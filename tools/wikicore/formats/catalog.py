"""Единая сборка каталога: wiki/graph.json и wiki/index.md.

Сборка детерминирована, без временной метки. Служебные файлы не индексируются.
Блоки кода исключены из разбора заголовков и ссылок.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .attachments import AttachmentResolver
from . import c4model, c4views, diagrams
from wikicore.base.fsutil import sha256_bytes
from wikicore.base.errors import OpError
from .ledger import file_sha_or_none
from .lintrules import Rules, form_problems
from .markdown import as_list, page_number, PAGE_RE

GRAPH_SCHEMA_VERSION = 2


@dataclass
class Build:
    graph: dict
    graph_bytes: bytes
    index_bytes: bytes
    page_sha: dict[str, str]          # имя файла -> sha
    parsed: dict                      # имя файла -> ParsedPage | None
    texts: dict[str, str]
    diagnostics: list[dict] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)   # посторонние файлы в wiki
    views: dict[str, bytes] = field(default_factory=dict)
    diagram_jobs: list = field(default_factory=list)


def list_wiki_files(wiki: Path) -> list[str]:
    if not wiki.exists():
        return []
    from wikicore.base.paths import filename_key, mac_metadata
    return sorted(filename_key(e.name) for e in os.scandir(wiki)
                  if not mac_metadata(e.name) and e.is_file(follow_symlinks=False))


def build(wiki: Path, rules: Rules) -> Build:
    from .ledger import parse_log
    log = parse_log(wiki / "log.md")
    archived = {n.removesuffix(".md") for r in log.records if r.get("type") == "source_remove"
                for n in r["deleted"]} if log.ok else set()
    names = list_wiki_files(wiki)
    pages, foreign = [], []
    for n in names:
        if n in rules.service_files:
            continue
        if n == rules.overview_name or rules.page_name_re.match(n):
            pages.append(n)
        elif not n.startswith(".tmp-product-agent-"):
            foreign.append(n)
    texts, shas, parsed, diags = {}, {}, {}, []
    stems = {p[:-3] for p in pages}
    for n in pages:
        data = (wiki / n).read_bytes()
        shas[n] = sha256_bytes(data)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            diags.append({"page": n, "problem": "не UTF-8"})
            parsed[n] = None
            continue
        texts[n] = text
        probs, page = form_problems(n, text, rules, existing=stems)
        parsed[n] = page
        for p in probs:
            diags.append({"page": n, "problem": p})

    g_pages, g_heads, g_edges = [], [], []
    attachments = AttachmentResolver(wiki.parent)
    for n in pages:
        p = parsed.get(n)
        stem = n[:-3]
        meta = p.meta if p else {}
        sb = meta.get("superseded_by")
        sb = (sb[:-3] if isinstance(sb, str) and sb.endswith(".md") else sb)
        g_pages.append({
            "name": stem,
            "number": page_number(n),
            "title": p.title if p else None,
            "aliases": [str(a) for a in as_list(meta.get("aliases"))],
            "status": meta.get("status"),
            "sources": [str(s) for s in as_list(meta.get("sources"))],
            "superseded_by": sb if isinstance(sb, str) else None,
            "sha256": shas[n],
        })
        if not p:
            continue
        head_texts = {}
        for h in p.headings:
            g_heads.append({"page": stem, "position": h.position, "level": h.level,
                            "text": h.text, "parent": h.parent})
            head_texts.setdefault(h.text, h.position)
            g_edges.append({"type": "contains",
                            "from": stem if h.parent is None else f"{stem}#{h.parent}",
                            "to": f"{stem}#{h.position}", "location": {"line": h.position}})
        for s in as_list(meta.get("sources")):
            g_edges.append({"type": "cites", "from": stem, "to": str(s),
                            "location": {"field": "sources"}})
        if isinstance(sb, str):
            g_edges.append({"type": "superseded_by", "from": stem, "to": sb,
                            "location": {"field": "superseded_by"}})
        for att in p.attachments:
            _, problem = attachments.resolve(att.target, [str(s) for s in as_list(meta.get("sources"))])
            if problem:
                diags.append({"page": n, "problem": problem, "line": att.line,
                              "check": "attachments"})
        for ln in p.links:
            loc = {"line": ln.line, "heading": ln.heading}
            if ln.section:
                loc["section"] = ln.section
            if meta.get("status") == "approved" and ln.target in archived and ln.target not in stems:
                g_edges.append({"type": "historical", "from": stem, "to": "log.md", "location": loc,
                                "former_page": ln.target})
                continue
            g_edges.append({"type": "links", "from": stem, "to": ln.target, "location": loc})
            if ln.target not in stems:
                diags.append({"page": n, "problem": f"неразрешённая ссылка [[{ln.target}]]",
                              "line": ln.line})
            elif ln.section:
                tp = parsed.get(ln.target + ".md")
                if tp and ln.section not in {h.text for h in tp.headings}:
                    diags.append({"page": n, "line": ln.line,
                                  "problem": f"раздел «{ln.section}» не найден в {ln.target}"})
    # циклы superseded_by
    succ = {gp["name"]: gp["superseded_by"] for gp in g_pages if gp["superseded_by"]}
    for start in sorted(succ):
        seen, cur = set(), start
        while cur in succ:
            if cur in seen:
                diags.append({"page": start + ".md", "problem": "цикл superseded_by"})
                break
            seen.add(cur)
            cur = succ[cur]
    # повторы номеров
    nums: dict[int, list[str]] = {}
    for n in pages:
        k = page_number(n)
        if k is not None:
            nums.setdefault(k, []).append(n)
    for k, lst in sorted(nums.items()):
        if len(lst) > 1:
            for n in lst:
                diags.append({"page": n, "problem": f"повтор номера {k:04d}"})
    for f in foreign:
        diags.append({"page": f, "problem": "посторонний файл в wiki"})

    g_pages.sort(key=lambda x: x["name"])
    g_heads.sort(key=lambda x: (x["page"], x["position"]))
    g_edges.sort(key=lambda e: (e["type"], e["from"], e["to"],
                                json.dumps(e["location"], sort_keys=True, ensure_ascii=False)))
    model = c4model.build(parsed, texts, rules.raw.get("c4", {}), diags)
    try:
        views = c4views.generate(model, {p["name"]: p["title"] or p["name"] for p in g_pages})
    except Exception as exc:
        raise OpError("operation_incomplete", "не удалось сформировать виды C4",
                      {"available_generation": file_sha_or_none(wiki / "graph.json"), "reason": str(exc)}) from exc
    model["views"] = [{"file": name, "sha256": sha256_bytes(data)} for name, data in views.items()]
    for name, page in parsed.items():
        for ref in page.views if page else ():
            if ref.target not in views:
                diags.append(c4model.issue(name, ref.line, "нет вида в поколении: " + ref.target))
    jobs, issues = diagrams.inspect(texts, model, rules)
    diags.extend(issues)
    jobs.extend((name, 1, "view", data.decode()) for name, data in views.items())
    graph = {"schema_version": GRAPH_SCHEMA_VERSION, "pages": g_pages,
             "headings": g_heads, "edges": g_edges, "model": model}
    graph_bytes = (json.dumps(graph, ensure_ascii=False, sort_keys=True, indent=1) + "\n"
                   ).encode("utf-8")
    index_bytes = render_index(graph, sha256_bytes(graph_bytes)).encode("utf-8")
    diags.sort(key=lambda d: (d["page"], d.get("line") or 0, d["problem"]))
    return Build(graph, graph_bytes, index_bytes, shas, parsed, texts, diags, foreign, views, jobs)


KIND_TITLES = [("DEF", "Определения"), ("CON", "Понятия"), ("ENT", "Сущности"),
               ("SUM", "Саммари источников"), ("CMP", "Сравнения"), ("SYN", "Синтез")]


def render_index(graph: dict, graph_sha: str) -> str:
    out = ["# Каталог wiki", "",
           "Формируется сервером проекта вместе с graph.json; вручную не редактируется.",
           f"Сборка graph.json: sha256 {graph_sha}", ""]
    by_kind: dict[str, list[dict]] = {}
    for p in graph["pages"]:
        m = PAGE_RE.match(p["name"] + ".md")
        by_kind.setdefault(m.group(1) if m else "overview", []).append(p)
    if "overview" in by_kind:
        out += ["## Обзор", ""]
        for p in by_kind["overview"]:
            out.append(f"- [[{p['name']}]] — {p['title'] or '(без заголовка)'}; {p['status']}")
        out.append("")
    for k, title in KIND_TITLES:
        lst = by_kind.get(k)
        if not lst:
            continue
        out += [f"## {title}", ""]
        for p in lst:
            line = f"- [[{p['name']}]] — {p['title'] or '(без заголовка)'}; {p['status']}"
            if p["aliases"]:
                line += "; синонимы: " + ", ".join(p["aliases"])
            if p["superseded_by"]:
                line += f"; заменена: [[{p['superseded_by']}]]"
            out.append(line)
        out.append("")
    model = graph.get("model", {})
    nodes = model.get("nodes", [])
    if nodes:
        out += ["## Модель систем", ""]
        parents = {e["from"]: e["to"] for e in model["edges"] if e["type"] == "c4_parent"}
        for system in (n for n in nodes if n["type"] == "система"):
            out.append(f"- [[{system['page']}]] — {system['status']}")
            out.extend(f"  - [[{n['page']}]] — {n['status']}" for n in nodes
                       if parents.get(n["key"]) == system["key"])
    return "\n".join(out).rstrip("\n") + "\n"


def max_number(wiki: Path) -> int:
    mx = 0
    for n in list_wiki_files(wiki):
        k = page_number(n)
        if k is not None and k > mx:
            mx = k
    return mx
