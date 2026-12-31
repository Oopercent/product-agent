"""Синтетическая приёмка без внешней сети. Файлы только в папке аудита."""
from __future__ import annotations

import asyncio
import json
import os
from testsupport.paths import clean_guarded_fixture
import socket
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parents[1]
from mcp_audit.audit_server import build_server
from wikicore.areas.audit.auditops import Audit
from wikicore.areas.audit.common import Settings, Store, digest
from wikicore.areas.audit.checker import UsagePost
from wikicore.areas.audit.report import case_id
from wikicore.base.config import ModelService, Provider

import tempfile  # noqa: E402

# Временная база вне рабочей базы знаний; запись за её пределами запрещена аудит-хуком.
BASE = Path(tempfile.gettempdir()).resolve() / "product-agent-audit-tests"


def write_guard(event, args):
    def check(value):
        if not isinstance(value, (str, bytes, os.PathLike)):
            return
        path = Path(os.fsdecode(value)).absolute()
        if path != BASE and BASE not in path.parents:
            raise AssertionError("Тестовая запись вне папки аудита: " + str(path))
    if event == "open":
        mode, flags = args[1], args[2]
        if (mode and any(c in mode for c in "wax+")) or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            check(args[0])
    elif event in ("os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime"):
        check(args[0])
    elif event in ("os.rename", "os.link", "os.symlink"):
        check(args[0])
        check(args[1])
    elif event in ("subprocess.Popen", "os.system"):
        raise AssertionError("Синтетические тесты не запускают дочерние процессы")


sys.addaudithook(write_guard)


def no_network(*args, **kwargs):
    raise AssertionError("Внешняя сеть запрещена локальной проверкой")

original_connect = socket.socket.connect


def local_connect(sock, address):
    if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1", "localhost"):
        return original_connect(sock, address)
    return no_network()


socket.create_connection = no_network
socket.socket.connect = local_connect


class Reply:
    status_code = 200
    headers = {"x-request-id": "test-request"}
    def __init__(self, data):
        self.data = data
    def json(self):
        return self.data


