"""Задачи, расчёты, результаты и handoff (.claude/skills/plan/references/task-card.md;
.claude/skills/execute/SKILL.md, «Результат»).

Операции вида op(res, ctx, ...) вызываются через errors.run_op. Состояние задачи — только
карточка, файлы папки задачи, calc_records и журнал проверок; отдельных реестров и
progress-файлов нет. Записи task_confirm/result_accept фиксируют сказанное владельцем и не
являются независимым доказательством его согласия: согласие подтверждается в клиенте.

Расчёт исполняется отдельным процессом с правами пользователя. Ключи из servers.yaml и
переменные с признаками секрета из окружения удаляются; сеть и остальная файловая система
процессу не закрыты.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from markdown_it import MarkdownIt

from .errors import OpError, run_op
from .extract import extract, fmt_of
from .fsutil import (TMP_PREFIX, atomic_create, atomic_replace, canonical_json, file_lock,
                     local_date, lock_path_for, record_sha256, seal, sha256_bytes, utc_now_iso)
from .lines import apply_replacements, check_new_text, decode_utf8, split_lines
from .project_base import READ_LIMIT_CHARS
from . import textwindow, taskarchive, taskstatus
from .taskarchive import DECISIONS, STATE
from .legacy import ARCHIVES, MARKS
from .taskmodel import SEC_ARCHIVE, MARK_PATTERN
from .pagecheck import page_receipt
from .taskmodel import (CALC_DIR, CARD_NAME, HANDOFF_NAME, PLAN_EXCLUDED_SECTIONS, PLAN_HASH_SCHEMA,
                        SEC_CONFIRM, SEC_RESULT, SERVER_MARK, SERVER_SECTIONS, Card, check_task_id,
                        content_sha256, current_result, placement_sha256, render_server_section,
                        server_value, split_sections)

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
CALC_ID_RE = re.compile(r"^C-\d{3,}$")
MAX_CARD = 256 * 1024
RESUME_SECTION_CHARS = 2500
RESUME_SECTIONS = ("Цель", "Границы", "Критерии готовности", "План проекта",
                   "Существенные принятые решения", "Принятые толкования")
PROGRESS_SECTIONS = PLAN_EXCLUDED_SECTIONS.difference(SERVER_SECTIONS)
MAX_TASK_FILE = 2 * 1024 * 1024
MAX_HANDOFF = 256 * 1024
MAX_STATEMENT = 2000
MAX_PARAMS = 64 * 1024
MAX_INPUTS = 50
MAX_REFS = 200
MAX_ATTACHMENTS = 50
MAX_EXPORT = 20 * 1024 * 1024
TEXT_SUFFIXES = {".md", ".txt", ".csv", ".tsv", ".py", ".json", ".jsonl", ".yaml", ".yml",
                 ".sql", ".r", ".log", ".html", ".xml"}
REF_KINDS = ("calc", "source", "wiki", "web", "decision", "assumption", "task_file")
SECRET_NAME_RE = re.compile(r"(?i)(api_?key|token|secret|password|passwd|credential)")
PY_FLAGS = ("-I", "-B", "-X", "utf8")  # -I игнорирует PYTHON*; кодировка задаётся -X utf8
CALC_NOTE = ("процесс исполняется с правами пользователя; сеть и файловая система вне "
             "временной папки ему не закрыты")
STATEMENT_NOTE = ("запись фиксирует переданную формулировку владельца; она не является "
                  "независимым доказательством согласия: согласие подтверждается в клиенте")


# общие проверки

def _sha_arg(v, what: str) -> str:
    if not isinstance(v, str) or not SHA_RE.match(v):
        raise OpError("invalid_argument", f"{what}: ожидался SHA-256 (64 шестнадцатеричных "
                                          "символа в нижнем регистре)")
    return v


def _text_arg(v, what: str, limit: int, *, single_line=False) -> str:
    if not isinstance(v, str) or not v.strip():
        raise OpError("invalid_argument", f"{what}: ожидалась непустая строка")
    if len(v) > limit:
        raise OpError("limit_exceeded", f"{what}: не более {limit} символов")
    if "\x00" in v or "\r" in v:
        raise OpError("invalid_argument", f"{what}: CR и нулевой символ недопустимы")
    if single_line and "\n" in v:
        raise OpError("invalid_argument", f"{what}: ожидалась одна строка")
    return v.strip()


def _tdir(ctx, task_id: str, *, must_exist=True) -> Path:
    check_task_id(task_id)
    d = ctx.vault.resolve_in(ctx.vault.tasks, task_id)
    if must_exist and not d.is_dir():
        raise OpError("not_found", "задача не найдена", task_id)
    return d


def _task_path(ctx, task_id: str, rel: str, *, must_exist=False) -> Path:
    check_task_id(task_id)
    if not isinstance(rel, str):
        raise OpError("invalid_argument", "relative_path: ожидалась строка")
    return ctx.vault.resolve_in(ctx.vault.tasks, f"{task_id}/{rel}", must_exist=must_exist)


def _norm_rel(rel: str) -> str:
    return "/".join(x for x in re.split(r"[\\/]", rel) if x)


def _protected_rel(rel: str) -> str | None:
    parts = _norm_rel(rel).split("/")
    low = [p.lower() for p in parts]
    if low[0] == CALC_DIR:
        return "calc_records пишет только calculation_run"
    if len(parts) == 1 and low[0] in (CARD_NAME, HANDOFF_NAME):
        return "карточку и handoff меняют специальные операции"
    if any(p.startswith(TMP_PREFIX) or p.startswith(".product-agent") for p in parts):
        return "служебное имя"
    return None


def _decode(data: bytes, what: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise OpError("unsupported_format", f"{what}: не UTF-8") from None


def _load_card(ctx, task_id: str) -> tuple[Path, Card]:
    d = _tdir(ctx, task_id)
    p = d / CARD_NAME
    if not p.is_file():
        raise OpError("not_found", "карточка задачи не найдена", task_id)
    return p, Card(_decode(p.read_bytes(), "карточка"))


def _check_expected_card(card: Card, expected: str):
    _sha_arg(expected, "expected_card_sha256")
    if card.sha256 != expected:
        raise OpError("version_conflict", "карточка изменилась",
                      {"card_sha256": card.sha256})


def _write_card(p: Path, text: str) -> str:
    return atomic_replace(p, text.encode("utf-8"))


def _check_working_text(text: str, what: str):
    """Рабочий текст карточки не содержит серверных маркеров и разделов."""
    if any(mark in text for mark in MARKS):
        raise OpError("protected_object", f"{what}: серверный маркер недопустим")
    _, secs = split_sections(text)
    for h, _ in secs:
        if h in SERVER_SECTIONS:
            raise OpError("protected_object", f"{what}: раздел «{h}» заполняет сервер", h)


def _confirm_view(card: Card, cur: dict | None) -> list[dict]:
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


def _accepted(card: Card, content: str) -> list[dict]:
    return [c for c in card.confirmations
            if c.get("kind") == "result" and c.get("content_sha256") == content]


# карточка

def _warn_card_sections(res, ctx, card):
    from .config import required_path
    template = required_path("AGENT_ROOT", directory=True) / "config/templates/task-card.md"
    try:
        headings = re.findall(r"^## (.+)$", template.read_text(encoding="utf-8"), re.M)
    except (OSError, UnicodeError):
        headings = []
    if not headings:
        res.warn("Шаблон карточки недоступен: пропущенные разделы не проверены")

    sections = {}
    for heading, block in card.sections:
        sections.setdefault(heading, []).append(block.partition("\n")[2].strip().casefold())

    def body(name):
        return " ".join(sections.get(name, []))

    result_type = body("Тип результата")
    choice = result_type + " " + body("Цель")
    assessment = re.search(r"\b(одна сессия|проект)\b", body("Оценка сложности"))
    project = assessment is not None and assessment.group(0) == "проект"
    conditional = {
        "Каркас и формат результата": re.search(r"\b(синтез|методическ)", choice),
        "Варианты и критерии выбора": re.search(r"\b(выбор|выбрать|выбираем)\b", choice),
        "План проекта": project,
        "Оставшаяся работа, блокеры и следующий шаг": project,
    }
    meta = taskarchive.index(card)
    if meta and not meta["decisions"]:
        conditional[DECISIONS] = False
    for heading in headings:
        if heading not in sections and conditional.get(heading, True):
            res.warn(f"Отсутствует раздел «{heading}»")
    for heading, items in sections.items():
        if len(items) > 1:
            res.warn(f"Повторяется раздел «{heading}»")
        if "" in items and not (heading == DECISIONS and meta and not meta["decisions"]):
            res.warn(f"Пустой раздел «{heading}»")


def task_set_status(res, ctx, task_id, expected_card_sha256, status, explanation,
                    owner_statement=None, spec=None, events=None, pages=None):
    res.plan("запись статуса")
    with ctx.task_lock(task_id):
        p, card = _load_card(ctx, task_id)
        _check_expected_card(card, expected_card_sha256)
        taskstatus.validate(status, explanation)
        entries = taskstatus.history(card)
        previous = taskstatus.view(entries)
        if previous["status"] == taskstatus.READY and status not in (taskstatus.DONE, taskstatus.CANCELLED):
            raise OpError("invalid_argument", "После передачи допустимы только завершение и отмена")
        if status == taskstatus.READY:
            if previous["status"] != taskstatus.ACTIVE:
                raise OpError("invalid_argument", "Передать можно только задачу в работе")
            with ctx.wiki_lock():
                _check_transfer(ctx, task_id, card, spec, events, pages)
        if owner_statement is not None:
            _text_arg(owner_statement, "owner_statement", MAX_STATEMENT)
        elif taskstatus.needs_statement(ctx, task_id, card, previous, status, explanation):
            raise OpError("confirmation_required", "нужны дословные слова владельца: owner_statement")
        updated = taskstatus.append(card, entries, status, explanation, owner_statement)
        if len(updated.text.encode("utf-8")) > MAX_CARD:
            raise OpError("limit_exceeded", f"карточка больше {MAX_CARD} байт")
        sha = _write_card(p, updated.text)
        res.done("запись статуса")
    res.data.update(task_id=task_id, card_sha256=sha, plan_sha256=updated.plan_sha256,
                    note=STATEMENT_NOTE, **taskstatus.view(taskstatus.history(updated)))


def task_list(res, ctx, statuses=None, all_statuses=False, without_status=False,
              title=None, due_only=False, offset=0):
    taskstatus.list_tasks(res, ctx, _load_card, statuses, all_statuses, without_status,
                          title, due_only, offset)


def task_create(res, ctx, title, card, next_step=None):
    explanation = {"next_step": next_step}
    taskstatus.validate(taskstatus.ACTIVE, explanation)
    title = _text_arg(title, "title", 200, single_line=True)
    if title.startswith("#"):
        raise OpError("invalid_argument", "title: без символов заголовка")
    check_new_text(card, "card")
    if len(card.encode("utf-8")) > MAX_CARD:
        raise OpError("limit_exceeded", f"card: не более {MAX_CARD} байт")
    _check_working_text(card, "card")
    body = card.strip("\n")
    if body.startswith("# "):
        raise OpError("invalid_argument", "card: заголовок первого уровня формирует сервер "
                                          "из title")
    text = f"# {title}\n\n{body}\n" if body else f"# {title}\n"
    c = taskarchive.initialize(Card(text))
    c = taskstatus.append(c, [], taskstatus.ACTIVE, explanation)
    text = c.text
    if len(text.encode("utf-8")) > MAX_CARD:
        raise OpError("limit_exceeded", f"карточка больше {MAX_CARD} байт")
    _warn_card_sections(res, ctx, c)
    res.plan("выдача task_id", "запись карточки")
    tasks = ctx.vault.tasks
    tasks.mkdir(parents=True, exist_ok=True)
    from .identifiers import short_day, suffix
    day = short_day(local_date())
    with file_lock(lock_path_for(ctx.vault.root, "tasks")):
        nums = [int(x.name.split("-")[2]) for x in tasks.iterdir()
                if x.is_dir() and x.name.startswith(f"T-{day}-") and taskstatus.TASK_ID_RE.fullmatch(x.name)]
        n = max(nums, default=0) + 1
        if n > 999:
            raise OpError("limit_exceeded", "исчерпаны номера задач за день")
        tid = f"T-{day}-{n:03d}{suffix()}"
        d = ctx.vault.resolve_in(tasks, tid)
        d.mkdir()
        res.done("выдача task_id")
        sha = atomic_create(d / CARD_NAME, text.encode("utf-8"))
        res.done("запись карточки")
    res.data.update({"task_id": tid, "path": ctx.vault.rel(d / CARD_NAME), "card_sha256": sha,
                     "plan_sha256": c.plan_sha256, "level": c.level, "card_schema": 2,
                     **taskstatus.view(taskstatus.history(c))})
    if c.level is None:
        res.warn("уровень L0–L2 в карточке не найден (раздел «Уровень» или строка "
                 "«Уровень: Lx»)")


def _reviews_view(res, ctx, task_id, *, journal=None) -> dict:
    """Вычисляемый список проверок задачи из журнала (только чтение, вне хэшей карточки).

    Недоступный или повреждённый журнал не блокирует чтение: список пуст, а причина
    указана в reviews_problem — это не означает «проверок нет».
    """
    from .secondopinion import task_reviews
    try:
        st = journal if journal is not None else ctx.journal()
        if not st.ok:
            raise ValueError("журнал проверок повреждён: " + "; ".join(st.problems[:3]))
        items = task_reviews(ctx.vault.root, st, task_id)
    except Exception as e:  # noqa: BLE001 — чтение карточки не должно падать из-за журнала
        reason = str(e) if isinstance(e, ValueError) else \
            f"журнал проверок не прочитан: {type(e).__name__}"
        res.warn("список проверок задачи недоступен: " + reason[:300])
        return {"reviews": [], "reviews_problem": reason[:500]}
    unmarked = [{"review_id": r["review_id"], "unmarked": r["unmarked"]} for r in items
                if r["kind"] == "second_opinion" and r["unmarked"]]
    if unmarked:
        res.warn("есть замечания второго мнения без отметки владельца: "
                 + ", ".join(f"{u['review_id']} ({u['unmarked']})" for u in unmarked))
    return {"reviews": items, "reviews_problem": None}


def _read_card_sections(res, card, names, *, offset=0, resume=False):
    remaining = READ_LIMIT_CHARS
    available = {}
    for heading, body in card.sections:
        available.setdefault(heading, []).append(body)
    segments, missing = [], []
    for heading in names:
        bodies = available.get(heading)
        if not bodies:
            missing.append(heading)
            continue
        if len(bodies) > 1:
            res.warn(f"заголовок «{heading}» повторяется; возвращён первый раздел")
        body = bodies[0]
        start = offset
        full = resume and heading in (DECISIONS, STATE) and card.section(SEC_ARCHIVE) is not None
        if resume and not full and heading in PROGRESS_SECTIONS:
            start = max(0, len(body) - RESUME_SECTION_CHARS)
        if start > len(body):
            raise OpError("invalid_argument", f"section_offset за концом раздела «{heading}»")
        limit = min(remaining, RESUME_SECTION_CHARS) if resume else remaining
        end = len(body) if full else min(start + limit, len(body))
        if not full:
            remaining -= end - start
        segments.append({"heading": heading, "text": body[start:end], "chars": len(body),
                         "start_char": start, "next_offset": end if end < len(body) else None})
    res.data.update(sections=segments, missing_sections=missing)
    if any((resume and s["start_char"] > 0) or s["next_offset"] is not None for s in segments):
        res.warn("показана часть разделов; дочитайте нужный раздел через sections с card_sha256")


def task_read(res, ctx, task_id, sections=None, mode=None, section_offset=None,
              expected_card_sha256=None):
    if mode is not None and (mode != "resume" or sections is not None):
        raise OpError("invalid_argument", 'mode="resume" используется без sections')
    if sections is not None and (
        not isinstance(sections, list) or not sections
        or any(not isinstance(s, str) or not s.strip() or "\n" in s for s in sections)
        or len(set(sections)) != len(sections)
    ):
        raise OpError("invalid_argument", "sections: нужен непустой список разных заголовков")
    if section_offset is not None and (
        type(section_offset) is not int or section_offset < 0 or sections is None
        or len(sections) != 1 or expected_card_sha256 is None
    ):
        raise OpError("invalid_argument", "section_offset: неотрицательное целое; нужен один "
                      "заголовок в sections и expected_card_sha256")
    p, card = _load_card(ctx, task_id)
    if expected_card_sha256 is not None:
        _check_expected_card(card, expected_card_sha256)
    text = card.text
    res.data.update({"task_id": task_id, "path": ctx.vault.rel(p), "card_sha256": card.sha256,
                     "plan_sha256": card.plan_sha256, "level": card.level,
                     "chars": len(text), **taskstatus.view(taskstatus.history(card))})
    counts = taskarchive.summary(card)
    if counts["card_schema"] == 2 or mode == "resume":
        res.data.update(counts)
    else:
        res.data["card_schema"] = 1
    if mode == "resume":
        headings = RESUME_SECTIONS
        if counts["card_schema"] == 2 and not counts["archive_count"] and card.section(DECISIONS) is None:
            headings = tuple(h for h in headings if h != DECISIONS)
        names = (*headings,
                 *dict.fromkeys(h for h, _ in card.sections if h in PROGRESS_SECTIONS))
        _read_card_sections(res, card, names, resume=True)
        summary, cur = _task_state(res, ctx, task_id, p, card, resume=True)
        res.data.update(summary)
        _resume_result(res, card, cur)
        return
    if sections is not None:
        _read_card_sections(res, card, sections, offset=section_offset or 0)
        return
    if len(text) > READ_LIMIT_CHARS:
        text = text[:READ_LIMIT_CHARS]
        res.warn("карточка усечена по лимиту чтения")
    res.data["text"] = text
    res.data.update(_reviews_view(res, ctx, task_id))


def _check_append_headings(text: str, where: str):
    fenced = False
    for line in text.split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and re.match(r"^ {0,3}#{1,2}(?:[ \t]|$)", line):
            raise OpError("invalid_argument", f"{where}: заголовки первого и второго уровня "
                          "недопустимы")


def _archive_card(p, card, meta):
    """Публикация подготовленных объектов под блокировкой задачи."""
    new = Card(card.with_server(SEC_ARCHIVE, meta))
    if len(new.text.encode("utf-8")) > MAX_CARD:
        raise OpError("limit_exceeded", f"карточка больше {MAX_CARD} байт")
    if taskarchive.index(new) != meta:
        raise OpError("invalid_argument", "текст скрывает указатель архива")
    try:
        _write_card(p, new.text)
    except OSError as exc:
        raise OpError("outcome_unknown", "проверьте card_sha256 через task_status перед "
                      "повтором", {"expected_new_card_sha256": new.sha256}) from exc
    return new


def task_decision_add(res, ctx, task_id, expected_card_sha256, formulation=None,
                      owner_quote=None, reason=None, rejected_options=None):
    _decision_write(res, ctx, task_id, expected_card_sha256, None, formulation,
                    owner_quote, reason, rejected_options)


def task_decision_change(res, ctx, task_id, expected_card_sha256, number, formulation=None,
                         owner_quote=None, reason=None):
    res.include_empty_steps = True
    if not isinstance(number, str) or not number:
        raise OpError("invalid_argument", "нужен номер решения Р<n>")
    _decision_write(res, ctx, task_id, expected_card_sha256, number, formulation,
                    owner_quote, reason, None)


def _decision_write(res, ctx, task_id, expected, number, formulation, quote, reason, rejected):
    res.include_empty_steps = True
    step = "запись карточки и решения"
    res.plan(step)
    line = _text_arg(formulation, "formulation", MAX_CARD, single_line=True)
    if formulation.splitlines() != [formulation] or any(mark in line for mark in MARKS):
        raise OpError("invalid_argument", "нужна одна строка без серверного маркера")
    _text_arg(quote, "owner_quote", MAX_TASK_FILE)
    _text_arg(reason, "reason", MAX_TASK_FILE)
    if rejected is not None and (not isinstance(rejected, list) or
                                 any(not isinstance(s, str) or not s.strip() for s in rejected)):
        raise OpError("invalid_argument", "rejected_options: нужен список непустых строк")
    if len(formulation) > 300:
        res.warn("формулировка решения длиннее 300 знаков")
    with ctx.task_lock(task_id):
        p, card = _load_card(ctx, task_id)
        _check_expected_card(card, expected)
        meta = taskarchive.index(card)
        if not meta:
            raise OpError("invalid_argument", "для прежней схемы используйте task_update")
        lines = [line_text for line_text in taskarchive.body(card, DECISIONS).splitlines()
                 if line_text.strip()]
        if len(lines) != len(meta["decisions"]):
            raise OpError("operation_incomplete", "число решений не совпадает с архивом")
        history = []
        if number is None:
            number = f"Р{len(meta['decisions']) + 1}"
            lines.append(f"{number} · {line}")
        else:
            old = taskarchive.decision(ctx, task_id, meta, number)
            history = old.pop("history")
            rejected = old.pop("rejected_options")
            history.append({**old, "change_quote": quote})
            pos = int(number[1:]) - 1
            if lines[pos] != f"{number} · {old['formulation']}":
                raise OpError("operation_incomplete", "формулировка не совпадает с архивом", number)
            lines[pos] = f"{number} · {line}"
        record = {"number": number, "date": local_date(), "formulation": line,
                  "owner_quote": quote, "reason": reason, "rejected_options": rejected or [],
                  "history": history}
        block = f"## {DECISIONS}\n\n" + "\n".join(lines)
        sections = list(card.sections)
        pos = next(i for i, (h, _) in enumerate(sections) if h in (DECISIONS, SEC_ARCHIVE))
        if sections[pos][0] == DECISIONS:
            sections.pop(pos)
        sections.insert(pos, (DECISIONS, block))
        candidate = Card(_join_sections(card, sections))
        if candidate.section(DECISIONS) is None or taskarchive.index(candidate) != meta:
            raise OpError("operation_incomplete", "не удалось собрать карточку")
        meta["decisions"][number] = taskarchive.stage(ctx, task_id, record)
        new = _archive_card(p, candidate, meta)
        res.done(step)
    res.data.update(task_id=task_id, number=number, card_sha256=new.sha256,
                    previous_plan_sha256=card.plan_sha256, plan_sha256=new.plan_sha256,
                    **taskarchive.summary(new))
    if any(card.plan_confirmed(c) for c in card.confirmations) and new.plan_sha256 != card.plan_sha256:
        res.warn("прежнее подтверждение плана неактуально, подтвердите план заново")


def task_archive_read(res, ctx, task_id, numbers=None, journal_limit=0):
    _, card = _load_card(ctx, task_id)
    res.data.update(taskarchive.read(ctx, task_id, card, numbers, journal_limit))


def _join_sections(card, sections):
    return "\n\n".join(s.rstrip("\n") for s in
                       [card.preamble, *(b for _, b in sections)]).lstrip("\n") + "\n"



def task_update(res, ctx, task_id, expected_card_sha256, changes):
    res.include_empty_steps = True
    if not isinstance(changes, list) or not changes:
        raise OpError("invalid_argument", "changes: непустой список {section, content} или "
                      "{section, append}")
    if len(changes) > 50:
        raise OpError("limit_exceeded", "changes: не более 50 разделов")
    norm = []
    seen = set()
    for i, ch in enumerate(changes):
        if (not isinstance(ch, dict) or "section" not in ch
                or set(ch) - {"section", "content", "append"}):
            raise OpError("invalid_argument", f"changes[{i}]: поля section и content или append")
        append = "append" in ch
        if append and "content" in ch:
            raise OpError("invalid_argument", f"changes[{i}]: выберите append или content")
        h = _text_arg(ch["section"], f"changes[{i}].section", 200, single_line=True)
        if h.startswith("#"):
            raise OpError("invalid_argument", f"changes[{i}].section: имя без символов #")
        if h in ARCHIVES:
            raise OpError("protected_object", "архив меняет только сервер")
        if append and h != DECISIONS and (h not in PLAN_EXCLUDED_SECTIONS or h in SERVER_SECTIONS):
            raise OpError("invalid_argument", f"append недоступен для раздела «{h}»")
        if h == taskstatus.SEC_STATUS:
            raise OpError("protected_object", "статус меняет только task_set_status")
        if h in SERVER_SECTIONS:
            raise OpError("protected_object", f"раздел «{h}» меняют task_confirm, "
                          "result_update, result_add_attachment, result_accept и result_publish", h)
        if h in seen:
            raise OpError("invalid_argument", f"повтор раздела «{h}»")
        seen.add(h)
        field = "append" if append else "content"
        c = ch.get(field)
        if append or c is not None:
            where = f"changes[{i}].{field}"
            check_new_text(c, where)
            _check_working_text(c, where)
            _, inner = split_sections(c)
            if inner:
                raise OpError("invalid_argument", f"{where}: вложенные заголовки "
                              "второго уровня недопустимы")
            if append:
                _check_append_headings(c, where)
            elif c.lstrip().startswith("# "):
                raise OpError("invalid_argument", f"{where}: заголовок первого "
                              "уровня недопустим")
        norm.append((h, c, append))
    res.plan("запись карточки")
    with ctx.task_lock(task_id):
        p, card = _load_card(ctx, task_id)
        _check_expected_card(card, expected_card_sha256)
        meta = taskarchive.index(card)
        if DECISIONS in seen:
            if meta:
                raise OpError("protected_object", taskarchive.WRITE_HINT)
            if any(h == DECISIONS and append for h, _, append in norm):
                raise OpError("invalid_argument", f"append недоступен для раздела «{DECISIONS}»")
        if meta and any(h == STATE and append for h, _, append in norm):
            raise OpError("invalid_argument", f"для «{STATE}» замените текст через content")
        secs = list(card.sections)
        applied = []
        for h, c, append in norm:
            idx = next((k for k, (hh, _) in enumerate(secs) if hh == h), None)
            if c is None:
                if idx is None:
                    raise OpError("not_found", f"раздел «{h}» отсутствует", h)
                secs.pop(idx)
                applied.append({"section": h, "action": "removed"})
                continue
            prefix = secs[idx][1].rstrip("\n") if append and idx is not None else f"## {h}"
            block = f"{prefix}\n\n{c.strip(chr(10))}\n"
            if idx is None:
                pos = next((k for k, (hh, _) in enumerate(secs) if hh in SERVER_SECTIONS),
                           len(secs))
                secs.insert(pos, (h, block))
                action = "added"
            else:
                secs[idx] = (h, block)
                action = "replaced"
            applied.append({"section": h, "action": "appended" if append else action})
        text = _join_sections(card, secs)
        if len(text.encode("utf-8")) > MAX_CARD:
            raise OpError("limit_exceeded", f"карточка больше {MAX_CARD} байт")
        new = Card(text)
        _warn_card_sections(res, ctx, new)
        has_append = any(append for _, _, append in norm)
        if meta and (taskarchive.index(new) != meta or
                     taskarchive.body(new, DECISIONS) != taskarchive.body(card, DECISIONS) or
                     [h for h, _ in new.sections] != [h for h, _ in secs]):
            raise OpError("invalid_argument", "текст нарушает структуру карточки")
        if has_append or (meta and seen == {STATE}):
            if new.plan_sha256 != card.plan_sha256:
                raise OpError("operation_incomplete", "при append изменился бы хэш плана; "
                              "запись отменена")
            if [h for h, _ in new.sections] != [h for h, _ in secs]:
                raise OpError("operation_incomplete", "текст скрывает заголовок раздела карточки")
        if taskstatus.history(new) != taskstatus.history(card) or \
                new.server(SEC_RESULT) != card.server(SEC_RESULT) or \
                new.server(SEC_CONFIRM) != card.server(SEC_CONFIRM):
            raise OpError("operation_incomplete", "серверные разделы изменились бы; запись "
                          "отменена")
        if meta and STATE in seen:
            previous = taskarchive.body(card, STATE)
            if previous.strip():
                taskarchive.log_state(ctx, task_id, meta, previous)
            new = _archive_card(p, new, meta)
            sha = new.sha256
        else:
            sha = _write_card(p, text)
        if has_append:
            try:
                _, saved = _load_card(ctx, task_id)
                if saved.plan_sha256 != card.plan_sha256 or saved.sha256 != new.sha256:
                    raise OpError("operation_incomplete", "сохранённая карточка не прошла сверку")
            except (OSError, OpError) as err:
                try:
                    _write_card(p, card.text)
                except OSError as restore_err:
                    raise OpError("outcome_unknown", "не удалось восстановить карточку после "
                                  "ошибки сверки") from restore_err
                raise OpError("operation_incomplete", "ошибка сверки после append; восстановлена "
                              "исходная карточка") from err
        res.done("запись карточки")
    stale = [c for c in _confirm_view(new, None) if c.get("kind") == "plan" and not c["current"]]
    res.data.update({"task_id": task_id, "card_sha256": sha, "plan_sha256": new.plan_sha256,
                     "previous_plan_sha256": card.plan_sha256, "applied": applied,
                     "level": new.level})
    if stale and not any(new.plan_confirmed(c) for c in new.confirmations):
        res.warn("подтвердите план заново: прежние подтверждения не актуальны для "
                 "текущего хэша и схемы")
    if card.level and new.level and _lvl(new.level) < _lvl(card.level):
        res.warn(f"уровень понижен {card.level} → {new.level}: допустимо только по команде "
                 "владельца")


def _lvl(s: str) -> int:
    return int(s[1]) if s and len(s) == 2 else -1


def task_confirm(res, ctx, task_id, scope, expected_plan_sha256, owner_statement):
    scope = _text_arg(scope, "scope", 500)
    stmt = _text_arg(owner_statement, "owner_statement", MAX_STATEMENT)
    _sha_arg(expected_plan_sha256, "expected_plan_sha256")
    res.plan("запись подтверждения")
    with ctx.task_lock(task_id):
        p, card = _load_card(ctx, task_id)
        if card.plan_sha256 != expected_plan_sha256:
            raise OpError("version_conflict", "содержание плана изменилось",
                          {"plan_sha256": card.plan_sha256})
        lst = list(card.confirmations)
        rec = {"kind": "plan", "scope": scope, "plan_sha256": card.plan_sha256,
               "plan_hash_schema": PLAN_HASH_SCHEMA, "level": card.level,
               "owner_statement": stmt, "recorded_at": utc_now_iso()}
        lst.append(rec)
        sha = _write_card(p, card.with_server(SEC_CONFIRM, lst))
        res.done("запись подтверждения")
    res.data.update({"task_id": task_id, "confirmation": rec, "card_sha256": sha,
                     "note": STATEMENT_NOTE})
    if card.level is None:
        res.warn("уровень в карточке не указан")


# status

def _calc_list(d: Path) -> list[dict]:
    cd = d / CALC_DIR
    out = []
    if not cd.is_dir():
        return out
    for x in sorted(cd.iterdir(), key=lambda q: q.name):
        if not x.is_dir() or not CALC_ID_RE.match(x.name):
            continue
        rp = x / "record.json"
        if not rp.is_file():
            out.append({"calculation_id": x.name, "status": "record_missing",
                        "note": "запись не завершена: исход запуска неизвестен"})
            continue
        try:
            rec = json.loads(rp.read_text(encoding="utf-8"))
        except ValueError:
            out.append({"calculation_id": x.name, "status": "record_unreadable"})
            continue
        out.append({"calculation_id": x.name, "status": rec.get("status"),
                    "exit_code": rec.get("exit_code"), "finished_at": rec.get("finished_at"),
                    "script": (rec.get("script") or {}).get("original_path"),
                    "seal_ok": rec.get("sha256") == record_sha256(rec)})
    return out


def _work_files(d: Path, limit=200) -> tuple[list[dict], bool]:
    out = []
    for p in sorted(d.rglob("*")):
        rel = p.relative_to(d).as_posix()
        if rel.split("/")[0] == CALC_DIR or not p.is_file() or rel in (CARD_NAME, HANDOFF_NAME):
            continue
        if p.name.startswith(TMP_PREFIX):
            continue
        out.append({"relative_name": rel, "bytes": p.stat().st_size})
        if len(out) >= limit:
            return out, True
    return out, False


def _handoff_info(d: Path, card: Card, cur: dict | None) -> dict | None:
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


def _status_reviews(res, ctx, task_id) -> dict:
    from .journal import unknown_outcomes
    try:
        st = ctx.journal()
    except OSError as e:
        problem = f"журнал проверок не прочитан: {type(e).__name__}"
        res.warn("список проверок задачи недоступен: " + problem)
        return {"checks": {"problem": problem}, "reviews": [], "reviews_problem": problem}
    if not st.ok:
        checks = {"problem": "журнал проверок повреждён", "details": st.problems[:5]}
    else:
        checks = {"unknown_paid_outcomes": [
            item for scope in ("second_opinion", "consult")
            for item in unknown_outcomes(st, scope, task_id)]}
    return {"checks": checks, **_reviews_view(res, ctx, task_id, journal=st)}


def _task_state(res, ctx, task_id, p, card, *, resume=False):
    try:
        cur = current_result(ctx.vault.root, task_id, card)
    except OpError as e:
        cur = None
        if resume and e.code != "not_found":
            res.warn("состояние комплекта не установлено: " + e.message)
    confirmations = _confirm_view(card, cur)
    plans = [c for c in confirmations if c.get("kind") == "plan"]
    plan_current = any(c["current"] for c in plans)
    if plans and not plan_current:
        res.warn("подтвердите план заново: прежние подтверждения не актуальны для "
                 "текущего хэша и схемы")
    data = {"confirmations": confirmations, "handoff": _handoff_info(p.parent, card, cur),
            **_status_reviews(res, ctx, task_id)}
    if not resume:
        return data, cur

    data["plan_hash_schema"] = PLAN_HASH_SCHEMA
    data["plan_confirmed_current"] = plan_current
    data["plan_confirmation_required"] = card.level == "L2" and not plan_current
    if data["plan_confirmation_required"] and not plans:
        res.warn("L2: требуется подтверждение текущего плана")
    if card.level is None:
        res.warn("уровень задачи не установлен; проверьте раздел «Уровень»")
    data["confirmations"] = [
        {k: c.get(k) for k in ("kind", "scope", "recorded_at", "current")}
        for c in confirmations if c.get("current")
    ]
    data["reviews"] = [
        {k: r.get(k) for k in ("review_id", "kind", "status", "verdict", "unmarked",
                              "materials_current")}
        for r in data["reviews"] if r["unmarked"] or r["status"] == "unknown"
    ]
    if data["checks"].get("unknown_paid_outcomes") or any(
        r["status"] == "unknown" for r in data["reviews"]
    ):
        res.warn("есть проверки или обращения с неизвестным исходом; сначала вызовите "
                 "review_status по review_id")
    data["calculations_needing_status"] = [
        c for c in _calc_list(p.parent) if c["status"] in ("record_missing", "record_unreadable")
    ]
    if data["calculations_needing_status"]:
        res.warn("есть расчёты без читаемой записи; проверьте их через calculation_read")
    return data, cur


def _result_version_state(card, cur) -> dict:
    return {"content_sha256": cur["content_sha256"],
            "working_files_match": cur["actual_content_sha256"] == cur["content_sha256"],
            "accepted_current_version": bool(_accepted(card, cur["content_sha256"]))}


def _resume_result(res, card, cur):
    if not cur:
        res.data["result"] = None
        return
    result = _result_version_state(card, cur)
    result["placement_sha256"] = card.result.get("placement_sha256")
    result["acceptance_required"] = card.level == "L2" and not result["accepted_current_version"]
    if result["acceptance_required"]:
        res.warn("L2: для текущей версии комплекта требуется принятие владельца")
    if not result["working_files_match"]:
        res.warn("рабочие файлы комплекта изменились или отсутствуют; проверьте файлы "
                 "и размещения через task_status")
    res.data["result"] = result


def task_status(res, ctx, task_id):
    from .ledger import ingest_states, parse_log
    p, card = _load_card(ctx, task_id)
    d = p.parent
    state, cur = _task_state(res, ctx, task_id, p, card)
    entries = taskstatus.history(card)
    data = {**taskstatus.view(entries), "status_history": entries, "task_id": task_id,
            "card_sha256": card.sha256, "plan_sha256": card.plan_sha256,
            "level": card.level, **state, **taskarchive.summary(card)}
    if cur:
        files_state = []
        for f in cur["files"]:
            st = "matches" if f["actual_sha256"] == f["sha256"] else (
                "missing" if f["actual_sha256"] is None else "changed")
            files_state.append({"role": f["role"], "relative_name": f["relative_name"],
                                "state": st})
        pl = []
        for x in cur["placements"]:
            try:
                rp = ctx.vault.resolve_vault_rel(x["path"], [ctx.vault.raw])
                act = sha256_bytes(rp.read_bytes()) if rp.is_file() else None
            except OpError:
                act = None
            pl.append({**x, "state": "matches" if act == x["sha256"] else (
                "missing" if act is None else "changed")})
        data["result"] = {**_result_version_state(card, cur), "files": files_state,
                          "placements": pl,
                          "basis_references": len(cur["basis_references"])}
    else:
        data["result"] = None
    data["calculations"] = _calc_list(d)
    wf, more = _work_files(d)
    data["work_files"] = wf
    if more:
        res.warn("список рабочих файлов усечён до 200")
    # ingest, начатые с этой задачей
    try:
        lst = parse_log(ctx.log_path)
        data["ingests"] = [{"ingest_id": i.ingest_id, "finished": i.finished is not None,
                            "cancelled": i.cancelled is not None,
                            "continues": i.begin.get("continues")}
                           for i in ingest_states(lst).values()
                           if i.begin.get("task_id") == task_id]
    except Exception as e:  # noqa: BLE001 — статус показывает проблему, а не падает
        data["ingests"] = {"problem": f"log.md не разобран: {type(e).__name__}"}
    res.data.update(data)


# файлы задачи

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
    p = _task_path(ctx, task_id, relative_path, must_exist=True)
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
        rel = _norm_rel(relative_path)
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
    res.data.update({"task_id": task_id, "relative_path": _norm_rel(relative_path),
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
    why = _protected_rel(rel)
    if why:
        raise OpError("protected_object", why, rel)


def task_file_create(res, ctx, task_id, relative_path, content):
    check_new_text(content, "content")
    data = content.encode("utf-8")
    if len(data) > MAX_TASK_FILE:
        raise OpError("limit_exceeded", f"content: не более {MAX_TASK_FILE} байт")
    _tdir(ctx, task_id)
    p = _task_path(ctx, task_id, relative_path)
    _check_task_write(relative_path)
    res.plan("создание файла")
    with ctx.task_lock(task_id):
        sha = atomic_create(p, data)
        res.done("создание файла")
    res.data.update({"task_id": task_id, "relative_path": _norm_rel(relative_path),
                     "sha256": sha, "bytes": len(data)})


def task_file_replace(res, ctx, task_id, relative_path, expected_sha256, content):
    _sha_arg(expected_sha256, "expected_sha256")
    check_new_text(content, "content")
    data = content.encode("utf-8")
    if len(data) > MAX_TASK_FILE:
        raise OpError("limit_exceeded", f"content: не более {MAX_TASK_FILE} байт")
    p = _task_path(ctx, task_id, relative_path, must_exist=True)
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
        _, card = _load_card(ctx, task_id)
    rel = _norm_rel(relative_path)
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
    _sha_arg(expected_sha256, "expected_sha256")
    p = _task_path(ctx, task_id, relative_path, must_exist=True)
    _check_task_write(relative_path)
    rel = _norm_rel(relative_path)
    if os.name == "nt":
        # Windows принимает также короткие имена и другой регистр.
        p = p.resolve(strict=True)
        canonical = p.relative_to(_tdir(ctx, task_id)).as_posix()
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
        _, card = _load_card(ctx, task_id)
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


# расчёт

_PY_INFO: dict[str, dict] = {}


def _python_info(py: str) -> dict:
    if py in _PY_INFO:
        return _PY_INFO[py]
    info = {"executable": py}
    try:
        r = subprocess.run([py, "-I", "-c", "import sys,platform;print(sys.version);"
                            "print(platform.platform())"], capture_output=True, text=True,
                           timeout=30, stdin=subprocess.DEVNULL)
        lines = r.stdout.strip().split("\n")
        info["version"] = lines[0] if lines else None
        info["platform"] = lines[1] if len(lines) > 1 else None
    except (OSError, subprocess.SubprocessError) as e:
        info["problem"] = f"{type(e).__name__}"
    _PY_INFO[py] = info
    return info


def _calc_env(ctx) -> tuple[dict, list[str]]:
    env, removed = {}, []
    secret = set(ctx.secret_envs)
    for k, v in os.environ.items():
        if k in secret or SECRET_NAME_RE.search(k) or k.upper().startswith("PYTHON"):
            removed.append(k)
            continue
        env[k] = v
    return env, sorted(removed)


def _input_path(ctx, task_id: str, path: str) -> Path:
    v = ctx.vault
    return v.resolve_vault_rel(path, [v.raw, v.tasks / task_id, v.incoming], must_exist=True)


def _kill_tree(p: subprocess.Popen):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True,
                           timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        import signal
        try:
            os.killpg(p.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        p.kill()
    except OSError:
        pass


def _new_calc_dir(d: Path) -> Path:
    cd = d / CALC_DIR
    cd.mkdir(parents=True, exist_ok=True)
    nums = [int(x.name[2:]) for x in cd.iterdir() if CALC_ID_RE.match(x.name)]
    n = max(nums, default=0) + 1
    while True:
        p = cd / f"C-{n:03d}"
        try:
            p.mkdir()
            return p
        except FileExistsError:
            n += 1


def _safe_name(name: str, i: int) -> str:
    s = re.sub(r"[^\w.\-]", "_", name)[:80] or "input"
    return f"{i:02d}_{s}"


def _check_calc_plan(card: Card):
    if card.require_level() == "L2" and not any(card.plan_confirmed(c)
                                               for c in card.confirmations):
        raise OpError("confirmation_required", "L2: подтвердите план заново — требуется "
                      "подтверждение текущего хэша новой схемы с формулировкой владельца",
                      {"plan_sha256": card.plan_sha256, "plan_hash_schema": PLAN_HASH_SCHEMA})


@dataclass
class _CalcSpec:
    """Что исполнять: скрипт, входы (original_path, sha256, bytes), параметры, ожидаемые выходы."""
    script_bytes: bytes
    script_meta: dict
    in_items: list
    params: dict
    outs: list | None


@dataclass
class _CalcRun:
    """Запуск после записи копий: каталог записи, хэш плана, время начала и исход процесса."""
    rec_dir: Path
    plan_sha: str
    started: str
    status: str
    code: int | None


def _calc_spec_from_record(ctx, d: Path, from_record) -> _CalcSpec:
    """Повтор по сохранённой записи: печать записи и копий скрипта/входов должна совпасть."""
    if not isinstance(from_record, str) or not CALC_ID_RE.match(from_record):
        raise OpError("invalid_argument", "from_record: идентификатор C-NNN")
    src_dir = ctx.vault.resolve_in(d, f"{CALC_DIR}/{from_record}", must_exist=True)
    try:
        old = json.loads((src_dir / "record.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise OpError("not_found", "запись расчёта не читается", from_record) from None
    if old.get("sha256") != record_sha256(old):
        raise OpError("protected_object", "печать записи расчёта не совпадает", from_record)
    script_bytes = (src_dir / "script.py").read_bytes()
    if sha256_bytes(script_bytes) != old["script"]["sha256"]:
        raise OpError("protected_object", "копия скрипта в записи изменена", from_record)
    script_meta = {"original_path": old["script"]["original_path"],
                   "sha256": old["script"]["sha256"]}
    in_items = []
    for it in old.get("inputs") or []:
        b = (src_dir / "inputs" / it["local_name"]).read_bytes()
        if sha256_bytes(b) != it["sha256"]:
            raise OpError("protected_object", "копия входа в записи изменена",
                          it["original_path"])
        in_items.append((it["original_path"], it["sha256"], b))
    return _CalcSpec(script_bytes, script_meta, in_items, old.get("parameters") or {},
                     old.get("output_names_expected"))


def _calc_inputs(ctx, task_id, inputs) -> list:
    if not isinstance(inputs, list) or len(inputs) > MAX_INPUTS:
        raise OpError("invalid_argument", f"inputs: список до {MAX_INPUTS} "
                      "{path, expected_sha256}")
    in_items = []
    for i, it in enumerate(inputs):
        if not isinstance(it, dict) or set(it) != {"path", "expected_sha256"}:
            raise OpError("invalid_argument", f"inputs[{i}]: ровно path, expected_sha256")
        _sha_arg(it["expected_sha256"], f"inputs[{i}].expected_sha256")
        ip = _input_path(ctx, task_id, it["path"])
        if not ip.is_file():
            raise OpError("invalid_argument", f"inputs[{i}]: не файл")
        b = ip.read_bytes()
        sh = sha256_bytes(b)
        if sh != it["expected_sha256"]:
            raise OpError("version_conflict", f"inputs[{i}]: версия отличается",
                          {"path": it["path"], "sha256": sh})
        in_items.append((ctx.vault.rel(ip), sh, b))
    return in_items


def _check_output_names(outs):
    if outs is None:
        return
    if not isinstance(outs, list) or not all(isinstance(x, str) for x in outs) \
            or len(outs) > 50:
        raise OpError("invalid_argument", "output_names: список имён до 50")
    for x in outs:
        if "/" in x or "\\" in x or x in ("", ".", ".."):
            raise OpError("invalid_argument", "output_names: только имена файлов", x)


def _calc_spec_from_args(ctx, task_id, script_path, expected_script_sha256, inputs,
                         parameters, output_names) -> _CalcSpec:
    """Новый расчёт: скрипт из рабочих файлов задачи и входы с ожидаемыми хэшами."""
    if not isinstance(script_path, str):
        raise OpError("invalid_argument", "script_path или from_record обязателен")
    _sha_arg(expected_script_sha256, "expected_script_sha256")
    if not script_path.lower().endswith(".py"):
        raise OpError("unsupported_format", "исполняются только скрипты .py")
    sp = _task_path(ctx, task_id, script_path, must_exist=True)
    if _norm_rel(script_path).split("/")[0] == CALC_DIR:
        raise OpError("invalid_argument", "скрипт берётся из рабочих файлов задачи; для "
                      "повтора — from_record")
    script_bytes = sp.read_bytes()
    s_sha = sha256_bytes(script_bytes)
    if s_sha != expected_script_sha256:
        raise OpError("version_conflict", "скрипт изменился", {"sha256": s_sha})
    script_meta = {"original_path": ctx.vault.rel(sp), "sha256": s_sha}
    in_items = _calc_inputs(ctx, task_id, inputs)
    if not isinstance(parameters, dict):
        raise OpError("invalid_argument", "parameters: JSON-объект")
    if len(canonical_json(parameters).encode("utf-8")) > MAX_PARAMS:
        raise OpError("limit_exceeded", f"parameters: не более {MAX_PARAMS} байт")
    _check_output_names(output_names)
    return _CalcSpec(script_bytes, script_meta, in_items, parameters, output_names)


def _calc_input_meta(in_items) -> list[dict]:
    return [{"original_path": orig, "sha256": sh, "local_name": _safe_name(Path(orig).name, i),
             "bytes": len(b)}
            for i, (orig, sh, b) in enumerate(in_items, 1)]


def _prepare_calc_work(work: Path, spec: _CalcSpec, in_meta):
    """Временный каталог исполнения: скрипт, входы, манифест входов и параметры."""
    (work / "inputs").mkdir()
    (work / "out").mkdir()
    (work / "script.py").write_bytes(spec.script_bytes)
    for m, (_, _, b) in zip(in_meta, spec.in_items):
        (work / "inputs" / m["local_name"]).write_bytes(b)
    manifest = [{"index": i, "original_path": m["original_path"], "sha256": m["sha256"],
                 "local_path": str(work / "inputs" / m["local_name"])}
                for i, m in enumerate(in_meta, 1)]
    (work / "inputs.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    (work / "params.json").write_text(json.dumps(spec.params, ensure_ascii=False, indent=1),
                                      encoding="utf-8")


def _check_calc_card(ctx, task_id, card_sha256):
    _, current = _load_card(ctx, task_id)
    _check_expected_card(current, card_sha256)
    _check_calc_plan(current)
    return current


def _start_calc(res, ctx, task_id, d, card_sha256, spec, in_meta, cmd, work, env, fo, fe):
    """Под task-lock: сверка карточки, копии в calc_records и запуск процесса."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    with ctx.task_lock(task_id):
        plan_sha = _check_calc_card(ctx, task_id, card_sha256).plan_sha256
        rec_dir = _new_calc_dir(d)
        res.data["calculation_id"] = rec_dir.name
        (rec_dir / "inputs").mkdir()
        atomic_create(rec_dir / "script.py", spec.script_bytes)
        for m, (_, _, b) in zip(in_meta, spec.in_items):
            atomic_create(rec_dir / "inputs" / m["local_name"], b)
        # Внешний редактор может не соблюдать task-lock: сверяем и после копирования.
        try:
            _check_calc_card(ctx, task_id, card_sha256)
        except OpError:
            shutil.rmtree(rec_dir)
            res.data.pop("calculation_id", None)
            raise
        res.done("копии скрипта и входов")
        started = utc_now_iso()
        proc = subprocess.Popen(cmd, cwd=str(work), env=env, stdin=subprocess.DEVNULL,
                                stdout=fo, stderr=fe, creationflags=flags,
                                start_new_session=os.name != "nt")
    return rec_dir, plan_sha, started, proc


