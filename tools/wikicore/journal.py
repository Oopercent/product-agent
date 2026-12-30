"""Журнал проверок workspace/verdicts/journal.jsonl и workspace/verdicts_personal/journal.jsonl.

Только добавление; пишет только код проверок (checkops, secondopinion; lint ingest —
внутри процесса project тем же кодом). Сервер проекта читает журнал для статуса
ingest и для списка проверок задачи (task_read/task_status). Каждая строка — запись с
seq/prev/sha256 (цепочка как в log.md), повреждение останавливает запись.

Типы записей (поле type):
  attempt  — попытки и технические события; поле event:
             script_run    состоявшийся запуск скриптовой части (A для ingest);
             model_send    намерение отправки внешнего модельного запроса;
             model_outcome исход отправки: received | not_sent | error | unknown;
             extension     дополнительный запуск, разрешённый владельцем (E, Et).
  verdict  — вердикт и охват по review_id.
  opinion  — итог второго мнения (scope=second_opinion): статус без вердикта.
  consult  — итог консультации с Codex (scope=consult): статус, полный ответ, утверждения
             со сверкой выдержек; без вердикта и без замечаний для отметки.
  finding  — нормализованное замечание (скриптовое или модельное).
  mark     — отметка владельца «верно»/«ложно».
  ingest_budget_link — явное объединение бюджетов версий источников, без новой попытки.
Полный модельный запрос, выдержки пакета и копия handoff не сохраняются.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .errors import OpError
from .fsutil import append_line, canonical_json, record_sha256, utc_now_iso

JOURNAL_NAME = "journal.jsonl"
BASE_LIMIT = 3


@dataclass
class JournalState:
    records: list[dict] = field(default_factory=list)
    last_sha: str | None = None
    problems: list[str] = field(default_factory=list)
    personal_aliases: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def next_seq(self) -> int:
        return (self.records[-1]["seq"] + 1) if self.records else 1


PERSONAL = {"verify", "second_opinion", "consult"}
TEAM = {"wiki", "ingest"}


def personal_path(path):
    return path.parent.with_name("verdicts_personal") / JOURNAL_NAME


def _translate(rec, mapping):
    if not mapping:
        return rec
    item = rec.copy()
    for key in ("review_id", "retry_of", "unknown_outcomes_acknowledged"):
        value = item.get(key)
        if isinstance(value, list):
            item[key] = [mapping.get(i, i) for i in value]
        elif isinstance(value, str):
            item[key] = mapping.get(value, value)
    if isinstance(item.get("retry_receipt"), dict):
        item["retry_receipt"] = _translate(item["retry_receipt"], mapping)
    return item


def parse_journal(path: Path) -> JournalState:
    shared = parse_single(path)
    if path.parent.name != "verdicts":
        return shared
    private = parse_single(personal_path(path))
    ids = {r["review_id"] for r in shared.records if r.get("review_id")}
    # Alias only in the merged view. A leading zero never changes the next counter.
    personal = {r["review_id"] for r in private.records if r.get("review_id")}
    used = ids | personal
    aliases = {}
    for rid in sorted(ids & personal):
        parts = rid.split("-")
        if len(parts) < 3:
            shared.problems.append("некорректный номер проверки")
            continue
        while "-".join(parts) in used:
            parts[2] = "0" + parts[2]
        aliases[rid] = "-".join(parts)
        used.add(aliases[rid])
    shared.personal_aliases = aliases
    shared.records.extend(_translate(r, aliases) for r in private.records)
    shared.problems.extend(private.problems)
    return shared


def parse_single(path: Path) -> JournalState:
    st = JournalState()
    if not path.exists():
        return st
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        st.problems.append("journal.jsonl не в UTF-8")
        return st
    prev = None
    for lineno, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            st.problems.append(f"строка {lineno}: не JSON")
            continue
        if not isinstance(rec, dict) or rec.get("sha256") != record_sha256(rec):
            st.problems.append(f"строка {lineno}: контрольная сумма не совпадает")
            continue
        exp = (st.records[-1]["seq"] + 1) if st.records else 1
        if rec.get("seq") != exp or rec.get("prev") != prev:
            st.problems.append(f"строка {lineno}: нарушена последовательность (ожидалась seq {exp})")
        st.records.append(rec)
        prev = rec["sha256"]
    st.last_sha = prev
    return st


def append(path: Path, st: JournalState, recs: list[dict]) -> list[dict]:
    """Добавить записи под удерживаемой вызывающим блокировкой журнала."""
    if not st.ok:
        raise OpError("operation_incomplete",
                      "журнал проверок повреждён; запись остановлена до разбора владельцем",
                      {"problems": st.problems[:20]})
    if path.parent.name == "verdicts" and recs:
        ids = {r["review_id"] for r in recs if r.get("review_id")}
        scopes = {r["scope"] for r in recs if r.get("scope")}
        scopes.update(r["scope"] for r in st.records if r.get("scope")
                      and r.get("review_id") in ids)
        if any(len({r["scope"] for r in st.records + recs
                    if r.get("review_id") == rid and r.get("scope")}) > 1 for rid in ids):
            raise OpError("operation_incomplete", "номер проверки уже занят другой областью")
        if scopes & TEAM and scopes & PERSONAL:
            by_id = {r["review_id"]: r["scope"] for r in st.records + recs
                     if r.get("review_id") and r.get("scope")}
            groups = ([], [])
            for r in recs:
                kind = r.get("scope") or by_id.get(r.get("review_id"))
                if kind not in TEAM | PERSONAL:
                    raise OpError("operation_incomplete", "неизвестная область проверки")
                groups[kind in PERSONAL].append(r)
            return [record for group in groups if group for record in append(path, st, group)]
        if scopes - TEAM - PERSONAL:
            raise OpError("operation_incomplete", "неоднозначная область проверки")
        if scopes & PERSONAL:
            path = personal_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        local = parse_single(path)
        if not local.ok:
            raise OpError("operation_incomplete", "повреждён журнал проверок")
        aliases = st.personal_aliases if scopes & PERSONAL else {}
        reverse = {v: k for k, v in aliases.items()}
        out = _append_local(path, local, [_translate(r, reverse) for r in recs])
        out = [_translate(r, aliases) for r in out]
        st.records.extend(out)
        return out
    return _append_local(path, st, recs)


def _append_local(path, st, recs):
    out, lines = [], []
    for r in recs:
        rec = dict(r)
        rec.setdefault("at", utc_now_iso())
        rec["seq"] = st.next_seq
        rec["prev"] = st.last_sha
        rec.pop("sha256", None)
        rec["sha256"] = record_sha256(rec)
        lines.append(canonical_json(rec) + "\n")
        st.records.append(rec)
        st.last_sha = rec["sha256"]
        out.append(rec)
    append_line(path, "".join(lines))
    return out


# подсчёты

def script_runs(st: JournalState, scope: str, target_id: str) -> int:
    return sum(1 for r in st.records if r.get("type") == "attempt"
               and r.get("event") == "script_run" and r.get("scope") == scope
               and r.get("target_id") == target_id)


def extensions(st: JournalState, scope: str, target_id: str) -> int:
    return sum(1 for r in st.records if r.get("type") == "attempt"
               and r.get("event") == "extension" and r.get("scope") == scope
               and r.get("target_id") == target_id)


def model_sent(st: JournalState, scope: str, target_id: str) -> int:
    """Отправленные модельные обращения: намерение без исхода not_sent учитывается."""
    not_sent = {r.get("review_id") for r in st.records if r.get("type") == "attempt"
                and r.get("event") == "model_outcome" and r.get("status") == "not_sent"}
    return sum(1 for r in st.records if r.get("type") == "attempt"
               and r.get("event") == "model_send" and r.get("scope") == scope
               and r.get("target_id") == target_id and r.get("review_id") not in not_sent)


def ingest_budget_nodes(st: JournalState, identity: str, sha256: str) -> set[tuple[str, str]]:
    """Версии одного бюджета; связь симметрична, SHA источников не переписывается."""
    nodes = {(identity, sha256)}
    edges = [(link["identity"], link["current_sha256"], link["previous_sha256"])
             for r in st.records if r.get("type") == "ingest_budget_link"
             for link in r["source_links"]]
    changed = True
    while changed:
        changed = False
        for ident, current, previous in edges:
            a, b = (ident, current), (ident, previous)
            if (a in nodes or b in nodes) and not {a, b} <= nodes:
                nodes.update((a, b))
                changed = True
    return nodes


def ingest_budget_ids(st: JournalState, states, source, ing) -> set[str]:
    from .ledger import source_identity
    nodes = ingest_budget_nodes(st, source_identity(ing, source), source["sha256"])
    return {i.ingest_id for i in states.values() if any(
        (source_identity(i, s), s["sha256"]) in nodes for s in i.sources)}


def ingest_budget_links(st: JournalState, log, ingest_id: str) -> list[dict]:
    from .ledger import ingest_states, source_identity
    ing = ingest_states(log)[ingest_id]
    nodes = set().union(*(ingest_budget_nodes(st, source_identity(ing, s), s["sha256"])
                          for s in ing.sources))
    return [dict(r) for r in st.records if r.get("type") == "ingest_budget_link" and any(
            (link["identity"], link["current_sha256"]) in nodes for link in r["source_links"])]


def ingest_attempts_info(st: JournalState, log, ingest_id: str, base=BASE_LIMIT) -> dict:
    """Лимит по логическому источнику/версии, вычисляется из существующих журналов."""
    from .ledger import ingest_states, source_identity
    states = ingest_states(log)
    ing = states[ingest_id]
    known_limit = type(base) is int and 1 <= base <= 20
    rows = []
    for source in ing.sources:
        identity = source_identity(ing, source)
        ids = ingest_budget_ids(st, states, source, ing)
        used = sum(script_runs(st, "ingest", iid) for iid in ids)
        ext = sum(extensions(st, "ingest", iid) for iid in ids)
        rows.append({"path": source["path"], "sha256": source["sha256"], "identity": identity,
                     "ingest_ids": sorted(ids), "used": used, "extensions": ext,
                     "allowed": base + ext if known_limit else None,
                     "available": max(0, base + ext - used) if known_limit else None})
    limiting = min(rows, key=lambda r: r["available"]) if known_limit else None
    return {"counter": "A (скриптовые запуски по источнику/версии)",
            "status": "known" if known_limit else "unknown",
            "base_limit": base if known_limit else None,
            **({k: limiting[k] for k in ("used", "extensions", "allowed", "available")}
               if limiting is not None else {"used": None, "extensions": None,
                                             "allowed": None, "available": None}),
            **({} if known_limit else {"reason": "применимый базовый лимит checker не загружен; "
                                      "расход доступен отдельно по источникам"}),
            "sources": rows}


def ingest_unknown_outcomes(st: JournalState, log, ingest_id: str, *, include_acknowledged=False):
    from .ledger import ingest_lineage, ingest_states, source_identity
    ids = set(ingest_lineage(log, ingest_id))
    states = ingest_states(log)
    ing = states[ingest_id]
    for source in ing.sources:
        if len(ingest_budget_nodes(st, source_identity(ing, source), source["sha256"])) > 1:
            for iid in ingest_budget_ids(st, states, source, ing):
                ids.update(ingest_lineage(log, iid))
    outcomes = {r.get("review_id"): r.get("status") for r in st.records
                if r.get("type") == "attempt" and r.get("event") == "model_outcome"}
    acknowledged = {rid for r in st.records if r.get("type") == "attempt" and
                    r.get("event") == "extension" and r.get("scope") == "ingest" and
                    r.get("target_id") in ids for rid in r.get("unknown_outcomes_acknowledged", [])}
    return [{"review_id": r["review_id"], "ingest_id": r["target_id"], "at": r.get("at"),
             "status": "unknown", "acknowledged": r["review_id"] in acknowledged}
            for r in st.records if r.get("type") == "attempt" and
            r.get("event") == "model_send" and r.get("scope") == "ingest" and
            r.get("target_id") in ids and outcomes.get(r["review_id"], "unknown") == "unknown"
            and (include_acknowledged or r["review_id"] not in acknowledged)]


def review_records(st: JournalState, review_id: str) -> list[dict]:
    return [r for r in st.records if r.get("review_id") == review_id]


def review_summary(st: JournalState, review_id: str) -> dict | None:
    recs = review_records(st, review_id)
    if not recs:
        return None
    verdict = next((r for r in reversed(recs) if r.get("type") == "verdict"), None)
    sends = [r for r in recs if r.get("type") == "attempt" and r.get("event") == "model_send"]
    outcomes = [r for r in recs if r.get("type") == "attempt" and r.get("event") == "model_outcome"]
    model_state = "not_requested"
    if sends:
        model_state = outcomes[-1]["status"] if outcomes else "unknown"
    first = recs[0]
    return {
        "review_id": review_id,
        "scope": first.get("scope"),
        "target_id": first.get("target_id"),
        "verdict": verdict.get("verdict") if verdict else None,
        "versions": (verdict or first).get("versions"),
        "verdict_record": verdict,
        "model_request": model_state,
        "findings": [r for r in recs if r.get("type") == "finding"],
        "marks": [r for r in recs if r.get("type") == "mark"],
    }


def unknown_outcomes(st: JournalState, scope: str, target_id: str) -> list[dict]:
    """Модельные отправки без исхода (или с исходом unknown) — неизвестные платные исходы.

    Неизвестный исход остаётся в счётчике попыток. Для новых записей он закрыт
    после отправки с явной ссылкой retry_of. Прежнее продление (без retry_receipt)
    закрывало все более ранние неизвестные исходы по той же области и цели.
    """
    outcome = {}
    for r in st.records:
        if r.get("type") == "attempt" and r.get("event") == "model_outcome":
            outcome[r.get("review_id")] = r.get("status")
    last_ext = max((r["seq"] for r in st.records if r.get("type") == "attempt"
                    and r.get("event") == "extension" and "retry_receipt" not in r
                    and r.get("scope") == scope and r.get("target_id") == target_id), default=0)
    acknowledged = {rid for r in st.records if r.get("event") == "model_send"
                    and r.get("scope") == scope and r.get("target_id") == target_id
                    for rid in r.get("retry_of", [])}
    return [{"review_id": r.get("review_id"), "at": r.get("at"),
             "status": outcome.get(r.get("review_id"), "no_outcome_recorded")}
            for r in st.records
            if r.get("type") == "attempt" and r.get("event") == "model_send"
            and r.get("scope") == scope and r.get("target_id") == target_id
            and outcome.get(r.get("review_id"), "unknown") == "unknown"
            and r["seq"] > last_ext and r["review_id"] not in acknowledged]
