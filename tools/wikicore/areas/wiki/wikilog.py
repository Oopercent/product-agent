"""Запись журнала wiki и реестра обработанных источников."""
from pathlib import Path

from wikicore.base.fsutil import (append_line, atomic_replace, canonical_json, local_date, record_sha256,
                     utc_now_iso)
from wikicore.formats.ledger import LOG_HEADER, REC_PREFIX, REC_SUFFIX, LogState, render_sources, require_ok


def append_records(path: Path, st: LogState, recs: list[dict], heading: str | None = None, *, atomic=False
                   ) -> list[dict]:
    """Добавить записи под удерживаемой вызывающим блокировкой wiki."""
    require_ok(st)
    lines = []
    if not path.exists():
        lines.append(LOG_HEADER)
    if heading:
        lines.append(f"\n## [{local_date()}] {heading}\n")
    out = []
    for r in recs:
        rec = dict(r)
        rec.setdefault("at", utc_now_iso())
        rec["seq"] = st.next_seq
        rec["prev"] = st.last_sha
        rec.pop("sha256", None)
        rec["sha256"] = record_sha256(rec)
        lines.append(REC_PREFIX + canonical_json(rec) + REC_SUFFIX + "\n")
        st.records.append(rec)
        st.last_sha = rec["sha256"]
        out.append(rec)
    if atomic:
        original = path.read_bytes() if path.exists() else b""
        atomic_replace(path, original + "".join(lines).encode("utf-8"))
    else:
        append_line(path, "".join(lines))
    return out


def write_sources(path: Path, entries: dict[str, dict]) -> str:
    return atomic_replace(path, render_sources(entries))
