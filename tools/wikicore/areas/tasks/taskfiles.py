"""Чтение, создание и правка рабочих файлов задачи."""
from __future__ import annotations

import os
from pathlib import Path

from wikicore.areas.wiki import textwindow
from wikicore.areas.wiki.project_base import READ_LIMIT_CHARS
from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_create, atomic_replace, sha256_bytes
from wikicore.formats.extract import extract, fmt_of
from wikicore.formats.lines import apply_replacements, check_new_text, decode_utf8, split_lines
from wikicore.formats.taskmodel import Card

from .taskbase import (
    MAX_TASK_FILE, load_card, norm_rel, protected_rel, sha_arg, task_dir, task_path,
)

TEXT_SUFFIXES = {".md", ".txt", ".csv", ".tsv", ".py", ".json", ".jsonl", ".yaml", ".yml",
                 ".sql", ".r", ".log", ".html", ".xml"}


def _read_text_file(p: Path, data: bytes) -> tuple[str, list[str]]:
    notes = []
    suf = p.suffix.lower()
    if suf in TEXT_SUFFIXES or suf == "":
        try:
            t = data.decode("utf-8")
        except UnicodeDecodeError:
            raise OpError("unsupported_format", "файл не в UTF-8") from None
        if t.startswith("﻿"):
            t = t[1:]
            notes.append("снят BOM")
        return t, notes
    if fmt_of(p):
        ex = extract(p, data)
        if not ex.complete:
            notes.append("извлечение неполное")
        notes += list(ex.issues[:10])
        return ex.search_text(), notes
    raise OpError("unsupported_format", "формат не читается как текст", p.suffix)


def task_file_read(res, ctx, task_id, relative_path, range=None, max_chars=None, cursor=None):
    p = task_path(ctx, task_id, relative_path, must_exist=True)
    if not p.is_file():
        raise OpError("invalid_argument", "путь указывает не на файл")
    data = p.read_bytes()
    data_sha = sha256_bytes(data)
    text, notes = _read_text_file(p, data)
    lines = text.split("\n")
    start, end = 1, len(lines)
    if range is not None:
        if not isinstance(range, dict) or set(range) - {"start_line", "end_line"}:
            raise OpError("invalid_argument", "range: {start_line, end_line}")
        start = int(range.get("start_line", 1))
        end = int(range.get("end_line", len(lines)))
        if start < 1 or end < start:
            raise OpError("invalid_argument", "range: 1 ≤ start_line ≤ end_line")
    if max_chars is not None or cursor is not None:
        rel = norm_rel(relative_path)
        version = textwindow.read_version("task_file_read", [task_id, rel], data_sha,
                                          range, max_chars)
        selected_end = min(end, len(lines))
        # Legacy ranges contain the LF between selected lines only.
        pieces = split_lines(text)
        count = len(pieces)
        if len(pieces) < len(lines):
            pieces.append("")
        if start <= selected_end < len(lines):
            pieces[selected_end - 1] = lines[selected_end - 1]
        result = textwindow.window(pieces, start, selected_end + 1, max_chars, version, cursor)
        span = result["span"]
        res.data.update(task_id=task_id, relative_path=rel, sha256=data_sha,
                        total_lines=len(lines), line_count=count, start_line=span["start_line"],
                        end_line=span["last_line"], **result)
        for note in notes:
            res.warn(note)
        return
    chunk, n, last = [], 0, start - 1
    for i in _rng(start - 1, min(end, len(lines))):
        ln = lines[i]
        if n + len(ln) + 1 > READ_LIMIT_CHARS and chunk:
            break
        chunk.append(ln)
        n += len(ln) + 1
        last = i + 1
    res.data.update({"task_id": task_id, "relative_path": norm_rel(relative_path),
                     "sha256": data_sha, "total_lines": len(lines),
                     "line_count": len(split_lines(text)), "start_line": start,
                     "end_line": last, "text": "\n".join(chunk)})
    if last < min(end, len(lines)):
        res.data["next_start_line"] = last + 1
        res.warn("выдача усечена по лимиту чтения; продолжение с next_start_line")
    for x in notes:
        res.warn(x)


def _rng(a, b):
    import builtins
    return builtins.range(a, b)


def _check_task_write(rel: str):
    why = protected_rel(rel)
    if why:
        raise OpError("protected_object", why, rel)


