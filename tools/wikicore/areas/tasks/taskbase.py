"""Пути, проверки аргументов и работа с карточкой задачи.

Карточка описана в .claude/skills/plan/references/task-card.md, результат в разделе
«Результат» файла .claude/skills/execute/SKILL.md.

Операции вида op(res, ctx, ...) вызываются через errors.run_op. Состояние задачи хранится
в карточке, файлах папки задачи, calc_records и журнале проверок. Записи task_confirm
и result_accept фиксируют слова владельца. Согласие подтверждается в клиенте."""
from __future__ import annotations

import re
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import TMP_PREFIX, atomic_replace
from wikicore.base.legacy import MARKS
from wikicore.formats.taskmodel import (
    CALC_DIR, CARD_NAME, Card, HANDOFF_NAME, SERVER_SECTIONS, check_task_id, split_sections,
)

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
CALC_ID_RE = re.compile(r"^C-\d{3,}$")
MAX_TASK_FILE = 2 * 1024 * 1024
MAX_STATEMENT = 2000
STATEMENT_NOTE = ("запись фиксирует переданную формулировку владельца; она не является "
                  "независимым доказательством согласия: согласие подтверждается в клиенте")


def sha_arg(v, what: str) -> str:
    if not isinstance(v, str) or not SHA_RE.match(v):
        raise OpError("invalid_argument", f"{what}: ожидался SHA-256 (64 шестнадцатеричных "
                                          "символа в нижнем регистре)")
    return v


def text_arg(v, what: str, limit: int, *, single_line=False) -> str:
    if not isinstance(v, str) or not v.strip():
        raise OpError("invalid_argument", f"{what}: ожидалась непустая строка")
    if len(v) > limit:
        raise OpError("limit_exceeded", f"{what}: не более {limit} символов")
    if "\x00" in v or "\r" in v:
        raise OpError("invalid_argument", f"{what}: CR и нулевой символ недопустимы")
    if single_line and "\n" in v:
        raise OpError("invalid_argument", f"{what}: ожидалась одна строка")
    return v.strip()


def task_dir(ctx, task_id: str, *, must_exist=True) -> Path:
    check_task_id(task_id)
    d = ctx.vault.resolve_in(ctx.vault.tasks, task_id)
    if must_exist and not d.is_dir():
        raise OpError("not_found", "задача не найдена", task_id)
    return d


def task_path(ctx, task_id: str, rel: str, *, must_exist=False) -> Path:
    check_task_id(task_id)
    if not isinstance(rel, str):
        raise OpError("invalid_argument", "relative_path: ожидалась строка")
    return ctx.vault.resolve_in(ctx.vault.tasks, f"{task_id}/{rel}", must_exist=must_exist)


def norm_rel(rel: str) -> str:
    return "/".join(x for x in re.split(r"[\\/]", rel) if x)


def protected_rel(rel: str) -> str | None:
    parts = norm_rel(rel).split("/")
    low = [p.lower() for p in parts]
    if low[0] == CALC_DIR:
        return "calc_records пишет только calculation_run"
    if len(parts) == 1 and low[0] in (CARD_NAME, HANDOFF_NAME):
        return "карточку и handoff меняют специальные операции"
    if any(p.startswith(TMP_PREFIX) or p.startswith(".product-agent") for p in parts):
        return "служебное имя"
    return None


def decode(data: bytes, what: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise OpError("unsupported_format", f"{what}: не UTF-8") from None


def load_card(ctx, task_id: str) -> tuple[Path, Card]:
    d = task_dir(ctx, task_id)
    p = d / CARD_NAME
    if not p.is_file():
        raise OpError("not_found", "карточка задачи не найдена", task_id)
    return p, Card(decode(p.read_bytes(), "карточка"))


def check_expected_card(card: Card, expected: str):
    sha_arg(expected, "expected_card_sha256")
    if card.sha256 != expected:
        raise OpError("version_conflict", "карточка изменилась",
                      {"card_sha256": card.sha256})


def write_card(p: Path, text: str) -> str:
    return atomic_replace(p, text.encode("utf-8"))


def check_working_text(text: str, what: str):
    """Рабочий текст карточки не содержит серверных маркеров и разделов."""
    if any(mark in text for mark in MARKS):
        raise OpError("protected_object", f"{what}: серверный маркер недопустим")
    _, secs = split_sections(text)
    for h, _ in secs:
        if h in SERVER_SECTIONS:
            raise OpError("protected_object", f"{what}: раздел «{h}» заполняет сервер", h)


def confirm_view(card: Card, cur: dict | None) -> list[dict]:
    out = []
    content = (cur or {}).get("content_sha256")
    for c in card.confirmations:
        v = dict(c)
        if c.get("kind") == "plan":
            v["current"] = card.plan_confirmed(c)
            if not v["current"]:
                v["note"] = "подтвердите план заново: хэш, схема или формулировка не актуальны"
        elif c.get("kind") == "result":
            v["current"] = content is not None and c.get("content_sha256") == content
        out.append(v)
    return out


def accepted(card: Card, content: str) -> list[dict]:
    return [c for c in card.confirmations
            if c.get("kind") == "result" and c.get("content_sha256") == content]
