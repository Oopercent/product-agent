"""Операции сервера проверок.

Lint после ingest — только скрипты (вердикт passed/failed); модельной части нет,
содержание raw→wiki проверяет audit. Прежние записи журнала с модельной частью
ingest, plan_review и ingest_model_retry читаются review_read как есть.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import paidretry
from wikicore.base.errors import OpError
from .reviewlog import append, new_review_id
from wikicore.base.fsutil import file_lock, lock_path_for
from wikicore.formats.journal import (JOURNAL_NAME, parse_journal, review_records,
                      review_summary, ingest_attempts_info, ingest_unknown_outcomes)
from wikicore.formats.ledger import (ingest_page_set, ingest_states, parse_log, require_ok, source_versions,
                     source_versions_current, ingest_verdict)
from wikicore.areas.wiki.lintcheck import LintOutput, run_lint
from wikicore.formats.lintrules import load_rules
from wikicore.formats.lintversion import LINT_REVISION

MARKS = {"верно": "correct", "ложно": "false", "correct": "correct", "false": "false"}
SECOND_OPINION_SCOPE = "second_opinion"


class CheckerCtx:
    def __init__(self, root, rules_path, *, model=None, model_problem=None, limits=None,
                 post=None):
        self.root = Path(root)
        self.rules = load_rules(Path(rules_path))
        self.rules_path = Path(rules_path)  # для сервера wiki_ro второго мнения
        self.model = model
        self.model_problem = model_problem
        if model is not None and (not isinstance(model.model, str) or not model.model.strip()):
            self.model = None
            self.model_problem = "модель не настроена"
        self.limits = limits or {"lint_script_runs_per_ingest": 3}
        self.post = post

    @property
    def journal_path(self) -> Path:
        return self.root / "workspace" / "verdicts" / JOURNAL_NAME

    def lock(self):
        return file_lock(lock_path_for(self.root, "journal"))

    def journal(self):
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        st = parse_journal(self.journal_path)
        return st

    def model_info(self) -> dict | None:
        if not self.model:
            return None
        info = {"model": self.model.model, "provider": self.model.provider.name}
        codex = getattr(self.model.provider, "codex", None)
        if codex is not None:
            info.update(protocol="codex_cli", reasoning_effort=codex.reasoning_effort)
        return info


# общее

def _validated_ingest(ctx, ingest_id, expected_pages_sha256=None):
    log = parse_log(ctx.root / "wiki" / "log.md")
    require_ok(log)
    ing = ingest_states(log).get(ingest_id)
    if ing is None:
        raise OpError("not_found", "ingest не найден в log.md", ingest_id)
    if ing.cancelled:
        raise OpError("operation_incomplete", "ingest отменён; проверка/вердикт не продолжаются", ingest_id)
    if not source_versions_current(ctx.root, ing):
        raise OpError("version_conflict", "источник изменился; прежний вердикт не применим", ingest_id)
    if expected_pages_sha256 is not None:
        _, actual = ingest_page_set(ctx.root / "wiki", ing)
        if actual != expected_pages_sha256:
            raise OpError("version_conflict", "набор страниц ingest изменился", {"pages_sha256": actual})
    return log, ing


# lint

INGEST_MODEL_CHECK = {"status": "not_requested",
                      "reason": "lint после ingest — только скрипты; содержание проверяет "
                                "audit"}


def ingest_lint_run(res, ctx: CheckerCtx, ingest_id: str, expected_pages_sha256: str):
    if not isinstance(ingest_id, str) or not ingest_id:
        raise OpError("invalid_argument", "ingest_id обязателен")
    if not isinstance(expected_pages_sha256, str) or len(expected_pages_sha256) != 64:
        raise OpError("invalid_argument", "expected_pages_sha256: 64 hex")
    base = ctx.limits["lint_script_runs_per_ingest"]
    with ctx.lock(), file_lock(lock_path_for(ctx.root, "wiki")):
        st = ctx.journal()
        if not st.ok:
            raise OpError("operation_incomplete", "журнал проверок повреждён",
                          {"problems": st.problems[:20]})
        log, ing = _validated_ingest(ctx, ingest_id, expected_pages_sha256)
        prev = ingest_verdict(st, ing, expected_pages_sha256)
        if prev:
            res.data.update(_reply_data(prev, st))
            res.data["reused"] = True
            res.warn("вердикт для этой версии набора уже получен; новый запуск не выполнялся")
            return
        if ing.finished:
            raise OpError("operation_incomplete", "завершённый ingest не требует нового lint")
        # Прежние неизвестные модельные исходы ingest (до удаления модельной части)
        # видны в ingest_status/review_status, но скриптовый lint не блокируют:
        # платного запроса в нём нет.
        info = ingest_attempts_info(st, log, ingest_id, base)
        res.data["attempts"] = info
        if info["available"] <= 0:
            raise OpError("limit_exceeded", "исчерпан лимит скриптовых запусков lint для "
                          "ingest; дополнительный запуск разрешает владелец (review_extend)", info)
        out = run_lint(ctx.root, ctx.rules, ingest_id=ingest_id,
                       expected_pages_sha256=expected_pages_sha256)
        rid = new_review_id(st)
        versions = {"pages_sha256": out.pages_sha256, "sources": source_versions(ing),
                    "lint_revision": LINT_REVISION, "catalog_sha256": (ing.prepared or {}).get("graph_sha256")}
        append(ctx.journal_path, st, [{
            "type": "attempt", "event": "script_run", "scope": "ingest",
            "target_id": ingest_id, "review_id": rid, "versions": versions,
            "result": "failed" if out.failed else "passed"}])
        res.done("скриптовая часть lint")
        res.data["review_id"] = rid
        _finalize(ctx, st, res, "ingest", ingest_id, rid, versions, out,
                  list(out.limitations),
                  INGEST_MODEL_CHECK if not out.failed else
                  {"status": "not_requested", "reason": "скрипты не пройдены"})


def _finalize(ctx, st, res, scope, target_id, rid, versions, out: LintOutput, lims,
              model_check):
    v = "failed" if out.failed else "passed"
    if scope == "wiki" and not out.failed and out.unverified_parts:
        v = "passed_with_notes"
    coverage = {"script_checks": {"status": "failed" if out.failed else "passed",
                                  **out.checked},
                "model_check": model_check, "calculation_reexecuted": False}
    findings = out.findings
    recs = [{"type": "finding", "review_id": rid, **f} for f in findings]
    recs.append({"type": "verdict", "review_id": rid, "scope": scope, "target_id": target_id,
                 "versions": versions, "verdict": v, "coverage": coverage,
                 "limitations": lims, "unverified_parts": out.unverified_parts,
                 "findings_count": {"script_errors": sum(1 for f in out.findings
                                                         if f["severity"] == "error"),
                                    "script_notes": sum(1 for f in out.findings
                                                        if f["severity"] == "note"),
                                     "model": 0},
                 "model": None})
    append(ctx.journal_path, st, recs)
    res.done("вердикт записан")
    res.data.update(_reply_data(recs[-1], st))
    res.data["findings"] = [_short(f) for f in findings[:30]]
    if len(findings) > 30:
        res.warn(f"показаны 30 из {len(findings)} замечаний; полностью — review_read")


def _short(f: dict) -> dict:
    keys = ("finding_id", "origin", "severity", "category", "location",
            "claim_or_fragment", "reason")
    if f.get("category") in ("missing_option", "hidden_assumption"):
        keys += ("consequence",)
    if "excerpt_check" in f:
        keys += ("basis_ref", "excerpt", "excerpt_check")
    return {k: f.get(k) for k in keys}


def _reply_data(vrec: dict, st) -> dict:
    return {"review_id": vrec["review_id"], "verdict": vrec["verdict"],
            "versions": vrec.get("versions"), "coverage": vrec.get("coverage"),
            "findings_count": vrec.get("findings_count"),
            "limitations": vrec.get("limitations"),
            "unverified_parts": vrec.get("unverified_parts")}


def wiki_lint_run(res, ctx: CheckerCtx, scope: str = "all"):
    if scope != "all":
        raise OpError("invalid_argument", "scope: поддерживается только all")
    with ctx.lock(), file_lock(lock_path_for(ctx.root, "wiki")):
        st = ctx.journal()
        out = run_lint(ctx.root, ctx.rules)
        rid = new_review_id(st)
        versions = {"wiki_pages_sha256": out.wiki_pages_sha256, "lint_revision": LINT_REVISION}
        _finalize(ctx, st, res, "wiki", "all", rid, versions, out, list(out.limitations),
                  {"status": "not_requested", "reason": "ручной lint — только скрипты"})


def _plan_current(res, ctx, summary):
    versions = summary.get("versions") or {}
    if summary.get("scope") != "verify" or "plan_sha256" not in versions:
        return
    from wikicore.formats.taskmodel import load_card
    try:
        current = load_card(ctx.root, summary["target_id"]).plan_sha256
    except (OpError, OSError):
        res.data.update(plan_current=None, current_plan_sha256=None)
        res.warn("актуальность проверки плана не установлена: карточка недоступна")
        return
    res.data.update(plan_current=current == versions["plan_sha256"], current_plan_sha256=current)
    if not res.data["plan_current"]:
        res.warn("проверка относится к прежней версии плана")


# review_*

def _rid(review_id):
    if not isinstance(review_id, str) or not re.match(r"^RV-(?:\d{8}-\d{3,}|\d{6}-\d{3,}(?:-[a-z0-9]{4})?)$", review_id):
        raise OpError("invalid_argument", "review_id: ожидалось RV-ГГММДД-NNN[-код] или прежний номер")
    return review_id


def review_read(res, ctx: CheckerCtx, review_id: str, finding_id: str | None = None,
                diagnostics: list[str] | None = None):
    diagnostic_fields = ("model_diagnostics", "wiki_reads")
    if diagnostics is not None and (not isinstance(diagnostics, list) or
                                    any(field not in diagnostic_fields for field in diagnostics)):
        raise OpError("invalid_argument", "diagnostics: выберите model_diagnostics и wiki_reads")
    if finding_id is not None and (not isinstance(finding_id, str) or not finding_id.strip()):
        raise OpError("invalid_argument", "finding_id: ожидался непустой идентификатор замечания")
    st = ctx.journal()
    s = review_summary(st, _rid(review_id))
    if review_id in st.personal_aliases:
        res.data["personal_review_id"] = st.personal_aliases[review_id]
        res.warn("Номер совпал с личной проверкой. Для неё используйте personal_review_id.")
    if s is None:
        raise OpError("not_found", "проверка не найдена", review_id)
    if finding_id is not None:
        if s["scope"] == "consult":
            raise OpError("invalid_argument", "консультация возвращает claims без finding_id")
        finding = next((f for f in s["findings"] if f.get("finding_id") == finding_id), None)
        if finding is None:
            raise OpError("not_found", "в журнале нет сохранённого замечания с этим finding_id",
                          {"review_id": review_id, "finding_id": finding_id,
                           "model_request": s["model_request"]})
        s["findings"] = [finding]
    if s["scope"] == SECOND_OPINION_SCOPE:
        from .secondopinion import read_view
        read_view(res, ctx, st, s)
    elif s["scope"] == "consult":
        from .consult import read_view as consult_read_view
        consult_read_view(res, ctx, st, s)
    else:
        _review_verdict_view(res, ctx, st, s)
    if diagnostics is not None:
        for field in diagnostic_fields:
            if field not in diagnostics:
                res.data.pop(field, None)
        # У неполной модельной проверки те же подробности могут быть внутри охвата.
        coverage = res.data.get("coverage")
        model_check = coverage.get("model_check") if isinstance(coverage, dict) else None
        if "model_diagnostics" not in diagnostics and isinstance(model_check, dict) and \
                "diagnostics" in model_check:
            res.data["coverage"] = {
                **coverage, "model_check": {k: v for k, v in model_check.items() if k != "diagnostics"},
            }


def _review_verdict_view(res, ctx, st, s):
    review_id = s["review_id"]
    v = s["verdict_record"] or {}
    marks = {}
    for m in s["marks"]:
        marks[m["finding_id"]] = {"mark": m["mark"], "at": m["at"]}
    res.data.update({
        "review_id": review_id, "scope": s["scope"], "target_id": s["target_id"],
        "verdict": s["verdict"], "versions": s["versions"], "coverage": v.get("coverage"),
        "limitations": v.get("limitations"), "unverified_parts": v.get("unverified_parts"),
        "model_request": s["model_request"], "mode": v.get("mode"),
        "wiki_reads": next(({k: r[k] for k in ("attempt_id", "receipts", "receipt_problems",
                                               "client_calls", "pages_read")}
                            for r in st.records if r.get("review_id") == review_id
                            and r.get("event") == "wiki_reads"), None),
        "model_diagnostics": [r["diagnostics"] for r in st.records
                              if r.get("review_id") == review_id and "diagnostics" in r],
        "retry_of": v.get("retry_of"),
        "retry_reviews": sorted({r["review_id"] for r in st.records
                                 if r.get("retry_of") == review_id}),
        "findings": [{**{k: f.get(k) for k in f if k not in ("type", "seq", "prev", "sha256",
                                                          "review_id")},
                      "owner_mark": marks.get(f.get("finding_id"))} for f in s["findings"]]})
    if not st.ok:
        res.warn("журнал проверок содержит повреждения: " + "; ".join(st.problems[:5]))
    _plan_current(res, ctx, s)
    if s["verdict"] is None:
        outcome = next((r for r in st.records if r.get("review_id") == review_id
                        and r.get("event") == "model_outcome"), {})
        if "unverified_parts" in outcome:
            res.data["unverified_parts"] = outcome["unverified_parts"]
        res.warn("вердикт по этой проверке не получен")


def review_status(res, ctx: CheckerCtx, review_id: str):
    with ctx.lock():
        st = ctx.journal()
        if not st.ok:
            raise OpError("operation_incomplete", "журнал проверок повреждён")
        s = review_summary(st, _rid(review_id))
        if s is None:
            raise OpError("not_found", "проверка не найдена", review_id)
        if s["scope"] in ("consult", SECOND_OPINION_SCOPE):
            token = paidretry.receipt(st, s["scope"], s["target_id"], review_id)
            if token:
                if paidretry.is_live(ctx, review_id, st):
                    res.data.update(status="in_progress", review_id=review_id,
                                    scope=s["scope"], target_id=s["target_id"])
                    return
                res.data["retry_receipt"] = token
        if s["scope"] in ("consult", SECOND_OPINION_SCOPE, "verify") and any(
                r.get("review_id") == review_id and r.get("type") in ("opinion", "consult", "verdict")
                for r in st.records):
            res.data["review_read"] = {"review_id": review_id}
    if s["scope"] == SECOND_OPINION_SCOPE:
        from .secondopinion import status_view
        status_view(res, ctx, st, s)
        return
    if s["scope"] == "consult":
        from .consult import status_view as consult_status_view
        consult_status_view(res, ctx, st, s)
        return
    res.data.update({"review_id": review_id, "scope": s["scope"], "target_id": s["target_id"],
                     "verdict": s["verdict"], "model_request": s["model_request"]})
    if s["model_request"] == "unknown":
        res.data["status"] = "unknown"
        res.warn("Исход внешнего запроса неизвестен. Повтор недоступен.")
    else:
        res.data["status"] = "verdict_recorded" if s["verdict"] else "no_verdict"
    _plan_current(res, ctx, s)
    if s["scope"] == "ingest":
        base = ctx.limits["lint_script_runs_per_ingest"]
        log = parse_log(ctx.root / "wiki" / "log.md")
        require_ok(log)
        res.data["attempts"] = ingest_attempts_info(st, log, s["target_id"], base)
        res.data["unknown_model_outcomes"] = ingest_unknown_outcomes(
            st, log, s["target_id"], include_acknowledged=True)


def review_mark(res, ctx: CheckerCtx, review_id: str, finding_id: str, mark: str,
                owner_statement: str):
    m = MARKS.get(str(mark).strip().lower())
    if m is None:
        raise OpError("invalid_argument", "mark: «верно» или «ложно»")
    if not isinstance(owner_statement, str) or not owner_statement.strip():
        raise OpError("confirmation_required", "owner_statement: дословная формулировка "
                      "владельца обязательна")
    with ctx.lock():
        st = ctx.journal()
        s = review_summary(st, _rid(review_id))
        if s is None:
            raise OpError("not_found", "проверка не найдена", review_id)
        if not any(f.get("finding_id") == finding_id for f in s["findings"]):
            raise OpError("not_found", "замечание не найдено", finding_id)
        prev = [x for x in s["marks"] if x.get("finding_id") == finding_id]
        rec = append(ctx.journal_path, st, [{
            "type": "mark", "review_id": review_id, "finding_id": finding_id, "mark": m,
            "owner_statement": owner_statement.strip()[:2000]}])[0]
    res.done("отметка записана")
    res.data.update({"review_id": review_id, "finding_id": finding_id, "mark": m,
                     "seq": rec["seq"]})
    if prev:
        res.warn(f"прежняя отметка {prev[-1]['mark']} сохранена в журнале; действует новая")
    res.warn("запись отметки не является независимым доказательством согласия владельца")


def ingest_budget_link(res, ctx: CheckerCtx, ingest_id: str, source_links: list,
                       owner_statement: str):
    """Явная связь версий бюджета, без попытки и без изменения прежних записей."""
    from wikicore.formats.journal import ingest_budget_nodes, ingest_budget_links
    from wikicore.formats.ledger import source_identity, unresolved_ingest_writes
    if not isinstance(ingest_id, str) or not ingest_id:
        raise OpError("invalid_argument", "ingest_id обязателен")
    if not isinstance(owner_statement, str) or not owner_statement.strip() or len(owner_statement) > 2000:
        raise OpError("confirmation_required", "owner_statement: 1–2000 символов")
    if not isinstance(source_links, list) or not 1 <= len(source_links) <= 50:
        raise OpError("invalid_argument", "source_links: 1–50 связей")
    fields = {"path", "expected_sha256", "previous_ingest_id", "previous_path", "previous_sha256"}
    for link in source_links:
        if not isinstance(link, dict) or set(link) != fields or any(
                not isinstance(v, str) or not v for v in link.values()):
            raise OpError("invalid_argument", "неверные поля source_links")
        for key in ("expected_sha256", "previous_sha256"):
            if not re.fullmatch(r"[0-9a-f]{64}", link[key]):
                raise OpError("invalid_argument", f"{key}: SHA-256")
    if len({s["path"] for s in source_links}) != len(source_links):
        raise OpError("invalid_argument", "повтор источника")
    with ctx.lock(), file_lock(lock_path_for(ctx.root, "wiki")):
        st = ctx.journal()
        if not st.ok:
            raise OpError("operation_incomplete", "журнал проверок повреждён", st.problems)
        log = parse_log(ctx.root / "wiki" / "log.md")
        require_ok(log)
        states = ingest_states(log)
        ing = states.get(ingest_id)
        if ing is None:
            raise OpError("not_found", "ingest не найден", ingest_id)
        normalized = []
        for link in source_links:
            source = next((s for s in ing.sources if s["path"] == link["path"] and
                           s["sha256"] == link["expected_sha256"]), None)
            prior = states.get(link["previous_ingest_id"])
            old = next((s for s in prior.sources if s["path"] == link["previous_path"] and
                        s["sha256"] == link["previous_sha256"]), None) if prior else None
            if source is None or old is None:
                raise OpError("version_conflict", "версия не входит в указанный ingest", link)
            identity = source_identity(ing, source)
            if identity != source_identity(prior, old):
                raise OpError("version_conflict", "идентичности источников различаются", link)
            if prior.ingest_id == ingest_id or not prior.finished:
                raise OpError("invalid_argument", "предыдущий ingest должен быть завершён", link)
            normalized.append({"path": source["path"], "identity": identity,
                               "current_sha256": source["sha256"],
                               "previous_ingest_id": prior.ingest_id,
                               "previous_path": old["path"], "previous_sha256": old["sha256"]})
        normalized.sort(key=lambda s: s["path"])
        if len({s["identity"] for s in normalized}) != len(normalized):
            raise OpError("invalid_argument", "одна связь на идентичность источника")
        existing = [r for r in st.records if r.get("type") == "ingest_budget_link" and
                    r.get("target_id") == ingest_id]
        reused = any(r["source_links"] == normalized for r in existing)
        if not reused:
            if ing.finished or ing.cancelled or ing.pages or unresolved_ingest_writes(log, ingest_id):
                raise OpError("operation_incomplete", "нужен активный ingest до записи страниц")
            if not source_versions_current(ctx.root, ing):
                raise OpError("version_conflict", "текущие файлы источников изменились")
            if any(r.get("scope") == "ingest" and r.get("target_id") == ingest_id and
                   r.get("event") in ("script_run", "model_send", "extension") for r in st.records):
                raise OpError("operation_incomplete", "учёт проверок целевого ingest уже начат")
            if existing:
                raise OpError("already_exists", "связь ingest уже установлена; изменение запрещено")
            for link in normalized:
                if any(old["identity"] == link["identity"] and
                       old["current_sha256"] == link["current_sha256"]
                       for r in st.records if r.get("type") == "ingest_budget_link"
                       for old in r["source_links"]):
                    raise OpError("already_exists", "у текущей версии уже есть связь бюджета")
                nodes = ingest_budget_nodes(st, link["identity"], link["current_sha256"])
                if (link["identity"], link["previous_sha256"]) in nodes:
                    raise OpError("already_exists", "версии уже в одном бюджете; цикл не нужен")
            append(ctx.journal_path, st, [{"type": "ingest_budget_link", "scope": "ingest",
                   "target_id": ingest_id, "source_links": normalized,
                   "owner_statement": owner_statement}])
        res.done("связь бюджета записана" if not reused else "существующая связь прочитана")
        res.data.update({"ingest_id": ingest_id, "reused": reused,
                         "budget_links": ingest_budget_links(st, log, ingest_id),
                         "attempts": ingest_attempts_info(st, log, ingest_id,
                             ctx.limits["lint_script_runs_per_ingest"]),
                         "unknown_model_outcomes": ingest_unknown_outcomes(
                             st, log, ingest_id, include_acknowledged=True)})
    res.warn("Новая попытка не разрешена; заявление владельца не является независимым доказательством согласия")


def review_extend(res, ctx: CheckerCtx, scope: str, target_id: str, owner_statement: str):
    if scope != "ingest":
        raise OpError("invalid_argument", "scope: ingest (ingest_id)")
    if not isinstance(owner_statement, str) or not owner_statement.strip():
        raise OpError("confirmation_required", "owner_statement обязателен")
    log = parse_log(ctx.root / "wiki" / "log.md")
    require_ok(log)
    if target_id not in ingest_states(log):
        raise OpError("not_found", "ingest не найден", target_id)
    base = ctx.limits["lint_script_runs_per_ingest"]
    with ctx.lock():
        st = ctx.journal()
        if not st.ok:
            raise OpError("operation_incomplete", "журнал проверок повреждён")
        unk = ingest_unknown_outcomes(st, log, target_id)
        append(ctx.journal_path, st, [{
            "type": "attempt", "event": "extension", "scope": scope, "target_id": target_id,
            "owner_statement": owner_statement.strip()[:2000],
            "unknown_outcomes_acknowledged": [u["review_id"] for u in unk]}])
        res.done("разрешение записано")
        res.data["attempts"] = ingest_attempts_info(st, log, target_id, base)
    if unk:
        res.warn("неизвестные исходы остаются учтёнными в счётчике: "
                 + ", ".join(u["review_id"] for u in unk))


# список проверок задачи

def _finding_counts(summary) -> dict:
    from .secondopinion import finding_marks
    assigned = finding_marks(summary)
    ids = [f.get("finding_id") for f in summary["findings"]]
    correct = sum(1 for i in ids if (assigned.get(i) or {}).get("mark") == "correct")
    false = sum(1 for i in ids if (assigned.get(i) or {}).get("mark") == "false")
    return {"findings": len(ids), "marked_correct": correct, "marked_false": false,
            "unmarked": len(ids) - correct - false}


def task_reviews(root: Path, st, task_id: str) -> list[dict]:
    """Проверки задачи из журнала: вторые мнения, консультации, архивные записи, прежние
    plan_review."""
    from .secondopinion import SCOPE, material_current, opinion_status
    from .consult import SCOPE as CONSULT_SCOPE, task_review_item
    order, seen = [], set()
    for r in st.records:
        rid = r.get("review_id")
        if rid and rid not in seen and r.get("target_id") == task_id and \
                r.get("scope") in ("verify", SCOPE, CONSULT_SCOPE):
            seen.add(rid)
            order.append(rid)
    out = []
    for rid in order:
        s = review_summary(st, rid)
        recs = review_records(st, rid)
        first = recs[0]
        item = {"review_id": rid, "at": first.get("at"), **_finding_counts(s)}
        if s["scope"] == CONSULT_SCOPE:
            item.update(task_review_item(root, task_id, s, recs))
        elif s["scope"] == SCOPE:
            send = next((x for x in recs if x.get("event") == "model_send"), {})
            opinion = next((x for x in reversed(recs) if x.get("type") == "opinion"), None)
            item.update(kind=SCOPE, question=send.get("question"), status=opinion_status(s, opinion),
                        verdict=None,
                        materials=[{"kind": m.get("kind"), "ref": m.get("ref"),
                                    "sha256": m.get("sha256"),
                                    **material_current(root, task_id, m)}
                                   for m in send.get("materials") or []])
        else:
            v = s["verdict_record"] or {}
            mode = v.get("mode") or first.get("mode")
            versions = s["versions"] or {}
            if mode == "plan":
                item["kind"] = "plan_review"
                mats = [{"kind": "plan", "ref": task_id,
                         "sha256": versions.get("plan_sha256")}]
            else:
                item["kind"] = "result_verify"
                item["mode"] = mode
                if v.get("question") or first.get("question"):
                    item["question"] = v.get("question") or first.get("question")
                mats = [{"kind": "result", "ref": task_id,
                         "sha256": versions.get("content_sha256")}]
            item["verdict"] = s["verdict"]
            item["status"] = s["verdict"] or ("unknown" if s["model_request"] == "unknown"
                                              else "no_verdict")
            item["materials"] = [{**m, **material_current(root, task_id, m)} for m in mats]
        cur = [m["current"] for m in item["materials"]]
        item["materials_current"] = all(cur) if cur and None not in cur else (
            False if False in cur else None)
        out.append(item)
    return out
