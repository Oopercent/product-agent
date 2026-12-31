"""Запись проверок в личный и общий журналы."""
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import append_line, canonical_json, local_date, record_sha256, utc_now_iso
from wikicore.formats.journal import PERSONAL, TEAM, JournalState, parse_single, personal_path, translate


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
        out = _append_local(path, local, [translate(r, reverse) for r in recs])
        out = [translate(r, aliases) for r in out]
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


def new_review_id(st: JournalState) -> str:
    from wikicore.base.identifiers import short_day, suffix
    day = short_day(local_date())
    pref = f"RV-{day}-"
    ids = {r.get("review_id") for r in st.records
           if str(r.get("review_id", "")).startswith(pref)}
    counter = max((int(i.split("-")[2]) for i in ids if i.split("-")[2].isdigit()), default=0)
    return f"{pref}{counter + 1:03d}{suffix()}"


def outcome_record(scope, target_id, rid, reply, obj) -> dict:
    status = reply.status
    rec = {"type": "attempt", "event": "model_outcome", "scope": scope,
           "target_id": target_id, "review_id": rid, "status": status}
    if reply.detail:
        rec["detail"] = reply.detail[:300]
    if reply.usage:
        rec["usage"] = reply.usage
    if reply.diagnostics:
        rec["diagnostics"] = reply.diagnostics
    if status == "received" and obj is None:
        rec["parse"] = "failed"
    return rec
