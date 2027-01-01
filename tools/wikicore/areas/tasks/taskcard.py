"""Создание и изменение карточки, решения, архив, список и смена статуса задач."""
from __future__ import annotations

import re
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import (
    atomic_create, file_lock, local_date, lock_path_for, sha256_bytes, utc_now_iso,
)
from wikicore.base.legacy import ARCHIVES, MARKS
from wikicore.formats.lines import check_new_text
from wikicore.formats.taskmodel import (
    CARD_NAME, Card, PLAN_EXCLUDED_SECTIONS, PLAN_HASH_SCHEMA, SEC_ARCHIVE, SEC_CONFIRM,
    SEC_RESULT, SERVER_SECTIONS, current_result, split_sections,
)

from . import taskarchive, taskstatus
from .results import result_file
from .taskarchive import DECISIONS, STATE
from .taskbase import (
    MAX_STATEMENT, MAX_TASK_FILE, STATEMENT_NOTE, accepted, check_expected_card,
    check_working_text, confirm_view, load_card, sha_arg, task_path, text_arg, write_card,
)

MAX_CARD = 256 * 1024


def _warn_card_sections(res, ctx, card):
    from wikicore.base.config import required_path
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
        p, card = load_card(ctx, task_id)
        check_expected_card(card, expected_card_sha256)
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
            text_arg(owner_statement, "owner_statement", MAX_STATEMENT)
        elif taskstatus.needs_statement(ctx, task_id, card, previous, status, explanation):
            raise OpError("confirmation_required", "нужны дословные слова владельца: owner_statement")
        updated = taskstatus.append(card, entries, status, explanation, owner_statement)
        if len(updated.text.encode("utf-8")) > MAX_CARD:
            raise OpError("limit_exceeded", f"карточка больше {MAX_CARD} байт")
        sha = write_card(p, updated.text)
        res.done("запись статуса")
    res.data.update(task_id=task_id, card_sha256=sha, plan_sha256=updated.plan_sha256,
                    note=STATEMENT_NOTE, **taskstatus.view(taskstatus.history(updated)))


def task_list(res, ctx, statuses=None, all_statuses=False, without_status=False,
              title=None, due_only=False, offset=0):
    taskstatus.list_tasks(res, ctx, load_card, statuses, all_statuses, without_status,
                          title, due_only, offset)


def task_create(res, ctx, title, card, next_step=None):
    explanation = {"next_step": next_step}
    taskstatus.validate(taskstatus.ACTIVE, explanation)
    title = text_arg(title, "title", 200, single_line=True)
    if title.startswith("#"):
        raise OpError("invalid_argument", "title: без символов заголовка")
    check_new_text(card, "card")
    if len(card.encode("utf-8")) > MAX_CARD:
        raise OpError("limit_exceeded", f"card: не более {MAX_CARD} байт")
    check_working_text(card, "card")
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
    from wikicore.base.identifiers import short_day, suffix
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
        write_card(p, new.text)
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
    line = text_arg(formulation, "formulation", MAX_CARD, single_line=True)
    if formulation.splitlines() != [formulation] or any(mark in line for mark in MARKS):
        raise OpError("invalid_argument", "нужна одна строка без серверного маркера")
    text_arg(quote, "owner_quote", MAX_TASK_FILE)
    text_arg(reason, "reason", MAX_TASK_FILE)
    if rejected is not None and (not isinstance(rejected, list) or
                                 any(not isinstance(s, str) or not s.strip() for s in rejected)):
        raise OpError("invalid_argument", "rejected_options: нужен список непустых строк")
    if len(formulation) > 300:
        res.warn("формулировка решения длиннее 300 знаков")
    with ctx.task_lock(task_id):
        p, card = load_card(ctx, task_id)
        check_expected_card(card, expected)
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
    _, card = load_card(ctx, task_id)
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
        h = text_arg(ch["section"], f"changes[{i}].section", 200, single_line=True)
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
            check_working_text(c, where)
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
        p, card = load_card(ctx, task_id)
        check_expected_card(card, expected_card_sha256)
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
            sha = write_card(p, text)
        if has_append:
            try:
                _, saved = load_card(ctx, task_id)
                if saved.plan_sha256 != card.plan_sha256 or saved.sha256 != new.sha256:
                    raise OpError("operation_incomplete", "сохранённая карточка не прошла сверку")
            except (OSError, OpError) as err:
                try:
                    write_card(p, card.text)
                except OSError as restore_err:
                    raise OpError("outcome_unknown", "не удалось восстановить карточку после "
                                  "ошибки сверки") from restore_err
                raise OpError("operation_incomplete", "ошибка сверки после append; восстановлена "
                              "исходная карточка") from err
        res.done("запись карточки")
    stale = [c for c in confirm_view(new, None) if c.get("kind") == "plan" and not c["current"]]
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
    scope = text_arg(scope, "scope", 500)
    stmt = text_arg(owner_statement, "owner_statement", MAX_STATEMENT)
    sha_arg(expected_plan_sha256, "expected_plan_sha256")
    res.plan("запись подтверждения")
    with ctx.task_lock(task_id):
        p, card = load_card(ctx, task_id)
        if card.plan_sha256 != expected_plan_sha256:
            raise OpError("version_conflict", "содержание плана изменилось",
                          {"plan_sha256": card.plan_sha256})
        lst = list(card.confirmations)
        rec = {"kind": "plan", "scope": scope, "plan_sha256": card.plan_sha256,
               "plan_hash_schema": PLAN_HASH_SCHEMA, "level": card.level,
               "owner_statement": stmt, "recorded_at": utc_now_iso()}
        lst.append(rec)
        sha = write_card(p, card.with_server(SEC_CONFIRM, lst))
        res.done("запись подтверждения")
    res.data.update({"task_id": task_id, "confirmation": rec, "card_sha256": sha,
                     "note": STATEMENT_NOTE})
    if card.level is None:
        res.warn("уровень в карточке не указан")


def _check_transfer(ctx, task_id, card, spec, events, pages):
    from wikicore.formats.ledger import ingest_states
    for ing in ingest_states(ctx.log_state()).values():
        if ing.begin.get("task_id") == task_id and not ing.finished and not ing.cancelled:
            raise OpError("operation_incomplete", "Ingest задачи не завершён", ing.ingest_id)
    if card.level == "L2":
        cur = current_result(ctx.vault.root, task_id, card)
        sha = cur["content_sha256"]
        if not sha or sha != cur["actual_content_sha256"] or not accepted(card, sha):
            raise OpError("confirmation_required", "Примите текущий комплект L2")
    for item, name in ((spec, "spec.md"), (events, "events.md")):
        if not isinstance(item, dict) or Path(str(item.get("path"))).name != name:
            raise OpError("invalid_argument", f"Передайте путь и sha256 {name}")
        path, digest = result_file(ctx, task_id, item["path"], name)
        if digest != item.get("sha256"):
            raise OpError("version_conflict", f"Изменился {name}", path)
        if name == "spec.md" and events is None:
            if task_path(ctx, task_id, path).with_name("events.md").exists():
                raise OpError("invalid_argument", "Передайте путь и sha256 events.md")
            break
    if not isinstance(pages, list) or not pages:
        raise OpError("invalid_argument", "Перечислите сверенные страницы и sha256")
    for item in pages:
        name = ctx.page_name(item.get("page"))
        data = ctx.page_path(name, must_exist=True).read_bytes()
        if sha256_bytes(data) != item.get("sha256"):
            raise OpError("version_conflict", "Сверьте спецификацию заново", name)
