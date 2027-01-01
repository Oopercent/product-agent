"""Сохранение, чтение и проверка актуальности handoff."""
from __future__ import annotations

import re
from markdown_it import MarkdownIt
from pathlib import Path

from wikicore.areas.wiki.project_base import READ_LIMIT_CHARS
from wikicore.base.errors import OpError
from wikicore.base.fsutil import (
    atomic_create, atomic_replace, canonical_json, sha256_bytes, utc_now_iso,
)
from wikicore.base.legacy import MARKS
from wikicore.formats.lines import check_new_text, split_lines
from wikicore.formats.taskmodel import (
    Card, HANDOFF_NAME, MARK_PATTERN, SERVER_MARK, current_result, server_value,
)

from .calculations import calc_list
from .taskbase import check_expected_card, decode, load_card, sha_arg, task_dir, text_arg

MAX_HANDOFF = 256 * 1024


def handoff_info(d: Path, card: Card, cur: dict | None) -> dict | None:
    p = d / HANDOFF_NAME
    if not p.is_file():
        return None
    data = p.read_bytes()
    try:
        hdr = server_value(data.decode("utf-8")) or {}
    except (UnicodeDecodeError, OpError):
        hdr = {}
    stale = []
    if hdr.get("plan_sha256") and hdr["plan_sha256"] != card.plan_sha256:
        stale.append("plan")
    if hdr.get("card_sha256") and hdr["card_sha256"] != card.sha256:
        stale.append("card")
    if hdr.get("content_sha256") != (cur or {}).get("content_sha256"):
        stale.append("result")
    return {"sha256": sha256_bytes(data),
            "saved_at": hdr.get("saved_at"), "versions_changed_since": stale}


def handoff_read(res, ctx, task_id):
    d = task_dir(ctx, task_id)
    p = d / HANDOFF_NAME
    if not p.is_file():
        raise OpError("not_found", "handoff отсутствует", task_id)
    _, card = load_card(ctx, task_id)
    try:
        cur = current_result(ctx.vault.root, task_id, card)
    except OpError:
        cur = None
    data = p.read_bytes()
    text = decode(data, "handoff")
    info = handoff_info(d, card, cur)
    header, text = _handoff_body(text, task_id)
    res.data.update({"task_id": task_id, "path": ctx.vault.rel(p), "sha256": sha256_bytes(data),
                     "header": header, "versions_changed_since":
                     info["versions_changed_since"], "text": text[:READ_LIMIT_CHARS]})
    if len(text) > READ_LIMIT_CHARS:
        res.warn("handoff усечён по лимиту чтения")
    if info["versions_changed_since"]:
        res.warn("после handoff изменились: " + ", ".join(info["versions_changed_since"])
                 + "; сверяйте актуальные материалы")


def _handoff_headings(body: str):
    """Source line spans of document headings (including boundaries around subsections)."""
    tokens = MarkdownIt("commonmark").disable("inline").parse(body)
    return [(token.map[0], token.map[1], token.tag, tokens[i + 1].content)
            for i, token in enumerate(tokens) if token.type == "heading_open" and token.level == 0]


def _handoff_body(text, task_id):
    # Match the envelope written by handoff_save. The body can itself start with "# Handoff ...".
    header = re.match(rf"# Handoff {re.escape(task_id)}\r?\n\r?\n{MARK_PATTERN}"
                      r"\r?\n```json\r?\n[^\r\n]+\r?\n```\r?\n\r?\n", text)
    versions = server_value(header[0]) if header else None
    if not isinstance(versions, dict):
        raise OpError("operation_incomplete", "не удалось отделить серверный заголовок handoff")
    return versions, text[header.end():]