def _wait_calc(proc, timeout) -> tuple[str, int | None]:
    try:
        code = proc.wait(timeout=timeout)
        return ("succeeded" if code == 0 else "failed"), code
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        return "timeout", proc.returncode


def _run_calc(res, ctx, task_id, d, card_sha256, py, spec, in_meta, work, env,
              timeout) -> _CalcRun:
    with open(work / "stdout.txt", "wb") as fo, open(work / "stderr.txt", "wb") as fe:
        rec_dir, plan_sha, started, proc = _start_calc(
            res, ctx, task_id, d, card_sha256, spec, in_meta,
            [py, *PY_FLAGS, str(work / "script.py")], work, env, fo, fe)
        status, code = _wait_calc(proc, timeout)
    return _CalcRun(rec_dir, plan_sha, started, status, code)


def _store_calc_streams(work: Path, rec_dir: Path, limit: int) -> dict:
    cid = rec_dir.name
    streams = {}
    for name in ("stdout", "stderr"):
        b = (work / f"{name}.txt").read_bytes()
        atomic_create(rec_dir / f"{name}.txt", b[:limit])
        streams[name] = {"stored": f"{CALC_DIR}/{cid}/{name}.txt", "bytes": len(b),
                         "truncated": len(b) > limit}
    return streams


