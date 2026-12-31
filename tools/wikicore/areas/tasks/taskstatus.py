"""Статусы обеих схем карточек. Последняя запись истории задаёт текущее состояние."""
from datetime import date

from wikicore.base.errors import OpError
from wikicore.base.fsutil import canonical_json, local_date
from wikicore.areas.wiki.project_base import READ_LIMIT_CHARS
from wikicore.formats.taskmodel import (Card, SEC_STATUS, SEC_CONFIRM, SEC_RESULT, TASK_ID_RE,
                        current_result, render_server_section)
from . import taskarchive

ACTIVE, WAITING, LATER, DONE, CANCELLED = (
    "В работе", "Ожидание", "Отложена", "Завершена", "Отменена")
FIELDS = {ACTIVE: ("next_step",), WAITING: ("waiting_for", "waiting_on"),
          LATER: ("return_date", "return_event"), DONE: ("outcome",), CANCELLED: ("reason",)}
READY = "Готова к передаче"
FIELDS[READY] = ("deliverable",)
OPEN = (ACTIVE, WAITING, LATER, READY)
ORDER = (WAITING, ACTIVE, LATER, READY, DONE, CANCELLED, None)


def valid_date(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (ValueError, TypeError):
        return False


def validate(status, explanation):
    if not isinstance(status, str) or status not in FIELDS:
        raise OpError("invalid_argument", "status: " + ", ".join(FIELDS))
    if not isinstance(explanation, dict):
        raise OpError("invalid_argument", "explanation: нужны поля " + ", ".join(FIELDS[status]))
    extra = explanation.keys() - set(FIELDS[status])
    if extra:
        raise OpError("invalid_argument", "лишние поля: " + ", ".join(sorted(extra)))
    if status == LATER:
        if not explanation:
            raise OpError("invalid_argument", "нужно return_date или return_event")
    else:
        missing = [k for k in FIELDS[status] if k not in explanation]
        if missing:
            raise OpError("invalid_argument", "нужны поля: " + ", ".join(missing))
    for k, v in explanation.items():
        if (not isinstance(v, str) or not v.strip() or len(v) > 500 or "\0" in v
                or v.splitlines() != [v]):
            raise OpError("invalid_argument", f"{k}: одна непустая строка до 500 знаков")
        if k == "return_date" and not valid_date(v):
            raise OpError("invalid_argument", "return_date: нужна дата ГГГГ-ММ-ДД")


def history(card):
    bodies = [b for h, b in card.sections if h == SEC_STATUS]
    if not bodies:
        return []
    entries = card.server(SEC_STATUS)
    if len(bodies) != 1 or not isinstance(entries, list) or not entries:
        raise OpError("operation_incomplete", "повреждена история статуса")
    for item in entries:
        if (not isinstance(item, dict) or not valid_date(item.get("status_since"))
                or not valid_date(item.get("recorded_on"))):
            raise OpError("operation_incomplete", "повреждена запись статуса")
        validate(item.get("status"), item.get("explanation"))
    return entries


def view(entries):
    last = entries[-1] if entries else {}
    return {k: last.get(k) for k in ("status", "explanation", "status_since")}


def needs_statement(ctx, task_id, card, previous, status, explanation):
    if previous["status"] == status:
        return status == LATER and previous["explanation"] != explanation
    if previous["status"] in (DONE, CANCELLED) or status in (LATER, CANCELLED):
        return True
    if status != DONE:
        return False
    if card.level != "L2":
        return card.level is None
    try:
        result = current_result(ctx.vault.root, task_id, card)
    except OpError:
        return True
    sha = result["content_sha256"]
    return (not sha or sha != result["actual_content_sha256"] or
            not any(c.get("kind") == "result" and c.get("content_sha256") == sha
                    for c in card.confirmations))


def append(card, entries, status, explanation, statement=None):
    today = local_date()
    last = view(entries)
    item = dict(status=status, explanation=explanation, recorded_on=today,
                status_since=last["status_since"] if last["status"] == status else today)
    if statement is not None:
        item["owner_statement"] = statement
    # При первой записи сохраняем исходный текст, при следующих меняем только JSON.
    block = render_server_section(SEC_STATUS, entries + [item])
    if not entries:
        separator = "\n" if card.text.endswith("\n") else "\n\n"
        updated = Card(card.text + separator + block)
    else:
        old = card.section(SEC_STATUS)
        start = card.text.index(old)
        end = start + len(old.rstrip("\n"))
        updated = Card(card.text[:start] + block.rstrip("\n") + card.text[end:])
    if (history(updated) != entries + [item] or updated.working_text() != card.working_text()
            or updated.plan_sha256 != card.plan_sha256):
        raise OpError("operation_incomplete", "нарушена структура карточки")
    return updated


def row(task_id, card, today):
    title = card.preamble.lstrip("\ufeff\n").partition("\n")[0]
    if "\0" in card.text or not title.startswith("# ") or not title[2:].strip():
        raise OpError("operation_incomplete", "нет названия карточки")
    taskarchive.summary(card)
    for name, kind in ((SEC_RESULT, dict), (SEC_CONFIRM, list)):
        if card.section(name) is not None and not isinstance(card.server(name), kind):
            raise OpError("operation_incomplete", "повреждён раздел " + name)
    state = view(history(card))
    day = task_id.split("-")[1]
    result = dict(task_id=task_id, title=title[2:].strip(), level=card.level,
                  created_on=date.fromisoformat("20" + day if len(day) == 6 else day).isoformat(),
                  card_sha256=card.sha256, **state)
    if state["status"] == LATER:
        day = state["explanation"].get("return_date")
        result["due"] = bool(day and day <= today)
    return result


def list_tasks(res, ctx, load_card, statuses=None, all_statuses=False, without_status=False,
               title=None, due_only=False, offset=0):
    if sum((statuses is not None, all_statuses, without_status)) > 1:
        raise OpError("invalid_argument", "выберите одно: statuses, all_statuses, without_status")
    if statuses is not None and (not isinstance(statuses, list) or not statuses or
                                 any(not isinstance(s, str) or s not in FIELDS for s in statuses)):
        raise OpError("invalid_argument", "statuses: непустой список из " + ", ".join(FIELDS))
    if type(offset) is not int or offset < 0:
        raise OpError("invalid_argument", "offset: неотрицательное целое")
    selected = ORDER if all_statuses else (None,) if without_status else statuses or OPEN
    words = (title or "").casefold().split()
    counts = dict.fromkeys(FIELDS, 0)
    missing = 0
    rows, errors = [], []
    today = local_date()
    tasks = ctx.vault.tasks
    for path in sorted(tasks.iterdir()) if tasks.exists() else ():
        tid = path.name
        if not TASK_ID_RE.fullmatch(tid):
            continue
        try:
            item = row(tid, load_card(ctx, tid)[1], today)
        except (OpError, OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            errors.append(dict(task_id=tid, reason=exc.message if isinstance(exc, OpError) else str(exc)))
            continue
        status = item["status"]
        if status is None:
            missing += 1
        else:
            counts[status] += 1
        if (status in selected and (not due_only or item.get("due"))
                and all(w in item["title"].casefold() for w in words)):
            rows.append(item)
    rows.sort(key=lambda r: (-1 if r.get("due") else ORDER.index(r["status"]),
                             r["status_since"] or "", r["task_id"]))
    # Продолжение охватывает и ошибки, даже если все карточки повреждены.
    page, problems = [], []
    size = 0
    for i, item in enumerate((rows + errors)[offset:], offset):
        length = len(canonical_json(item)) + 1
        if size and size + length > READ_LIMIT_CHARS:
            break
        (page if i < len(rows) else problems).append(item)
        size += length
    end = offset + len(page) + len(problems)
    res.data.update(tasks=page, counts=counts, without_status_count=missing, unreadable=problems,
                    next_offset=end if end < len(rows) + len(errors) else None)