def _replace_handoff_section(saved: bytes, task_id: str, section: str, new_text: str) -> str:
    _, body = _handoff_body(decode(saved, "handoff"), task_id)
    if re.search(r"\r(?!\n)", body):
        raise OpError("unsupported_format", "разделы handoff должны использовать LF или CRLF")
    lines = split_lines(body)
    headings = _handoff_headings(body)
    matches = [i for i, (_, _, tag, title) in enumerate(headings)
               if tag != "h1" and title == section]
    if len(matches) != 1:
        raise OpError("invalid_argument", "ожидался один раздел с точным заголовком", section)
    index = matches[0]
    start = headings[index][1]
    end = headings[index + 1][0] if index + 1 < len(headings) else len(lines)
    # Keep blank lines around the old prose, including their original whitespace.
    while start < end and not lines[start].strip(" \t\r\n"):
        start += 1
    while end > start and not lines[end - 1].strip(" \t\r\n"):
        end -= 1
    prefix = "".join(lines[:start])
    replacement = new_text.strip("\n")
    if replacement:
        if not prefix.endswith("\n"):
            prefix += "\n"
        replacement += "\n"
    updated = prefix + replacement + "".join(lines[end:])
    # Context matters: an open fence in new_text could absorb the following heading.
    # Check source positions too: an injected duplicate cannot stand in for a hidden sibling.
    delta = updated.count("\n") - body.count("\n")
    expected = headings[:index + 1] + [(a + delta, b + delta, tag, title)
                                       for a, b, tag, title in headings[index + 1:]]
    if _handoff_headings(updated) != expected:
        raise OpError("invalid_argument", "новый текст меняет границы разделов handoff")
    return updated


def handoff_save(res, ctx, task_id, expected_card_sha256, content=None,
                 expected_result_sha256=None, expected_handoff_sha256=None,
                 section=None, new_text=None):
    partial = section is not None or new_text is not None
    if partial:
        if content is not None or expected_handoff_sha256 is None:
            raise OpError("invalid_argument", "для замены раздела нужны section, new_text и "
                          "expected_handoff_sha256; content исключён")
        section = text_arg(section, "section", MAX_HANDOFF, single_line=True)
        check_new_text(new_text, "new_text")
        if len(new_text.encode("utf-8")) > MAX_HANDOFF:
            raise OpError("limit_exceeded", f"new_text больше {MAX_HANDOFF} байт")
    else:
        check_new_text(content, "content")
        if not content.strip():
            raise OpError("invalid_argument", "content пуст")
    if any(mark in (new_text if partial else content) for mark in MARKS):
        raise OpError("protected_object", "серверный маркер в теле handoff недопустим")
    res.plan("запись handoff")
    with ctx.task_lock(task_id):
        p, card = load_card(ctx, task_id)
        check_expected_card(card, expected_card_sha256)
        try:
            cur = current_result(ctx.vault.root, task_id, card)
        except OpError:
            cur = None
        csha = cur["content_sha256"] if cur else None
        if expected_result_sha256 is not None:
            sha_arg(expected_result_sha256, "expected_result_sha256")
            if csha != expected_result_sha256:
                raise OpError("version_conflict", "комплект результата другой версии",
                              {"content_sha256": csha})
        elif csha:
            res.warn("комплект результата есть, но expected_result_sha256 не передан: "
                     "привязка взята из карточки")
        hp = p.parent / HANDOFF_NAME
        exists = hp.is_file()
        if exists:
            if expected_handoff_sha256 is None:
                raise OpError("already_exists", "handoff существует; замена по "
                              "expected_handoff_sha256", {"sha256": sha256_bytes(
                                  hp.read_bytes())})
            sha_arg(expected_handoff_sha256, "expected_handoff_sha256")
            saved = hp.read_bytes()
            act = sha256_bytes(saved)
            if act != expected_handoff_sha256:
                raise OpError("version_conflict", "handoff изменился", {"sha256": act})
        elif expected_handoff_sha256 is not None:
            raise OpError("not_found", "handoff отсутствует, а expected_handoff_sha256 задан")
        body = (_replace_handoff_section(saved, task_id, section, new_text) if partial
                else content.strip("\n") + "\n")
        hdr = {"task_id": task_id, "saved_at": utc_now_iso(),
               "card_sha256": card.sha256, "plan_sha256": card.plan_sha256,
               "level": card.level, "content_sha256": csha,
               "placement_sha256": (card.result or {}).get("placement_sha256"),
               "calculations": [c["calculation_id"] for c in calc_list(p.parent)],
               "note": "версии на момент сохранения; при продолжении читать актуальные "
                       "карточку, результат и проверки"}
        mark = MARKS[1] if exists and MARKS[1].encode() in saved else SERVER_MARK
        text = (f"# Handoff {task_id}\n\n{mark}\n```json\n{canonical_json(hdr)}\n```\n\n"
                + body)
        data = text.encode("utf-8")
        if len(data) > MAX_HANDOFF:
            raise OpError("limit_exceeded", f"handoff больше {MAX_HANDOFF} байт")
        sha = atomic_replace(hp, data) if exists else atomic_create(hp, data)
        res.done("запись handoff")
    res.data.update({"task_id": task_id, "path": ctx.vault.rel(hp), "sha256": sha,
                     "header": hdr, "replaced": exists})