def _store_calc_outputs(res, work: Path, rec_dir: Path, limit: int) -> list[dict] | None:
    """Копии выходных файлов; None — суммарный размер больше лимита, ничего не сохранено."""
    cid = rec_dir.name
    produced = sorted(x for x in (work / "out").rglob("*") if x.is_file())
    total = sum(x.stat().st_size for x in produced)
    if total > limit:
        res.warn(f"выходные файлы ({total} байт) больше лимита {limit}; не сохранены")
        return None
    (rec_dir / "outputs").mkdir()
    out_meta = []
    for x in produced:
        rel = x.relative_to(work / "out").as_posix()
        b = x.read_bytes()
        tgt = rec_dir / "outputs" / rel
        tgt.parent.mkdir(parents=True, exist_ok=True)
        atomic_create(tgt, b)
        out_meta.append({"name": rel, "sha256": sha256_bytes(b), "bytes": len(b),
                         "stored": f"{CALC_DIR}/{cid}/outputs/{rel}"})
    return out_meta


def _calc_record(task_id, from_record, py, spec, in_meta, run: _CalcRun, status, duration,
                 streams, out_meta, missing, removed, timeout, limit) -> dict:
    cid = run.rec_dir.name
    return {
        "calculation_id": cid, "task_id": task_id, "started_at": run.started,
        "finished_at": utc_now_iso(), "duration_seconds": duration,
        "from_record": from_record, "plan_sha256": run.plan_sha,
        "script": {**spec.script_meta, "stored": f"{CALC_DIR}/{cid}/script.py"},
        "inputs": [{**m, "stored": f"{CALC_DIR}/{cid}/inputs/{m['local_name']}"}
                   for m in in_meta],
        "parameters": spec.params, "output_names_expected": spec.outs,
        "outputs": out_meta, "missing_outputs": missing,
        "status": status, "exit_code": run.code, "streams": streams,
        "environment": {**_python_info(py), "flags": list(PY_FLAGS),
                        "removed_env_names": removed,
                        "interface": ["AGENT_CALC_INPUTS", "AGENT_CALC_PARAMS",
                                      "AGENT_CALC_OUT"],
                        "isolation": CALC_NOTE},
        "limits": {"timeout_seconds": timeout, "output_limit_bytes": limit},
    }


