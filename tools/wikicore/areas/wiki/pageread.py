"""Список, чтение и поиск страниц wiki, чтение графа."""
from __future__ import annotations

import builtins as _b
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import sha256_bytes
from wikicore.formats import catalog
from wikicore.formats.ledger import file_sha_or_none
from wikicore.formats.lines import numbered, split_lines
from wikicore.formats.markdown import page_kind
from wikicore.formats.pagecheck import open_comparisons, page_receipt, unchecked

from . import textwindow
from .project_base import Ctx, READ_LIMIT_CHARS, make_cursor, read_cursor, version_of

LIST_PAGE = 200
SEARCH_PAGE = 50
builtins_range = _b.range


def wiki_page_list(res, ctx: Ctx, kind=None, status=None, cursor=None):
    b = catalog.build(ctx.wiki, ctx.rules)
    pages = b.graph["pages"]
    if kind:
        pages = [p for p in pages if (page_kind(p["name"] + ".md") or "overview") == kind]
    if status:
        pages = [p for p in pages if p["status"] == status]
    ver = version_of([[p["name"], p["sha256"]] for p in pages])
    start = int(read_cursor(cursor, ver).get("i", 0))
    chunk = pages[start:start + LIST_PAGE]
    res.data.update({
        "pages": [{"page": f"wiki/{p['name']}.md", "title": p["title"], "status": p["status"],
                   "aliases": p["aliases"], "sha256": p["sha256"],
                   "superseded_by": p["superseded_by"]} for p in chunk],
        "total": len(pages),
        "continuation": make_cursor(ver, i=start + LIST_PAGE)
        if start + LIST_PAGE < len(pages) else None})


def _read_any_wiki(ctx: Ctx, page: str) -> tuple[str, Path]:
    name = page.strip()
    if name.startswith("wiki/"):
        name = name[5:]
    if name in ctx.rules.service_files:
        return name, ctx.vault.resolve_in(ctx.wiki, name, must_exist=True)
    name = ctx.page_name(name)
    return name, ctx.page_path(name, must_exist=True)


def _range(rng, n: int) -> tuple[int, int]:
    if rng is None:
        return 1, n + 1
    if isinstance(rng, dict):
        s, e = rng.get("start_line", 1), rng.get("end_line", n + 1)
    elif isinstance(rng, list) and len(rng) == 2:
        s, e = rng
    else:
        raise OpError("invalid_argument", "range: {start_line, end_line} (полуоткрытый, с 1)")
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in (s, e)) or s < 1 \
            or e < s:
        raise OpError("invalid_argument", "range: недопустимые границы")
    return s, min(e, n + 1)


def wiki_page_read(res, ctx: Ctx, page, range=None, max_chars=None, cursor=None):
    if not isinstance(page, str):
        raise OpError("invalid_argument", "page: ожидалась строка")
    name, p = _read_any_wiki(ctx, page)
    try:
        data = p.read_bytes()
    except OSError as err:
        res.data["approval_check"] = unchecked(name, reason=err)
        raise OpError("operation_incomplete", "не удалось прочитать страницу", name) from err
    sha = sha256_bytes(data)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        res.data["approval_check"] = page_receipt(ctx, name, sha, data)
        raise OpError("unsupported_format", "файл не в UTF-8", name) from None
    check = page_receipt(ctx, name, sha, text)
    comparisons = []
    if name not in ctx.rules.service_files:
        comparisons = open_comparisons(ctx, res).get(name[:-3], [])
    res.data.update(status=check["status"], superseded_by=check["superseded_by"],
                    approval_check=check, open_comparisons=comparisons)
    if comparisons:
        res.warn("Открытые сравнения: " + ", ".join(comparisons))
    lines = split_lines(text)
    s, e = _range(range, len(lines))
    if max_chars is not None or cursor is not None:
        page_ref = f"wiki/{name}"
        version = textwindow.read_version("wiki_page_read", page_ref, sha, range, max_chars)
        result = textwindow.window(lines, s, e, max_chars, version, cursor)
        span = result["span"]
        res.data.update(page=page_ref, sha256=sha, total_lines=len(lines),
                        start_line=span["start_line"], end_line=span["last_line"] + 1, **result)
        return
    out, used, nxt = [], 0, None
    for i in builtins_range(s, e):
        ln = lines[i - 1]
        if used + len(ln) > READ_LIMIT_CHARS and out:
            nxt = i
            break
        out.append(ln)
        used += len(ln)
    res.data.update({"page": f"wiki/{name}", "sha256": sha, "total_lines": len(lines),
                     "start_line": s, "end_line": s + len(out),
                     "text": numbered(out, s),
                     "continuation": {"start_line": nxt, "end_line": e} if nxt else None})