class Model:
    def __init__(self):
        self.calls = 0
        self.mode = "valid"
    def __call__(self, url, **kwargs):
        import httpx
        self.calls += 1
        if self.mode == "unknown":
            raise httpx.ReadTimeout("test")
        packet = json.loads(kwargs["json"]["messages"][1]["content"])
        grades = [{"question_id": q["question_id"], "grade": "верно" if i > 0 else "частично",
                   "reason": "Условие передано не полностью"} for i, q in enumerate(packet["questions"])]
        content = "invalid" if self.mode == "invalid" else json.dumps({"grades": grades}, ensure_ascii=False)
        return Reply({"choices": [{"finish_reason": "stop", "message": {"content": content}}],
                      "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                                "cost": 0.012, "currency": "RUB"}})


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        BASE.mkdir(parents=True, exist_ok=True)
        import tempfile
        cls.root = Path(tempfile.mkdtemp(prefix="fixture-", dir=BASE))
        (cls.root / "wiki").mkdir(parents=True)
        (cls.root / "raw").mkdir()
        (cls.root / "workspace/config").mkdir(parents=True)
        rules = Path(os.environ["KNOWLEDGE_ROOT"]) / "workspace/config/lint.yaml"
        (cls.root / "workspace/config/lint.yaml").write_bytes(rules.read_bytes())
        for i in range(1, 13):
            (cls.root / f"raw/source-{i}.md").write_text(f"# Источник {i}\n\nУсловие: только при согласии.\nЗначение: {i}.\n", encoding="utf-8")
            sources = [f"raw/source-{i}.md"]
            if i == 1:
                sources.append("raw/source-2.md")
            body = "---\nstatus: draft\nsources:\n" + "".join(f"  - {p}\n" for p in sources) + f"---\n# Страница {i}\n\n## Условия\nТребуется согласие.\n"
            (cls.root / f"wiki/SUM-{i:04d}-source.md").write_text(body, encoding="utf-8")
        os.environ["AGENT_AUDIT_TEST_KEY"] = "synthetic-not-secret"
        cls.model = Model()
        service = ModelService(Provider("test", "openai_chat_completions", "https://invalid.example", "AGENT_AUDIT_TEST_KEY"),
                               "test-model", {"max_tokens": 1000}, 100000, 1000, 5)
        cls.settings = Settings(cls.root, service, read_chars=90)
        cls.audit = Audit(cls.settings, post=cls.model)
        cls.selected = [{"path": f"raw/source-{i}.md", "label": f"Источник {i}", "kind": "заметка"} for i in range(1, 11)]

    @classmethod
    def tearDownClass(cls):
        clean_guarded_fixture(cls.root)

    def call(self, operation, iteration="main", **data):
        result = self.audit.result(operation, iteration, data)
        self.assertEqual(result["outcome"], "completed", result)
        return result["data"]

    def read_all(self, source, kind="source", iteration="main", **kwargs):
        cursor = None
        loops = 0
        while True:
            result = self.call("read", iteration, source=source, kind=kind, cursor=cursor, **kwargs)
            loops += 1
            cursor = result["continuation"]
            if cursor is None:
                self.assertTrue(result["read_complete"])
                return loops

    def questions(self):
        return [{"question_id": str(i), "question": f"Какое условие {i}?", "expected_answer": "Только при согласии",
                 "loss_type": "условия и оговорки", "location": "строка 3", "quote": "Условие: только при согласии."} for i in range(1, 6)]

    def answers(self, source):
        i = int(source.split("-")[-1].split(".")[0])
        return [{"question_id": str(n), "answer": "При согласии", "completeness": "complete", "limitations": [],
                 "evidence": [{"page": f"SUM-{i:04d}-source.md", "title": f"Страница {i}", "section": "Условия", "quote": "Требуется согласие."}]} for n in range(1, 6)]

    def prepare(self, source, iteration="main"):
        self.read_all(source, iteration=iteration)
        return self.call("prepare_questions", iteration, source=source, questions=self.questions(), coverage_note="Все основные условия источника покрыты пятью вопросами.")

    def finish(self, source, iteration="main", other=False, reason="искажено"):
        self.prepare(source, iteration)
        self.call("check_answers", iteration, source=source, answers=self.answers(source))
        self.read_all(source, "pages", iteration)
        i = int(source.split("-")[-1].split(".")[0])
        analysis = {"question_id": "1", "reason": reason, "loss_type": "другое" if other else "условия и оговорки",
                    "other_description": "Потеря границы применимости" if other else None,
                    "explanation": "На странице нет части условия", "found_in_other_source": "не найдено",
                    "completeness": "complete", "evidence": [{"page": f"SUM-{i:04d}-source.md", "title": f"Страница {i}", "section": "Условия", "quote": "Требуется согласие."}]}
        self.call("save_result", iteration, source=source, analyses=[analysis])

    def test_00_resume_migrated_iteration(self):
        folder = self.root / "workspace/audit"
        old = folder.with_name("ingest_audit")
        name = "legacy"
        plan = self.call("create_plan", name, sources=self.selected[:1])
        snapshot = folder / name / "settings.json"
        original = snapshot.read_bytes().replace(b"workspace/audit", b"workspace/ingest_audit")
        self.assertIn(b"workspace/ingest_audit", original)
        snapshot.write_bytes(original)
        folder.rename(old)
        try:
            for op in ("create_plan", "status"):
                result = self.audit.result(op, name, {"sources": self.selected[:1]})
                self.assertIn("setup", result["error"]["message"])
                self.assertFalse(folder.exists())
        finally:
            old.rename(folder)
        self.assertEqual(self.call("status", name)["settings"]["output"], "workspace/audit")
        self.call("approve_plan", name, expected_plan_sha256=plan["plan_sha256"], owner_statement="Утверждаю")
        self.assertTrue(self.call("next_batch", name)["batch"]["sources"])
        self.assertEqual(snapshot.read_bytes(), original)

    def test_01_discovery_plan(self):
        found = self.call("discover")
        second = next(s for s in found["sources"] if s["path"] == "raw/source-2.md")
        self.assertEqual(len(second["pages"]), 2)
        self.assertTrue(found["complete"])
        created = self.call("create_plan", sources=self.selected)
        denied = self.audit.result("next_batch", "main")
        self.assertEqual(denied["error"]["code"], "confirmation_required")
        five = self.selected[:5]
        edited = self.call("edit_plan", expected_plan_sha256=created["plan_sha256"], sources=five)
        self.assertEqual(len(edited["plan"]["sources"]), 5)
        self.call("approve_plan", expected_plan_sha256=edited["plan_sha256"], owner_statement="Утверждаю список")
        self.assertEqual(len(self.call("next_batch")["batch"]["sources"]), 5)

        single = self.call("create_plan", "single", sources=self.selected[:1])
        self.assertEqual(len(single["plan"]["sources"]), 1)
        too_many = self.audit.result("create_plan", "too-many", {"sources": self.selected + [
            {"path": "raw/source-11.md", "label": "Источник 11", "kind": "заметка"},
            {"path": "raw/source-12.md", "label": "Источник 12", "kind": "заметка"},
            {"path": "raw/source-13.md", "label": "Источник 13", "kind": "заметка"},
            {"path": "raw/source-14.md", "label": "Источник 14", "kind": "заметка"},
            {"path": "raw/source-15.md", "label": "Источник 15", "kind": "заметка"},
            {"path": "raw/source-16.md", "label": "Источник 16", "kind": "заметка"},
        ]})
        self.assertEqual(too_many["outcome"], "not_applied")
        self.assertIn("от 1 до 15", too_many["error"]["message"])

    def test_02_limits_resume_five_sources(self):
        source = "raw/source-1.md"
        self.prepare(source)
        self.assertEqual(self.audit.result("prepare_questions", "main", {"source": source, "questions": self.questions()[:2], "coverage_note": "x"})["outcome"], "not_applied")
        first = self.call("check_answers", source=source, answers=self.answers(source))
        second = self.call("check_answers", source=source, answers=self.answers(source))
        self.assertTrue(second["reused"])
        self.assertEqual(self.model.calls, 1)
        self.assertEqual(second["call_id"], first["call_id"])
        for i in range(1, 6):
            self.finish(f"raw/source-{i}.md", other=i == 2, reason="есть, но не найдено" if i == 3 else "искажено")
        store = Store(self.settings, "main")
        # Имитация сбоя между записью результата и статуса.
        plan = store.read("plan.json")
        plan["sources"][0]["status"] = "в работе"
        store.write("plan.json", plan)
        self.assertEqual(self.call("status")["plan"]["sources"][0]["status"], "готов")
        key = case_id("raw/source-2.md", "1", 1)
        result = self.call("close_batch", summary="Преобладает потеря условий. Один ответ был на страницах, но не найден.", new_types=["границы применимости"], mappings={key: "границы применимости"})
        self.assertEqual(result["done"], 5)
        self.assertEqual(result["losses"], 4)
        self.assertEqual(result["retrieval"], 1)
        self.assertEqual(self.model.calls, 5)
        report = store.path("report.md").read_text(encoding="utf-8")
        self.assertIn("0.060000 RUB", report)
        self.assertIn("неполный учёт", report)
        self.assertIn("Порция 1", report)
        self.assertNotIn("SUM-0001", report)

    def test_03_marks_second_iteration_and_versions(self):
        store = Store(self.settings, "main")
        report = store.path("report.md").read_text(encoding="utf-8")
        store.path("report.md").write_text(report.replace("Спорный: нет", "Спорный: да", 1), encoding="utf-8")
        summary = self.call("collect_patterns")
        self.assertEqual(summary["losses"], 3)
        summary = self.call("collect_patterns")
        self.assertEqual(summary["losses"], 3)
        before = {p.relative_to(store.directory).as_posix(): digest(p.read_bytes().hex()) for p in store.directory.rglob("*") if p.is_file()}
        fresh = self.call("create_plan", "second", from_iteration="main")
        self.assertTrue(all(s["status"] == "не начат" for s in fresh["plan"]["sources"]))
        after = {p.relative_to(store.directory).as_posix(): digest(p.read_bytes().hex()) for p in store.directory.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        small = self.call("create_plan", "small", sources=self.selected[:5])
        copied = self.call("create_plan", "small-copy", from_iteration="small")
        self.assertEqual(len(copied["plan"]["sources"]), 5)
        self.assertEqual([s["path"] for s in copied["plan"]["sources"]],
                         [s["path"] for s in small["plan"]["sources"]])
        path = self.root / "raw/source-1.md"
        path.write_text(path.read_text(encoding="utf-8") + "\nИзменено\n", encoding="utf-8")
        self.assertTrue(self.call("status")["plan"]["sources"][0]["stale"])
        self.assertEqual(self.model.calls, 5)
        self.call("recalculate", source="raw/source-1.md", owner_statement="Пересчитать источник")
        self.assertEqual(self.call("next_batch")["batch"]["sources"][0], "raw/source-1.md")

    def test_035_page_set_and_mark_reversal(self):
        store = Store(self.settings, "main")
        report = store.path("report.md").read_text(encoding="utf-8")
        store.path("report.md").write_text(report.replace("Спорный: да", "Спорный: нет"), encoding="utf-8")
        self.call("collect_patterns")
        self.assertFalse(any(store.read("marks.json").values()))
        page = self.root / "wiki/CON-0070-extra.md"
        page.write_text('---\nstatus: draft\nsources: [raw/source-2.md]\n---\n# Дополнительное понятие\n', encoding="utf-8")
        state = self.call("status")
        self.assertTrue(next(s for s in state["plan"]["sources"] if s["path"] == "raw/source-2.md")["stale"])
        page.unlink()
        self.assertFalse(next(s for s in self.call("status")["plan"]["sources"] if s["path"] == "raw/source-2.md")["stale"])
        original_page = self.root / "wiki/SUM-0002-source.md"
        old = original_page.read_text(encoding="utf-8")
        original_page.write_text(old + "\nИзменённая страница\n", encoding="utf-8")
        self.assertTrue(next(s for s in self.call("status")["plan"]["sources"] if s["path"] == "raw/source-2.md")["stale"])
        original_page.write_text(old, encoding="utf-8")
        self.assertEqual(self.model.calls, 5)

    def test_invalid_grade_sets(self):
        from wikicore.areas.audit.checker import parse_grades
        from types import SimpleNamespace
        good = [{"question_id": q, "grade": "верно", "reason": "ответ совпал"} for q in ("1", "2")]
        for rows in ([good[0]] * 2, good[:1], [good[0], {**good[1], "reason": "   "}]):
            reply = SimpleNamespace(text=json.dumps({"grades": rows}))
            self.assertIsNone(parse_grades(reply, {"1", "2"}))

    def test_04_unknown_limit_invalid(self):
        for mode in ("unknown", "invalid"):
            iteration = mode
            created = self.call("create_plan", iteration, sources=self.selected)
            self.call("approve_plan", iteration, expected_plan_sha256=created["plan_sha256"], owner_statement="да")
            self.call("next_batch", iteration)
            self.prepare("raw/source-2.md", iteration)
            self.model.mode = mode
            result = self.audit.result("check_answers", iteration, {"source": "raw/source-2.md", "answers": self.answers("raw/source-2.md")})
            if mode == "unknown":
                self.assertEqual(result["error"]["code"], "outcome_unknown")
            else:
                self.assertFalse(result["data"]["valid"])
            calls = self.model.calls
            again = self.audit.result("check_answers", iteration, {"source": "raw/source-2.md", "answers": self.answers("raw/source-2.md")})
            self.assertEqual(again["error"]["code"], "outcome_unknown" if mode == "unknown" else "limit_exceeded")
            self.assertEqual(calls, self.model.calls)
        self.model.mode = "valid"
        store = Store(self.settings, "invalid")
        calls = store.path("calls")
        record_path = next(calls.glob("*.json"))
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["status"] = "intent"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        result = self.audit.result("check_answers", "invalid", {"source": "raw/source-2.md", "answers": self.answers("raw/source-2.md")})
        self.assertEqual(result["error"]["code"], "outcome_unknown")

    def test_05_bad_page_and_pagination(self):
        bad = self.root / "wiki/SUM-0099-bad.md"
        bad.write_text("---\nstatus: [\n---\n# Ошибка\n", encoding="utf-8")
        found = self.call("discover")
        self.assertFalse(found["complete"])
        self.assertTrue(found["issues"])
        bad.unlink()
        self.assertGreater(self.read_all("raw/source-2.md", "pages", "second"), 1)
        cursor, chunks = None, []
        while True:
            piece = self.call("read_state", "second", kind="plan", cursor=cursor)
            chunks.append(piece["text"])
            cursor = piece["continuation"]
            if cursor is None:
                break
        self.assertEqual(len(json.loads("".join(chunks))["sources"]), 5)
        forbidden = self.audit.result("status", "../bad")
        self.assertNotEqual(forbidden["outcome"], "completed")

    def test_06_provenance_tables_model_and_metrics(self):
        from dataclasses import replace
        from wikicore.areas.audit.common import usage_record
        from wikicore.areas.audit.checker import costs
        original = self.root / "raw/book.pdf"
        original.write_bytes(b"synthetic original, not a PDF for conversion")
        sha = __import__("hashlib").sha256(original.read_bytes()).hexdigest()
        converted = self.root / "raw/book.pdf.md"
        converted.write_text('---\noriginal_file: "raw/book.pdf"\noriginal_sha256: ' + sha + '\n---\n# Книга\nТекст\n', encoding="utf-8")
        page = self.root / "wiki/SUM-0080-book.md"
        page.write_text('---\nstatus: draft\nsources: [raw/book.pdf.md, raw/book.pdf]\n---\n# Книга\n', encoding="utf-8")
        before = self.call("discover")
        book = next(s for s in before["sources"] if s["path"] == "raw/book.pdf.md")
        self.assertFalse(book["converted"])
        self.assertTrue(any(s["path"] == "raw/book.pdf" for s in before["excluded"]))
        state_dir = self.root / "workspace/conversion" / __import__("hashlib").sha256(b"raw/book.pdf").hexdigest()
        state_dir.mkdir(parents=True)
        (state_dir / "state.json").write_text(json.dumps({"revision": 1, "original_path": "raw/book.pdf", "original_sha256": sha,
                                                         "status": "completed", "outputs": ["raw/book.pdf.md"]}), encoding="utf-8")
        self.assertTrue(next(s for s in self.call("discover")["sources"] if s["path"] == "raw/book.pdf.md")["converted"])
        original.write_bytes(b"changed original")
        self.assertFalse(next(s for s in self.call("discover")["sources"] if s["path"] == "raw/book.pdf.md")["converted"])
        csv = self.root / "raw/data.csv"
        csv.write_text("name,value\n" + "\n".join(f"a{i},{i}" for i in range(80)), encoding="utf-8")
        csv_page = self.root / "wiki/SUM-0081-table.md"
        csv_page.write_text('---\nstatus: draft\nsources: [raw/data.csv]\n---\n# Таблица\n', encoding="utf-8")
        initial = self.call("read", "second", source="raw/data.csv")
        self.assertFalse(initial["coverage"]["presentation_complete"])
        self.read_all("raw/data.csv", iteration="second", full_tables=True)
        changed = replace(self.settings, service=replace(self.settings.service, model="different-model"))
        result = Audit(changed).result("status", "second")
        self.assertTrue(all(s["stale"] for s in result["data"]["plan"]["sources"]))
        self.assertEqual(costs({"prompt_tokens": 100, "completion_tokens": 20}, None,
                               {"currency": "RUB", "input_per_million": 10, "output_per_million": 20})["amount"], 0.0014)
        metric = {"event_id": "one", "role": "main", "origin": "test runtime", "actual": True, "total_tokens": 123}
        store = Store(self.settings, "second")
        self.assertEqual(store.remember_usage(metric), store.remember_usage(metric))
        with self.assertRaises(Exception):
            store.remember_usage({**metric, "total_tokens": 124})
        with self.assertRaises(Exception):
            usage_record({**metric, "actual": False})
        for p in (page, csv_page):
            p.unlink()

    def new_case(self, iteration):
        created = self.call("create_plan", iteration, sources=self.selected)
        self.call("approve_plan", iteration, expected_plan_sha256=created["plan_sha256"], owner_statement="да")
        self.call("next_batch", iteration)
        self.prepare("raw/source-2.md", iteration)
        return Store(self.settings, iteration)

    def test_08_quotes_and_read_only(self):
        from copy import deepcopy
        iteration = "quote-diagnostics"
        store = self.new_case(iteration)
        self.read_all("raw/source-3.md", iteration=iteration)
        questions = deepcopy(self.questions())
        questions[0]["quote"] = "Условие: только\nпри согласии."
        self.call("prepare_questions", iteration, source="raw/source-3.md", questions=questions, coverage_note="Пробелы")
        questions[0]["quote"] = "условие: только при согласии."
        rejected = self.audit.result("prepare_questions", iteration, {"source": "raw/source-3.md", "questions": questions})
        self.assertEqual(rejected["diagnostics"]["question_id"], questions[0]["question_id"])
        questions[0]["quote"] = "Условие:​ только при согласии."
        self.assertEqual(self.audit.result("prepare_questions", iteration, {"source": "raw/source-3.md", "questions": questions})["outcome"], "not_applied")
        before = {str(p.relative_to(store.directory)): p.read_bytes() for p in store.directory.rglob("*") if p.is_file()}
        self.call("status", iteration)
        self.call("read_state", iteration, kind="calls")
        after = {str(p.relative_to(store.directory)): p.read_bytes() for p in store.directory.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        piece = self.call("read", iteration, source="raw/source-3.md")
        self.assertTrue(piece["content"][0]["text"].startswith("# Источник"))
        from wikicore.formats.extract import normalize_ws
        self.assertNotEqual(normalize_ws("é"), normalize_ws("é"))
        self.assertNotEqual(normalize_ws("**5,07**"), normalize_ws("5.07"))

    def test_09_failure_stages(self):
        from unittest.mock import patch
        from wikicore.base.errors import OpError
        source = "raw/source-2.md"
        for label, fail_stage in (("preflight", "evidence_pages"), ("intent", "intent_save"),
                                  ("transport", "model_call"), ("response", "response_save"),
                                  ("check", "check_save")):
            iteration = "failure-" + label
            store = self.new_case(iteration)
            original = Store.write
            def failing_write(obj, name, value, create=False):
                if label == "intent" and name.startswith("calls/") and create:
                    raise OSError("SECRET")
                if label == "response" and name.startswith("calls/") and not create:
                    raise OSError("SECRET")
                if label == "check" and name.startswith("checks/"):
                    raise OSError("SECRET")
                return original(obj, name, value, create)
            old_calls = self.model.calls
            if label == "preflight":
                context = patch("wikicore.areas.audit.checker.source_pages", side_effect=OpError("not_found", "SECRET", "SECRET"))
            elif label == "transport":
                context = patch("wikicore.areas.audit.checker.modelcall.chat", side_effect=RuntimeError("SECRET"))
            else:
                context = patch.object(Store, "write", failing_write)
            with context:
                result = self.audit.result("check_answers", iteration, {"source": source, "answers": self.answers(source)})
            self.assertEqual(result["diagnostics"]["stage"], fail_stage, result)
            self.assertNotIn("SECRET", json.dumps(result))
            self.assertTrue(result["diagnostics"]["diagnostics_saved"])
            self.assertTrue(result["diagnostics"]["frames"])
            self.assertEqual(set(result["diagnostics"]["frames"][-1]), {"file", "function", "line"})
            failures = store.records("failures")
            self.assertEqual(len(failures), 1)
            self.assertNotIn("SECRET", json.dumps(failures))
            calls = store.records("calls")
            compact = self.call("status", iteration, mode="compact")
            state = next(row for row in compact["sources"] if row["source"] == source)
            if label in ("preflight", "intent"):
                self.assertEqual(self.model.calls, old_calls)
                self.assertFalse(calls)
                self.assertEqual(result["diagnostics"]["send_state"], "not_sent")
            elif label in ("transport", "response"):
                self.assertEqual(calls[0]["status"], "intent")
                self.assertIn("outcome_unknown", state["blockers"])
                attempt, = compact["unknown_attempts"]
                self.assertTrue(attempt["retry_blocked"])
                self.assertEqual(attempt["status"], "intent")
                self.assertEqual(attempt["read_state"], {"kind": "calls", "id": calls[0]["id"]})
                again = self.audit.result("check_answers", iteration, {"source": source, "answers": self.answers(source)})
                self.assertEqual(again["error"]["code"], "outcome_unknown")
            else:
                self.assertTrue(calls[0]["valid"])
                self.assertIn("answers", state["saved"])
                self.assertNotIn("check", state["saved"])
                self.assertEqual(state["reusable_call"]["id"], calls[0]["id"])
                self.assertFalse(state["blockers"])
                again = self.call("check_answers", iteration, source=source, answers=self.answers(source))
                self.assertTrue(again["reused"])
                self.assertEqual(self.model.calls, old_calls + 1)

    def test_10_table_quotes_and_persistence_failure(self):
        from copy import deepcopy
        from unittest.mock import patch
        source = "raw/table-quotes.csv"
        (self.root / source).write_text('name,value\n"alpha,beta",42\n', encoding="utf-8")
        page = self.root / "wiki/SUM-0082-quotes.md"
        page.write_text('---\nstatus: draft\nsources: [raw/table-quotes.csv]\n---\n# Таблица\n', encoding="utf-8")
        iteration = "table-quotes"
        created = self.call("create_plan", iteration, sources=[{"path": source, "label": "Таблица", "kind": "таблица"}])
        self.call("approve_plan", iteration, expected_plan_sha256=created["plan_sha256"], owner_statement="да")
        self.call("next_batch", iteration)
        self.read_all(source, iteration=iteration, full_tables=True)
        questions = deepcopy(self.questions())
        for question in questions:
            question["quote"] = "alpha,beta | 42"
        self.call("prepare_questions", iteration, source=source, questions=questions, coverage_note="Таблица")
        page.unlink()
        store = self.new_case("cannot-save-diagnostics")
        old_calls = self.model.calls
        with patch("wikicore.areas.audit.checker.source_pages", side_effect=RuntimeError("SECRET")), \
             patch.object(Store, "write", side_effect=OSError("SECRET")):
            result = self.audit.result("check_answers", "cannot-save-diagnostics", {"source": "raw/source-2.md", "answers": self.answers("raw/source-2.md")})
        self.assertFalse(result["diagnostics"]["diagnostics_saved"])
        self.assertEqual(result["diagnostics"]["send_state"], "not_sent")
        self.assertEqual(self.model.calls, old_calls)
        self.assertNotIn("SECRET", json.dumps(result))

    def test_11_not_sent_and_parse_failure(self):
        from unittest.mock import patch
        import httpx
        source = "raw/source-2.md"
        store = self.new_case("not-sent")
        with patch.object(self.audit, "post", side_effect=httpx.ConnectError("SECRET")):
            result = self.call("check_answers", "not-sent", source=source, answers=self.answers(source))
        self.assertEqual(result["model_status"], "not_sent")
        self.assertEqual(store.records("calls")[0]["status"], "not_sent")
        self.assertTrue(self.call("check_answers", "not-sent", source=source, answers=self.answers(source))["valid"])
        store = self.new_case("parse-crash")
        old_calls = self.model.calls
        with patch("wikicore.areas.audit.checker.parse_grades", side_effect=RuntimeError("SECRET")):
            result = self.audit.result("check_answers", "parse-crash", {"source": source, "answers": self.answers(source)})
        self.assertEqual(result["diagnostics"]["send_state"], "received")
        self.assertEqual(store.records("calls")[0]["status"], "received")
        self.assertEqual(result["diagnostics"]["stage"], "grade_validation")
        again = self.audit.result("check_answers", "parse-crash", {"source": source, "answers": self.answers(source)})
        self.assertEqual(again["error"]["code"], "limit_exceeded")
        self.assertEqual(self.model.calls, old_calls + 1)

    def test_12_other_source_coverage(self):
        from copy import deepcopy
        from wikicore.areas.audit.report import render_report
        source = "raw/coverage.md"
        (self.root / source).write_text("# Источник\nФормула: A-B. Границы: -100 и +100.\n", encoding="utf-8")
        related = "SUM-0090-coverage.md"
        additional = "SUM-0091-additional.md"
        (self.root / f"wiki/{related}").write_text(
            f"---\nstatus: draft\nsources: [{source}]\n---\n# Формула\n\n## Расчёт\nФормула: A-B.\n", encoding="utf-8")
        extra_path = self.root / f"wiki/{additional}"
        related_evidence = {"page": related, "title": "Формула", "section": "Расчёт", "quote": "Формула: A-B."}
        scenarios = [
            ("unrelated", "Общее описание.", "не найдено"),
            ("formula-only", "Формула: A-B.", "не найдено"),
            ("partial", "Нижняя граница: -100.", "найдено частично"),
            ("missing-complete", "Границы: -100 и +100.", "найдено полностью"),
            ("full-answer", "Формула: A-B. Границы: -100 и +100.", "найдено полностью"),
        ]
        for label, quote, found in scenarios:
            with self.subTest(label=label):
                iteration = "coverage-" + label
                extra_path.write_text(
                    f"---\nstatus: draft\nsources: [raw/source-12.md]\n---\n# Дополнительная страница\n\n## Расчёт\n{quote}\n", encoding="utf-8")
                extra_evidence = {"page": additional, "title": "Дополнительная страница", "section": "Расчёт", "quote": quote}
                created = self.call("create_plan", iteration, sources=[{"path": source, "label": "Формула", "kind": "заметка"}])
                self.call("approve_plan", iteration, expected_plan_sha256=created["plan_sha256"], owner_statement="да")
                self.call("next_batch", iteration)
                self.read_all(source, iteration=iteration)
                questions = self.questions()
                for q in questions:
                    q.update(question="Каковы формула и границы?", expected_answer="A-B; -100 и +100", quote="Формула: A-B. Границы: -100 и +100.")
                self.call("prepare_questions", iteration, source=source, questions=questions, coverage_note="Формула и границы")
                answers = [{"question_id": str(n), "answer": "Формула A-B, границы не найдены", "completeness": "complete",
                            "evidence": [deepcopy(related_evidence), deepcopy(extra_evidence)]} for n in range(1, 6)]
                self.call("check_answers", iteration, source=source, answers=answers)
                self.read_all(source, "pages", iteration)
                store = Store(self.settings, iteration)
                check_before = store.path("checks/" + store.key(source) + ".json").read_bytes()
                calls_before = self.model.calls
                analysis = {"question_id": "1", "reason": "нет на страницах", "loss_type": "числа и таблицы",
                            "explanation": "На связанной странице нет границ; дополнительная цитата: " + quote + " Покрытие: " + found,
                            "completeness": "complete", "found_in_other_source": found,
                            "evidence": [deepcopy(related_evidence)]}
                for invalid in (False, True, "неизвестно"):
                    bad = deepcopy(analysis)
                    bad["found_in_other_source"] = invalid
                    self.assertEqual(self.audit.result("save_result", iteration, {"source": source, "analyses": [bad]})["outcome"], "not_applied")
                if found != "не найдено":
                    denied = self.audit.result("save_result", iteration, {"source": source, "analyses": [analysis]})
                    self.assertIn("цитата дополнительной", denied["error"]["message"])
                    analysis["evidence"].append(deepcopy(extra_evidence))
                    bad = deepcopy(analysis)
                    bad["explanation"] = ""
                    self.assertEqual(self.audit.result("save_result", iteration, {"source": source, "analyses": [bad]})["outcome"], "not_applied")
                bad = deepcopy(analysis)
                bad["evidence"][-1]["quote"] = "Несуществующая выдержка"
                self.assertEqual(self.audit.result("save_result", iteration, {"source": source, "analyses": [bad]})["error"]["code"], "version_conflict")
                bad = deepcopy(analysis)
                bad.update(reason="есть, но не найдено", evidence=[deepcopy(extra_evidence)])
                self.assertEqual(self.audit.result("save_result", iteration, {"source": source, "analyses": [bad]})["outcome"], "not_applied")
                self.call("save_result", iteration, source=source, analyses=[analysis])
                result = render_report(self.settings, store)
                self.assertEqual(result["losses"], 1)
                self.assertEqual(result["retrieval"], 0)
                report = store.path("report.md").read_text(encoding="utf-8")
                self.assertIn("Недостающие сведения в другом источнике: " + found, report)
                self.assertNotIn("Ответ найден на странице другого источника.", report)
                patterns = store.read("patterns.json")
                self.assertEqual(len(patterns["other_source"]), int(found != "не найдено"))
                self.assertEqual(store.path("checks/" + store.key(source) + ".json").read_bytes(), check_before)
                self.assertEqual(self.model.calls, calls_before)
                # Старые отметки читаются без переписывания и без нового смыслового вывода.
                result_name = "results/" + store.key(source) + ".json"
                saved = store.read(result_name)
                for legacy in (False, True):
                    saved["analyses"][0]["found_in_other_source"] = legacy
                    store.write(result_name, saved)
                    before = store.path(result_name).read_bytes()
                    summary = render_report(self.settings, store)
                    self.assertEqual(summary["losses"], 1)
                    self.assertEqual(store.read("patterns.json")["other_source"], [])
                    self.assertIn("по старому правилу", store.path("report.md").read_text(encoding="utf-8"))
                    self.assertEqual(store.path(result_name).read_bytes(), before)
                self.assertEqual(self.model.calls, calls_before)

    def test_13_resume_incomplete_batch(self):
        from copy import deepcopy
        from wikicore.areas.audit.report import render_report
        source = "raw/source-2.md"
        iteration = "resume-incomplete"
        store = self.new_case(iteration)
        self.call("check_answers", iteration, source=source, answers=self.answers(source))
        self.call("close_batch", iteration, summary="Остановлена до сохранения", stop_incomplete=True)
        prior = deepcopy(store.read("batches.json")["batches"][0])
        preserved = {name: store.path(name).read_bytes() for name in (
            "packages/" + store.key(source) + ".json", "answers/" + store.key(source) + ".json",
            "checks/" + store.key(source) + ".json")}
        calls_before = deepcopy(store.records("calls"))
        model_calls = self.model.calls
        for sources, batch_id in (([], 1), ([source, source], 1), (["raw/source-6.md"], 1), ([source], 99), (["raw/source-3.md"], 1)):
            denied = self.audit.result("resume_batch", iteration, {"batch_id": batch_id, "sources": sources, "owner_statement": "Продолжить"})
            self.assertEqual(denied["outcome"], "not_applied")
            self.assertEqual(store.read("batches.json")["batches"], [prior])
        check_name = "checks/" + store.key(source) + ".json"
        checked = store.read(check_name)
        invalid = deepcopy(checked)
        invalid["valid"] = False
        store.write(check_name, invalid)
        self.assertEqual(self.audit.result("resume_batch", iteration, {"batch_id": 1, "sources": [source], "owner_statement": "да"})["outcome"], "not_applied")
        store.write(check_name, checked)
        call = store.records("calls")[0]
        unknown = deepcopy(call)
        unknown["status"] = "unknown"
        store.write("calls/" + call["id"] + ".json", unknown)
        self.assertEqual(self.audit.result("resume_batch", iteration, {"batch_id": 1, "sources": [source], "owner_statement": "да"})["error"]["code"], "outcome_unknown")
        store.write("calls/" + call["id"] + ".json", call)
        resumed = self.call("resume_batch", iteration, batch_id=1, sources=[source], owner_statement="Продолжить только этот источник")
        self.assertEqual(resumed["batch"]["sources"], [source])
        self.assertEqual(resumed["batch"]["resumes"], 1)
        self.assertEqual(store.read("batches.json")["batches"][0], prior)
        self.assertTrue(self.call("resume_batch", iteration, batch_id=1, sources=[source], owner_statement="да")["reused"])
        self.assertEqual(len(store.read("batches.json")["batches"]), 2)
        self.assertEqual(self.audit.result("resume_batch", iteration, {"batch_id": 1, "sources": ["raw/source-3.md"], "owner_statement": "да"})["outcome"], "not_applied")
        self.assertEqual(self.call("next_batch", iteration)["batch"]["sources"], [source])
        denied = self.audit.result("check_answers", iteration, {"source": source, "answers": self.answers(source)})
        self.assertIn("check_answers запрещён", denied["error"]["message"])
        self.assertEqual(self.audit.result("prepare_questions", iteration, {"source": source, "questions": self.questions()})["outcome"], "not_applied")
        self.read_all(source, "pages", iteration)
        analysis = {"question_id": "1", "reason": "нет на страницах", "loss_type": "условия и оговорки",
                    "explanation": "Часть условия отсутствует", "completeness": "complete", "found_in_other_source": "не найдено",
                    "evidence": [{"page": "SUM-0002-source.md", "title": "Страница 2", "section": "Условия", "quote": "Требуется согласие."}]}
        invalid = deepcopy(checked)
        invalid["usage"] = {"available": False, "changed": True}
        store.write(check_name, invalid)
        self.assertEqual(self.audit.result("save_result", iteration, {"source": source, "analyses": [analysis]})["error"]["code"], "version_conflict")
        store.write(check_name, checked)
        self.call("save_result", iteration, source=source, analyses=[analysis])
        result = self.call("close_batch", iteration, summary="Доделан выбранный источник")
        self.assertEqual(result["done"], 1)
        self.assertEqual(result["remaining"], 9)
        self.assertEqual(store.read("batches.json")["batches"][0], prior)
        self.assertEqual(store.read("results/" + store.key(source) + ".json")["batch_id"], 2)
        self.assertEqual(self.audit.result("resume_batch", iteration, {"batch_id": 1, "sources": [source], "owner_statement": "да"})["error"]["code"], "already_exists")
        self.assertEqual(self.audit.result("resume_batch", iteration, {"batch_id": 2, "sources": [source], "owner_statement": "да"})["outcome"], "not_applied")
        for name, value in preserved.items():
            self.assertEqual(store.path(name).read_bytes(), value)
        self.assertEqual(store.records("calls"), calls_before)
        self.assertEqual(self.model.calls, model_calls)
        report = store.path("report.md").read_text(encoding="utf-8")
        self.assertIn("Продолжение неполной порции 1", report)
        self.assertEqual(report.count("<!-- audit-case:"), 1)
        # Повторное построение не получает дублированных меток из исходной порции.
        render_report(self.settings, store)

    def test_14_resume_versions(self):
        source = "raw/source-2.md"
        iteration = "resume-versions"
        store = self.new_case(iteration)
        answers = self.answers(source)
        answers[0]["evidence"].append({"page": "SUM-0012-source.md", "title": "Страница 12", "section": "Условия", "quote": "Требуется согласие."})
        self.call("check_answers", iteration, source=source, answers=answers)
        self.call("close_batch", iteration, summary="Остановлена", stop_incomplete=True)
        prior = store.read("batches.json")
        for path in (self.root / source, self.root / "wiki/SUM-0002-source.md", self.root / "wiki/SUM-0012-source.md"):
            before = path.read_bytes()
            path.write_bytes(before + b"\nChanged\n")
            denied = self.audit.result("resume_batch", iteration, {"batch_id": 1, "sources": [source], "owner_statement": "да"})
            self.assertEqual(denied["error"]["code"], "version_conflict")
            self.assertEqual(store.read("batches.json"), prior)
            path.write_bytes(before)
        resumed = self.call("resume_batch", iteration, batch_id=1, sources=[source], owner_statement="да")
        self.assertEqual(resumed["batch"]["sources"], [source])

    def test_07_mcp_interface(self):
        async def check():
            from fastmcp import Client
            server = build_server(self.audit)
            async with Client(server) as client:
                tools = await client.list_tools()
                self.assertEqual([t.name for t in tools], ["audit"])
                result = await client.call_tool("audit", {"operation": "discover"})
                self.assertFalse(result.is_error)
        asyncio.run(check())

    def test_15_compact_status_and_filtered_state_mcp(self):
        from fastmcp import Client

        iteration = "compact-mcp"
        first, blocked, other = (f"raw/source-{i}.md" for i in range(1, 4))
        created = self.call("create_plan", iteration, sources=self.selected[:3])
        unapproved = self.call("status", iteration, mode="compact")
        self.assertEqual(unapproved["blockers"], ["confirmation_required"])
        self.assertIsNone(unapproved["current_batch"])
        self.call("approve_plan", iteration, expected_plan_sha256=created["plan_sha256"], owner_statement="да")
        batch = self.call("next_batch", iteration)["batch"]
        self.assertNotIn("resumes", batch)
        self.assertNotIn("incomplete", batch)
        self.finish(first, iteration, other=True)
        self.finish(other, iteration, other=True)
        self.prepare(blocked, iteration)
        answers = self.answers(blocked)
        answers[0]["answer"] = "Сохранённый ответ другого источника"
        self.model.mode = "unknown"
        try:
            lost = self.audit.result("check_answers", iteration, {"source": blocked, "answers": answers})
        finally:
            self.model.mode = "valid"
        self.assertEqual(lost["outcome"], "unknown")
        store = Store(self.settings, iteration)
        calls_before = self.model.calls
        files_before = {p: p.read_bytes() for p in store.directory.rglob("*") if p.is_file()}

        async def check():
            async with Client(build_server(self.audit)) as client:
                async def request(operation, **data):
                    result = await client.call_tool("audit", {"operation": operation,
                                                    "iteration": iteration, "data": data})
                    self.assertFalse(result.is_error)
                    return result.structured_content

                async def load_state(arguments, cursor=None):
                    chunks = []
                    while True:
                        reply = await request("read_state", **arguments, cursor=cursor)
                        self.assertEqual(reply["outcome"], "completed", reply)
                        chunks.append(reply["data"]["text"])
                        cursor = reply["data"]["continuation"]
                        if cursor is None:
                            return json.loads("".join(chunks))

                self.assertEqual((await request("status", mode="incorrect"))["error"]["code"], "invalid_argument")
                full = (await request("status"))["data"]
                self.assertEqual(full, (await request("status", mode="full"))["data"])
                self.assertEqual(full["answers"][blocked]["answers"], answers)
                self.assertIn(first, full["results"])
                compact = (await request("status", mode="compact"))["data"]
                self.assertEqual(compact["current_batch"], {"id": batch["id"], "sources": batch["sources"], "closed": False})
                self.assertTrue(compact["plan_approved"])
                self.assertEqual(compact["plan_sha256"], full["plan_sha256"])
                states = {row["source"]: row for row in compact["sources"]}
                self.assertEqual(states[first]["status"], "готов")
                self.assertEqual(states[blocked]["blockers"], ["outcome_unknown"])
                self.assertEqual(states[blocked]["saved"]["answers"], {"kind": "answers", "source": blocked})
                compact_text = json.dumps(compact, ensure_ascii=False)
                for private in (answers[0]["answer"], "Только при согласии", "Условие передано не полностью",
                                "Потеря границы применимости", "На странице нет части условия"):
                    self.assertNotIn(private, compact_text)
                self.assertLess(len(compact_text), len(json.dumps(full, ensure_ascii=False)))
                attempt, = compact["unknown_attempts"]
                self.assertTrue(attempt["retry_blocked"])
                self.assertEqual(attempt["status"], "unknown")
                call, = await load_state(attempt["read_state"])
                self.assertEqual(call["id"], lost["diagnostics"]["call_id"])
                failure_group, = compact["failures"]
                failure, = await load_state(failure_group["read_state"])
                self.assertEqual(await load_state({"kind": "failures", "id": failure["failure_id"]}), [failure])
                self.assertEqual(await load_state(states[blocked]["saved"]["answers"]), full["answers"][blocked])
                self.assertEqual(await load_state(states[first]["saved"]["result"]), full["results"][first])
                cases = await load_state(compact["details"]["other_cases"])
                self.assertEqual({row["source"] for row in cases}, {first, other})
                selected, = [row for row in cases if row["source"] == first]
                case_query = {**compact["details"]["other_cases"], "source": first, "id": selected["key"]}
                self.assertEqual(await load_state(case_query), [selected])
                self.assertEqual(await load_state({**case_query, "batch_id": batch["id"] + 1}), [])
                all_calls = await load_state({"kind": "calls"})
                legacy_piece = (await request("read_state", kind="calls"))["data"]
                self.assertEqual(set(legacy_piece["continuation"]), {"version", "offset"})
                legacy_rest = legacy_piece["text"]
                cursor = legacy_piece["continuation"]
                while cursor is not None:
                    part = (await request("read_state", kind="calls", cursor=cursor))["data"]
                    legacy_rest += part["text"]
                    cursor = part["continuation"]
                self.assertEqual(json.loads(legacy_rest), all_calls)
                args = {"kind": "calls", "source": blocked, "batch_id": batch["id"]}
                piece = (await request("read_state", **args))["data"]
                cursor = piece["continuation"]
                self.assertEqual(set(cursor), {"version", "offset", "query"})
                self.assertEqual((await request("read_state", **attempt["read_state"], cursor=cursor))["error"]["code"],
                                 "version_conflict")
                self.assertEqual((await request("read_state", kind="calls", cursor=cursor))["error"]["code"],
                                 "version_conflict")
                self.assertEqual(files_before, {p: p.read_bytes() for p in store.directory.rglob("*") if p.is_file()})

                unrelated = next(row for row in all_calls if row["source"] == first)
                store.write("calls/" + unrelated["id"] + ".json", {**unrelated, "stage": "test-change"})
                part = await request("read_state", **args, cursor=cursor)
                self.assertEqual(part["outcome"], "completed")
                store.write("calls/" + call["id"] + ".json", {**call, "stage": "test-change"})
                changed = await request("read_state", **args, cursor=cursor)
                self.assertEqual(changed["error"]["code"], "version_conflict")

        asyncio.run(check())
        self.assertEqual(self.model.calls, calls_before)
        self.call("close_batch", iteration, summary="Остановлена", stop_incomplete=True)
        status = self.call("status", iteration, mode="compact")
        self.assertIsNone(status["current_batch"])
        self.assertTrue(status["last_closed_batch"]["incomplete"])
        self.assertEqual(status["unknown_attempts"][0]["batch_id"], batch["id"])

    def test_16_compact_status_for_continuation_and_versions(self):
        from dataclasses import replace

        iteration = "compact-resume"
        source = "raw/source-2.md"
        store = self.new_case(iteration)
        answers = self.answers(source)
        answers[0]["evidence"].append({"page": "SUM-0012-source.md", "title": "Страница 12",
                                        "section": "Условия", "quote": "Требуется согласие."})
        self.call("check_answers", iteration, source=source, answers=answers)
        self.call("close_batch", iteration, summary="Остановлена до сохранения", stop_incomplete=True)
        resumed = self.call("resume_batch", iteration, batch_id=1, sources=[source], owner_statement="Продолжить")
        def compact_source():
            status = self.call("status", iteration, mode="compact")
            return next(row for row in status["sources"] if row["source"] == source)

        calls_before = self.model.calls
        compact = self.call("status", iteration, mode="compact")
        self.assertEqual(compact["current_batch"], {"id": resumed["batch"]["id"], "sources": [source],
                                                   "closed": False, "resumes": 1})
        state = compact_source()
        self.assertTrue(state["check"]["valid"])
        self.assertEqual(state["check"]["batch_id"], 1)
        self.assertEqual(set(state["saved"]), {"package", "answers", "check"})
        self.assertFalse(state["blockers"])
        self.assertIsNone(state["reusable_call"])
        extra = self.root / "wiki/SUM-0012-source.md"
        original_page = extra.read_bytes()
        try:
            extra.write_bytes(original_page + b"\nChanged\n")
            self.assertIn("answer_pages_version_conflict", compact_source()["blockers"])
        finally:
            extra.write_bytes(original_page)
        check_name = "checks/" + store.key(source) + ".json"
        original_check = store.read(check_name)
        try:
            store.write(check_name, {**original_check, "usage": {"available": False, "changed": True}})
            self.assertIn("check_version_conflict", compact_source()["blockers"])
        finally:
            store.write(check_name, original_check)
        changed_settings = replace(self.settings, service=replace(self.settings.service, model="new-model"))
        status = Audit(changed_settings, post=self.model).call("status", iteration, {"mode": "compact"})
        source_change = next(change for change in status["changes"] if change["source"] == source)
        self.assertEqual(source_change, {"source": source, "fields": ["model"], "current_missing": False})
        self.assertEqual(self.model.calls, calls_before)


    def test_17_unknown_in_another_batch_precedes_cache(self):
        source = "raw/source-2.md"
        iteration = "unknown-before-cache"
        store = self.new_case(iteration)
        self.model.mode = "valid"
        args = {"source": source, "answers": self.answers(source)}
        self.call("check_answers", iteration, **args)
        sent = self.model.calls
        first, = store.records("calls")
        self.call("close_batch", iteration, summary="Неполная порция", stop_incomplete=True)
        current = self.call("next_batch", iteration)["batch"]
        self.assertIn(source, current["sources"])
        self.assertGreater(current["id"], first["batch_id"])
        self.assertTrue(self.call("check_answers", iteration, **args)["reused"])
        # Действительный кэш и отдельная прежняя попытка с неизвестным исходом.
        for state in ("unknown", "intent"):
            old = {**first, "id": "a" * 64, "status": state, "valid": False}
            store.write("calls/" + old["id"] + ".json", old)
            before = store.records("calls")
            self.call("status", iteration, mode="compact")
            for changed in (False, True):
                answers = self.answers(source)
                if changed:
                    answers[0]["answer"] += " с уточнением"
                out = self.audit.result("check_answers", iteration, {"source": source, "answers": answers})
                self.assertEqual(out["error"]["code"], "outcome_unknown", out)
            self.assertEqual(store.records("calls"), before)
        self.assertEqual(self.model.calls, sent)


if __name__ == "__main__":
    import io
    stream = io.StringIO()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    BASE.mkdir(parents=True, exist_ok=True)
    log = stream.getvalue()
    (BASE / "test-output.txt").write_text(log, encoding="utf-8")
    print(log)
    sys.exit(0 if result.wasSuccessful() else 1)