def calculation_run(res, ctx, task_id, script_path=None, expected_script_sha256=None,
                    inputs=None, parameters=None, output_names=None, from_record=None):
    calc = ctx.calc or {}
    if not calc.get("python"):
        raise OpError("dependency_unavailable", "services.project.calculation не настроен")
    py = calc["python"]
    if not Path(py).is_file():
        raise OpError("dependency_unavailable", "интерпретатор расчёта не найден", py)
    d = _tdir(ctx, task_id)
    if from_record is not None:
        if any(x is not None for x in (script_path, expected_script_sha256, inputs,
                                       parameters, output_names)):
            raise OpError("invalid_argument", "from_record несовместим с script_path, "
                          "expected_script_sha256, inputs, parameters и output_names")
        spec = _calc_spec_from_record(ctx, d, from_record)
    else:
        spec = _calc_spec_from_args(ctx, task_id, script_path, expected_script_sha256, inputs,
                                    parameters, output_names)
    timeout = float(calc.get("timeout_seconds", 300))
    limit = int(calc.get("output_limit_bytes", 1024 * 1024))
    res.plan("копии скрипта и входов", "исполнение", "запись calc_record")
    with ctx.task_lock(task_id):
        _, card = _load_card(ctx, task_id)
        _check_calc_plan(card)
    in_meta = _calc_input_meta(spec.in_items)
    work = Path(tempfile.mkdtemp(prefix="product-agent-calc-"))
    t0 = time.monotonic()
    try:
        _prepare_calc_work(work, spec, in_meta)
        env, removed = _calc_env(ctx)
        env.update({"AGENT_CALC_INPUTS": str(work / "inputs.json"),
                    "AGENT_CALC_PARAMS": str(work / "params.json"),
                    "AGENT_CALC_OUT": str(work / "out")})
        run = _run_calc(res, ctx, task_id, d, card.sha256, py, spec, in_meta, work, env, timeout)
        res.done("исполнение")
        duration = round(time.monotonic() - t0, 3)
        status = run.status
        streams = _store_calc_streams(work, run.rec_dir, limit)
        out_meta = _store_calc_outputs(res, work, run.rec_dir, limit)
        if out_meta is None:
            out_meta = []
            if status == "succeeded":
                status = "output_limit_exceeded"
        missing = [x for x in (spec.outs or []) if x not in {m["name"] for m in out_meta}]
        if missing and status == "succeeded":
            status = "output_missing"
        record = _calc_record(task_id, from_record, py, spec, in_meta, run, status, duration,
                              streams, out_meta, missing, removed, timeout, limit)
        sealed = seal(record)
        atomic_create(run.rec_dir / "record.json",
                      json.dumps(sealed, ensure_ascii=False, indent=1).encode("utf-8"))
        res.done("запись calc_record")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    rec_dir = run.rec_dir
    res.data.update({"task_id": task_id, "status": status, "exit_code": run.code,
                     "record_path": ctx.vault.rel(rec_dir / "record.json"),
                     "record_sha256": sealed["sha256"], "outputs": out_meta,
                     "missing_outputs": missing, "duration_seconds": duration,
                     "stderr_head": (rec_dir / "stderr.txt").read_bytes()[:2000]
                     .decode("utf-8", "replace")})
    if status != "succeeded":
        res.warn(f"расчёт не успешен (status {status}); результат не объявляется успешным")
    res.warn(CALC_NOTE)


