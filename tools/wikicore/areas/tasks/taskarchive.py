"""Неизменяемые записи вне рабочих файлов. Карточка публикует ссылки одной заменой."""
from __future__ import annotations

import json
import re

from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_create, canonical_json, sha256_bytes, utc_now_iso
from wikicore.formats.taskmodel import Card, SEC_ARCHIVE

DECISIONS = "Существенные принятые решения"
STATE = "Оставшаяся работа, блокеры и следующий шаг"
WRITE_HINT = "Решения записывает task_decision_add, изменяет task_decision_change"


def initialize(card):
    for heading in (DECISIONS, STATE):
        if sum(h == heading for h, _ in card.sections) > 1:
            raise OpError("invalid_argument", f"повтор раздела «{heading}»")
    if body(card, DECISIONS).strip():
        raise OpError("protected_object", WRITE_HINT)
    new = Card(card.with_server(SEC_ARCHIVE, {
        "schema": 2, "decisions": {}, "journal": None, "journal_count": 0}))
    if not index(new):
        raise OpError("invalid_argument", "незакрытый блок кода скрывает указатель архива")
    return new


def body(card, heading):
    return (card.section(heading) or "").partition("\n")[2].strip("\n")


def index(card):
    if card.section(SEC_ARCHIVE) is None:
        return None
    data = card.server(SEC_ARCHIVE)
    if not isinstance(data, dict) or data.get("schema") != 2:
        raise OpError("operation_incomplete", "не удалось прочитать указатель архива")
    return data


def summary(card):
    meta = index(card)
    lines = [s for s in body(card, DECISIONS).split("\n") if s.strip()]
    return {"card_schema": 2 if meta else 1,
            "decision_count": len(lines) if meta else None,
            "archive_count": len(meta["decisions"]) if meta else 0,
            "journal_count": meta["journal_count"] if meta else 0}


def _path(ctx, task_id, digest):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise OpError("operation_incomplete", "повреждена ссылка на архив")
    return ctx.vault.resolve_in(ctx.vault.workspace, f"task_archives/{task_id}/{digest}.json")


def load(ctx, task_id, digest):
    data = _path(ctx, task_id, digest).read_bytes()
    if sha256_bytes(data) != digest:
        raise OpError("operation_incomplete", "хэш архивной записи не совпал", digest)
    return json.loads(data)


def stage(ctx, task_id, record):
    # После сбоя до замены карточки объект недоступен. Повтор с тем же хэшем безопасен.
    data = canonical_json(record).encode("utf-8")
    digest = sha256_bytes(data)
    path = _path(ctx, task_id, digest)
    if path.exists():
        load(ctx, task_id, digest)
    else:
        atomic_create(path, data)
    return digest


def log_state(ctx, task_id, meta, text):
    meta["journal"] = stage(ctx, task_id, {"at": utc_now_iso(), "text": text,
                                           "previous": meta["journal"]})
    meta["journal_count"] += 1


def decision(ctx, task_id, meta, number):
    if not isinstance(number, str) or number not in meta["decisions"]:
        raise OpError("not_found", f"решение {number} не найдено", number)
    return load(ctx, task_id, meta["decisions"][number])


def read(ctx, task_id, card, numbers, journal_limit):
    meta = index(card)
    if not meta:
        raise OpError("invalid_argument", "у карточки прежней схемы нет архива")
    if numbers is not None and not isinstance(numbers, list):
        raise OpError("invalid_argument", "numbers: нужен список номеров Р1, Р2, …")
    if journal_limit is not None and (type(journal_limit) is not int or journal_limit < 0):
        raise OpError("invalid_argument", "journal_limit: целое число от 0 или null")
    records = [decision(ctx, task_id, meta, n) for n in numbers or []]
    journal = []
    digest = meta["journal"]
    while digest and (journal_limit is None or len(journal) < journal_limit):
        entry = load(ctx, task_id, digest)
        digest = entry.pop("previous")
        journal.append(entry)
    return {"task_id": task_id, "card_sha256": card.sha256, "decisions": records,
            "journal": journal[::-1]}