def task_file_create(res, ctx, task_id, relative_path, content):
    check_new_text(content, "content")
    data = content.encode("utf-8")
    if len(data) > MAX_TASK_FILE:
        raise OpError("limit_exceeded", f"content: не более {MAX_TASK_FILE} байт")
    task_dir(ctx, task_id)
    p = task_path(ctx, task_id, relative_path)
    _check_task_write(relative_path)
    res.plan("создание файла")
    with ctx.task_lock(task_id):
        sha = atomic_create(p, data)
        res.done("создание файла")
    res.data.update({"task_id": task_id, "relative_path": norm_rel(relative_path),
                     "sha256": sha, "bytes": len(data)})


def task_file_replace(res, ctx, task_id, relative_path, expected_sha256, content):
    sha_arg(expected_sha256, "expected_sha256")
    check_new_text(content, "content")
    data = content.encode("utf-8")
    if len(data) > MAX_TASK_FILE:
        raise OpError("limit_exceeded", f"content: не более {MAX_TASK_FILE} байт")
    p = task_path(ctx, task_id, relative_path, must_exist=True)
    _check_task_write(relative_path)
    res.plan("замена файла")
    with ctx.task_lock(task_id):
        cur = sha256_bytes(p.read_bytes())
        if cur != expected_sha256:
            raise OpError("version_conflict", "файл изменился", {"sha256": cur})
        if cur == sha256_bytes(data):
            raise OpError("invalid_argument", "новое содержимое совпадает с текущим")
        sha = atomic_replace(p, data)
        res.done("замена файла")
        _, card = load_card(ctx, task_id)
    rel = norm_rel(relative_path)
    res.data.update({"task_id": task_id, "relative_path": rel, "sha256": sha,
                     "previous_sha256": cur})
    warning = _result_file_warning(card, rel)
    if warning:
        res.warn(warning)


def _result_file_warning(card: Card, rel: str) -> str | None:
    import sys
    def key(name):
        return name.casefold() if sys.platform == "darwin" and name else name
    if any(key(f.get("relative_name")) == key(rel) for f in (card.result.get("files") or [])):
        return ("файл входит в зафиксированный комплект: версия комплекта изменилась, "
                "прежнее принятие её не подтверждает; нужен result_update")
    return None


def task_file_patch(res, ctx, task_id, relative_path, expected_sha256, replacements):
    sha_arg(expected_sha256, "expected_sha256")
    p = task_path(ctx, task_id, relative_path, must_exist=True)
    _check_task_write(relative_path)
    rel = norm_rel(relative_path)
    if os.name == "nt":
        # Windows принимает также короткие имена и другой регистр.
        p = p.resolve(strict=True)
        canonical = p.relative_to(task_dir(ctx, task_id)).as_posix()
        _check_task_write(os.path.normcase(canonical))
    if not p.is_file():
        raise OpError("invalid_argument", "путь указывает не на файл")
    if p.suffix and p.suffix.lower() not in TEXT_SUFFIXES:
        raise OpError("unsupported_format", "точечная правка доступна только для текста", rel)
    res.plan("правка файла")
    with ctx.task_lock(task_id):
        original = p.read_bytes()
        previous = sha256_bytes(original)
        if previous != expected_sha256:
            raise OpError("version_conflict", "файл изменился", {"sha256": previous})
        text = decode_utf8(original, f"{rel} (для полной замены используйте task_file_replace)")
        updated, count = apply_replacements(text, replacements)
        data = updated.encode("utf-8")
        if len(data) > MAX_TASK_FILE:
            raise OpError("limit_exceeded", f"файл больше {MAX_TASK_FILE} байт")
        if data == original:
            raise OpError("invalid_argument", "новое содержимое совпадает с текущим")
        _, card = load_card(ctx, task_id)
        warning = _result_file_warning(card, rel)
        if not warning and os.name == "nt" and canonical != rel:
            warning = _result_file_warning(card, canonical)
        line_count = len(split_lines(updated))
        sha = atomic_replace(p, data)
        res.done("правка файла")
    if warning:
        res.warn(warning)
    res.data.update({"task_id": task_id, "relative_path": rel, "sha256": sha,
                     "previous_sha256": previous, "replacements_applied": count,
                     "line_count": line_count})