def calculation_read(res, ctx, task_id, calculation_id):
    if not isinstance(calculation_id, str) or not CALC_ID_RE.match(calculation_id):
        raise OpError("invalid_argument", "calculation_id: C-NNN")
    d = _tdir(ctx, task_id)
    rd = ctx.vault.resolve_in(d, f"{CALC_DIR}/{calculation_id}", must_exist=True)
    rp = rd / "record.json"
    if not rp.is_file():
        raise OpError("not_found", "запись расчёта не завершена: исход запуска неизвестен",
                      calculation_id)
    try:
        rec = json.loads(rp.read_text(encoding="utf-8"))
    except ValueError:
        raise OpError("operation_incomplete", "record.json не разбирается") from None
    checks = {"seal_ok": rec.get("sha256") == record_sha256(rec)}
    sp = rd / "script.py"
    checks["script_copy_ok"] = sp.is_file() and \
        sha256_bytes(sp.read_bytes()) == (rec.get("script") or {}).get("sha256")
    bad = []
    for o in rec.get("outputs") or []:
        op = rd / "outputs" / o["name"]
        if not op.is_file() or sha256_bytes(op.read_bytes()) != o["sha256"]:
            bad.append(o["name"])
    checks["outputs_changed_or_missing"] = bad
    heads = {}
    for name in ("stdout", "stderr"):
        p = rd / f"{name}.txt"
        if p.is_file():
            heads[name] = p.read_bytes()[:8000].decode("utf-8", "replace")
    res.data.update({"task_id": task_id, "record": rec, "checks": checks,
                     "stream_heads": heads, "record_sha256_file": sha256_bytes(rp.read_bytes())})
    if not checks["seal_ok"] or not checks["script_copy_ok"] or bad:
        res.warn("запись расчёта или её копии не совпадают с печатью")


# результат

def _result_file(ctx, task_id: str, rel, what: str) -> tuple[str, str]:
    if not isinstance(rel, str):
        raise OpError("invalid_argument", f"{what}: ожидалось имя файла задачи")
    p = _task_path(ctx, task_id, rel, must_exist=True)
    if not p.is_file():
        raise OpError("invalid_argument", f"{what}: не файл", rel)
    n = _norm_rel(rel)
    if n in (CARD_NAME, HANDOFF_NAME):
        raise OpError("invalid_argument", f"{what}: карточка и handoff не входят в комплект")
    return n, sha256_bytes(p.read_bytes())


def _check_web_page_ref(ctx, r: dict, i: int, pages) -> None:
    """Основание kind=web на загруженную страницу: страница цела, хэш исходника совпадает,
    страница загружена для ref=record_id#n, record_sha256 — текущая версия записи."""
    from .webpages import reference_problem
    what = f"basis_references[{i}]"
    problem = reference_problem(pages, r["ref"], r.get("page_id"), r.get("page_sha256"))
    if problem:
        raise OpError(problem[0], f"{what}: {problem[1]}", r.get("page_id"))
    sha = r.get("record_sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise OpError("invalid_argument", f"{what}: для страницы нужен record_sha256 записи "
                      "(web_record_read)")
    try:
        from mcp_web_search.web_record_store import RecordStore
        rec = RecordStore(ctx.vault.root, read_only=True).read(r["ref"].split("#")[0])
    except Exception as exc:
        raise OpError("invalid_content", f"{what}: веб-запись недоступна "
                      f"({type(exc).__name__})", r["ref"]) from None
    if not rec.get("integrity_ok"):
        raise OpError("invalid_content", f"{what}: целостность веб-записи не подтверждена",
                      r["ref"])
    if rec.get("sha256") != sha:
        raise OpError("version_conflict", f"{what}: record_sha256 не совпадает с записью",
                      {"record_sha256": rec.get("sha256")})


def _check_refs(ctx, task_id: str, d: Path, refs) -> tuple[list, list[str]]:
    if refs is None:
        return [], []
    if not isinstance(refs, list) or len(refs) > MAX_REFS:
        raise OpError("invalid_argument", f"basis_references: список до {MAX_REFS}")
    from .webpages import PageSet
    out, warns = [], []
    pages = PageSet(ctx.vault.root)
    wiki_receipts = {}
    for i, r in enumerate(refs):
        if not isinstance(r, dict) or "kind" not in r or "ref" not in r:
            raise OpError("invalid_argument", f"basis_references[{i}]: {{kind, ref, ...}}")
        if r["kind"] not in REF_KINDS:
            raise OpError("invalid_argument", f"basis_references[{i}].kind: {REF_KINDS}")
        if not isinstance(r["ref"], str) or not r["ref"].strip() or len(r["ref"]) > 500:
            raise OpError("invalid_argument", f"basis_references[{i}].ref: строка до 500")
        item = dict(r)
        if r["kind"] == "wiki":
            # Квитанцию при повторной регистрации формирует сервер.
            item.pop("approval_check", None)
        if len(canonical_json(item)) > 4000:
            raise OpError("limit_exceeded", f"basis_references[{i}]: слишком велик")
        if r["kind"] != "web" and ("page_id" in r or "page_sha256" in r):
            raise OpError("invalid_argument",
                          f"basis_references[{i}]: page_id/page_sha256 только для kind=web")
        if r["kind"] == "calc":
            if not CALC_ID_RE.match(r["ref"]):
                raise OpError("invalid_argument", f"basis_references[{i}]: calc ref C-NNN")
            rp = d / CALC_DIR / r["ref"] / "record.json"
            if not rp.is_file():
                raise OpError("not_found", "запись расчёта не найдена", r["ref"])
            try:
                rec = json.loads(rp.read_text(encoding="utf-8"))
            except ValueError:
                raise OpError("operation_incomplete", "запись расчёта не разбирается",
                              r["ref"]) from None
            item["record_sha256"] = rec.get("sha256")
            if rec.get("status") != "succeeded":
                warns.append(f"{r['ref']}: расчёт со статусом {rec.get('status')}")
        elif r["kind"] in ("source", "wiki"):
            try:
                if r["kind"] == "wiki":
                    sp = ctx.page_path(ctx.page_name(r["ref"]), must_exist=True)
                else:
                    sp = ctx.vault.resolve_vault_rel(r["ref"], [ctx.vault.raw], must_exist=True)
                if not sp.is_file():
                    raise OpError("invalid_argument", "основание: не файл")
                if r["kind"] == "wiki":
                    if sp not in wiki_receipts:
                        data = sp.read_bytes()
                        receipt = page_receipt(ctx, sp.name, sha256_bytes(data), data)
                        wiki_receipts[sp] = receipt
                        warns.extend(f"{sp.name}: {msg}" for msg in receipt["problems"])
                    item["approval_check"] = wiki_receipts[sp]
                    actual = wiki_receipts[sp]["page_sha256"]
                else:
                    actual = sha256_bytes(sp.read_bytes())
                if "sha256" in r:
                    _sha_arg(r["sha256"], f"basis_references[{i}].sha256")
                    if r["sha256"] != actual:
                        raise OpError("version_conflict", "версия основания изменилась",
                                      {"sha256": actual})
                item["sha256"] = actual
            except OpError as e:
                raise OpError(e.code, f"basis_references[{i}]: {e.message}", r["ref"]) from None
        elif r["kind"] == "task_file":
            n, sh = _result_file(ctx, task_id, r["ref"], f"basis_references[{i}]")
            item.update({"ref": n, "sha256": sh})
        elif r["kind"] == "web" and ("page_id" in r or "page_sha256" in r):
            _check_web_page_ref(ctx, r, i, pages)
        out.append(item)
    return out, warns


def _check_result_names(files):
    names = [f["relative_name"].lower() for f in files]
    if len(set(names)) != len(names):
        raise OpError("invalid_argument", "файл указан в комплекте дважды")


