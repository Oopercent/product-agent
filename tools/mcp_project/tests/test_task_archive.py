
from testsupport.paths import vault_rules
"""Стартовый набор и архив на изолированной базе, без вызова модели."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client
from mcp_project.project_server import build_server
from wikicore.areas.tasks import taskarchive as A, handoff, taskcard, taskfiles, taskstate
from wikicore.areas.checks import secondopinion
from wikicore.base.errors import run_op
from wikicore.areas.wiki.project_base import Ctx
from wikicore.formats.taskmodel import CARD_NAME, SEC_ARCHIVE

RULES = vault_rules()


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = Ctx(self.root, RULES)
        body = f"## Уровень\nL2\n\n## {A.DECISIONS}\n\n## {A.STATE}\n"
        created = run_op(taskcard.task_create, self.ctx, "Тест", body, next_step="Проверить")["data"]
        self.tid = created["task_id"]
        self.path = self.ctx.vault.tasks / self.tid / CARD_NAME
        self.sha = created["card_sha256"]

    def ok(self, fn, *args, **kwargs):
        r = run_op(fn, self.ctx, self.tid, *args, **kwargs)
        self.assertEqual(r["outcome"], "completed", r)
        if "card_sha256" in r["data"]:
            self.sha = r["data"]["card_sha256"]
        return r["data"]

    def reject(self, fn, *args):
        before = self.path.read_bytes()
        r = run_op(fn, self.ctx, self.tid, *args)
        self.assertEqual(r["outcome"], "not_applied", r)
        self.assertEqual(before, self.path.read_bytes())
        return r["error"]["message"]

    def update(self, text):
        return self.ok(taskcard.task_update, self.sha, [{"section": A.STATE, "content": text}])

    def test_decisions(self):
        for fn in (taskstate.task_read, taskstate.task_status):
            self.assertEqual(self.ok(fn)["card_schema"], 2)
        old = self.sha
        first = self.ok(taskcard.task_decision_add, old, "Выбор", "Цитата", "Причина", ["Другое"])
        self.assertEqual(first["number"], "Р1")
        self.reject(taskcard.task_decision_add, old, "Ещё", "Цитата", "Причина")
        second = self.ok(taskcard.task_decision_add, self.sha, "Срок", "Цитата 2", "причина не названа")
        self.assertEqual(second["number"], "Р2")
        self.assertIn("Р1 · Выбор\nР2 · Срок", self.ok(taskstate.task_read)["text"])
        self.ok(taskcard.task_confirm, "всё", second["plan_sha256"], "да")
        self.assertTrue(self.ok(taskstate.task_read, mode="resume")["plan_confirmed_current"])
        changed = self.ok(taskcard.task_decision_change, self.sha, "Р1", "Отменено", "Новая цитата", "Иное")
        self.assertNotEqual(second["plan_sha256"], changed["plan_sha256"])
        resume = self.ok(taskstate.task_read, mode="resume")
        self.assertFalse(resume["plan_confirmed_current"])
        self.assertNotIn("Цитата", str(resume))
        self.assertNotIn("Выбор", str(resume))
        self.assertIn("Р1 · Отменено", str(resume))
        plan = secondopinion.resolve(self.root, self.tid, "plan", self.tid)
        self.assertIn("Р1 · Отменено", plan["text"])
        self.assertNotIn("цитата", plan["text"].lower())
        self.assertNotIn(SEC_ARCHIVE, plan["text"])
        records = self.ok(taskcard.task_archive_read, ["Р1", "Р2"])["decisions"]
        self.assertEqual([x["number"] for x in records], ["Р1", "Р2"])
        self.assertEqual(records[0]["rejected_options"], ["Другое"])
        prior = records[0]["history"][0]
        self.assertTrue(prior["date"])
        self.assertEqual(prior["formulation"], "Выбор")
        self.assertEqual(prior["owner_quote"], "Цитата")
        self.assertEqual(prior["change_quote"], "Новая цитата")
        self.assertIn("Р3", self.reject(taskcard.task_archive_read, ["Р1", "Р3"]))
        self.assertIn("Р3", self.reject(taskcard.task_decision_change, self.sha, "Р3", "x", "y", "z"))
        status = self.ok(taskstate.task_status)
        for key in ("decision_count", "archive_count"):
            self.assertEqual(status[key], 2)
            self.assertEqual(resume[key], 2)

    def test_limits_and_guards(self):
        for args in [("a\nb", "q", "r"), ("x", "", "r"), ("", "q", "r"), ("x", "q"), ("x",)]:
            self.reject(taskcard.task_decision_add, self.sha, *args)
        for field in ("content", "append"):
            msg = self.reject(taskcard.task_update, self.sha, [{"section": A.DECISIONS, field: "x"}])
            for name in ("task_decision_add", "task_decision_change"):
                self.assertIn(name, msg)
        self.reject(taskcard.task_update, self.sha, [{"section": SEC_ARCHIVE, "content": None}])
        self.reject(taskcard.task_update, self.sha, [{"section": A.STATE, "append": "x"}])
        result = run_op(taskcard.task_decision_add, self.ctx, self.tid, self.sha, "я"*3001, "q", "r")
        self.assertEqual(result["outcome"], "completed", result)
        self.assertIn("300", str(result["warnings"]))
        self.assertEqual(result["pending_steps"], [])
        self.assertTrue(result["completed_steps"])
        self.assertIn("я"*3001, str(self.ok(taskstate.task_read, mode="resume")))

    def test_journal(self):
        plan = self.ok(taskstate.task_read)["plan_sha256"]
        for text in ("Первое", "Второе", "Новое" * 1000):
            self.assertEqual(self.update(text)["plan_sha256"], plan)
        resume = self.ok(taskstate.task_read, mode="resume")
        self.assertIn("Новое" * 1000, str(resume))
        self.assertNotIn("Второе", str(resume))
        self.assertEqual(resume["journal_count"], 2)
        self.assertEqual(self.ok(taskstate.task_status)["journal_count"], 2)
        all_entries = self.ok(taskcard.task_archive_read, journal_limit=None)["journal"]
        self.assertEqual([e["text"] for e in all_entries], ["Первое", "Второе"])
        self.assertIn("T", all_entries[0]["at"])
        self.assertEqual(self.ok(taskcard.task_archive_read, journal_limit=1)["journal"], all_entries[-1:])

    def test_failure_and_status(self):
        self.update("Ранее")
        self.ok(taskcard.task_decision_add, self.sha, "a", "q", "r")
        before = self.ok(taskstate.task_status)
        with patch.object(A, "atomic_create", side_effect=OSError("disk")):
            self.reject(taskcard.task_decision_add, self.sha, "b", "q", "r")
            self.reject(taskcard.task_decision_change, self.sha, "Р1", "b", "q", "r")
            self.reject(taskcard.task_update, self.sha, [{"section": A.STATE, "content": "Иное"}])
        self.assertEqual(before, self.ok(taskstate.task_status))
        with patch.object(taskcard, "write_card", side_effect=OSError("commit")):
            result = run_op(taskcard.task_decision_add, self.ctx, self.tid, self.sha, "b", "q", "r")
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["completed_steps"], [])
        self.assertTrue(result["pending_steps"])
        self.assertEqual(before, self.ok(taskstate.task_status))
        self.assertIn("Р2", self.reject(taskcard.task_archive_read, ["Р2"]))

    def test_lost_receipt_after_commit(self):
        write = taskcard.write_card

        def lost_receipt(path, text):
            write(path, text)
            raise OSError("lost receipt")

        with patch.object(taskcard, "write_card", side_effect=lost_receipt):
            result = run_op(taskcard.task_decision_add, self.ctx, self.tid, self.sha, "Выбор", "Да", "Причина")
        self.assertEqual(result["outcome"], "unknown")
        status = self.ok(taskstate.task_status)
        self.assertEqual(status["card_sha256"], result["error"]["object"]["expected_new_card_sha256"])
        self.assertEqual(status["archive_count"], 1)
        record = self.ok(taskcard.task_archive_read, ["Р1"])["decisions"][0]
        self.assertEqual(record["formulation"], "Выбор")

    def test_missing_sections_and_empty_template(self):
        for body in ("## Цель\\nТест", f"## {A.DECISIONS}\\n   "):
            created = run_op(taskcard.task_create, self.ctx, "Тест", body, next_step="Проверить")["data"]
            self.tid = created["task_id"]
            self.ok(taskcard.task_decision_add, created["card_sha256"], "Выбор", "Да", "Причина")
            self.ok(taskcard.task_decision_change, self.sha, "Р1", "Иное", "Нет", "Причина")
            self.assertIn("Р1 · Иное", self.ok(taskstate.task_read)["text"])

    def test_protected(self):
        self.ok(taskcard.task_decision_add, self.sha, "a", "q", "r")
        self.update("Старое")
        self.update("Новое")
        files = list((self.root / "workspace/task_archives" / self.tid).glob("*.json"))
        self.assertEqual(len(files), 2)
        for path in files:
            before = path.read_bytes()
            for rel in (str(path), "../../task_archives/" + self.tid + "/" + path.name):
                self.reject(taskfiles.task_file_read, rel)
                self.reject(taskfiles.task_file_create, rel, "x")
                self.reject(taskfiles.task_file_replace, rel, path.stem, "x")
                self.reject(taskfiles.task_file_patch, rel, path.stem,
                            [{"start_line": 1, "end_line": 1, "new_text": "x"}])
            self.assertEqual(before, path.read_bytes())

    def test_legacy_and_handoff(self):
        self.path.write_bytes(f"# Тест\n## {A.STATE}\nНачало\n".encode())
        self.assertEqual(self.ok(taskstate.task_read)["card_schema"], 1)
        self.ok(taskcard.task_update, self.sha, [{"section": A.DECISIONS, "content": "Как раньше"}])
        self.ok(taskcard.task_update, self.sha, [{"section": A.STATE, "append": "Ещё"}])
        self.assertEqual(self.ok(taskstate.task_status)["card_schema"], 1)
        self.ok(handoff.handoff_save, self.sha, "Дальше")
        read = self.ok(handoff.handoff_read)
        self.assertEqual(read["header"]["card_sha256"], self.sha)
        self.assertEqual(read["text"].strip(), "Дальше")

    async def test_client_descriptions(self):
        async with Client(build_server(self.ctx)) as client:
            docs = {tool.name: tool.description for tool in await client.list_tools()}
        fields = ("card_schema", "decision_count", "archive_count", "journal_count")
        expected = {
            "task_create": ("схеме 2", "card_schema", A.DECISIONS, "task_decision_add"),
            "task_update": ("Схема 1. append разрешён", "Схема 2", A.STATE, A.DECISIONS,
                            "task_decision_add", "task_decision_change", "только content",
                            "в журнал задачи с датой", "task_archive_read", "append отклоняется",
                            "не меняет plan_sha256"),
            "task_read": (*fields, "mode=resume", "Р<n> · формулировка", A.STATE,
                          "прежние формулировки", "task_archive_read"),
            "task_status": fields,
        }
        for name, phrases in expected.items():
            for phrase in phrases:
                with self.subTest(name=name, phrase=phrase):
                    self.assertIn(phrase, docs[name])

    def test_before_first_decision(self):
        created = run_op(taskcard.task_create, self.ctx, "Тест", "## Цель\nПроверка", next_step="Проверить")
        self.assertEqual(created["data"]["card_schema"], 2)
        self.tid = created["data"]["task_id"]
        updated = run_op(taskcard.task_update, self.ctx, self.tid, created["data"]["card_sha256"],
                         [{"section": A.STATE, "content": "Начато"}])
        for response in (created, updated):
            self.assertEqual(response["outcome"], "completed", response)
            self.assertNotIn(A.DECISIONS, str(response.get("warnings", [])))
        for kwargs in ({}, {"sections": ["Цель"]}, {"mode": "resume"}):
            data = self.ok(taskstate.task_read, **kwargs)
            self.assertEqual(data["card_schema"], 2)
            for key in ("decision_count", "archive_count", "journal_count"):
                self.assertEqual(data[key], 0)
        self.assertNotIn(A.DECISIONS, data["missing_sections"])
        explicit = self.ok(taskstate.task_read, sections=[A.DECISIONS])
        self.assertIn(A.DECISIONS, explicit["missing_sections"])
        self.ok(taskcard.task_decision_add, self.sha, "Принято", "Да", "Причина")
        self.assertIn("Р1 · Принято", self.ok(taskstate.task_read)["text"])
        resume = self.ok(taskstate.task_read, mode="resume")
        sections = {s["heading"]: s["text"] for s in resume["sections"]}
        self.assertIn("Р1 · Принято", sections[A.DECISIONS])

    def test_legacy_missing_decisions(self):
        self.path.write_bytes("# Тест\n## Цель\nПроверка\n".encode())
        self.assertIn(A.DECISIONS, self.ok(taskstate.task_read, mode="resume")["missing_sections"])
        result = run_op(taskcard.task_update, self.ctx, self.tid, self.sha,
                        [{"section": A.STATE, "append": "Начато"}])
        self.assertEqual(result["outcome"], "completed", result)
        self.assertIn(f"Отсутствует раздел «{A.DECISIONS}»", result["warnings"])

    async def test_mcp(self):
        async with Client(build_server(self.ctx)) as client:
            args = dict(task_id=self.tid, expected_card_sha256=self.sha, formulation="А",
                        owner_quote="Да", reason="Причина")
            for name in ("task_decision_add", "task_decision_change"):
                result = (await client.call_tool(name, args)).structured_content
                self.assertEqual(result["outcome"], "completed", result)
                args.update(expected_card_sha256=result["data"]["card_sha256"],
                            number="Р1", formulation="Б")
            data = (await client.call_tool("task_archive_read", dict(
                task_id=self.tid, numbers=["Р1"], journal_limit=None))).structured_content
            self.assertEqual(data["data"]["decisions"][0]["formulation"], "Б")


if __name__ == "__main__":
    unittest.main()