def _match_columns(line, folded, index, length):
    """Translate a casefold match to original Unicode offsets (e.g. ß → ss)."""
    if len(line) == len(folded):
        return index, index + length
    offset = 0
    for column, char in enumerate(line):
        following = offset + len(char.casefold())
        if offset <= index < following:
            start = column
        if following >= index + length:
            return start, column + 1
        offset = following


def _search_window(lines, i, start, end, page, sha, budget, left):
    # One contiguous piece of the previous, matching and following line.
    first, stop = max(1, i), min(len(lines) + 1, i + 3)
    line = i + 1
    after = len(lines[i]) - end
    if i + 1 < len(lines):
        after += len(lines[i + 1])
    spare = max(0, left - (end - start))
    before = max(spare // 2, spare - after)
    offset = start - before
    if offset < 0 and line > first:
        line -= 1
        offset += len(lines[i - 1])
    rng = {"start_line": first, "end_line": stop}
    version = textwindow.read_version("wiki_page_read", page, sha, rng, budget)
    position = make_cursor(version, line=line, char=max(0, offset))
    result = textwindow.window(lines, first, stop, left, version, position)
    span = result["span"]
    return {"text": result["text"], "span": span,
            "truncated": (span["start_line"], span["start_char"]) != (first, 0)
                         or result["truncated"],
            "match_start_char": start, "match_end_char": end,
            "read_ref": {"page": page, "range": rng, "max_chars": budget,
                         "cursor": make_cursor(version, line=i + 1, char=start)}}


def wiki_page_search(res, ctx: Ctx, literal, scope=None, cursor=None, max_chars=None):
    if not isinstance(literal, str) or not literal.strip():
        raise OpError("invalid_argument", "literal: ожидалась непустая строка")
    if len(literal) > 500:
        raise OpError("limit_exceeded", "literal не длиннее 500 символов")
    b = catalog.build(ctx.wiki, ctx.rules)
    names = sorted(b.page_sha)
    if scope is not None:
        if isinstance(scope, str):
            scope = [scope]
        if not isinstance(scope, list):
            raise OpError("invalid_argument", "scope: вид (DEF, …), имя страницы или их список")
        sel = []
        for s in scope:
            if s in ctx.rules.kind_statuses or s == "overview":
                sel += [n for n in names if (page_kind(n) or "overview") == s]
            else:
                n = ctx.page_name(s)
                if n not in b.page_sha:
                    raise OpError("not_found", "страница не найдена", s)
                sel.append(n)
        names = sorted(set(sel))
    versions = [[n, b.page_sha[n]] for n in names]
    ver = version_of([literal] + versions)
    if max_chars is not None:
        textwindow.check_budget(max_chars)
        ver = version_of(["wiki_page_search", literal, scope, max_chars, versions])
    pos = read_cursor(cursor, ver).get("i", 0)
    if type(pos) is not int or pos < 0:
        raise OpError("invalid_argument", "позиция курсора вне результатов поиска")
    needle = literal.casefold()
    chunk, skipped = [], []
    checks = {}
    comparisons = open_comparisons(ctx, res, b)
    total, left = 0, max_chars
    for n in names:
        text = b.texts.get(n)
        if text is None:
            skipped.append(f"wiki/{n}: не UTF-8")
            continue
        ls = text.split("\n") if max_chars is None else split_lines(text)
        for i, ln in enumerate(ls):
            body = ln.removesuffix("\n")
            folded = body.casefold()
            index = folded.find(needle)
            if index < 0:
                continue
            total += 1
            if total <= pos or len(chunk) >= SEARCH_PAGE or left == 0:
                continue
            page, sha = f"wiki/{n}", b.page_sha[n]
            if max_chars is None:
                fragment = {"text": ln.rstrip("\r"),
                            "before": ls[i - 1].rstrip("\r") if i > 0 else None,
                            "after": ls[i + 1].rstrip("\r") if i + 1 < len(ls) else None}
            else:
                start, end = _match_columns(body, folded, index, len(needle))
                fragment = _search_window(ls, i, start, end, page, sha, max_chars, left)
                left -= len(fragment["text"])
            if page not in checks:
                checks[page] = page_receipt(ctx, n, sha, text)
                for problem in checks[page]["problems"]:
                    res.warn(f"{page}: {problem}")
                if n[:-3] in comparisons:
                    res.warn(f"{page}: открытые сравнения: " + ", ".join(comparisons[n[:-3]]))
            row = checks[page]
            chunk.append({"page": page, "line": i + 1, "sha256": sha, "status": row["status"],
                          "superseded_by": row["superseded_by"],
                          "open_comparisons": comparisons.get(n[:-3], []), **fragment})
    res.data["approval_checks"] = {p: r for p, r in checks.items() if r["status"] == "approved"}
    more = pos + len(chunk) < total
    res.data.update({"literal": literal, "matching": "буквально, без учёта регистра, по строкам",
                     "pages_searched": len(names), "total_matches": total,
                     "matches": chunk, "skipped": skipped,
                     "continuation": make_cursor(ver, i=pos + len(chunk)) if more else None})
    if max_chars is not None:
        res.data["truncated"] = more or any(hit["truncated"] for hit in chunk)
    if skipped:
        res.warn("часть страниц не просмотрена; см. skipped")


def wiki_graph_read(res, ctx: Ctx, query=None, page=None, detail="pages", hops=1,
                    max_heading_level=None, cursor=None):
    if detail not in ("pages", "sections", "model"):
        raise OpError("invalid_argument", "detail: pages, sections или model")
    if not isinstance(hops, int) or isinstance(hops, bool) or not 0 <= hops <= 3:
        raise OpError("invalid_argument", "hops: целое 0–3")
    if max_heading_level is not None and (not isinstance(max_heading_level, int)
                                          or not 1 <= max_heading_level <= 6):
        raise OpError("invalid_argument", "max_heading_level: 1–6")
    b = catalog.build(ctx.wiki, ctx.rules)
    g = b.graph
    stored = file_sha_or_none(ctx.wiki / "graph.json")
    current = stored == sha256_bytes(b.graph_bytes)
    by_name = {p["name"]: p for p in g["pages"]}
    model_nodes = {n["page"]: n for n in g["model"]["nodes"]}
    page_keys = {n["key"]: n["page"] for n in model_nodes.values()}
    adj: dict[str, set] = {n: set() for n in by_name}
    if detail == "model":
        for e in g["model"]["edges"]:
            a, z = page_keys[e["from"]], page_keys[e["to"]]
            adj[a].add(z)
            adj[z].add(a)
    for e in g["edges"] if detail != "model" else ():
        if e["type"] in ("links", "superseded_by") and e["from"] in by_name \
                and e["to"] in by_name:
            adj[e["from"]].add(e["to"])
            adj[e["to"]].add(e["from"])
    seeds = set()
    if page:
        n = ctx.page_name(page)[:-3]
        if n not in by_name:
            raise OpError("not_found", "страница не найдена", page)
        seeds.add(n)
    if query:
        q = str(query).casefold()
        seeds |= {n for n, p in by_name.items() if q in n.casefold()
                  or q in (p["title"] or "").casefold()
                  or any(q in a.casefold() for a in p["aliases"])}
    if not page and not query:
        seeds = set(by_name)
        hops = 0
    if detail == "model":
        seeds &= model_nodes.keys()
    dist = {n: 0 for n in seeds}
    frontier = set(seeds)
    for h in builtins_range(1, hops + 1):
        nxt = set()
        for n in frontier:
            for m in adj[n]:
                if m not in dist:
                    dist[m] = h
                    nxt.add(m)
        frontier = nxt
    names = sorted(dist, key=lambda n: (dist[n], n))
    ver = version_of([sha256_bytes(b.graph_bytes), query, page, detail, hops, max_heading_level])
    pos = int(read_cursor(cursor, ver).get("i", 0))
    chunk = names[pos:pos + LIST_PAGE]
    sel = set(chunk)
    nodes = [{**by_name[n], "hop": dist[n]} for n in chunk]
    edges = [e for e in g["edges"] if e["type"] != "contains" and
             (e["from"] in sel or e["to"] in sel)]
    out = {"graph_sha256": sha256_bytes(b.graph_bytes), "stored_graph_current": current,
           "nodes": nodes, "edges": edges, "total_nodes": len(names),
           "continuation": make_cursor(ver, i=pos + LIST_PAGE)
           if pos + LIST_PAGE < len(names) else None}
    if detail == "sections":
        heads = [h for h in g["headings"] if h["page"] in sel and
                 (max_heading_level is None or h["level"] <= max_heading_level)]
        keep = {f"{h['page']}#{h['position']}" for h in heads}
        out["headings"] = heads
        out["edges"] += [e for e in g["edges"] if e["type"] == "contains" and e["to"] in keep]
    if detail == "model":
        out["nodes"] = [{**model_nodes[n], "hop": dist[n]} for n in chunk]
        out["edges"] = [e for e in g["model"]["edges"]
                        if page_keys[e["from"]] in dist and page_keys[e["to"]] in dist
                        and (page_keys[e["from"]] in sel or page_keys[e["to"]] in sel)]
        out["views"] = g["model"]["views"]
    visible_diags = sel | ({ctx.page_name(page)[:-3]} if page and detail == "model" else set())
    out["diagnostics"] = [d for d in b.diagnostics if d["page"][:-3] in visible_diags
                          or not d["page"].endswith(".md") or detail == "model" and not (query or page)]
    if not current:
        res.warn("сохранённый graph.json не соответствует текущей wiki; ответ построен по "
                 "текущим файлам, восстановление — wiki_catalog_rebuild")
    res.data.update(out)