def _write_result_locked(res, ctx, task_id, p, card, files, refs, warns):
    """Обе операции сверяют байты и записывают весь комплект под блокировкой задачи."""
    for f in files:
        path = _task_path(ctx, task_id, f["relative_name"])
        data = path.read_bytes() if path.is_file() else None
        if data is None or sha256_bytes(data) != f["sha256"]:
            raise OpError("version_conflict", "файл комплекта изменился или отсутствует",
                          f["relative_name"])
        if f["role"] == "primary":
            try:
                primary = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                primary = None
            binary_format = path.suffix.lower() in (".pdf", ".docx", ".xlsx", ".pptx", ".epub", ".bin")
            if primary is None or binary_format or re.search(r"[\x00-\x08\x0e-\x1f]", primary):
                warns.append("Объём не посчитан: двоичный основной файл")
            elif len(primary) > 15000:
                count = f"{len(primary):,}".replace(",", " ")
                warns.append(f"В основном файле {count} знаков с пробелами. Мера — 15 000 "
                             "без расчётных таблиц. Если в файле есть такие таблицы, "
                             "проверьте объём остального текста.")
    csha = content_sha256(files)
    old = card.result
    placements = old.get("placements") or [] if old.get("content_sha256") == csha else []
    val = {"files": files, "content_sha256": csha, "basis_references": refs,
           "recorded_at": utc_now_iso(), "placements": placements}
    if placements:
        val["placement_sha256"] = old.get("placement_sha256")
    sha = _write_card(p, card.with_server(SEC_RESULT, val))
    res.done("запись состава результата")
    res.data.update({"task_id": task_id, "content_sha256": csha, "files": files,
                     "card_sha256": sha, "basis_references": len(refs)})
    for w in warns:
        res.warn(w)
    if old.get("content_sha256") and old["content_sha256"] != csha:
        res.warn("версия комплекта изменилась: прежнее принятие её не подтверждает")


def result_update(res, ctx, task_id, expected_card_sha256, primary_file, attachments=None,
                  basis_references=None):
    if not isinstance(basis_references, list):
        raise OpError("invalid_argument", "basis_references: явный список, допустим []")
    if not isinstance(attachments, list) or len(attachments) > MAX_ATTACHMENTS:
        raise OpError("invalid_argument", f"attachments: список до {MAX_ATTACHMENTS} имён")
    d = _tdir(ctx, task_id)
    files = []
    pn, ps = _result_file(ctx, task_id, primary_file, "primary_file")
    files.append({"role": "primary", "relative_name": pn, "sha256": ps})
    for i, a in enumerate(attachments):
        an, ash = _result_file(ctx, task_id, a, f"attachments[{i}]")
        files.append({"role": "attachment", "relative_name": an, "sha256": ash})
    _check_result_names(files)
    res.plan("запись состава результата")
    with ctx.task_lock(task_id):
        p, card = _load_card(ctx, task_id)
        _check_expected_card(card, expected_card_sha256)
        refs, warns = _check_refs(ctx, task_id, d, basis_references)
        _write_result_locked(res, ctx, task_id, p, card, files, refs, warns)


def result_add_attachment(res, ctx, task_id, expected_card_sha256, attachment):
    check_task_id(task_id)
    res.plan("запись состава результата")
    with ctx.task_lock(task_id):
        p, card = _load_card(ctx, task_id)
        _check_expected_card(card, expected_card_sha256)
        old = card.result
        files = old.get("files")
        if not files:
            raise OpError("not_found", "сначала зарегистрируйте комплект через result_update", task_id)
        roles = [f["role"] for f in files]
        if roles.count("primary") != 1 or roles.count("attachment") != len(files) - 1:
            raise OpError("invalid_content", "ошибка ролей в зарегистрированном комплекте")
        if content_sha256(files) != old.get("content_sha256"):
            raise OpError("version_conflict", "состав не совпадает с версией комплекта", task_id)
        if roles.count("attachment") >= MAX_ATTACHMENTS:
            raise OpError("invalid_argument", f"attachments: список до {MAX_ATTACHMENTS} имён")
        name, sha = _result_file(ctx, task_id, attachment, "attachment")
        files = [*files, {"role": "attachment", "relative_name": name, "sha256": sha}]
        _check_result_names(files)
        if any(f["relative_name"].lower() in (CARD_NAME, HANDOFF_NAME) for f in files):
            raise OpError("invalid_argument", "карточка и handoff не входят в комплект")
        refs = old.get("basis_references", [])
        if not isinstance(refs, list):
            raise OpError("invalid_content", "basis_references: в карточке ожидался список")
        checked, warns = _check_refs(ctx, task_id, p.parent, refs)
        for saved, current in zip(refs, checked):
            # В старой карточке некоторые реквизиты могут отсутствовать.
            if any(current[key] != value for key, value in saved.items()):
                raise OpError("version_conflict", "версия основания изменилась", saved["ref"])
        _write_result_locked(res, ctx, task_id, p, card, files, refs, warns)


def _verified_set(ctx, task_id, card, expected):
    _sha_arg(expected, "expected_content_sha256")
    cur = current_result(ctx.vault.root, task_id, card)
    if cur["content_sha256"] != expected:
        raise OpError("version_conflict", "в карточке другая версия комплекта",
                      {"content_sha256": cur["content_sha256"]})
    return cur


def result_accept(res, ctx, task_id, expected_content_sha256, scope, owner_statement):
    scope = _text_arg(scope, "scope", 500)
    stmt = _text_arg(owner_statement, "owner_statement", MAX_STATEMENT)
    res.plan("запись принятия")
    with ctx.task_lock(task_id):
        p, card = _load_card(ctx, task_id)
        cur = _verified_set(ctx, task_id, card, expected_content_sha256)
        if cur["actual_content_sha256"] != cur["content_sha256"]:
            raise OpError("version_conflict", "рабочие файлы комплекта изменились после "
                          "result_update", [f["relative_name"] for f in cur["files"]
                                            if f["actual_sha256"] != f["sha256"]])
        rec = {"kind": "result", "scope": scope, "content_sha256": cur["content_sha256"],
               "level": card.level, "owner_statement": stmt, "recorded_at": utc_now_iso()}
        lst = list(card.confirmations) + [rec]
        sha = _write_card(p, card.with_server(SEC_CONFIRM, lst))
        res.done("запись принятия")
    res.data.update({"task_id": task_id, "acceptance": rec, "card_sha256": sha,
                     "note": STATEMENT_NOTE})
    if card.level != "L2":
        res.warn(f"уровень карточки {card.level}: обязательное принятие требуется только L2")


def _publish_target(res, ctx, task_id, i, ds, by_name, seen_f, seen_t) -> dict:
    """Проверка одного назначения публикации: файл комплекта, цель в raw и её версия."""
    if not isinstance(ds, dict) or not {"result_file", "raw_path"} <= set(ds) or \
            set(ds) - {"result_file", "raw_path", "expected_target_sha256"}:
        raise OpError("invalid_argument", f"destinations[{i}]: result_file, raw_path, "
                      "expected_target_sha256?")
    rf = _norm_rel(str(ds["result_file"]))
    f = by_name.get(rf)
    if f is None:
        raise OpError("invalid_argument", f"destinations[{i}]: файл не входит в "
                      "комплект", rf)
    if rf in seen_f:
        raise OpError("invalid_argument", "файл комплекта указан дважды", rf)
    seen_f.add(rf)
    if f["actual_sha256"] != f["sha256"]:
        # рабочая копия могла быть удалена после прежней сверенной публикации
        raise OpError("version_conflict", "рабочая копия отсутствует или изменилась", rf)
    src = _task_path(ctx, task_id, rf)
    tp = ctx.vault.resolve_vault_rel(ds["raw_path"], [ctx.vault.raw])
    rel_t = ctx.vault.rel(tp)
    if rel_t.lower() in seen_t:
        raise OpError("invalid_argument", "одна цель для двух файлов", rel_t)
    seen_t.add(rel_t.lower())
    exp = ds.get("expected_target_sha256")
    if tp.exists():
        if not tp.is_file():
            raise OpError("invalid_argument", "цель не файл", rel_t)
        act = sha256_bytes(tp.read_bytes())
        if exp is None:
            raise OpError("already_exists", "цель существует; замена требует "
                          "expected_target_sha256 и согласования", {"path": rel_t,
                                                                    "sha256": act})
        _sha_arg(exp, f"destinations[{i}].expected_target_sha256")
        if act != exp:
            raise OpError("version_conflict", "цель другой версии",
                          {"path": rel_t, "sha256": act})
        action = "replace"
    else:
        if exp is not None:
            raise OpError("not_found", "цель отсутствует, а expected_target_sha256 "
                          "задан", rel_t)
        action = "create"
    if fmt_of(tp) is None:
        res.warn(f"{rel_t}: формат не поддерживается ingest")
    return {"role": f["role"], "result_file": rf, "src": src, "target": tp,
            "path": rel_t, "sha256": f["sha256"], "action": action}


def _publish_plan(res, ctx, task_id, destinations, cur) -> list[dict]:
    """План публикации всего комплекта; неполный список назначений отклоняется."""
    by_name = {f["relative_name"]: f for f in cur["files"]}
    seen_t, seen_f = set(), set()
    plan = [_publish_target(res, ctx, task_id, i, ds, by_name, seen_f, seen_t)
            for i, ds in enumerate(destinations)]
    missing = [n for n in by_name if n not in seen_f]
    if missing:
        raise OpError("invalid_argument", "публикуется весь комплект; не указаны файлы",
                      missing)
    return plan


def _publish_files(res, plan) -> list[dict]:
    """Запись файлов по плану с проверкой хэша; останавливается на первой неудаче."""
    receipts = []
    for x in plan:
        step = f"публикация {x['path']}"
        try:
            data = x["src"].read_bytes()
            if sha256_bytes(data) != x["sha256"]:
                raise OpError("version_conflict", "рабочая копия изменилась", x["result_file"])
            if x["action"] == "create":
                atomic_create(x["target"], data)
            else:
                atomic_replace(x["target"], data)
            ok = sha256_bytes(x["target"].read_bytes()) == x["sha256"]
        except OpError as e:
            receipts.append({"result_file": x["result_file"], "path": x["path"],
                             "status": "failed", "error": e.as_dict()})
            break
        except OSError as e:
            receipts.append({"result_file": x["result_file"], "path": x["path"],
                             "status": "unknown", "error": f"{type(e).__name__}"})
            break
        receipts.append({"result_file": x["result_file"], "path": x["path"],
                         "role": x["role"], "sha256": x["sha256"], "action": x["action"],
                         "status": "verified" if ok else "mismatch"})
        if not ok:
            break
        res.done(step)
    return receipts


def _record_placements(res, p, card, done, complete) -> dict:
    """Размещения сверенных файлов в карточке; печать размещения — только у полного комплекта."""
    val = dict(card.result)
    if not done:
        return val
    placements = [{"role": r["role"], "path": r["path"], "sha256": r["sha256"]} for r in done]
    old_pl = {x["path"]: x for x in (val.get("placements") or [])}
    for x in placements:
        old_pl[x["path"]] = x
    val["placements"] = sorted(old_pl.values(), key=lambda q: q["path"])
    if complete:
        val["placement_sha256"] = placement_sha256(placements)
    val["published_at"] = utc_now_iso()
    _write_card(p, card.with_server(SEC_RESULT, val))
    res.done("запись размещения в карточке")
    return val


def _protected_inputs(res, ctx, p, plan, cur) -> set:
    """Файлы, которые нельзя удалять: входы и скрипты calc_records и основания комплекта."""
    protected = set()
    for rp in (p.parent / CALC_DIR).glob("*/record.json"):
        try:
            rec = json.loads(rp.read_text(encoding="utf-8"))
            if rec.get("sha256") != record_sha256(rec):
                raise ValueError("неверная печать calc_record")
            protected.update(it["original_path"] for it in rec.get("inputs", []))
            protected.add(rec["script"]["original_path"])
        except (OSError, ValueError, KeyError, TypeError):
            protected.update(ctx.vault.rel(x["src"]) for x in plan)
            res.warn("calc_record не сверён: удаление рабочих копий не выполняется")
    protected.update(r["ref"] for r in cur["basis_references"] if r.get("kind") == "task_file")
    return protected


def _remove_working_copies(res, ctx, p, plan, cur) -> tuple[list, list]:
    protected = _protected_inputs(res, ctx, p, plan, cur)
    removed, kept = [], []
    all_verified = all(sha256_bytes(x["target"].read_bytes()) == x["sha256"] for x in plan)
    for x in plan:
        if not all_verified or _norm_rel(x["result_file"]).split("/")[0] == CALC_DIR or \
                x["src"].suffix.lower() in (".py", ".r", ".sql") or \
                ctx.vault.rel(x["src"]) in protected or x["result_file"] in protected:
            kept.append(x["result_file"])
            continue
        if sha256_bytes(x["src"].read_bytes()) == x["sha256"] and \
                sha256_bytes(x["target"].read_bytes()) == x["sha256"]:
            x["src"].unlink()
            removed.append(x["result_file"])
        else:
            kept.append(x["result_file"])
    return removed, kept


