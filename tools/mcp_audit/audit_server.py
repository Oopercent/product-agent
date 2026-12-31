"""Самостоятельный MCP: один инструмент и три действия навыка. Только папка аудита."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

sys.dont_write_bytecode = True
from mcp_audit.common import AuditError, Store, audit_output, digest, load_settings, require
from mcp_audit.discovery import discover_sources, read_material, source_pages
from mcp_audit.state import (approve_plan, check_versions, create_iteration, edit_plan, next_batch,
                                    plan_hash, prepare_questions, reset_source, resume_batch,
                                    save_source_result)
from mcp_audit.checker import audit_check_answers, current_instructions
from mcp_audit.report import case_id, close_batch, render_report, result_rows
from wikicore.errors import OpError
from wikicore.fsutil import file_lock
from wikicore.mcpheartbeat import run_with_heartbeat

OPERATIONS = Literal["discover", "create_plan", "edit_plan", "read_state", "approve_plan", "status", "next_batch", "read",
                     "prepare_questions", "check_answers", "save_result", "close_batch", "collect_patterns",
                     "recalculate", "record_usage", "resume_batch"]


class Audit:
    def __init__(self, settings, post=None):
        self.settings = settings
        self.post = post

    def call(self, operation, iteration=None, data=None):
        if (self.settings.vault.workspace / "ingest_audit").exists():
            raise AuditError("operation_incomplete", "Найдена workspace/ingest_audit. Повторите setup.")
        from wikicore.config import checks_problem
        if self.settings.service is None and checks_problem():
            raise AuditError("dependency_unavailable", checks_problem())
        data = data or {}
        require(isinstance(data, dict), "data: нужен JSON-объект")
        if operation == "discover":
            return discover_sources(self.settings)
        require(iteration or self.settings.iteration, "Укажите название итерации")
        iteration = iteration or self.settings.iteration
        if operation == "create_plan":
            result = create_iteration(self.settings, iteration, data.get("sources"), data.get("from_iteration"))
            render_report(self.settings, Store(self.settings, iteration))
            return result
        store = Store(self.settings, iteration)
        require(store.exists("plan.json"), "Итерация не создана", "not_found")
        # Зафиксированные параметры запуска не меняются вслед за общей конфигурацией.
        saved = store.read("settings.json")
        saved["output"] = audit_output(saved["output"])
        require(saved["output"] == self.settings.output, "Папка итерации не совпадает с настройками")
        settings = replace(self.settings, **{k: saved[k] for k in SAVED_SETTINGS})
        store = Store(settings, iteration)
        with (nullcontext() if operation in UNLOCKED else file_lock(store.path("product-agent-audit.lock"))):
            handler = OPERATION_HANDLERS.get(operation)
            if handler is None:
                raise AuditError("invalid_argument", "Неизвестная операция")
            return handler(self, Context(settings, store, saved, data))

    def result(self, *args, **kwargs):
        try:
            return {"outcome": "completed", "data": self.call(*args, **kwargs)}
        except AuditError as exc:
            return {"outcome": exc.outcome or ("unknown" if exc.code == "outcome_unknown" else "not_applied"),
                    "error": {"code": exc.code, "message": str(exc)}, "diagnostics": exc.diagnostics}
        except OpError as exc:
            return {"outcome": "partial", "error": {"code": exc.code, "message": "Ошибка библиотеки проекта"},
                    "diagnostics": {"error_type": "OpError"}}
        except Exception as exc:
            # Не включать строку исключения: в ней могут оказаться данные запроса.
            return {"outcome": "partial", "error": {"code": "operation_incomplete", "message": type(exc).__name__},
                    "warnings": ["Прочитайте status перед повтором: отдельные записи могли сохраниться."]}


@dataclass(frozen=True)
class Context:
    """Параметры операции существующей итерации: зафиксированные настройки и хранилище."""
    settings: Any
    store: Store
    saved: dict
    data: dict


SAVED_SETTINGS = ("batch_size", "min_questions", "max_questions", "short_min", "short_max",
                  "requests_per_source_batch", "read_chars", "tariff")
UNLOCKED = ("status", "read_state")
STATE_KINDS = ("plan", "package", "answers", "check", "result", "calls", "types", "other_cases", "failures")
SOURCE_STATE_DIRS = {"package": "packages", "answers": "answers", "check": "checks", "result": "results"}
JOURNAL_KINDS = ("calls", "failures", "other_cases")
STATE_CONSISTENCY = "Наблюдение нескольких атомарных файлов, не транзакционный снимок."


def _other_cases(store, plan, batch_id=None):
    return [{"key": case_id(s["path"], a["question_id"], r["batch_id"]),
             "source": s["path"], "description": a.get("other_description")}
            for s, r in result_rows(store, plan)
            if batch_id is None or r["batch_id"] == batch_id
            for a in r["analyses"] if a["loss_type"] == "другое"]


def _source_states(store, plan, directory):
    names = {s["path"]: directory + "/" + store.key(s["path"]) + ".json" for s in plan["sources"]}
    return {path: store.read(name) for path, name in names.items() if store.exists(name)}


def _journal_state(store, kind, source, record_id, batch_id):
    if kind == "other_cases":
        plan = store.read("plan.json")
        if source is not None:
            plan["sources"] = [s for s in plan["sources"] if s["path"] == source]
        rows = _other_cases(store, plan, batch_id)
    else:
        rows = store.records(kind)
    id_key = {"calls": "id", "failures": "failure_id", "other_cases": "key"}[kind]
    return [row for row in rows if (source is None or row.get("source") == source)
            and (record_id is None or row.get(id_key) == record_id)
            and (batch_id is None or kind == "other_cases" or row.get("batch_id") == batch_id)]


def _read_state(audit, c):
    store, data = c.store, c.data
    kind = data.get("kind")
    require(kind in STATE_KINDS, "Неизвестный вид состояния")
    source, record_id, batch_id = (data.get(key) for key in ("source", "id", "batch_id"))
    require(record_id is None or (kind in JOURNAL_KINDS and isinstance(record_id, str) and record_id.strip()),
            "id: нужна непустая строка для calls, failures или other_cases")
    require(batch_id is None or (kind in ("calls", "other_cases") and type(batch_id) is int and batch_id > 0),
            "batch_id: нужен номер порции для calls или other_cases")
    query = None
    if kind in SOURCE_STATE_DIRS:
        require(source in {s["path"] for s in store.read("plan.json")["sources"]}, "Источник не в плане")
        value = store.read(SOURCE_STATE_DIRS[kind] + "/" + store.key(source) + ".json")
    elif kind == "plan":
        value = store.read("plan.json")
    elif kind == "types":
        value = store.read("types.json")
    else:
        require(source is None or (isinstance(source, str) and source.strip()), "source: нужен путь источника")
        if any(part is not None for part in (source, record_id, batch_id)):
            query = digest([store.name, kind, source, record_id, batch_id])
        value = _journal_state(store, kind, source, record_id, batch_id)
    raw = json.dumps(value, ensure_ascii=False, sort_keys=query is not None)
    version = digest(value)
    cursor = data.get("cursor")
    offset = 0
    if cursor is not None:
        require(isinstance(cursor, dict), "Неверное продолжение состояния")
    if cursor or (cursor is not None and query is not None):
        require(cursor.get("query") == query, "Продолжение для другого запроса", "version_conflict")
        require(cursor.get("version") == version, "Состояние изменилось", "version_conflict")
        offset = cursor.get("offset")
        require(type(offset) is int and 0 <= offset < len(raw), "Неверное продолжение состояния")
    end = offset + c.settings.read_chars
    continuation = {"version": version, "offset": end} if end < len(raw) else None
    if continuation is not None and query is not None:
        continuation["query"] = query
    return {"text": raw[offset:end], "version": version, "continuation": continuation}


def _call_reference(call):
    return {**{key: call[key] for key in ("id", "source", "batch_id", "status")},
            "stage": call.get("stage"), "read_state": {"kind": "calls", "id": call["id"]}}


def _compact_source(c, row, active, calls):
    source = row["path"]
    store = c.store
    key = store.key(source) + ".json"
    saved = {kind: {"kind": kind, "source": source} for kind, directory in SOURCE_STATE_DIRS.items()
             if store.exists(directory + "/" + key)}
    finished = row["status"] == "готов" and not row["stale"]
    active_id = active["id"] if active and source in active["sources"] else None
    continuation = active_id is not None and "resumes" in active
    checked = store.read("checks/" + key) if "check" in saved and not finished else None
    blockers = []
    if row["stale"]:
        blockers.append("version_conflict")
    if any(call["status"] in ("intent", "unknown") for call in calls):
        blockers.append("outcome_unknown")
    check_valid = bool(checked and checked.get("valid") and current_instructions(c.settings, checked))
    if check_valid and not row["stale"] and checked.get("answer_pages"):
        try:
            _, pages = source_pages(c.settings, source, checked["answer_pages"])
            extra = {p["name"]: p["sha256"] for p in pages if not p["related"]}
        except (AuditError, OpError, OSError, ValueError):
            extra = {}
        if extra != checked["answer_pages"]:
            blockers.append("answer_pages_version_conflict")
    if continuation and not finished:
        if not check_valid or "package" not in saved or "answers" not in saved:
            blockers.append("state_incomplete")
        elif digest(checked) != active.get("saved_checks", {}).get(source):
            blockers.append("check_version_conflict")
    reusable = None
    if active_id is not None and not (continuation or finished or check_valid or blockers):
        valid_calls = [call for call in calls if call["status"] == "received" and call.get("valid")
                       and current_instructions(c.settings, call)]
        if valid_calls and "answers" in saved:
            packet = store.read("answers/" + key).get("package_sha256")
            reusable = next((call for call in valid_calls if call.get("package_sha256") == packet), None)
        if reusable is None:
            used = sum(call["batch_id"] == active_id and call["status"] != "not_sent" for call in calls)
            if used >= c.settings.requests_per_source_batch:
                blockers.append("limit_exceeded")
    check = None
    if checked is not None:
        recorded = next((call for call in calls if call["id"] == checked.get("call_id")), None)
        check = {"valid": check_valid, "batch_id": checked.get("batch_id"),
                 "call": _call_reference(recorded) if recorded else None}
    return {"source": source, "status": row["status"], "stale": row["stale"], "saved": saved,
            "check": check, "blockers": blockers,
            "reusable_call": _call_reference(reusable) if reusable else None}


def _batch_summary(batch):
    if batch is None:
        return None
    return {key: batch[key] for key in ("id", "sources", "closed", "incomplete", "resumes") if key in batch}


def _compact_status(c, info, plan_sha256, batches):
    store, plan = c.store, info["plan"]
    active = next((b for b in batches if not b["closed"]), None)
    latest_closed = next((b for b in reversed(batches) if b["closed"]), None)
    calls = defaultdict(list)
    unknown = []
    for call in store.records("calls"):
        calls[call["source"]].append(call)
        if call["status"] in ("intent", "unknown"):
            unknown.append({**_call_reference(call), "retry_blocked": True})
    failures = defaultdict(Counter)
    for failure in store.records("failures"):
        source = failure.get("source")
        error = (failure.get("code"), failure.get("stage"), failure.get("send_state"))
        failures[source if isinstance(source, str) and source.strip() else None][error] += 1
    approved = (plan.get("approved") or {}).get("plan_sha256") == plan_sha256
    details = {kind: {"kind": kind} for kind in ("plan", "types", *JOURNAL_KINDS)}
    if active or latest_closed:
        details["other_cases"]["batch_id"] = (active or latest_closed)["id"]
    return {"mode": "compact", "consistency": STATE_CONSISTENCY, "plan_sha256": plan_sha256,
            "plan_approved": approved, "blockers": [] if approved else ["confirmation_required"],
            "discovery_complete": info["discovery_complete"], "model_available": c.settings.service is not None,
            "current_batch": _batch_summary(active),
            "last_closed_batch": _batch_summary(latest_closed),
            "sources": [_compact_source(c, row, active, calls[row["path"]]) for row in plan["sources"]],
            "changes": [{"source": change["source"],
                         "fields": [k for k, v in change["previous"].items()
                                    if change["current"] is None or change["current"].get(k) != v],
                         "current_missing": change["current"] is None} for change in info["changes"]],
            "unknown_attempts": unknown,
            "failures": [{"source": source, "read_state": {"kind": "failures", "source": source},
                          "errors": [{"code": code, "stage": stage, "send_state": send_state, "count": count}
                                     for (code, stage, send_state), count in errors.items()]}
                         for source, errors in failures.items()],
            "details": details}


def _status(audit, c):
    store = c.store
    mode = c.data.get("mode", "full")
    require(mode in ("full", "compact"), "mode: full/compact")
    info = check_versions(c.settings, store, persist=False)
    plan = info["plan"]
    plan_sha256 = plan_hash(plan)
    batches = store.read("batches.json")
    if mode == "compact":
        return _compact_status(c, info, plan_sha256, batches["batches"])
    return {**info, "failures": store.records("failures"),
             "consistency": STATE_CONSISTENCY,
             "plan_sha256": plan_sha256, "settings": c.saved,
             "types": store.read("types.json"), "batches": batches,
            "calls": [store.read("calls/" + p.name) for p in store.path("calls").glob("*.json")],
            "packages": _source_states(store, plan, "packages"),
            "results": _source_states(store, plan, "results"),
            "checks": _source_states(store, plan, "checks"),
            "answers": _source_states(store, plan, "answers"),
            "other_cases": _other_cases(store, plan)}


def _record_usage(audit, c):
    store = c.store
    record = store.remember_usage(c.data["usage"])
    batches = store.read("batches.json")
    active = next((b for b in batches["batches"] if not b["closed"]), None)
    require(active is not None, "Нет текущей порции")
    if record.get("available") and record["event_id"] not in active["usage_events"]:
        active["usage_events"].append(record["event_id"])
        store.write("batches.json", batches)
    return {"usage_saved": record}


# Операции существующей итерации; discover и create_plan обрабатываются в Audit.call до них.
OPERATION_HANDLERS = {
    "edit_plan": lambda a, c: edit_plan(c.settings, c.store, c.data.get("expected_plan_sha256"),
                                        c.data.get("sources")),
    "approve_plan": lambda a, c: approve_plan(c.store, c.data.get("expected_plan_sha256"),
                                              c.data.get("owner_statement")),
    "read_state": _read_state,
    "status": _status,
    "next_batch": lambda a, c: next_batch(c.settings, c.store),
    "resume_batch": lambda a, c: resume_batch(c.settings, c.store, c.data.get("batch_id"),
                                              c.data.get("sources"), c.data.get("owner_statement")),
    "read": lambda a, c: read_material(c.settings, c.store, c.data["source"],
                                       kind=c.data.get("kind", "source"), cursor=c.data.get("cursor"),
                                       full_tables=c.data.get("full_tables", False),
                                       additional=c.data.get("additional", [])),
    "prepare_questions": lambda a, c: prepare_questions(c.settings, c.store, c.data["source"],
                                                        c.data["questions"],
                                                        c.data.get("size_class", "short"),
                                                        c.data.get("coverage_note")),
    "check_answers": lambda a, c: audit_check_answers(c.settings, c.store, c.data["source"],
                                                      c.data["answers"], c.data.get("usage"),
                                                      post=a.post),
    "save_result": lambda a, c: save_source_result(c.settings, c.store, c.data["source"],
                                                   c.data["analyses"], c.data.get("usage")),
    "close_batch": lambda a, c: close_batch(c.settings, c.store, c.data["summary"],
                                            c.data.get("new_types"), c.data.get("mappings"),
                                            c.data.get("usage"), c.data.get("stop_incomplete", False)),
    "collect_patterns": lambda a, c: render_report(c.settings, c.store),
    "recalculate": lambda a, c: reset_source(c.settings, c.store, c.data["source"],
                                             c.data["owner_statement"]),
    "record_usage": _record_usage,
}


def build_server(service):
    from fastmcp import FastMCP
    from mcp.types import ToolAnnotations
    server = FastMCP("product-agent-audit", instructions="Аудит raw→wiki. Запись только workspace/audit. "
                    "Один инструмент обслуживает три действия навыка. Платная check_answers только по разрешённой порции. "
                    "После неизвестного исхода сначала status с data.mode=compact; автоматического повтора нет. "
                    "Действующие лимиты checker не затрагиваются.")

    @server.tool(name="audit", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                  idempotentHint=False, openWorldHint=True), description="Аудит содержательных потерь. operation — внутренний шаг навыка; "
                  "iteration — название; data — пакет. Запись в workspace/audit. Если требуется перенос, повторите setup. check_answers отправляет платный пакет "
                   "одного источника с независимым лимитом, намерением и кэшем. status: data.mode=compact или полный по умолчанию. "
                   "read_state: kind, source, cursor; для calls/failures/other_cases также id, для calls/other_cases batch_id. "
                   "status/read/read_state/discover без внешней сети. "
                  "create_plan принимает 1–15 источников; next_batch требует утверждённый список. Детальный контракт в README.md инструмента.")
    async def audit(operation: OPERATIONS, iteration: str | None = None, data: dict[str, Any] | None = None) -> dict:
        # check_answers ждёт модель дольше порога тишины клиента: уведомления о ходе работы.
        return await run_with_heartbeat(service.result, operation, iteration, data)
    return server


if __name__ == "__main__":
    from wikicore.config import runtime
    root = runtime()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    settings = load_settings(args.config)
    if settings.root.resolve() != root:
        sys.exit("KNOWLEDGE_ROOT: неверный корень в профиле аудита")
    build_server(Audit(settings)).run(transport="stdio")
