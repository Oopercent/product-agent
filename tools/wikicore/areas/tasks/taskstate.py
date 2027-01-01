"""Чтение карточки, сведений для продолжения работы и полного состояния задачи."""
from __future__ import annotations

from pathlib import Path

from wikicore.areas.wiki.project_base import READ_LIMIT_CHARS
from wikicore.base.errors import OpError
from wikicore.base.fsutil import TMP_PREFIX, sha256_bytes
from wikicore.formats.taskmodel import (
    CALC_DIR, CARD_NAME, HANDOFF_NAME, PLAN_EXCLUDED_SECTIONS, PLAN_HASH_SCHEMA, SEC_ARCHIVE,
    SERVER_SECTIONS, current_result,
)

from . import taskarchive, taskstatus
from .calculations import calc_list
from .handoff import handoff_info
from .taskarchive import DECISIONS, STATE
from .taskbase import accepted, check_expected_card, confirm_view, load_card

RESUME_SECTION_CHARS = 2500
RESUME_SECTIONS = ("Цель", "Границы", "Критерии готовности", "План проекта",
                   "Существенные принятые решения", "Принятые толкования")
PROGRESS_SECTIONS = PLAN_EXCLUDED_SECTIONS.difference(SERVER_SECTIONS)


def _reviews_view(res, ctx, task_id, *, journal=None) -> dict:
    """Вычисляемый список проверок задачи из журнала (только чтение, вне хэшей карточки).

    Недоступный или повреждённый журнал не блокирует чтение: список пуст, а причина
    указана в reviews_problem — это не означает «проверок нет».
    """
    from wikicore.areas.checks.checkops import task_reviews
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
    p, card = load_card(ctx, task_id)
    if expected_card_sha256 is not None:
        check_expected_card(card, expected_card_sha256)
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


def _status_reviews(res, ctx, task_id) -> dict:
    from wikicore.formats.journal import unknown_outcomes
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
    confirmations = confirm_view(card, cur)
    plans = [c for c in confirmations if c.get("kind") == "plan"]
    plan_current = any(c["current"] for c in plans)
    if plans and not plan_current:
        res.warn("подтвердите план заново: прежние подтверждения не актуальны для "
                 "текущего хэша и схемы")
    data = {"confirmations": confirmations, "handoff": handoff_info(p.parent, card, cur),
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
        c for c in calc_list(p.parent) if c["status"] in ("record_missing", "record_unreadable")
    ]
    if data["calculations_needing_status"]:
        res.warn("есть расчёты без читаемой записи; проверьте их через calculation_read")
    return data, cur


def _result_version_state(card, cur) -> dict:
    return {"content_sha256": cur["content_sha256"],
            "working_files_match": cur["actual_content_sha256"] == cur["content_sha256"],
            "accepted_current_version": bool(accepted(card, cur["content_sha256"]))}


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
    from wikicore.formats.ledger import ingest_states, parse_log
    p, card = load_card(ctx, task_id)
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
    data["calculations"] = calc_list(d)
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