def result_publish(res, ctx, task_id, expected_content_sha256, destinations,
                   remove_working_copies=False):
    if not isinstance(remove_working_copies, bool):
        raise OpError("invalid_argument", "remove_working_copies: true/false")
    if not isinstance(destinations, list) or not destinations:
        raise OpError("invalid_argument", "destinations: непустой список {result_file, "
                      "raw_path, expected_target_sha256?}")
    with ctx.task_lock(task_id):
        p, card = _load_card(ctx, task_id)
        cur = _verified_set(ctx, task_id, card, expected_content_sha256)
        lvl = card.require_level()
        if lvl == "L0":
            res.warn("L0 автоматически не архивируется; публикация выполняется только по "
                     "явной команде владельца")
        if lvl == "L2" and not _accepted(card, cur["content_sha256"]):
            raise OpError("confirmation_required", "нужен result_accept владельца для этой "
                          "версии комплекта",
                          {"content_sha256": cur["content_sha256"]})
        plan = _publish_plan(res, ctx, task_id, destinations, cur)
        res.plan(*[f"публикация {x['path']}" for x in plan], "запись размещения в карточке")
        receipts = _publish_files(res, plan)
        done = [r for r in receipts if r["status"] == "verified"]
        complete = len(done) == len(plan)
        transfer_error = None
        if done:
            from .split import basis, references, promote
            ids = basis(cur["basis_references"])
            try:
                for item in plan[:len(done)]:
                    ids.update(references(item["target"]))
                promote(ctx.vault.root, ids)
            except Exception as exc:
                transfer_error = OpError("operation_incomplete",
                    "Не удалось передать веб-основания: " + type(exc).__name__,
                    {"record_ids": sorted(ids), "files": [item["path"] for item in done]})
                res.warn(transfer_error.message + " " + ", ".join(sorted(ids)))
                complete = False
        val = _record_placements(res, p, card, done, complete)
        removed, kept = [], []
        if remove_working_copies and complete:
            removed, kept = _remove_working_copies(res, ctx, p, plan, cur)
        elif remove_working_copies:
            res.warn("публикация неполная: рабочие копии не удалялись")
    res.data.update({"task_id": task_id, "content_sha256": cur["content_sha256"],
                     "receipts": receipts, "complete": complete,
                     "working_copies_removed": removed, "working_copies_kept": kept or
                     [x["result_file"] for x in plan if x["result_file"] not in removed]})
    if transfer_error:
        return res.fail(transfer_error, outcome="partial")
    if complete:
        res.data["placement_sha256"] = val["placement_sha256"]
        primary = next(r["path"] for r in done if r["role"] == "primary")
        res.data["ingest_pending"] = {"sources": [{"path": r["path"], "expected_sha256":
                                                   r["sha256"]} for r in done],
                                      "task_id": task_id, "primary_path": primary,
                                      "note": "ingest не начат; следующий шаг — ingest_begin"}
        return res.finish()
    res.warn("комплект опубликован не полностью: ingest неполного комплекта не начинается")
    bad = receipts[-1] if receipts else None
    err = OpError("operation_incomplete", "публикация прервана", bad)
    return res.fail(err, outcome="partial" if done else (
        "unknown" if bad and bad["status"] == "unknown" else "not_applied"))


def result_export(res, ctx, task_id, expected_content_sha256):
    """Сверка комплекта и чтение байтов для транспорта; ничего не пишет."""
    _, card = _load_card(ctx, task_id)
    cur = _verified_set(ctx, task_id, card, expected_content_sha256)
    if cur["actual_content_sha256"] != cur["content_sha256"]:
        raise OpError("version_conflict", "рабочие файлы комплекта отсутствуют или изменились",
                      [f["relative_name"] for f in cur["files"]
                       if f["actual_sha256"] != f["sha256"]])
    total = 0
    items = []
    for f in cur["files"]:
        b = _task_path(ctx, task_id, f["relative_name"]).read_bytes()
        total += len(b)
        if total > MAX_EXPORT:
            raise OpError("limit_exceeded", f"комплект больше {MAX_EXPORT} байт")
        mime = mimetypes.guess_type(f["relative_name"])[0] or "application/octet-stream"
        items.append({"role": f["role"], "relative_name": f["relative_name"],
                      "sha256": f["sha256"], "bytes": len(b), "mime_type": mime, "_data": b})
    if card.level == "L2" and not _accepted(card, cur["content_sha256"]):
        res.warn("L2: комплект этой версии владельцем не принят")
    res.data.update({"task_id": task_id, "content_sha256": cur["content_sha256"],
                     "files": items,
                     "note": "файлы подготовлены для передачи; доставка пользователю этим не "
                             "подтверждается; raw и ingest не менялись"})


# handoff

def handoff_read(res, ctx, task_id):
    d = _tdir(ctx, task_id)
    p = d / HANDOFF_NAME
    if not p.is_file():
        raise OpError("not_found", "handoff отсутствует", task_id)
    _, card = _load_card(ctx, task_id)
    try:
        cur = current_result(ctx.vault.root, task_id, card)
    except OpError:
        cur = None
    data = p.read_bytes()
    text = _decode(data, "handoff")
    info = _handoff_info(d, card, cur)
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
    _, body = _handoff_body(_decode(saved, "handoff"), task_id)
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
        section = _text_arg(section, "section", MAX_HANDOFF, single_line=True)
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
        p, card = _load_card(ctx, task_id)
        _check_expected_card(card, expected_card_sha256)
        try:
            cur = current_result(ctx.vault.root, task_id, card)
        except OpError:
            cur = None
        csha = cur["content_sha256"] if cur else None
        if expected_result_sha256 is not None:
            _sha_arg(expected_result_sha256, "expected_result_sha256")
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
            _sha_arg(expected_handoff_sha256, "expected_handoff_sha256")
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
               "calculations": [c["calculation_id"] for c in _calc_list(p.parent)],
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


# регистрация

