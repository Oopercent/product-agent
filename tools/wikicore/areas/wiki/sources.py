"""Обход, чтение и перенос источников."""
from __future__ import annotations

import os
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import TMP_PREFIX, sha256_bytes, sha256_file
from wikicore.base.paths import filename_key, is_link_or_junction, mac_metadata
from wikicore.formats import catalog
from wikicore.formats.extract import SUPPORTED, extract, fmt_of
from wikicore.formats.ledger import ingest_states, parse_sources
from wikicore.formats.markdown import PageFormatError, as_list, parse_page, split_frontmatter

from . import plantuml, sourceupdate
from .lintcheck import body_lines_with, decision_pins_path
from .project_base import (
    Ctx, READ_LIMIT_CHARS, make_cursor, read_cursor, reconcile_dangling, sha_arg, write_page,
)
from .wikicatalog import rebuild_catalog
from .wikilog import append_records, write_sources

SCAN_LIMIT = 5000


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
