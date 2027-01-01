"""Операции источников, ingest и wiki сервера проекта.

Каждая функция имеет вид op(res, ctx, ...) и вызывается через errors.run_op.
Запись wiki — только под блокировкой wiki по протоколу намерение → запись → итог
(project_base.write_page). Долгий вызов checker выполняется без блокировки.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from wikicore.formats import catalog
from . import c4publish, plantuml, sourceupdate, textwindow
from wikicore.formats.pagecheck import open_comparisons, page_receipt, unchecked
from wikicore.base.errors import OpError
from wikicore.formats.extract import SUPPORTED, extract, fmt_of
from wikicore.base.fsutil import TMP_PREFIX, atomic_replace, canonical_json, local_date, pages_set_sha256, sha256_bytes, \
    sha256_file
from wikicore.formats.journal import ingest_attempts_info, ingest_unknown_outcomes, ingest_budget_links
from .wikilog import append_records, write_sources
from wikicore.formats.ledger import (file_sha_or_none, ingest_page_set, ingest_states,
                     parse_sources, source_identity, source_versions,
                     source_versions_current, ingest_verdict, unresolved_ingest_writes)
from wikicore.formats.lines import MAX_NEW_TEXT_BYTES, apply_replacements, check_new_text, decode_utf8, \
    numbered, split_lines
from wikicore.formats.lintrules import form_problems
from .lintcheck import body_lines_with, decision_pins_path
from wikicore.formats.lintversion import LINT_REVISION, current_lint
from wikicore.formats.markdown import PAGE_RE, SLUG_RE, PageFormatError, as_list, page_kind, parse_page, \
    split_frontmatter
from wikicore.base.paths import is_link_or_junction, filename_key, mac_metadata
from .project_base import READ_LIMIT_CHARS, Ctx, make_cursor, read_cursor, reconcile_dangling, \
    version_of, write_page

OK_VERDICTS = ("passed", "passed_with_notes")
SCAN_LIMIT = 5000
LIST_PAGE = 200
SEARCH_PAGE = 50


def sha_arg(v, where: str) -> str:
    if not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
        raise OpError("invalid_argument", f"{where}: ожидался SHA-256 (64 строчные hex-цифры)")
    return v


# источники

def _source_path(ctx: Ctx, rel: str, *, must_exist=True) -> tuple[Path, str]:
    """Путь источника ingest/чтения: raw или workspace/decisions."""
    p = ctx.vault.resolve_vault_rel(rel, [ctx.vault.raw, ctx.vault.decisions],
                                    must_exist=must_exist)
    if must_exist and not p.is_file():
        raise OpError("invalid_argument", "путь указывает не на файл", rel)
    return p, ctx.vault.rel(p)


def source_scan(res, ctx: Ctx, paths=None, recursive=True):
    raw = ctx.vault.raw
    entries, sprob = parse_sources(ctx.sources_path)
    recorded = {filename_key(name): name for name in entries}
    issues = list(sprob)
    complete = True
    scopes = []
    if paths is None:
        paths = ["raw"]
    if not isinstance(paths, list) or not paths:
        raise OpError("invalid_argument", "paths: ожидался непустой список путей внутри raw")
    if not raw.exists():
        return _scan_out(res, ["raw"], False, [], ["каталог raw отсутствует"], entries)
    targets = []
    for rel in paths:
        if not isinstance(rel, str):
            raise OpError("invalid_argument", "paths: элементы должны быть строками")
        if rel.strip().rstrip("/\\") in ("raw", ""):
            targets.append(raw)
            scopes.append("raw")
            continue
        p = ctx.vault.resolve_vault_rel(rel, [raw], must_exist=True)
        targets.append(p)
        scopes.append(ctx.vault.rel(p))
    files: list[Path] = []

    def walk(d: Path):
        nonlocal complete
        try:
            it = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError as e:
            complete = False
            issues.append(f"{ctx.vault.rel(d)}: недоступно ({type(e).__name__})")
            return
        for e in it:
            if mac_metadata(e.name):
                continue
            p = Path(e.path)
            if is_link_or_junction(p):
                complete = False
                issues.append(f"{ctx.vault.rel(p)}: ссылка или junction пропущены")
                continue
            if e.is_dir(follow_symlinks=False):
                if recursive:
                    walk(p)
            elif e.is_file(follow_symlinks=False) and not e.name.startswith(TMP_PREFIX):
                files.append(p)

    for t in targets:
        if any(mac_metadata(part) for part in t.relative_to(raw).parts):
            continue
        if t.is_dir():
            walk(t)
        else:
            files.append(t)
    files = sorted(set(files))
    if len(files) > SCAN_LIMIT:
        complete = False
        issues.append(f"обойдено {SCAN_LIMIT} из {len(files)} файлов; сузьте paths")
        files = files[:SCAN_LIMIT]
    items = []
    for p in files:
        rel = ctx.vault.rel(p)
        rel = recorded.get(rel, rel)
        fmt = fmt_of(p)
        try:
            size = p.stat().st_size
            sha = sha256_file(p)
        except OSError as e:
            complete = False
            issues.append(f"{rel}: не читается ({type(e).__name__})")
            continue
        items.append({"path": rel, "format": fmt or p.suffix.lower().lstrip(".") or None,
                      "supported": fmt is not None, "size": size, "sha256": sha})
        if p.suffix.lower() in (".pdf", ".epub"):
            from wikicore.areas.conversion.conversion import pair_status
            if rel in entries:
                items[-1].update(conversion_status="migration_blocked",
                                 conversion_reason="оригинал уже зарегистрирован; требуется миграция")
            else:
                items[-1].update(pair_status(ctx.vault.root, rel, sha))
            items[-1]['knowledge_source'] = False
            items[-1]['conversion_message'] = ('требуют конвертации' if items[-1]['conversion_status'] in ('required','pending')
                                                else items[-1]['conversion_status'])
    return _scan_out(res, scopes, complete, items, issues, entries, ctx.vault.root)


def _scan_out(res, scopes, complete, items, issues, entries, root=None):
    by_sha_files: dict[str, list[str]] = {}
    for it in items:
        by_sha_files.setdefault(it["sha256"], []).append(it["path"])
    in_scope = [e for p, e in entries.items() if p.startswith("raw/") and any(
        s == "raw" or p == s or p.startswith(s.rstrip("/") + "/") for s in scopes)]
    scanned = {it["path"] for it in items}
    missing_entries = [e for e in in_scope if e["path"] not in scanned]
    reg_by_sha: dict[str, list[dict]] = {}
    for e in entries.values():
        reg_by_sha.setdefault(e["sha256"], []).append(e)
    moved_used = set()
    unreg_by_sha: dict[str, int] = {}
    for it in items:
        if it["supported"] and it["path"] not in entries:
            unreg_by_sha[it["sha256"]] = unreg_by_sha.get(it["sha256"], 0) + 1
    for it in items:
        if not it["supported"]:
            it["category"] = "unsupported"
            continue
        e = entries.get(it["path"])
        if e:
            it["category"] = "unchanged" if e["sha256"] == it["sha256"] else "changed"
            if it["category"] == "changed":
                it["registered_sha256"] = e["sha256"]
            continue
        cands = [m for m in missing_entries if m["sha256"] == it["sha256"]
                 and m["path"] not in moved_used]
        if cands and unreg_by_sha[it["sha256"]] > 1:
            it["category"] = "duplicate"
            it["possible_move_of"] = [m["path"] for m in cands]
            it["same_content_as"] = sorted(p for p in by_sha_files[it["sha256"]]
                                           if p != it["path"])
            continue
        if cands:
            it["category"] = "moved"
            it["registered_path"] = cands[0]["path"]
            moved_used.add(cands[0]["path"])
            continue
        others = [p for p in by_sha_files[it["sha256"]] if p != it["path"]] + \
                 [e["path"] for e in reg_by_sha.get(it["sha256"], [])]
        if others:
            it["category"] = "duplicate"
            it["same_content_as"] = sorted(set(others))
        else:
            it["category"] = "new"
            it["update_candidates"] = sourceupdate.move_candidates(entries, it["path"],
                                                                  root) if root else []
    missing = [{"path": m["path"], "registered_sha256": m["sha256"], "category": "missing"}
               for m in missing_entries if m["path"] not in moved_used]
    summary: dict[str, int] = {}
    for it in items + missing:
        summary[it["category"]] = summary.get(it["category"], 0) + 1
    res.data.update({"scope": scopes, "complete": complete, "items": items + missing,
                     "issues": issues, "summary": summary})
    if not complete:
        res.warn("обход неполон: отсутствие файла вне охваченной области не доказано")


def source_read(res, ctx: Ctx, path, expected_sha256, location=None, cursor=None):
    sha_arg(expected_sha256, "expected_sha256")
    allowed = [ctx.vault.raw, ctx.vault.decisions, ctx.vault.incoming]
    p = ctx.vault.resolve_vault_rel(path, allowed, must_exist=True)
    if not p.is_file():
        raise OpError("invalid_argument", "путь указывает не на файл", path)
    fmt = fmt_of(p)
    if fmt is None:
        raise OpError("unsupported_format", f"формат не поддерживается; доступно {list(SUPPORTED)}",
                      path)
    data = p.read_bytes()
    sha = sha256_bytes(data)
    if sha != expected_sha256:
        raise OpError("version_conflict", "версия источника отличается от ожидаемой",
                      {"path": ctx.vault.rel(p), "current_sha256": sha})
    ex = extract(p, data)
    segs = ex.segments
    if location:
        segs = [s for s in segs if location in s.location]
        if not segs:
            raise OpError("not_found", "место не найдено",
                          {"location": location, "available": [s.location for s in ex.segments][:200]})
    pos = read_cursor(cursor, sha + (location or ""))
    si, off = int(pos.get("s", 0)), int(pos.get("o", 0))
    out, used, nxt = [], 0, None
    while si < len(segs):
        s = segs[si]
        chunk = s.text[off:]
        room = READ_LIMIT_CHARS - used
        if len(chunk) > room:
            if room < 500 and out:
                nxt = (si, off)
                break
            out.append({"location": s.location, "text": chunk[:room], "from_char": off})
            nxt = (si, off + room)
            break
        out.append({"location": s.location, "text": chunk, "from_char": off} if off else
                   {"location": s.location, "text": chunk})
        used += len(chunk)
        si, off = si + 1, 0
    res.data.update({
        "path": ctx.vault.rel(p), "sha256": sha, "format": fmt, "content": out,
        "structure": ex.structure,
        "coverage": {"extraction_complete": ex.complete, "segments_total": len(segs),
                     "response_truncated": nxt is not None, "limitations": ex.limitations},
        "continuation": make_cursor(sha + (location or ""), s=nxt[0], o=nxt[1]) if nxt else None,
        "issues": ex.issues,
    })
    if not ex.complete:
        res.warn("извлечение неполное: источник нельзя считать обработанным полностью")


def source_relink(res, ctx: Ctx, old_path, new_path, expected_sha256, choices=None):
    sha_arg(expected_sha256, "expected_sha256")
    res.plan("сверка путей и хэша", "реестр источников", "ссылки страниц", "каталог")
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        old_p = ctx.vault.resolve_vault_rel(old_path, [ctx.vault.raw])
        old_rel = ctx.vault.rel(old_p)
        if old_p.exists():
            raise OpError("invalid_argument", "старый путь ещё существует; перенос не установлен",
                          old_rel)
        new_p = ctx.vault.resolve_vault_rel(new_path, [ctx.vault.raw], must_exist=True)
        new_rel = ctx.vault.rel(new_p)
        sha = sha256_file(new_p)
        if sha != expected_sha256:
            raise OpError("version_conflict", "хэш нового файла отличается от ожидаемого",
                          {"path": new_rel, "current_sha256": sha})
        entries, probs = parse_sources(ctx.sources_path)
        if probs:
            raise OpError("operation_incomplete", "SOURCES.md не разбирается", probs[:20])
        e = entries.get(old_rel)
        if not e:
            raise OpError("not_found", "старый путь не значится в SOURCES.md", old_rel)
        if e["sha256"] != sha:
            raise OpError("version_conflict", "содержимое нового файла не совпадает с "
                          "зарегистрированной версией; это не перенос",
                          {"registered_sha256": e["sha256"], "current_sha256": sha})
        if new_rel in entries:
            raise OpError("already_exists", "новый путь уже значится в SOURCES.md", new_rel)
        same = [p for p, x in entries.items() if x["sha256"] == sha and p != old_rel]
        if same:
            raise OpError("invalid_argument", "хэш неоднозначен: та же версия зарегистрирована "
                          "под другим путём", same)
        for ing in ingest_states(st).values():
            reserved = {s["path"] for s in ing.sources} | {
                s["previous_registration"]["path"] for s in ing.sources if "previous_registration" in s}
            if not ing.finished and not ing.cancelled and reserved.intersection((old_rel, new_rel)):
                raise OpError("invalid_argument", "старый путь входит в незавершённый ingest",
                              ing.ingest_id)
        res.done("сверка путей и хэша")
        new_entries = dict(entries)
        new_entries.pop(old_rel)
        new_entries[new_rel] = {**e, "path": new_rel}
        write_sources(ctx.sources_path, new_entries)
        append_records(ctx.log_path, st, [{"type": "source_relink", "old_path": old_rel,
                                           "new_path": new_rel, "sha256": sha}],
                       heading=f"перенос источника {old_rel} → {new_rel}")
        res.done("реестр источников")
        affected, skipped = [], []
        b = catalog.build(ctx.wiki, ctx.rules)
        for name, page in sorted(b.parsed.items()):
            if not page:
                continue
            cur_srcs = [str(s) for s in as_list(page.meta.get("sources"))]
            in_sources = old_rel in cur_srcs
            text = b.texts[name]
            body_lines = body_lines_with(text, old_rel)
            if not in_sources and not body_lines:
                continue
            if page.meta.get("status") == "approved":
                skipped.append({"page": f"wiki/{name}",
                                "reason": "approved не переписывается автоматически"})
                continue
            fm, body_start = split_frontmatter(text)
            lines = text.split("\n")
            head = "\n".join(lines[:body_start - 1]).replace(old_rel, new_rel)
            body = "\n".join(lines[body_start - 1:])
            body_kept = bool(body_lines) and decision_pins_path(ctx.vault.root, cur_srcs, old_rel)
            if body_lines and not body_kept:
                body = body.replace(old_rel, new_rel)
            new_text = head + "\n" + body
            if in_sources:
                try:
                    srcs = [str(s) for s in
                            as_list(parse_page(name, new_text).meta.get("sources"))]
                except PageFormatError:
                    srcs = []
                if new_rel not in srcs or old_rel in srcs:
                    skipped.append({"page": f"wiki/{name}", "reason": "ссылку не удалось "
                                    "заменить однозначно во frontmatter"})
                    continue
            if body_kept:
                skipped.append({"page": f"wiki/{name}", "lines": body_lines,
                                "reason": "прежний путь в тексте совпадает с записью решения "
                                "из sources; текст не изменён, решение за владельцем"})
            if new_text == text:
                continue
            rec = write_page(ctx, res, st, name, b.page_sha[name], new_text.encode("utf-8"),
                             {"relink": {"old_path": old_rel, "new_path": new_rel}})
            if body_lines and not body_kept:
                rec["body_lines"] = body_lines
            affected.append(rec)
        res.done("ссылки страниц")
        rebuild_catalog(ctx, st, res, reason="source_relink")
        res.done("каталог")
    res.data.update({"old_path": old_rel, "new_path": new_rel, "sha256": sha,
                     "affected": affected, "pending": skipped})
    if skipped:
        res.warn("часть ссылок не обновлена автоматически; см. pending")


# каталог

def publish_catalog(ctx, st, b, reason):
    def record(changed, token):
        append_records(ctx.log_path, st, [{"type": "catalog", "reason": reason,
                                          "graph_sha256": sha256_bytes(b.graph_bytes),
                                          "index_sha256": sha256_bytes(b.index_bytes), "changed": changed,
                                          "publication": token}], atomic=True)
    return c4publish.publish(ctx.wiki, b, record)


def rebuild_catalog(ctx: Ctx, st, res, reason: str, *, ingest=False) -> dict:
    c4publish.recover(ctx.wiki)
    try:
        b = catalog.build(ctx.wiki, ctx.rules)
        b.diagnostics.extend(plantuml.validate(b.diagram_jobs, ctx.rules, b.diagnostics))
    except OpError:
        raise
    except Exception as exc:
        raise OpError("operation_incomplete", "не удалось подготовить поколение каталога",
                      {"available_generation": file_sha_or_none(ctx.wiki / "graph.json"),
                       "reason": str(exc)}) from exc
    invalid = [d for d in b.diagnostics if d.get("check") in ("c4", "plantuml")
               and d.get("severity") == "error"]
    g_sha, i_sha = sha256_bytes(b.graph_bytes), sha256_bytes(b.index_bytes)

    if invalid and not ingest:
        raise OpError("operation_incomplete", "ошибки модели или схем; сохранено прежнее поколение",
                      {"diagnostics": invalid, "available_generation": file_sha_or_none(ctx.wiki / "graph.json")})
    staged = ingest and bool(b.diagram_jobs or invalid or c4publish.stored(ctx.wiki).get("views"))
    changed = [] if staged else publish_catalog(ctx, st, b, reason)
    return {"graph_sha256": g_sha, "index_sha256": i_sha, "changed": changed,
            "pages": len(b.graph["pages"]), "diagnostics": b.diagnostics, "build": b,
            "staged": staged, "valid": not invalid}


def wiki_catalog_rebuild(res, ctx: Ctx):
    res.plan("сборка graph.json и index.md")
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        out = rebuild_catalog(ctx, st, res, reason="manual")
    out.pop("build")
    res.done("сборка graph.json и index.md")
    res.data.update(out)


# ingest

def find_ingest(st, ingest_id):
    if not isinstance(ingest_id, str) or not ingest_id:
        raise OpError("invalid_argument", "ingest_id: ожидалась строка")
    ing = ingest_states(st).get(ingest_id)
    if not ing:
        raise OpError("not_found", "ingest не найден", ingest_id)
    return ing


def _new_ingest_id(st) -> str:
    day = local_date().replace("-", "")
    n = sum(1 for r in st.records if r.get("type") == "ingest_begin"
            and str(r.get("ingest_id", "")).startswith(f"ING-{day}-"))
    return f"ING-{day}-{n + 1:03d}"


def _ingest_view(ctx: Ctx, ing, *, journal=None, log=None, built=None) -> dict:
    srcs = []
    for s in ing.sources:
        p = ctx.vault.root / s["path"]
        cur = file_sha_or_none(p) if p.is_file() else None
        srcs.append({"path": s["path"], "sha256": s["sha256"], "current_sha256": cur,
                     "actual": cur == s["sha256"],
                     "extraction_complete": s.get("extraction_complete", True)})
    pages = []
    for name, r in sorted(ing.pages.items()):
        cur = file_sha_or_none(ctx.wiki / name)
        pages.append({"page": f"wiki/{name}", "recorded_sha256": r.get("sha256_after"),
                      "current_sha256": cur, "status": r.get("status")})
    js = journal if journal is not None else None
    out = {"ingest_id": ing.ingest_id, "sources": srcs, "pages": pages,
           "task_id": ing.begin.get("task_id"), "primary_path": ing.begin.get("primary_path"),
           "unfinished_writes": [{"page": d["page"], "seq": d["seq"]} for d in ing.dangling],
           "stages": [{"stage": s["stage"], "at": s.get("at"),
                       **({"verdict": s.get("verdict"), "review_id": s.get("review_id")}
                          if s["stage"] == "lint_result" else {})} for s in ing.stages],
           "finished": bool(ing.finished), "cancelled": bool(ing.cancelled),
           "state": "cancelled" if ing.cancelled else "finished" if ing.finished else "active",
           "continues": ing.begin.get("continues")}
    log = log if log is not None else ctx.log_state()
    if ing.finished and "model_changes" in ing.finished:
        out["model_changes"] = ing.finished["model_changes"]
    previous = ingest_states(log).get(ing.begin.get("continues"))
    if previous:
        out["previous_pages"] = [{"page": f"wiki/{n}", "kind": page_kind(n),
                                  "recorded_sha256": r.get("sha256_after"),
                                  "current_sha256": file_sha_or_none(ctx.wiki / n)}
                                 for n, r in sorted(previous.pages.items())]
        out["previous_sum_pages"] = [p for p in out["previous_pages"] if p["kind"] == "SUM"]
    if ing.begin.get("related_pages"):
        out["previous_pages"], approved = sourceupdate.previous_pages(ctx, ing, built)
        if approved:
            out["approved_pages"] = approved
        out["previous_sum_pages"] = [p for p in out["previous_pages"] if p["kind"] == "SUM"]
    out["source_links"] = ing.begin.get("source_links", [])
    if js is not None:
        if js.ok:
            out["attempts"] = ingest_attempts_info(
                js, log, ing.ingest_id, ctx.checker_limits.get("lint_script_runs_per_ingest"))
            out["unknown_model_outcomes"] = ingest_unknown_outcomes(
                js, log, ing.ingest_id, include_acknowledged=True)
            out["budget_links"] = ingest_budget_links(js, log, ing.ingest_id)
        else:
            out["attempts"] = {"status": "unknown", "used": None, "extensions": None,
                               "base_limit": ctx.checker_limits.get("lint_script_runs_per_ingest"),
                               "allowed": None, "available": None,
                               "reason": "журнал проверок повреждён", "problems": js.problems}
    return out


def _continuation_sources(previous, checked, source_links):
    old = {s["path"]: s for s in previous.sources}
    new = {s["path"]: s for s in checked}
    links = {}
    if source_links is not None:
        if not isinstance(source_links, list):
            raise OpError("invalid_argument", "source_links: список {previous_path, path}")
        for link in source_links:
            if not isinstance(link, dict) or set(link) != {"previous_path", "path"} or \
                    not all(isinstance(v, str) for v in link.values()):
                raise OpError("invalid_argument", "source_links: ровно previous_path, path")
            before, after = link["previous_path"], link["path"]
            if before not in old or after not in new or after in links or before in links.values():
                raise OpError("invalid_argument", "source_links: неверная или повторная связь", link)
            # Явная связь не переименовывает очевидную идентичность для сброса лимита.
            if after in old and before != after or before in new and before != after:
                raise OpError("invalid_argument", "source_links противоречит сохранённому пути", link)
            same_hash = [p for p, s in old.items() if s["sha256"] == new[after]["sha256"]]
            if len(same_hash) == 1 and before != same_hash[0]:
                raise OpError("invalid_argument", "source_links противоречит однозначному хэшу", link)
            links[after] = before
    for path in new:
        if path not in links and path in old and path not in links.values():
            links[path] = path
    for path, source in new.items():
        if path in links:
            continue
        matches = [p for p, s in old.items() if p not in links.values() and
                   s["sha256"] == source["sha256"]]
        reverse = [p for p in new if p not in links and new[p]["sha256"] == source["sha256"]]
        if len(matches) == len(reverse) == 1:
            links[path] = matches[0]
    unmatched_old = set(old) - set(links.values())
    unmatched_new = set(new) - set(links)
    if len(unmatched_old) == len(unmatched_new) == 1:
        links[next(iter(unmatched_new))] = next(iter(unmatched_old))
    elif unmatched_old or unmatched_new:
        raise OpError("confirmation_required", "связь источников неоднозначна или состав изменён; "
                      "уточните у владельца и передайте source_links", {
                          "previous_paths": sorted(unmatched_old), "paths": sorted(unmatched_new)})
    for path, before in links.items():
        new[path]["identity"] = source_identity(previous, old[before])
    return [{"previous_path": links[p], "path": p} for p in sorted(links)]


def _check_ingest_source(ctx: Ctx, i, s) -> dict:
    """Один источник ingest: формат, ожидаемая версия и извлекаемый текст."""
    if not isinstance(s, dict) or set(s) != {"path", "expected_sha256"}:
        raise OpError("invalid_argument", f"sources[{i}]: ровно поля path, expected_sha256")
    sha_arg(s["expected_sha256"], f"sources[{i}].expected_sha256")
    p, rel = _source_path(ctx, s["path"])
    fmt = fmt_of(p)
    if fmt is None:
        raise OpError("unsupported_format", "формат источника не поддерживается", rel)
    data = p.read_bytes()
    sha = sha256_bytes(data)
    if sha != s["expected_sha256"]:
        raise OpError("version_conflict", "версия источника отличается от ожидаемой",
                      {"path": rel, "current_sha256": sha})
    ex = extract(p, data)
    if not ex.search_text().strip():
        raise OpError("extraction_incomplete", "из источника не извлечено текста; "
                      "как полный не загружается", {"path": rel, "issues": ex.issues})
    return {"path": rel, "sha256": sha, "format": fmt, "extraction_complete": ex.complete,
            **({"extraction_issues": ex.issues[:10]} if ex.issues else {})}


def _check_ingest_request(ctx: Ctx, sources, task_id, primary_path) -> list[dict]:
    checked = [_check_ingest_source(ctx, i, s) for i, s in enumerate(sources)]
    paths = [c["path"] for c in checked]
    if len(set(paths)) != len(paths):
        raise OpError("invalid_argument", "повтор источника в sources")
    if primary_path is not None and primary_path not in paths:
        raise OpError("invalid_argument", "primary_path должен входить в sources", primary_path)
    if task_id is not None and (not isinstance(task_id, str) or not task_id):
        raise OpError("invalid_argument", "task_id: ожидалась строка")
    return checked


def _same_request(active, want, continues, source_links, statement) -> bool:
    """Незавершённый ingest с тем же запросом (повтор после потери ответа)."""
    if active.finished or active.cancelled or "request_source_links" not in active.begin:
        return False
    return ({s["path"]: s["sha256"] for s in active.sources} == want and
            active.begin.get("continues") == continues and
            active.begin["request_source_links"] == source_links and
            active.begin.get("source_links_owner_statement") == statement)


def _continuation_links(st, previous, checked, source_links) -> list[dict]:
    """Связи с источниками отменённого ingest; подтверждённый перенос переходит без изменений."""
    if not previous.cancelled:
        raise OpError("invalid_argument", "continues должен ссылаться на отменённый ingest")
    links = _continuation_sources(previous, checked, source_links)
    for link in links:
        prior_source = next(s for s in previous.sources if s["path"] == link["previous_path"])
        prior_registration = prior_source.get("previous_registration")
        if prior_registration:
            current_source = next(s for s in checked if s["path"] == link["path"])
            if link["path"] != prior_source["path"] or (
                    prior_registration["path"] != link["path"] and
                    current_source["sha256"] != prior_source["sha256"]):
                raise OpError("confirmation_required", "версия/путь подтверждённого переноса "
                              "изменены после отмены; требуется отдельное согласование связи")
            current_source["previous_registration"] = dict(prior_registration)
    if unresolved_ingest_writes(st, previous.ingest_id):
        raise OpError("operation_incomplete", "неразрешённые намерения прежнего ingest")
    return links


def _registered_links(ctx: Ctx, checked, states, source_links, statement):
    entries, problems = parse_sources(ctx.sources_path)
    if problems:
        raise OpError("operation_incomplete", "SOURCES.md не разбирается", problems[:20])
    return sourceupdate.registered_links(ctx, checked, entries, states, source_links, statement)


def _overlapping_ingest(states, checked, want, previous):
    """Первый незавершённый ingest, пересекающийся по путям или идентичности источников."""
    old_paths = {s["previous_registration"]["path"] for s in checked
                 if "previous_registration" in s}
    for ing in states.values():
        if ing.finished or ing.cancelled:
            continue
        have = {s["path"]: s["sha256"] for s in ing.sources}
        reserved = set(have) | {s["previous_registration"]["path"] for s in ing.sources
                                if "previous_registration" in s}
        common = reserved & (set(want) | old_paths)
        identity_overlap = previous and any(
            source_identity(ing, s) in {c.get("identity") for c in checked} for s in ing.sources)
        if common or identity_overlap:
            return ing, have, common
    return None


def _resume_overlap(res, ctx: Ctx, st, overlap, want, continues, links, statement) -> None:
    """Пересечение допустимо только как возврат того же незавершённого ingest."""
    ing, have, common = overlap
    version_paths = set(have) & set(want)
    if any(have[p] != want[p] for p in version_paths):
        raise OpError("version_conflict",
                      "источник входит в незавершённый ingest с другой версией; "
                      "продолжение остановлено до оценки новой версии",
                      {"ingest_id": ing.ingest_id,
                       "paths": sorted(p for p in version_paths if have[p] != want[p])})
    if have == want and ing.begin.get("continues") == continues and \
            ing.begin.get("source_links", []) == (links or []) and \
            ing.begin.get("source_links_owner_statement") == statement:
        res.data.update(_ingest_view(ctx, ing, journal=ctx.journal(), log=st))
        res.data["resumed"] = True
        res.done("запись начала ingest")
        res.warn("возвращён существующий незавершённый ingest с теми же версиями")
        return
    raise OpError("already_exists", "источники пересекаются с незавершённым ingest "
                  "другого состава", {"ingest_id": ing.ingest_id, "paths": sorted(common)})


def _check_no_continuation(states, continues):
    children = [i.ingest_id for i in states.values() if i.begin.get("continues") == continues]
    if children:
        raise OpError("confirmation_required", "у этого ingest уже есть продолжение; "
                      "используйте актуальный конец цепочки", {"ingest_ids": children})


def _check_no_cancelled_candidates(states, want):
    continued = {i.begin.get("continues") for i in states.values()}
    candidates = [i.ingest_id for i in states.values() if i.cancelled and
                  i.ingest_id not in continued and any(
                      s["path"] in want or s["sha256"] in want.values() for s in i.sources)]
    if candidates:
        raise OpError("confirmation_required", "найден отменённый ingest; укажите "
                      "явную связь continues, при неоднозначности уточните владельца",
                      {"ingest_ids": candidates})


def _begin_record(iid, checked, *, source_links, links, previous, continues, related,
                  statement, task_id, primary_path) -> dict:
    rec = {"type": "ingest_begin", "ingest_id": iid, "sources": checked,
           "request_source_links": source_links}
    if links:
        rec["source_links"] = links
    if previous:
        rec["continues"] = continues
    if related:
        rec["related_pages"] = related
    if statement is not None:
        rec["source_links_owner_statement"] = statement
    if task_id:
        rec["task_id"] = task_id
    if primary_path:
        rec["primary_path"] = primary_path
    return rec


def ingest_begin(res, ctx: Ctx, sources, task_id=None, primary_path=None, continues=None,
                 source_links=None, source_links_owner_statement=None, choices=None):
    statement = source_links_owner_statement
    if continues is not None and (not isinstance(continues, str) or not continues):
        raise OpError("invalid_argument", "continues: ingest_id отменённой обработки")
    if continues is not None and statement is not None:
        raise OpError("invalid_argument", "подтверждение регистрации не применяется к continues")
    if not isinstance(sources, list) or not sources:
        raise OpError("invalid_argument", "sources: ожидался непустой список {path, expected_sha256}")
    if len(sources) > 50:
        raise OpError("limit_exceeded", "не более 50 источников в одном ingest")
    res.plan("сверка источников", "запись начала ingest")
    plantuml.preflight(ctx)
    checked = _check_ingest_request(ctx, sources, task_id, primary_path)
    res.done("сверка источников")
    want = {c["path"]: c["sha256"] for c in checked}
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        for source in checked:
            p, _ = _source_path(ctx, source["path"])
            if file_sha_or_none(p) != source["sha256"]:
                raise OpError("version_conflict", "источник изменился при начале ingest", source["path"])
        reconcile_dangling(ctx, st, res)
        states = ingest_states(st)
        previous = find_ingest(st, continues) if continues else None
        for active in states.values():
            if _same_request(active, want, continues, source_links, statement):
                sourceupdate.check_registry(ctx, active, st)
                built = catalog.build(ctx.wiki, ctx.rules) if active.begin.get("related_pages") else None
                sourceupdate.related_pages(ctx, active.sources, built, states=states)
                res.data.update(_ingest_view(ctx, active, journal=ctx.journal(), log=st, built=built))
                res.data["resumed"] = True
                res.done("запись начала ingest")
                return
        if previous:
            links = _continuation_links(st, previous, checked, source_links)
        else:
            links = _registered_links(ctx, checked, states, source_links, statement)
        overlap = _overlapping_ingest(states, checked, want, previous)
        if overlap:
            _resume_overlap(res, ctx, st, overlap, want, continues, links, statement)
            return
        if previous is not None:
            _check_no_continuation(states, continues)
        from wikicore.areas.conversion.conversion import attach_pair_sources
        attach_pair_sources(ctx.vault.root, checked)
        built = (catalog.build(ctx.wiki, ctx.rules)
                 if any("previous_registration" in s or "pair_original" in s for s in checked) else None)
        related = sourceupdate.related_pages(ctx, checked, built, states=states)
        if previous:
            known = {p["page"] for p in related}
            related.extend(p for p in previous.begin.get("related_pages", [])
                           if p["page"] not in known)
        if previous is None:
            _check_no_cancelled_candidates(states, want)
        iid = _new_ingest_id(st)
        for source in checked:
            source.setdefault("identity", f"{iid}:{source['path']}")
        rec = _begin_record(iid, checked, source_links=source_links, links=links,
                            previous=previous, continues=continues, related=related,
                            statement=statement, task_id=task_id, primary_path=primary_path)
        if related and built:
            extra = sourceupdate.cited_sums(built, related)
            if extra:
                rec["cited_sums"] = extra
        append_records(ctx.log_path, st, [rec], heading=f"ingest {iid}")
        ing = ingest_states(st)[iid]
    res.done("запись начала ingest")
    res.data.update(_ingest_view(ctx, ing, journal=ctx.journal(), log=st, built=built))
    res.data["resumed"] = False
    for c in checked:
        if not c["extraction_complete"]:
            res.warn(f"{c['path']}: извлечение неполное — ограничения указать на странице-саммари")


def ingest_cancel(res, ctx: Ctx, ingest_id, owner_statement):
    if not isinstance(owner_statement, str) or not owner_statement.strip() or len(owner_statement) > 2000:
        raise OpError("invalid_argument", "owner_statement: формулировка владельца, 1–2000 символов")
    res.plan("сверка незакрытых намерений", "фиксация отмены")
    with ctx.wiki_lock():
        st = ctx.log_state()
        ing = find_ingest(st, ingest_id)
        if ing.finished:
            raise OpError("invalid_argument", "успешно завершённый ingest отменять нельзя")
        if ing.cancelled:
            res.data.update(_ingest_view(ctx, ing, journal=ctx.journal(), log=st))
            res.data["already_cancelled"] = True
            for step in list(res.pending_steps):
                res.done(step)
            return
        commit = next((r for r in reversed(st.records) if r.get("type") == "sources_commit"
                       and r.get("ingest_id") == ingest_id), None)
        if commit:
            raise OpError("operation_incomplete", "регистрация уже подготовлена к фиксации; "
                          "сначала восстановите ingest_finish, отмена после commit запрещена")
        reconcile_dangling(ctx, st, res, ingest_id=ingest_id, include_diverged=True)
        unresolved = unresolved_ingest_writes(st, ingest_id)
        if unresolved:
            res.data["unresolved_writes"] = [{"seq": r["seq"], "page": r["page"]} for r in unresolved]
            raise OpError("operation_incomplete", "неизвестность записи не разрешена; отмена "
                          "не закреплена", res.data["unresolved_writes"])
        res.done("сверка незакрытых намерений")
        js = ctx.journal()
        unknown = ingest_unknown_outcomes(js, st, ingest_id, include_acknowledged=True) if js.ok else None
        append_records(ctx.log_path, st, [{"type": "ingest_stage", "ingest_id": ingest_id,
            "stage": "cancelled", "owner_statement": owner_statement.strip(),
            "unknown_review_ids": [u["review_id"] for u in unknown] if unknown is not None else None}],
            heading=f"ingest {ingest_id} отменён без rollback")
        res.done("фиксация отмены")
        ing = find_ingest(st, ingest_id)
        res.data.update(_ingest_view(ctx, ing, journal=js, log=st))
    res.warn("отмена не является успешной обработкой; страницы сохранены, SOURCES не закреплялся")
    if unknown:
        res.warn("unknown платного обращения сохранён; отмена не разрешает новый модельный вызов")


def ingest_status(res, ctx: Ctx, ingest_id):
    st = ctx.log_state()
    ing = find_ingest(st, ingest_id)
    js = ctx.journal()
    v = _ingest_view(ctx, ing, journal=js)
    pairs, psha = ingest_page_set(ctx.wiki, ing)
    v["pages_sha256"] = psha
    b = catalog.build(ctx.wiki, ctx.rules)
    v["catalog_current"] = (file_sha_or_none(ctx.wiki / "graph.json") ==
                            sha256_bytes(b.graph_bytes) and
                            file_sha_or_none(ctx.wiki / "index.md") == sha256_bytes(b.index_bytes))
    lr = ing.lint
    current_sources = source_versions_current(ctx.vault.root, ing)
    if lr:
        applies = lr.get("pages_sha256") == psha and lr.get("sources") == source_versions(ing) \
            and current_lint(lr) and current_sources and not ing.cancelled
        v["lint"] = {"verdict": lr.get("verdict"), "review_id": lr.get("review_id"),
                     "applies_to_current_pages": applies, "applies_to_current_sources": applies}
    jv = ingest_verdict(js, ing, psha) if js.ok and current_sources and not ing.cancelled else None
    if jv and (not lr or not applies):
        v["lint"] = {"verdict": jv.get("verdict"), "review_id": jv.get("review_id"),
                     "applies_to_current_pages": True, "from_journal": True}
    if not js.ok:
        res.warn("журнал проверок повреждён: сведения о попытках неполны")
    remainder = []
    if not ing.finished and not ing.cancelled:
        if any(not s["actual"] for s in v["sources"]):
            remainder.append("источник изменился: оценить новую версию")
        if not ing.pages:
            remainder.append("страницы не записаны")
        if v["unfinished_writes"]:
            remainder.append("есть незавершённые записи")
        remainder.append("ingest_finish")
    v["remaining"] = remainder
    res.data.update(v)


def _check_finish_inputs(res, ctx: Ctx, st, ing):
    """Шаг 1: источники не изменились, регистрация и страницы ingest согласованы."""
    changed = []
    for s in ing.sources:
        p = ctx.vault.root / s["path"]
        if (file_sha_or_none(p) if p.is_file() else None) != s["sha256"]:
            changed.append(s["path"])
    if changed:
        raise OpError("version_conflict", "источник изменился после начала ingest; "
                      "завершение остановлено до оценки новой версии", changed)
    sourceupdate.check_registry(ctx, ing, st)
    sourceupdate.check_pages(ctx, ing)
    if not ing.pages:
        raise OpError("invalid_argument", "в ingest нет записанных страниц")
    res.done("сверка входов и страниц")


def _finish_page_set(res, ctx: Ctx, st, ingest_id):
    """Шаг 2: разрешение незавершённых записей и набор страниц с общим хэшем."""
    reconcile_dangling(ctx, st, res)
    ing = ingest_states(st)[ingest_id]
    pairs, psha = ingest_page_set(ctx.wiki, ing)
    missing = [p for p, s in pairs if s is None]
    if missing:
        raise OpError("not_found", "страницы ingest отсутствуют в wiki", missing)
    diverged = [n for n, r in ing.pages.items() if r.get("status") == "diverged"]
    for n in diverged:
        res.warn(f"wiki/{n}: файл расходился с учтённой записью; проверяется текущая версия")
    res.done("неизвестные записи")
    return ing, pairs, psha


def _record_sources_prepared(ctx: Ctx, st, ing, ingest_id, pairs, psha, cat):
    """Шаг 4: запись sources_prepared, если прежняя не относится к текущим версиям."""
    prepared = [{"path": s["path"], "sha256": s["sha256"]} for s in ing.sources]
    p = ing.prepared
    if not (p and p.get("pages_sha256") == psha and p.get("sources") == prepared
            and p.get("graph_sha256") == cat["graph_sha256"]
            and bool(p.get("staged_catalog")) == cat["staged"]):
        append_records(ctx.log_path, st, [{
            "type": "ingest_stage", "ingest_id": ingest_id, "stage": "sources_prepared",
            "sources": prepared, "pages": pairs, "pages_sha256": psha,
            "graph_sha256": cat["graph_sha256"], "index_sha256": cat["index_sha256"],
            "staged_catalog": cat["staged"]}])


def _reusable_lint(ctx: Ctx, st, ing, ingest_id, psha):
    """Вердикт lint для текущих страниц и источников из log или журнала проверок.

    None — вердикта нет: тогда фиксируется lint_requested. Lint только скриптовый, поэтому
    прежние неизвестные модельные исходы ingest новый запуск не блокируют.
    """
    js = ctx.journal()
    reuse = None
    candidate = (ing.prepared or {}).get("graph_sha256") if (ing.prepared or {}).get("staged_catalog") else None
    if ing.lint and ing.lint.get("pages_sha256") == psha and \
            ing.lint.get("sources") == source_versions(ing) and current_lint(ing.lint) and \
            (not candidate or ing.lint.get("catalog_sha256") == candidate):
        reuse = {"verdict": ing.lint.get("verdict"), "review_id": ing.lint.get("review_id")}
    elif js.ok:
        jv = ingest_verdict(js, ing, psha)
        if jv:
            reuse = {"verdict": jv.get("verdict"), "review_id": jv.get("review_id")}
            append_records(ctx.log_path, st, [{
                "type": "ingest_stage", "ingest_id": ingest_id, "stage": "lint_result",
                "verdict": reuse["verdict"], "review_id": reuse["review_id"],
                "pages_sha256": psha, "sources": source_versions(ing), "from_journal": True,
                "lint_revision": LINT_REVISION, "catalog_sha256": candidate}])
    if reuse is None:
        if not js.ok:
            raise OpError("operation_incomplete", "журнал проверок повреждён", js.problems)
        append_records(ctx.log_path, st, [{"type": "ingest_stage", "ingest_id": ingest_id,
                                           "stage": "lint_requested", "pages_sha256": psha}])
    return reuse


def _run_ingest_lint(res, ctx: Ctx, ingest_id, psha) -> dict:
    """Шаг 5: lint через checker без блокировки wiki."""
    client = ctx.need_checker()
    body = client.call("/ingest_lint_run", {"ingest_id": ingest_id,
                                            "expected_pages_sha256": psha})
    if body.get("outcome") != "completed" or not (body.get("data") or {}).get("verdict"):
        err = body.get("error") or {}
        code = err.get("code") if err.get("code") in (
            "dependency_unavailable", "limit_exceeded", "version_conflict",
            "outcome_unknown", "operation_incomplete", "confirmation_required") \
            else "operation_incomplete"
        raise OpError(code, "lint не дал вердикта: " + str(err.get("message", ""))[:500],
                      {"checker_outcome": body.get("outcome"), "checker_error": err})
    d = body["data"]
    if not current_lint(d.get("versions") or {}):
        raise OpError("dependency_unavailable", "checker использует другую версию lint; "
                      "обновите и перезапустите оба сервера")
    for w in body.get("warnings") or []:
        res.warn(f"checker: {w}")
    return {"verdict": d["verdict"], "review_id": d.get("review_id"),
            "coverage": d.get("coverage"), "findings": d.get("findings_count"),
            "limitations": d.get("limitations")}


def ingest_finish(res, ctx: Ctx, ingest_id):
    res.plan("сверка входов и страниц", "неизвестные записи", "каталог, graph, index",
             "подготовка регистрации источников", "lint", "SOURCES.md", "завершение")
    # ---- шаги 1–4 под блокировкой
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        ing = find_ingest(st, ingest_id)
        if ing.cancelled:
            raise OpError("invalid_argument", "ingest отменён; продолжение — ingest_begin с continues")
        if ing.finished:
            res.data.update(_ingest_view(ctx, ing, journal=ctx.journal()))
            res.data["already_finished"] = True
            for s in list(res.pending_steps):
                res.done(s)
            return
        _check_finish_inputs(res, ctx, st, ing)
        ing, pairs, psha = _finish_page_set(res, ctx, st, ingest_id)
        cat = rebuild_catalog(ctx, st, res, reason=f"ingest {ingest_id}", ingest=True)
        model = cat["build"].graph["model"]
        baseline = next((r["model_baseline"] for r in st.records if r.get("ingest_id") == ingest_id
                         and "model_baseline" in r), {})
        model_changes = c4publish.changes(baseline, model, ing.pages, cat["build"].graph["pages"])
        res.data["model_changes"] = model_changes
        res.done("каталог, graph, index")
        _record_sources_prepared(ctx, st, ing, ingest_id, pairs, psha, cat)
        res.done("подготовка регистрации источников")
        ing = ingest_states(st)[ingest_id]
        reuse = _reusable_lint(ctx, st, ing, ingest_id, psha)
    # ---- шаг 5: lint без блокировки wiki
    lint_new = reuse is None
    if lint_new:
        reuse = _run_ingest_lint(res, ctx, ingest_id, psha)
    # ---- шаги 6–7 под блокировкой
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        ing = ingest_states(st)[ingest_id]
        if ing.cancelled:
            res.data["cancelled"] = True
            raise OpError("operation_incomplete", "ingest отменён во время lint; SOURCES не изменён")
        if lint_new:
            append_records(ctx.log_path, st, [{
                "type": "ingest_stage", "ingest_id": ingest_id, "stage": "lint_result",
                "verdict": reuse["verdict"], "review_id": reuse["review_id"],
                "pages_sha256": psha, "sources": source_versions(ing),
                "lint_revision": LINT_REVISION, "catalog_sha256": cat["graph_sha256"]}])
        res.done("lint")
        res.data["lint"] = {**reuse, "reused": not lint_new}
        if reuse["verdict"] not in OK_VERDICTS or not cat["valid"]:
            raise OpError("operation_incomplete", "скриптовый lint не пройден; ingest не закрыт",
                          {"verdict": reuse["verdict"], "review_id": reuse["review_id"]})
        ing = ingest_states(st)[ingest_id]
        pairs2, psha2 = ingest_page_set(ctx.wiki, ing)
        if psha2 != psha:
            raise OpError("version_conflict", "страницы изменились во время lint; "
                          "вердикт к новой версии не относится", {"pages_sha256": psha2})
        for s in ing.sources:
            p = ctx.vault.root / s["path"]
            if (file_sha_or_none(p) if p.is_file() else None) != s["sha256"]:
                raise OpError("version_conflict", "источник изменился во время lint", s["path"])
        sourceupdate.check_pages(ctx, ing)
        if cat["staged"]:
            # A different ingest can write another endpoint while the checker runs.
            built = cat["build"]
            if existing_stems(ctx) != {name[:-3] for name in built.page_sha} or any(
                    file_sha_or_none(ctx.wiki / n) != digest for n, digest in built.page_sha.items()):
                raise OpError("version_conflict", "страницы модели изменились во время lint")
            c4publish.recover(ctx.wiki)
            publish_catalog(ctx, st, built, f"ingest {ingest_id}")
        if file_sha_or_none(ctx.wiki / "graph.json") != cat["graph_sha256"]:
            raise OpError("version_conflict", "поколение каталога изменилось во время lint")
        ssha = sourceupdate.commit_registry(ctx, ing, st)
        res.done("SOURCES.md")
        append_records(ctx.log_path, st, [{
            "type": "ingest_stage", "ingest_id": ingest_id, "stage": "finished",
            "sources_sha256": ssha, "pages_sha256": psha, "verdict": reuse["verdict"], "model_changes": model_changes,
            "review_id": reuse["review_id"]}], heading=f"ingest {ingest_id} завершён")
        res.done("завершение")
        ing = ingest_states(st)[ingest_id]
    res.data.update(_ingest_view(ctx, ing, journal=ctx.journal()))
    if reuse["verdict"] == "passed_with_notes":
        # Только прежний вердикт (до удаления модельной части), переиспользованный как есть.
        res.warn("lint: passed_with_notes — замечания и непроверенные части в review_read")
    for s in ing.sources:
        if not s.get("extraction_complete", True):
            res.warn(f"{s['path']}: извлечение было неполным; ограничения должны быть указаны")


# чтение wiki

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


import builtins as _b  # noqa: E402
builtins_range = _b.range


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


# запись wiki

def _check_context(st, context) -> dict:
    if not isinstance(context, dict) or len(context) != 1 or \
            next(iter(context)) not in ("ingest_id", "review_correction"):
        raise OpError("invalid_argument",
                      "context: ровно одно из {ingest_id} или {review_correction}")
    if "ingest_id" in context:
        ing = find_ingest(st, context["ingest_id"])
        if ing.cancelled:
            raise OpError("invalid_argument", "ingest отменён; используйте ingest_begin с continues")
        if ing.finished:
            raise OpError("invalid_argument", "ingest уже завершён; для новой правки нужен новый "
                          "ingest или review_correction", ing.ingest_id)
        return {"ingest_id": ing.ingest_id}
    rc = context["review_correction"]
    if not isinstance(rc, dict) or set(rc) != {"basis", "change"} or \
            not isinstance(rc["basis"], str) or not rc["basis"].strip() or \
            not isinstance(rc["change"], dict):
        raise OpError("invalid_argument", "review_correction: basis — замечание review_id#finding_id "
                      "или подтверждение владельца; change — {page, expected_sha256, "
                      "replacements} либо {page, expected_sha256, content}")
    ch = rc["change"]
    if set(ch) not in ({"page", "expected_sha256", "replacements"},
                       {"page", "expected_sha256", "content"}):
        raise OpError("invalid_argument", "change: page, expected_sha256 и ровно одно из "
                      "replacements/content")
    sha_arg(ch["expected_sha256"], "review_correction.change.expected_sha256")
    if len(rc["basis"]) > 2000 or len(canonical_json(ch).encode("utf-8")) > 2 * MAX_NEW_TEXT_BYTES:
        raise OpError("limit_exceeded", "review_correction: превышен размер basis/change")
    return {"review_correction": {"basis": rc["basis"], "change": dict(ch)}}


def _check_correction(ctx: Ctx, rc: dict, name: str, data: bytes, new_text: str):
    ch = rc["change"]
    before_sha = sha256_bytes(data)
    if ctx.page_name(ch["page"]) != name or ch["expected_sha256"] != before_sha:
        raise OpError("version_conflict", "подтверждённая правка относится к другой странице/версии")
    old_text = decode_utf8(data, f"wiki/{name}")
    if "replacements" in ch:
        allowed, _ = apply_replacements(old_text, ch["replacements"])
    else:
        allowed = ch["content"]
        if not isinstance(allowed, str):
            raise OpError("invalid_argument", "change.content: ожидалась строка")
        check_new_text(allowed, "change.content")
    if new_text != allowed:
        raise OpError("invalid_argument", "фактическое изменение шире или отличается от "
                      "review_correction.change; запись не выполнена")
    old_page = parse_page(name, old_text)
    new_page = parse_page(name, new_text)
    if old_page.meta.get("sources") != new_page.meta.get("sources"):
        raise OpError("invalid_argument", "review_correction не меняет источники; новое знание "
                      "проводится через ingest")
    refs = re.findall(r"\b(RV-(?:\d{8}-\d{3,}|\d{6}-\d{3,}(?:-[a-z0-9]{4})?))#([A-Za-z][A-Za-z0-9_-]*)\b", rc["basis"])
    if "RV-" in rc["basis"] and not refs:
        raise OpError("invalid_argument", "basis: некорректная ссылка review_id#finding_id")
    if refs:
        js = ctx.journal()
        if not js.ok:
            raise OpError("operation_incomplete", "журнал замечаний повреждён", js.problems)
        for rid, fid in refs:
            finding = next((r for r in js.records if r.get("type") == "finding" and
                            r.get("review_id") == rid and r.get("finding_id") == fid), None)
            if finding is None:
                raise OpError("not_found", "сохранённое замечание не найдено", f"{rid}#{fid}")
    rc["before_sha256"] = before_sha
    rc["change_sha256"] = sha256_bytes(canonical_json(ch).encode("utf-8"))


def validate_new(ctx: Ctx, name: str, text: str, existing: set[str]):
    check_new_text(text, "content")
    if len(text.encode("utf-8")) > MAX_NEW_TEXT_BYTES:
        raise OpError("limit_exceeded", "страница больше 1 МиБ")
    plantuml.preflight(ctx, text)
    probs, page = form_problems(name, text, ctx.rules, existing=existing)
    if page is not None and page.meta.get("status") == "approved":
        raise OpError("protected_object", "статус approved ставится только процедурой "
                      "wiki_page_approve", name)
    if probs:
        raise OpError("invalid_argument", "страница не прошла проверку формы",
                      {"page": name, "problems": probs})
    return page


def existing_stems(ctx: Ctx) -> set[str]:
    return {n[:-3] for n in catalog.list_wiki_files(ctx.wiki)
            if n.endswith(".md") and n not in ctx.rules.service_files}


def _after_correction(ctx: Ctx, st, res, receipt: dict, ctxrec: dict):
    rc = ctxrec["review_correction"]
    append_records(ctx.log_path, st, [{"type": "review_correction", "page": receipt["page"],
                                       "sha256_before": rc["before_sha256"],
                                       "sha256_after": receipt["sha256"], "basis": rc["basis"],
                                       "change_sha256": rc["change_sha256"]}],
                   heading=f"исправление {receipt['page']}")
    res.done("запись в log")
    rebuild_catalog(ctx, st, res, reason="review_correction")
    res.done("каталог, graph, index")


def _correction_lint(ctx: Ctx, res):
    """Скриптовый lint после review_correction: только скрипты, модель не вызывается."""
    try:
        body = ctx.need_checker().call("/wiki_lint_run", {"scope": "all"})
    except OpError as e:
        res.data["script_lint"] = {"status": "unknown" if e.code == "outcome_unknown" else
                                  "not_performed", "error": e.as_dict()}
        raise OpError("operation_incomplete", "страница сохранена, но скриптовый lint не "
                      "завершён; повторно применять старую правку нельзя", e.as_dict()) from None
    d = body.get("data") or {}
    if body.get("outcome") != "completed" or d.get("verdict") not in (*OK_VERDICTS, "failed"):
        res.data["script_lint"] = {"status": "incomplete", "checker_outcome": body.get("outcome"),
                                  "error": body.get("error")}
        raise OpError("operation_incomplete", "страница сохранена, но checker не завершил lint",
                      res.data["script_lint"])
    res.data["script_lint"] = {"status": "completed", "verdict": d["verdict"],
                               "review_id": d.get("review_id"),
                               "findings_count": d.get("findings_count")}
    res.done("скриптовый lint")
    if d["verdict"] == "failed":
        raise OpError("operation_incomplete", "страница сохранена; скриптовый lint провален",
                      res.data["script_lint"])


def wiki_page_create(res, ctx: Ctx, ingest_id, kind, slug, content):
    kinds = set(ctx.rules.kind_statuses) | {"overview"}
    if kind not in kinds:
        raise OpError("invalid_argument", f"kind: одно из {sorted(kinds)}")
    if kind != "overview" and (not isinstance(slug, str) or not SLUG_RE.match(slug)
                               or len(slug) > 80):
        raise OpError("invalid_argument", "slug: строчные латинские буквы, цифры и дефисы")
    if not isinstance(content, str):
        raise OpError("invalid_argument", "content: ожидалась строка")
    res.plan("проверка формы", "запись страницы")
    plantuml.preflight(ctx, content)
    with ctx.wiki_lock():
        plantuml.preflight(ctx, content)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        cx = _check_context(st, {"ingest_id": ingest_id})
        ing = find_ingest(st, ingest_id)
        if kind == "SUM" and ing.begin.get("related_pages"):
            try:
                candidate = parse_page("SUM-0000-candidate.md", content)
            except PageFormatError as e:
                raise OpError("invalid_argument", "страница не разбирается", str(e)) from None
            incoming = {str(s) for s in as_list(candidate.meta.get("sources"))}
            linked = {s["path"] for s in ing.sources if "previous_registration" in s}
            prior_paths = {s["path"]: s["previous_registration"]["path"]
                           for s in ing.sources if "previous_registration" in s}
            if any(p["kind"] == "SUM" and any(
                    prior_paths[path] in p.get("source_paths", []) for path in incoming & linked)
                   for p in ing.begin["related_pages"]):
                raise OpError("already_exists", "переиспользуйте прежний SUM через replace/patch",
                              ing.begin["related_pages"])
        if kind == "overview":
            name = ctx.rules.overview_name
            if (ctx.wiki / name).exists():
                raise OpError("already_exists", "overview.md уже существует", name)
        else:
            reserved = [r.get("max_number", 0) for r in st.records if r.get("type") == "source_remove"]
            num = max([catalog.max_number(ctx.wiki), *reserved]) + 1
            if num > 9999:
                raise OpError("limit_exceeded", "номера страниц исчерпаны")
            name = f"{kind}-{num:04d}-{slug}.md"
        stems = existing_stems(ctx) | {name[:-3]}
        validate_new(ctx, name, content, stems)
        res.done("проверка формы")
        receipt = write_page(ctx, res, st, name, None, content.encode("utf-8"), cx)
    res.done("запись страницы")
    res.data.update(receipt)


def load_for_write(ctx: Ctx, page, expected_sha256) -> tuple[str, Path, bytes]:
    sha_arg(expected_sha256, "expected_sha256")
    name = ctx.page_name(page)
    p = ctx.page_path(name, must_exist=True)
    data = p.read_bytes()
    sha = sha256_bytes(data)
    if sha != expected_sha256:
        raise OpError("version_conflict", "страница изменилась; перечитайте текущую версию",
                      {"page": f"wiki/{name}", "current_sha256": sha, "content": data.decode("utf8")})
    text = decode_utf8(data, f"wiki/{name}")
    try:
        cur = parse_page(name, text)
        if cur.meta.get("status") == "approved":
            raise OpError("protected_object", "утверждённая страница меняется только процедурой "
                          "wiki_page_amend", f"wiki/{name}")
    except PageFormatError:
        pass
    return name, p, data


def _write_existing(res, ctx: Ctx, page, expected_sha256, context, make_text):
    res.plan("проверка формы", "запись страницы")
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        cx = _check_context(st, context)
        if "review_correction" in cx:
            res.plan("запись в log", "каталог, graph, index", "скриптовый lint")
        name, p, data = load_for_write(ctx, page, expected_sha256)
        new_text, count = make_text(decode_utf8(data, f"wiki/{name}"))
        if new_text.encode("utf-8") == data:
            ing = find_ingest(st, cx["ingest_id"]) if "ingest_id" in cx else None
            if ing is None or not any(p["page"] == f"wiki/{name}"
                                      for p in ing.begin.get("related_pages", [])):
                raise OpError("invalid_argument", "новый текст совпадает с текущим")
            append_records(ctx.log_path, st, [{"type": "page_reviewed", "ingest_id": ing.ingest_id,
                                               "page": name, "sha256_after": sha256_bytes(data)}])
            for step in list(res.pending_steps):
                res.done(step)
            res.data.update({"page": f"wiki/{name}", "sha256": sha256_bytes(data),
                             "unchanged": True, "reviewed": True})
            return
        validate_new(ctx, name, new_text, existing_stems(ctx))
        if "review_correction" in cx:
            _check_correction(ctx, cx["review_correction"], name, data, new_text)
        res.done("проверка формы")
        write_context = cx
        if "review_correction" in cx:
            rc = cx["review_correction"]
            write_context = {"review_correction": {"basis": rc["basis"],
                             "change_sha256": rc["change_sha256"]}}
        receipt = write_page(ctx, res, st, name, sha256_bytes(data), new_text.encode("utf-8"),
                             write_context)
        res.done("запись страницы")
        if count is not None:
            receipt["replacements"] = count
        res.data.update(receipt)
        if "review_correction" in cx:
            _after_correction(ctx, st, res, receipt, cx)
    if "review_correction" in cx:
        _correction_lint(ctx, res)


def wiki_page_replace(res, ctx: Ctx, page, expected_sha256, content, context):
    if not isinstance(content, str):
        raise OpError("invalid_argument", "content: ожидалась строка")
    check_new_text(content, "content")
    plantuml.preflight(ctx, content)
    return _write_existing(res, ctx, page, expected_sha256, context, lambda t: (content, None))


def wiki_page_patch(res, ctx: Ctx, page, expected_sha256, replacements, context):
    return _write_existing(res, ctx, page, expected_sha256, context,
                           lambda t: apply_replacements(t, replacements))


MAX_BATCH_PAGES = 100


def wiki_page_correct_batch(res, ctx: Ctx, basis, changes):
    """Одна подтверждённая review_correction на одной или нескольких неутверждённых страницах.

    Сначала проверяются все страницы; при любой ошибке ничего не записывается. Затем
    запись по страницам, log, одна пересборка каталога и один скриптовый lint.
    """
    if not isinstance(changes, list) or not changes:
        raise OpError("invalid_argument", "changes: непустой список "
                      "{page, expected_sha256, replacements|content}")
    if len(changes) > MAX_BATCH_PAGES:
        raise OpError("limit_exceeded", f"не более {MAX_BATCH_PAGES} страниц за вызов")
    res.plan("проверка всех страниц", "запись страниц", "запись в log", "каталог, graph, index",
             "скриптовый lint")
    written: list[dict] = []
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        prepared, seen = [], set()
        for i, ch in enumerate(changes):
            try:
                if not isinstance(ch, dict):
                    raise OpError("invalid_argument", "элемент changes должен быть объектом")
                cx = _check_context(st, {"review_correction": {"basis": basis, "change": ch}})
                rc = cx["review_correction"]
                name, _, data = load_for_write(ctx, ch["page"], ch["expected_sha256"])
                if name in seen:
                    raise OpError("invalid_argument", "страница повторяется в пакете", name)
                seen.add(name)
                old_text = decode_utf8(data, f"wiki/{name}")
                if "replacements" in ch:
                    new_text, _ = apply_replacements(old_text, ch["replacements"])
                else:
                    new_text = ch["content"]
                    if not isinstance(new_text, str):
                        raise OpError("invalid_argument", "change.content: ожидалась строка")
                if new_text == old_text:
                    raise OpError("invalid_argument", "новый текст совпадает с текущим", name)
                validate_new(ctx, name, new_text, existing_stems(ctx))
                _check_correction(ctx, rc, name, data, new_text)
            except OpError as e:
                raise OpError(e.code, f"changes[{i}]: {e.message}; ничего не записано",
                              e.obj) from None
            prepared.append((name, data, new_text, rc))
        res.done("проверка всех страниц")
        try:
            for name, data, new_text, rc in prepared:
                receipt = write_page(ctx, res, st, name, sha256_bytes(data),
                                     new_text.encode("utf-8"),
                                     {"review_correction": {"basis": rc["basis"],
                                                            "change_sha256": rc["change_sha256"]}})
                append_records(ctx.log_path, st, [{
                    "type": "review_correction", "page": receipt["page"],
                    "sha256_before": rc["before_sha256"], "sha256_after": receipt["sha256"],
                    "basis": rc["basis"], "change_sha256": rc["change_sha256"]}],
                    heading=f"исправление {receipt['page']} (пакет)")
                written.append(receipt)
        except OpError as e:
            res.data.update({"written": written,
                             "not_written": [f"wiki/{n}" for n, *_ in prepared[len(written):]]})
            if written:
                rebuild_catalog(ctx, st, res, reason="review_correction")
            raise OpError("operation_incomplete", "пакет записан частично; см. written/"
                          "not_written; повторять записанные правки нельзя", e.as_dict()) from None
        res.done("запись страниц")
        res.done("запись в log")
        rebuild_catalog(ctx, st, res, reason="review_correction")
        res.done("каталог, graph, index")
    res.data.update({"written": written, "pages": len(written)})
    _correction_lint(ctx, res)


def source_remove(res, ctx, path, changes=None, owner_statement=None, choices=None):
    """Preflight every affected page before making any change."""
    p = ctx.vault.resolve_vault_rel(path, [ctx.vault.raw])
    path = ctx.vault.rel(p)
    with ctx.wiki_lock():
        if p.exists():
            raise OpError("invalid_argument", "Документ ещё существует", path)
        st = ctx.log_state()
        entries, errors = parse_sources(ctx.sources_path)
        from .removal import members, current
        files, authors = current.get() or (members(ctx.vault.root, path, entries), {})
        removed = set(files)
        registered = removed.intersection(entries)
        if errors or not registered:
            raise OpError("operation_incomplete", "Проверьте регистрацию в SOURCES.md", path)
        if any(not i.finished and not i.cancelled and any(s["path"] in removed for s in i.sources)
               for i in ingest_states(st).values()):
            raise OpError("operation_incomplete", "Сначала завершите ingest")
        build = catalog.build(ctx.wiki, ctx.rules)
        deleted, required, protected = set(), {}, []
        for name, page in build.parsed.items():
            if not page:
                raise OpError("invalid_content", "Не удалось разобрать страницу", name)
        # A summary can itself be the sole basis of another page.
        while True:
            targets = {n[:-3] for n in deleted}
            cascade = set()
            for name, page in build.parsed.items():
                refs = {s.removeprefix("wiki/").removesuffix(".md") if s.startswith("wiki/") else
                        s.removesuffix(".md") if not s.startswith("raw/") else s
                        for s in as_list(page.meta.get("sources"))}
                if refs and refs <= targets | removed and page.meta.get("status") != "approved":
                    cascade.add(name)
            if cascade <= deleted:
                break
            deleted.update(cascade)
        for name, page in build.parsed.items():
            if name in deleted:
                continue
            places = [i for i, line in enumerate(build.texts[name].splitlines(), 1)
                      if any(t in line for t in targets | removed)]
            if page.meta.get("status") == "approved":
                if places:
                    protected.append(name)
            elif places or removed.intersection(as_list(page.meta.get("sources"))):
                required[name] = dict(page=name, lines=places, expected_sha256=build.page_sha[name])
        res.data.update(deleted_pages=sorted(deleted), required=list(required.values()),
                        protected=protected, preview=True, files=sorted(files), authors=authors)
        if changes == []:
            return
        if authors and (not isinstance(owner_statement, str) or not owner_statement.strip()):
            raise OpError("confirmation_required", "Подтвердите удаление чужой версии в owner_statement", authors)
        if required and changes is None:
            return
        updates = {ctx.page_name(c["page"]): c for c in changes or []}
        if set(updates) != set(required) or len(updates) != len(changes or []):
            raise OpError("operation_incomplete", "Исправьте все перечисленные страницы и ссылки")
        for name, item in updates.items():
            load_for_write(ctx, name, item["expected_sha256"])
            text = item["content"]
            page = validate_new(ctx, name, text, existing_stems(ctx) - targets)
            if removed.intersection(as_list(page.meta.get("sources"))) or any(t in text for t in targets | removed):
                raise OpError("invalid_content", "Осталась ссылка на удаляемое знание", name)
        for name in deleted | set(updates):
            if file_sha_or_none(ctx.page_path(name)) != build.page_sha[name]:
                raise OpError("version_conflict", "Страница изменилась", name)
        pending = {}
        for rel, expected in files.items():
            target = ctx.vault.resolve_vault_rel(rel, [ctx.vault.raw])
            if target.exists():
                digest = sha256_file(target)
                if rel == path or (expected and digest != expected):
                    raise OpError("version_conflict", "Файл изменён, удаление остановлено", rel)
                pending[target] = digest
        record = dict(type="source_remove", original=path, files=sorted(files),
                      max_number=catalog.max_number(ctx.wiki), deleted=sorted(deleted),
                      updated=sorted(updates), owner_statement=owner_statement)
        hashes = {rel: entries[rel]["sha256"] for rel in sorted(registered)}
        primary = path if path in hashes else min(hashes)
        record.update(path=primary, source_sha256=hashes[primary], removed_sources=hashes)
        append_records(ctx.log_path, st, [record], heading="Удаление знаний", atomic=True)
        res.done("запись удаления")
        for name, item in updates.items():
            write_page(ctx, res, st, name, build.page_sha[name], item["content"].encode(),
                       dict(source_remove=path))
        for name in sorted(deleted):
            ctx.page_path(name).unlink()
        for target, digest in pending.items():
            if file_sha_or_none(target) != digest:
                raise OpError("version_conflict", "Файл изменён во время удаления", ctx.vault.rel(target))
            target.unlink()
        for rel in registered:
            del entries[rel]
        write_sources(ctx.sources_path, entries)
        rebuild_catalog(ctx, st, res, "удаление знаний")
        res.data["preview"] = False
        res.done("обновление страниц и каталога")