def register(m, ctx, tool, RO, WR):  # noqa: N803
    from mcp.types import EmbeddedResource, TextContent  # noqa: F401
    EXEC = dict(WR, openWorldHint=True)
    PUB = dict(WR, destructiveHint=True)

    @tool("task_list", "Список задач, по умолчанию открытых. Один из фильтров: statuses "
          "(список названий: В работе, Ожидание, Отложена, Готова к передаче, Завершена, Отменена), all_statuses "
          "(включая без статуса), without_status (только без статуса). title — все слова "
          "в названии без учёта регистра, due_only — наступила дата возврата. counts и "
          "without_status_count по всей базе, unreadable отдельно. Для продолжения передайте "
          "offset=next_offset с теми же фильтрами.", RO)
    def task_list_tool(statuses: list[str] | None = None, all_statuses: bool = False,
                       without_status: bool = False, title: str | None = None,
                       due_only: bool = False, offset: int = 0) -> dict:
        return run_op(task_list, ctx, statuses, all_statuses, without_status, title, due_only, offset)

    @tool("task_set_status", "Сменить статус или заменить пояснение по card_sha256. "
          "explanation — объект, поля по одной строке до 500 знаков. В работе: next_step. "
          "Ожидание: waiting_for (кого), waiting_on (чего). Отложена: return_date (ГГГГ-ММ-ДД) "
          "и/или return_event. Готова к передаче: deliverable, отдельно spec и events "
          "{path,sha256}, pages [{page,sha256}]. Отменённые ingest не мешают передаче. Завершена: outcome. Отменена: reason. owner_statement — "
          "дословные слова владельца, обязательны для отсрочки и её изменения, отмены, "
          "выхода из закрытого статуса, завершения без уровня или L2 без принятого текущего "
          "комплекта. Остальные правки пояснения свободны. Запись не является независимым "
          "доказательством согласия. При unknown сначала прочитайте task_status.", WR)
    def task_set_status_tool(task_id: str, expected_card_sha256: str, status: str,
                             explanation: dict[str, str], owner_statement: str | None = None,
                             spec: dict[str, str] | None = None, events: dict[str, str] | None = None,
                             pages: list[dict[str, str]] | None = None) -> dict:
        return run_op(task_set_status, ctx, task_id, expected_card_sha256, status,
                      explanation, owner_statement, spec, events, pages)

    @tool("task_create", "Обязательный next_step — одна строка до 500 знаков для начального "
          "статуса «В работе». Новые карточки создаются по схеме 2. Ответ содержит card_schema=2. "
          "Раздел «Существенные принятые решения» в card не передавайте. Записывайте решения "
          "через task_decision_add. Сервер выдаёт task_id T-ГГММДД-NNN[-код] и пишет "
          "карточку workspace/tasks/<id>/task_card.md. card — рабочие разделы «## …» "
          "(цель, тип результата, данные, уровень L0–L2, критерии и т. п.); разделы «Состав "
          "результата» и «Подтверждения и принятие» заполняет только сервер. Предупреждает "
          "об отсутствующих, повторяющихся и пустых разделах.", WR)
    def task_create_tool(title: str, card: str, next_step: str) -> dict:
        return run_op(task_create, ctx, title, card, next_step)

    @tool("task_read", "Во всех режимах status, explanation, status_since (null без статуса). "
          "Ответ содержит card_schema. Для схемы 2 во всех режимах также есть "
          "decision_count (решения), archive_count (решения с архивной записью) и journal_count "
          "(записи журнала задачи). В схеме 2 mode=resume показывает решения строками "
          "«Р<n> · формулировка» и весь раздел «Оставшаяся работа, блокеры и следующий шаг». "
          "До первого решения раздел решений необязателен. Цитаты, прежние формулировки и "
          "журнал задачи в resume не входят. Для их чтения используйте task_archive_read. "
          "Без дополнительных аргументов возвращает текст карточки, card_sha256, "
          "plan_sha256 (схема 2), уровень и полный список reviews из журнала. "
          "sections — список точных заголовков второго уровня без ##, в порядке запроса. "
          "Возвращает только эти разделы и missing_sections. Для продолжения передайте "
          "один заголовок, section_offset=next_offset и expected_card_sha256=card_sha256 "
          "из исходного ответа. Смещения в символах от начала раздела с заголовком. "
          "mode=resume без sections: цель, границы, решения, критерии, план проекта и "
          "прогресс; версии, действующие области согласия, актуальность подтверждения и "
          "принятия, неизвестные исходы, идентификаторы проверок с неотмеченными замечаниями. "
          "start_char > 0 в resume означает пропущенное начало, next_offset — остаток. "
          "Дочитайте через sections с expected_card_sha256; полный статус — task_status, "
          "замечания — review_read, неизвестный исход проверки — review_status. "
          "При недоступности журнала причина указана в reviews_problem.", RO)
    def task_read_tool(task_id: str, sections: list[str] | None = None,
                       mode: Literal["resume"] | None = None,
                       section_offset: int | None = None,
                       expected_card_sha256: str | None = None) -> dict:
        return run_op(task_read, ctx, task_id, sections, mode, section_offset, expected_card_sha256)

    @tool("task_decision_add", "Схема 2. Записать решение по текущей версии карточки. "
          "formulation — одна строка, при длине более 300 знаков предупреждение. "
          "owner_quote — дословная цитата владельца, reason — причина или «причина не названа», "
          "rejected_options — список отвергнутых вариантов. Возвращает номер Р<n> и версии "
          "карточки и плана. При unknown сначала прочитайте task_status.", WR)
    def task_decision_add_tool(task_id: str, expected_card_sha256: str, formulation: str,
                               owner_quote: str, reason: str,
                               rejected_options: list[str] | None = None) -> dict:
        return run_op(task_decision_add, ctx, task_id, expected_card_sha256, formulation,
                      owner_quote, reason, rejected_options)

    @tool("task_decision_change", "Схема 2. Изменить или отменить решение по номеру Р<n>. "
          "Передайте новую формулировку одной строкой, цитату владельца об изменении и причину. "
          "Номер сохраняется, прежняя версия уходит в архив. Изменение формулировки меняет "
          "хэш плана. При unknown сначала прочитайте task_status.", WR)
    def task_decision_change_tool(task_id: str, expected_card_sha256: str, number: str,
                                  formulation: str, owner_quote: str, reason: str) -> dict:
        return run_op(task_decision_change, ctx, task_id, expected_card_sha256, number,
                      formulation, owner_quote, reason)

    @tool("task_archive_read", "Схема 2. numbers — список номеров решений (Р1, Р2, …) "
          "для чтения записей с историей. journal_limit — последние N состояний по времени "
          "от старых к новым, null — весь журнал, по умолчанию 0. Возвращает decisions, "
          "journal и card_sha256.", RO)
    def task_archive_read_tool(task_id: str, numbers: list[str] | None = None,
                               journal_limit: int | None = 0) -> dict:
        return run_op(task_archive_read, ctx, task_id, numbers, journal_limit)


    @tool("task_update", "Изменить рабочие разделы карточки по expected_card_sha256. changes — "
          "список {section, content} (текст раздела или null для удаления) или {section, append} "
          "(дописать через пустую строку, при отсутствии раздела создать его). "
          "Схема 1. append разрешён для разделов «Оставшаяся работа, блокеры и следующий шаг», "
          "«Прогресс», «Выполнено», «Блокеры», «Следующий шаг», «Оставшаяся работа». "
          "Схема 2. Раздел «Существенные принятые решения» через task_update менять нельзя. "
          "Используйте task_decision_add и task_decision_change. Для раздела «Оставшаяся работа, "
          "блокеры и следующий шаг» разрешён только content. Он заменяет текст целиком. "
          "Сервер переносит прежний текст в журнал задачи с датой и временем. Журнал читает "
          "task_archive_read. Для этого раздела append отклоняется, замена состояния не меняет "
          "plan_sha256. Для остальных разделов append действует как в схеме 1. "
          "В обеих схемах пакет с append должен сохранить "
          "хэш плана. Серверные разделы защищены. Статус меняет task_set_status. "
          "Изменение плана через content требует "
          "повторного подтверждения ранее подтверждённого плана. Разделы итоговой карточки "
          "проверяются по тем же правилам, что при создании.", WR)
    def task_update_tool(task_id: str, expected_card_sha256: str,
                         changes: list[dict]) -> dict:
        return run_op(task_update, ctx, task_id, expected_card_sha256, changes)

    @tool("task_confirm", "Записать подтверждение плана владельцем: scope — область "
          "подтверждения, expected_plan_sha256 из task_read/task_status, owner_statement — "
          "дословная формулировка владельца. Только по явному подтверждению; запись не "
          "является независимым доказательством согласия.", WR)
    def task_confirm_tool(task_id: str, scope: str, expected_plan_sha256: str,
                          owner_statement: str) -> dict:
        return run_op(task_confirm, ctx, task_id, scope, expected_plan_sha256, owner_statement)

    @tool("task_status", "Текущие status, explanation, status_since и история status_history. "
          "Факты по задаче включают схему карточки card_schema, число решений "
          "decision_count (null для схемы 1), число решений с архивной записью archive_count, "
          "число записей журнала задачи journal_count, карточку "
          "и актуальность подтверждений, комплект и "
          "размещения, calc_records, рабочие файлы, handoff, журнал проверок (неизвестные "
          "платные исходы второго мнения и консультаций), reviews — список проверок "
          "задачи как в task_read, ingest с этим task_id. Ничего не пишет.", RO)
    def task_status_tool(task_id: str) -> dict:
        return run_op(task_status, ctx, task_id)

    @tool("task_file_read", "Прочитать файл своей задачи (текст; PDF/DOCX/XLSX — извлечённый "
          "текст). range: {start_line, end_line}, обе границы включены. Возвращает sha256 "
          "и line_count: пустой текст содержит 0 строк, конечный LF не добавляет строку. "
          "В task_file_patch диапазоны полуоткрытые [start_line, end_line). "
          "max_chars (1–32000) ограничивает текст по символам Unicode. При truncated "
          "повтори запрос с тем же диапазоном и бюджетом, передав continuation в cursor.", RO)
    def task_file_read_tool(task_id: str, relative_path: str,
                            range: dict | None = None, max_chars: int | None = None,
                            cursor: str | None = None) -> dict:
        return run_op(task_file_read, ctx, task_id, relative_path, range, max_chars, cursor)

    @tool("task_file_create", "Создать новый рабочий текстовый файл в папке задачи (UTF-8, "
          "LF). Существующий файл не перезаписывается; карточка, handoff и calc_records "
          "защищены.", WR)
    def task_file_create_tool(task_id: str, relative_path: str, content: str) -> dict:
        return run_op(task_file_create, ctx, task_id, relative_path, content)

    @tool("task_file_replace", "Заменить рабочий файл задачи по expected_sha256. calc_records, "
          "карточка и handoff не меняются. Замена файла комплекта меняет его версию.", WR)
    def task_file_replace_tool(task_id: str, relative_path: str, expected_sha256: str,
                               content: str) -> dict:
        return run_op(task_file_replace, ctx, task_id, relative_path, expected_sha256, content)

    @tool("task_file_patch", "Изменить рабочий текстовый файл при совпадении expected_sha256. "
          "replacements: [{start_line, end_line, new_text}], полуоткрытые непересекающиеся "
          "диапазоны [start_line, end_line) по исходной версии. Пакет применяется целиком. "
          "task_file_read включает end_line; номера строк начинаются с 1. Для вставки в конец "
          "обе границы равны line_count + 1. Карточка, handoff и calc_records защищены. "
          "Нужен UTF-8 без BOM; PDF/DOCX/XLSX не поддерживаются. Правка файла комплекта "
          "меняет его версию. Ответ содержит sha256, previous_sha256, replacements_applied "
          "и line_count.", WR)
    def task_file_patch_tool(task_id: str, relative_path: str, expected_sha256: str,
                             replacements: list[dict]) -> dict:
        return run_op(task_file_patch, ctx, task_id, relative_path, expected_sha256, replacements)

    @tool("calculation_run", "Исполнить сохранённый скрипт .py задачи отдельным процессом "
          "(без ключей, временная папка, таймаут и лимит вывода из servers.yaml). inputs: "
          "явно переданный список (допустим []), parameters — явный JSON-объект (допустим {}). "
          "inputs: [{path от корня базы в raw/, workspace/tasks/<task_id>/ или workspace/incoming/, "
          "expected_sha256}]. Скрипт получает пути через AGENT_CALC_INPUTS (inputs.json), "
          "AGENT_CALC_PARAMS (params.json), AGENT_CALC_OUT (папка выходных файлов). "
          "Для L2 нужно актуальное подтверждение плана схемы 2; scope не классифицируется. "
          "Каждый разрешённый запуск сохраняет plan_sha256 и новую запись calc_records/C-NNN "
          "с копиями скрипта, входов, "
          "выходов, параметрами, окружением и итогом. from_record=C-NNN — отдельно "
          "запрошенный повтор по сохранённым копиям, без других параметров. Процесс работает "
          "с правами пользователя; сеть и ФС ему не закрыты.", EXEC)
    def calculation_run_tool(task_id: str, script_path: str | None = None,
                             expected_script_sha256: str | None = None,
                             inputs: list[dict] | None = None, parameters: dict | None = None,
                             output_names: list[str] | None = None,
                             from_record: str | None = None) -> dict:
        return run_op(calculation_run, ctx, task_id, script_path, expected_script_sha256,
                      inputs, parameters, output_names, from_record)

    @tool("calculation_read", "Прочитать запись расчёта calc_records/<calculation_id>: "
          "скрипт и хэш, входы, параметры, выходы, статус, окружение, начало stdout/stderr, "
          "сверка печати и копий.", RO)
    def calculation_read_tool(task_id: str, calculation_id: str) -> dict:
        return run_op(calculation_read, ctx, task_id, calculation_id)

    @tool("result_update", "Зафиксировать комплект результата в карточке: один primary_file "
          "и обязательные attachments (пути в папке задачи; [] допустим), обязательные "
          "basis_references ([] допустим) [{kind: calc|source|wiki|web|"
          "decision|assumption|task_file, ref, ...}]. Загруженная страница: kind=web, "
          "ref=record_id#n, record_sha256, page_id, page_sha256 (bytes_sha256 исходника); "
          "сервер сверяет страницу, хэши и связь с record_id#n. Сервер считает content_sha256; новая "
          "версия не наследует прежнее принятие. Для kind=wiki в карточке сохраняется "
          "approval_check. Сервер предупреждает при объёме текстового primary свыше 15 000 "
          "знаков или при невозможности подсчёта.", WR)
    def result_update_tool(task_id: str, expected_card_sha256: str, primary_file: str,
                           attachments: list[str], basis_references: list[dict]) -> dict:
        return run_op(result_update, ctx, task_id, expected_card_sha256, primary_file,
                      attachments, basis_references)

    @tool("result_add_attachment", "Добавить один файл задачи к зарегистрированному комплекту. "
          "Передайте версию карточки и путь attachment. Сервер сверяет прежние файлы и основания, "
          "сохраняет их реквизиты и возвращает версию нового состава. При конфликте запись "
          "отклоняется. Принятие прежнего состава остаётся при своей версии.", WR)
    def result_add_attachment_tool(task_id: str, expected_card_sha256: str, attachment: str) -> dict:
        return run_op(result_add_attachment, ctx, task_id, expected_card_sha256, attachment)

    @tool("result_accept", "Записать принятие владельцем конкретного комплекта "
          "(expected_content_sha256) в области scope; owner_statement — дословно. Только по "
          "явному решению владельца; запись не является независимым доказательством "
          "согласия.", WR)
    def result_accept_tool(task_id: str, expected_content_sha256: str, scope: str,
                           owner_statement: str) -> dict:
        return run_op(result_accept, ctx, task_id, expected_content_sha256, scope,
                      owner_statement)

    @tool("result_publish", "Разместить весь комплект в raw: destinations [{result_file, "
          "raw_path (raw/…), expected_target_sha256 — только для согласованной замены}]. Для "
          "L2 нужно принятие этой версии; отсутствующий/неверный уровень — ошибка карточки. "
          "Новый файл — только при "
          "отсутствии цели. Каждый файл сверяется после записи; partial возможен, отката нет. "
          "Рабочие копии удаляются только при remove_working_copies=true и после сверки raw. "
          "Ingest не запускается: при полном размещении возвращается ingest_pending для "
          "ingest_begin.", PUB)
    def result_publish_tool(task_id: str, expected_content_sha256: str,
                            destinations: list[dict],
                            remove_working_copies: bool = False) -> dict:
        return run_op(result_publish, ctx, task_id, expected_content_sha256, destinations,
                      remove_working_copies)

    @tool("result_export", "Подготовить файлы комплекта (expected_content_sha256) для передачи "
          "в чат: файлы возвращаются вложениями ответа. raw и ingest не меняются; подготовка "
          "не доказывает доставку пользователю.", RO)
    def result_export_tool(task_id: str, expected_content_sha256: str):
        from fastmcp.tools import ToolResult
        from fastmcp.utilities.types import File
        out = run_op(result_export, ctx, task_id, expected_content_sha256)
        files = (out.get("data") or {}).get("files") or []
        blocks = []
        for f in files:
            b = f.pop("_data", None)
            if b is None:
                continue
            blocks.append(File(data=b, name=Path(f["relative_name"]).name)
                          .to_resource_content(mime_type=f["mime_type"]))
        summary = TextContent(type="text", text=json.dumps(out, ensure_ascii=False))
        return ToolResult(content=[summary] + blocks, structured_content=out)

    @tool("handoff_read", "Прочитать handoff задачи: текст, хэш, серверный заголовок версий и "
          "что изменилось после сохранения.", RO)
    def handoff_read_tool(task_id: str) -> dict:
        return run_op(handoff_read, ctx, task_id)

    @tool("handoff_save", "Сохранить handoff для продолжения работы. "
          "Передайте content для полного сохранения либо section (точный текст "
          "уникального заголовка уровня 2–6 без разметки уровня) и new_text (текст до "
          "следующего заголовка, без самого заголовка). При замене обязателен "
          "expected_handoff_sha256 из чтения. Сервер формирует заголовок версий.", WR)
    def handoff_save_tool(task_id: str, expected_card_sha256: str, content: str | None = None,
                          expected_result_sha256: str | None = None,
                          expected_handoff_sha256: str | None = None,
                          section: str | None = None, new_text: str | None = None) -> dict:
        return run_op(handoff_save, ctx, task_id, expected_card_sha256, content,
                      expected_result_sha256, expected_handoff_sha256, section, new_text)


def _check_transfer(ctx, task_id, card, spec, events, pages):
    from .ledger import ingest_states
    for ing in ingest_states(ctx.log_state()).values():
        if ing.begin.get("task_id") == task_id and not ing.finished and not ing.cancelled:
            raise OpError("operation_incomplete", "Ingest задачи не завершён", ing.ingest_id)
    if card.level == "L2":
        cur = current_result(ctx.vault.root, task_id, card)
        sha = cur["content_sha256"]
        if not sha or sha != cur["actual_content_sha256"] or not _accepted(card, sha):
            raise OpError("confirmation_required", "Примите текущий комплект L2")
    for item, name in ((spec, "spec.md"), (events, "events.md")):
        if not isinstance(item, dict) or Path(str(item.get("path"))).name != name:
            raise OpError("invalid_argument", f"Передайте путь и sha256 {name}")
        path, digest = _result_file(ctx, task_id, item["path"], name)
        if digest != item.get("sha256"):
            raise OpError("version_conflict", f"Изменился {name}", path)
        if name == "spec.md" and events is None:
            if _task_path(ctx, task_id, path).with_name("events.md").exists():
                raise OpError("invalid_argument", "Передайте путь и sha256 events.md")
            break
    if not isinstance(pages, list) or not pages:
        raise OpError("invalid_argument", "Перечислите сверенные страницы и sha256")
    for item in pages:
        name = ctx.page_name(item.get("page"))
        data = ctx.page_path(name, must_exist=True).read_bytes()
        if sha256_bytes(data) != item.get("sha256"):
            raise OpError("version_conflict", "Сверьте спецификацию заново", name)
