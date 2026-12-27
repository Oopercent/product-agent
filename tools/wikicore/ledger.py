"""Серверный учёт в wiki/log.md и реестр wiki/SOURCES.md.

Каждая техническая запись — одна строка
    <!-- product-agent-record {canonical json} -->
с полями seq, prev (sha предыдущей записи), sha256. Цепочка
seq/prev/sha позволяет обнаружить повреждение или удаление записей; при
повреждении запись останавливается. Заголовки
`## [дата] тип название` добавляются для читаемости журнала.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .errors import OpError
from .lintversion import current_lint
from .fsutil import append_line, atomic_replace, canonical_json, local_date, record_sha256, \
    sha256_bytes, utc_now_iso

from .legacy import NAMES
PREFIXES = tuple(f"<!-- {n}-record " for n in NAMES)
REC_PREFIX = "<!-- product-agent-record "
REC_SUFFIX = " -->"
LOG_HEADER = ("# Журнал wiki\n\nХронологический журнал. Скрытые служебные строки формирует "
              "сервер проекта; вручную их не изменять.\n")


@dataclass
class LogState:
    records: list[dict] = field(default_factory=list)
    last_sha: str | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def next_seq(self) -> int:
        return (self.records[-1]["seq"] + 1) if self.records else 1


def parse_log(path: Path) -> LogState:
    st = LogState()
    if not path.exists():
        return st
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        st.problems.append("log.md не в UTF-8")
        return st
    prev = None
    for lineno, line in enumerate(text.split("\n"), 1):
        s = line.rstrip("\r")
        prefix = next((p for p in PREFIXES if s.startswith(p)), None)
        if not prefix:
            if any(p.strip() in s for p in PREFIXES):
                st.problems.append(f"строка {lineno}: искажённая серверная запись")
            continue
        if not s.endswith(REC_SUFFIX):
            st.problems.append(f"строка {lineno}: незавершённая серверная запись")
            continue
        try:
            rec = json.loads(s[len(prefix):-len(REC_SUFFIX)])
        except json.JSONDecodeError:
            st.problems.append(f"строка {lineno}: запись не разбирается как JSON")
            continue
        if not isinstance(rec, dict) or rec.get("sha256") != record_sha256(rec):
            st.problems.append(f"строка {lineno}: контрольная сумма записи не совпадает")
            continue
        exp_seq = (st.records[-1]["seq"] + 1) if st.records else 1
        if rec.get("seq") != exp_seq or rec.get("prev") != prev:
            st.problems.append(f"строка {lineno}: нарушена последовательность записей "
                               f"(ожидалась seq {exp_seq})")
        st.records.append(rec)
        prev = rec["sha256"]
    st.last_sha = prev
    return st


def require_ok(st: LogState) -> None:
    if not st.ok:
        raise OpError("operation_incomplete",
                      "серверный учёт log.md повреждён; запись остановлена до разбора владельцем",
                      {"problems": st.problems[:20]})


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


# SOURCES.md

SOURCES_HEADER = ("# Реестр источников\n\nОбработанные версии источников. Формирует сервер "
                  "проекта после допустимого lint; вручную не редактировать.\n\n"
                  "| Источник | SHA-256 | Ingest |\n|---|---|---|\n")
_ROW = re.compile(r"^\|\s*`?([^|`]+?)`?\s*\|\s*([0-9a-f]{64})\s*\|\s*([^|]*?)\s*\|\s*$")


def parse_sources(path: Path) -> tuple[dict[str, dict], list[str]]:
    entries: dict[str, dict] = {}
    problems: list[str] = []
    if not path.exists():
        return entries, problems
    text = path.read_text(encoding="utf-8")
    for lineno, line in enumerate(text.split("\n"), 1):
        s = line.rstrip("\r")
        if not s.startswith("|") or s.startswith("|---") or s.startswith("| Источник"):
            continue
        m = _ROW.match(s)
        if not m:
            problems.append(f"SOURCES.md строка {lineno}: не разбирается")
            continue
        p = m.group(1).strip()
        if p in entries:
            problems.append(f"SOURCES.md: повтор источника {p}")
        entries[p] = {"path": p, "sha256": m.group(2), "ingest_id": m.group(3).strip()}
    return entries, problems


def render_sources(entries: dict[str, dict]) -> bytes:
    rows = [f"| `{e['path']}` | {e['sha256']} | {e.get('ingest_id') or ''} |"
            for _, e in sorted(entries.items())]
    return (SOURCES_HEADER + "\n".join(rows) + ("\n" if rows else "")).encode("utf-8")


def write_sources(path: Path, entries: dict[str, dict]) -> str:
    return atomic_replace(path, render_sources(entries))


# состояние ingest

@dataclass
class IngestState:
    ingest_id: str
    begin: dict
    sources: list[dict]
    pages: dict[str, dict] = field(default_factory=dict)      # имя -> последняя запись итога
    dangling: list[dict] = field(default_factory=list)        # намерения без итога
    stages: list[dict] = field(default_factory=list)
    finished: dict | None = None
    prepared: dict | None = None
    lint: dict | None = None
    lint_requested: dict | None = None
    cancelled: dict | None = None


def approved_source_moves(root, states):
    """Пути в неизменённых approved после подтверждённых переносов с правкой."""
    moves = {}
    for ing in states.values():
        if ing.cancelled:
            continue
        for source in ing.sources:
            old = source.get("previous_registration", {}).get("path")
            new = source["path"]
            if old and old != new:
                for prior, target in list(moves.items()):
                    if target == old:
                        moves[prior] = new
                moves[old] = new
    return {old: new for old, new in moves.items() if not (root / old).exists()}


def source_identity(ing: IngestState, source: dict) -> str:
    return source.get("identity") or f"{ing.ingest_id}:{source['path']}"


def source_versions(ing: IngestState) -> list[dict]:
    return sorted([{"path": s["path"], "sha256": s["sha256"]} for s in ing.sources],
                  key=lambda s: s["path"])


def source_versions_current(root: Path, ing: IngestState) -> bool:
    return all((root / s["path"]).is_file() and
               file_sha_or_none(root / s["path"]) == s["sha256"] for s in ing.sources)


def ingest_verdict(st, ing: IngestState, pages_sha256: str) -> dict | None:
    # Один pages_sha256 не подтверждает версии источников.
    prepared = ing.prepared or {}
    return next((r for r in reversed(st.records) if r.get("type") == "verdict" and
                 r.get("scope") == "ingest" and r.get("target_id") == ing.ingest_id and
                 current_lint(r.get("versions") or {}) and
                 (not prepared.get("staged_catalog") or
                  (r.get("versions") or {}).get("catalog_sha256") == prepared.get("graph_sha256")) and
                 (r.get("versions") or {}).get("pages_sha256") == pages_sha256 and
                 (r.get("versions") or {}).get("sources") == source_versions(ing)), None)


def ingest_states(st: LogState) -> dict[str, IngestState]:
    out: dict[str, IngestState] = {}
    intents: dict[int, dict] = {}
    last_results = {r["intent_seq"]: r for r in st.records if r.get("type") == "write_result"}
    for r in st.records:
        t = r.get("type")
        iid = r.get("ingest_id")
        if t == "ingest_begin":
            s = IngestState(iid, r, r["sources"])
            previous = out.get(r.get("continues"))
            if previous:
                s.pages.update(previous.pages)
            out[iid] = s
        elif t == "write_intent":
            intents[r["seq"]] = r
        elif t == "write_result":
            if last_results[r["intent_seq"]] is not r:
                continue
            it = intents.get(r["intent_seq"])
            if it and it.get("ingest_id") in out and r.get("status") in ("written", "recovered",
                                                                          "diverged"):
                s = out[it["ingest_id"]]
                prev = s.pages.get(it["page"])
                if prev is None or r["intent_seq"] >= prev.get("intent_seq", 0):
                    s.pages[it["page"]] = r
        elif t == "approval" and r.get("op") == "amend":
            # Include the exact approved revision in the ingest lint set.
            for active in out.values():
                if active.finished or active.cancelled:
                    continue
                if any(p["page"] == "wiki/" + r["page"]
                       for p in active.begin.get("related_pages", [])):
                    active.pages[r["page"]] = {"status": "amended", "intent_seq": r["seq"],
                                               "ingest_id": active.ingest_id,
                                               "sha256_after": r["page_sha256"]}
        elif t == "page_reviewed" and iid in out:
            out[iid].pages[r["page"]] = {**r, "status": "reviewed", "intent_seq": r["seq"]}
        elif t == "ingest_stage" and iid in out:
            s = out[iid]
            s.stages.append(r)
            if r["stage"] == "sources_prepared":
                s.prepared = r
            elif r["stage"] == "lint_requested":
                s.lint_requested = r
            elif r["stage"] == "lint_result":
                s.lint = r
            elif r["stage"] == "finished":
                s.finished = r
            elif r["stage"] == "cancelled":
                s.cancelled = r
    resolved = {r.get("intent_seq") for r in st.records if r.get("type") == "write_result"}
    for seq, it in intents.items():
        if seq in resolved:
            continue
        if it.get("ingest_id") in out:
            out[it["ingest_id"]].dangling.append(it)
    return out


def unresolved_ingest_writes(st: LogState, ingest_id: str) -> list[dict]:
    results = {r["intent_seq"]: r for r in st.records if r.get("type") == "write_result"}
    return [r for r in st.records if r.get("type") == "write_intent" and
            r.get("ingest_id") == ingest_id and
            results.get(r["seq"], {}).get("status") not in ("written", "recovered", "not_written")]


def ingest_lineage(log: LogState, ingest_id: str) -> list[str]:
    states = ingest_states(log)
    ids = []
    while ingest_id in states and ingest_id not in ids:
        ids.append(ingest_id)
        ingest_id = states[ingest_id].begin.get("continues")
    return ids


def dangling_intents(st: LogState) -> list[dict]:
    intents: dict[int, dict] = {}
    for r in st.records:
        if r.get("type") == "write_intent":
            intents[r["seq"]] = r
        elif r.get("type") == "write_result":
            intents.pop(r.get("intent_seq"), None)
    return list(intents.values())


def file_sha_or_none(p: Path) -> str | None:
    return sha256_bytes(p.read_bytes()) if p.exists() else None


def ingest_page_set(wiki: Path, ing: IngestState) -> tuple[list[list], str]:
    """Серверный набор страниц ingest: фактически записанные страницы и их текущие хэши.

    Возвращает пары [имя, sha|None] и хэш набора. Отсутствующая
    страница даёт sha None — это видно проверке, страница не выпадает из набора.
    """
    from .fsutil import pages_set_sha256
    pairs = [[name, file_sha_or_none(wiki / name)] for name in sorted(ing.pages)]
    return pairs, pages_set_sha256(pairs)


def last_page_sha(st: LogState) -> dict[str, str]:
    """Последний учтённый сервером хэш каждой страницы (по всем контекстам)."""
    intents = {}
    out: dict[str, str] = {}
    for r in st.records:
        if r.get("type") == "write_intent":
            intents[r["seq"]] = r
        elif r.get("type") == "write_result":
            it = intents.get(r.get("intent_seq"))
            if it and r.get("sha256_after"):
                out[it["page"]] = r["sha256_after"]
    return out
