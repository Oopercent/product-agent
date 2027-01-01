
from testsupport.paths import vault_rules
"""Список проверок задачи в task_read/task_status: только чтение журнала, вне хэшей."""
import tempfile
import unittest
from pathlib import Path

from fastmcp import Client
from mcp_project.project_server import build_server
from wikicore.areas.tasks import results, taskstate
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_bytes
from wikicore.areas.checks.reviewlog import append
from wikicore.formats.journal import parse_journal
from wikicore.areas.wiki.project_base import Ctx
from wikicore.formats.taskmodel import Card, SEC_RESULT, content_sha256

RULES = vault_rules()
TID = "T-20261120-002"


class TaskReviewsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-task-reviews-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for d in ("raw", "wiki", "workspace/verdicts", "workspace/tasks", "workspace/decisions",
                  "workspace/approved_copies"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        self.td = self.root / "workspace/tasks" / TID
        self.td.mkdir()
        self.card_path = self.td / "task_card.md"
        self.card_path.write_text("# Задача\n\n## Цель\nЦЕЛЬ\n\n## Уровень\nL2\n",
                                  encoding="utf-8", newline="")
        res = self.td / "result.md"
        res.write_text("# Итог\n", encoding="utf-8", newline="")
        files = [{"role": "primary", "relative_name": "result.md",
                  "sha256": sha256_bytes(res.read_bytes())}]
        self.content_sha = content_sha256(files)
        card = Card(self.card_path.read_text(encoding="utf-8"))
        self.card_path.write_text(card.with_server(SEC_RESULT, {
            "files": files, "content_sha256": self.content_sha, "basis_references": []}),
            encoding="utf-8", newline="")
        (self.td / "draft.md").write_text("черновик\n", encoding="utf-8", newline="")
        self.ctx = Ctx(self.root, RULES)
        self.journal = self.ctx.journal_path

    def card(self):
        return Card(self.card_path.read_text(encoding="utf-8"))

    def write_reviews(self):
        st = parse_journal(self.journal)
        plan = self.card().plan_sha256
        draft_sha = sha256_bytes((self.td / "draft.md").read_bytes())
        mats = [{"id": "C1", "kind": "plan", "ref": TID, "sha256": plan, "role": "checked"},
                {"id": "C2", "kind": "task_file", "ref": "draft.md", "sha256": draft_sha,
                 "role": "checked"}]
        append(self.journal, st, [
            # прежний plan_review
            {"type": "attempt", "event": "script_run", "scope": "verify", "target_id": TID,
             "review_id": "RV-20261101-001", "versions": {"plan_sha256": plan,
                                                          "plan_hash_schema": 2},
             "mode": "plan", "result": "passed"},
            {"type": "finding", "review_id": "RV-20261101-001", "finding_id": "M1",
             "origin": "model", "category": "hidden_assumption"},
            {"type": "verdict", "review_id": "RV-20261101-001", "scope": "verify",
             "target_id": TID, "versions": {"plan_sha256": plan, "plan_hash_schema": 2},
             "verdict": "passed_with_notes", "mode": "plan"},
            {"type": "mark", "review_id": "RV-20261101-001", "finding_id": "M1",
             "mark": "correct", "owner_statement": "верно"},
            {"type": "attempt", "event": "script_run", "scope": "verify", "target_id": TID,
             "review_id": "RV-20261102-001", "versions": {"content_sha256": self.content_sha},
             "mode": "standard", "result": "passed"},
            {"type": "verdict", "review_id": "RV-20261102-001", "scope": "verify",
             "target_id": TID, "versions": {"content_sha256": self.content_sha},
             "verdict": "passed", "mode": "standard"},
            # второе мнение с двумя замечаниями, одно отмечено
            {"type": "attempt", "event": "model_send", "scope": "second_opinion",
             "target_id": TID, "review_id": "RV-20261120-001", "kind": "second_opinion",
             "question": "Что пропущено?", "owner_statement": "Запроси второе мнение",
             "materials": mats},
            {"type": "attempt", "event": "model_outcome", "scope": "second_opinion",
             "target_id": TID, "review_id": "RV-20261120-001", "status": "received"},
            {"type": "finding", "review_id": "RV-20261120-001", "finding_id": "O1",
             "origin": "model"},
            {"type": "finding", "review_id": "RV-20261120-001", "finding_id": "O2",
             "origin": "model"},
            {"type": "opinion", "review_id": "RV-20261120-001", "scope": "second_opinion",
             "target_id": TID, "status": "received", "materials": mats},
            {"type": "mark", "review_id": "RV-20261120-001", "finding_id": "O2",
             "mark": "false", "owner_statement": "ложно"},
            # второе мнение с неизвестным исходом
            {"type": "attempt", "event": "model_send", "scope": "second_opinion",
             "target_id": TID, "review_id": "RV-20261120-002", "kind": "second_opinion",
             "question": "Ещё вопрос", "materials": mats[:1]},
            # проверки другой задачи и ingest в список не попадают
            {"type": "verdict", "review_id": "RV-20261103-001", "scope": "verify",
             "target_id": "T-20261120-999", "versions": {}, "verdict": "passed"},
            {"type": "verdict", "review_id": "RV-20261103-002", "scope": "ingest",
             "target_id": TID, "versions": {}, "verdict": "passed"}])

    def test_list_contents_and_hashes(self):
        before = self.card_path.read_bytes()
        card_sha, plan_sha = self.card().sha256, self.card().plan_sha256
        r = run_op(taskstate.task_read, self.ctx, TID)
        self.assertEqual(r["data"]["reviews"], [])
        self.assertIsNone(r["data"]["reviews_problem"])
        self.write_reviews()
        r = run_op(taskstate.task_read, self.ctx, TID)
        self.assertEqual(r["outcome"], "completed", r)
        self.assertEqual(self.card_path.read_bytes(), before)
        self.assertEqual((r["data"]["card_sha256"], r["data"]["plan_sha256"]),
                         (card_sha, plan_sha))
        self.assertNotIn("RV-", r["data"]["text"])
        items = {i["review_id"]: i for i in r["data"]["reviews"]}
        self.assertEqual(list(items), ["RV-20261101-001", "RV-20261102-001",
                                       "RV-20261120-001", "RV-20261120-002"])
        plan = items["RV-20261101-001"]
        self.assertEqual((plan["kind"], plan["verdict"], plan["findings"],
                          plan["marked_correct"], plan["unmarked"]),
                         ("plan_review", "passed_with_notes", 1, 1, 0))
        self.assertTrue(plan["materials_current"])
        ver = items["RV-20261102-001"]
        self.assertEqual((ver["materials"][0]["kind"], ver["status"], ver["mode"]),
                         ("result", "passed", "standard"))
        self.assertTrue(ver["materials_current"])
        so = items["RV-20261120-001"]
        self.assertEqual((so["kind"], so["question"], so["status"], so["verdict"]),
                         ("second_opinion", "Что пропущено?", "received", None))
        self.assertEqual((so["findings"], so["marked_correct"], so["marked_false"],
                          so["unmarked"]), (2, 0, 1, 1))
        self.assertTrue(so["at"])
        self.assertTrue(so["materials_current"])
        self.assertEqual(items["RV-20261120-002"]["status"], "unknown")
        self.assertTrue(any("без отметки владельца" in w and "RV-20261120-001" in w
                            for w in r["warnings"]))
        # task_status возвращает тот же список
        s = run_op(taskstate.task_status, self.ctx, TID)
        self.assertEqual(s["data"]["reviews"], r["data"]["reviews"])

    def test_append_leaves_acceptance_and_review_on_previous_version(self):
        self.write_reviews()
        accepted = run_op(results.result_accept, self.ctx, TID, self.content_sha,
                          "комплект", "Принимаю тестовый комплект")
        status = run_op(taskstate.task_status, self.ctx, TID)["data"]
        self.assertTrue(status["result"]["accepted_current_version"])
        self.assertEqual(set(status["checks"]), {"unknown_paid_outcomes"})
        history = self.journal.read_bytes()
        added = run_op(results.result_add_attachment, self.ctx, TID,
                       accepted["data"]["card_sha256"], "draft.md")
        self.assertEqual(added["outcome"], "completed", added)
        status = run_op(taskstate.task_status, self.ctx, TID)["data"]
        self.assertNotEqual(status["result"]["content_sha256"], self.content_sha)
        self.assertFalse(status["result"]["accepted_current_version"])
        self.assertEqual(self.card().confirmations[-1], accepted["data"]["acceptance"])
        self.assertEqual(self.journal.read_bytes(), history)
        review = next(r for r in status["reviews"] if r["review_id"] == "RV-20261102-001")
        self.assertFalse(review["materials_current"])

    def test_currency_changes_on_read(self):
        self.write_reviews()
        (self.td / "draft.md").write_text("другой черновик\n", encoding="utf-8", newline="")
        text = self.card_path.read_text(encoding="utf-8").replace("ЦЕЛЬ", "НОВАЯ ЦЕЛЬ")
        self.card_path.write_text(text, encoding="utf-8", newline="")
        items = {i["review_id"]: i for i in
                 run_op(taskstate.task_read, self.ctx, TID)["data"]["reviews"]}
        self.assertFalse(items["RV-20261101-001"]["materials_current"])
        so = {m["kind"]: m["current"] for m in items["RV-20261120-001"]["materials"]}
        self.assertEqual(so, {"plan": False, "task_file": False})
        self.assertTrue(items["RV-20261102-001"]["materials_current"])
        (self.td / "result.md").write_text("изменён\n", encoding="utf-8", newline="")
        items = {i["review_id"]: i for i in
                 run_op(taskstate.task_read, self.ctx, TID)["data"]["reviews"]}
        self.assertFalse(items["RV-20261102-001"]["materials_current"])

    def test_damaged_journal_does_not_block(self):
        self.write_reviews()
        data = self.journal.read_bytes()
        self.journal.write_bytes(data + b"{broken\n")
        for fn in (taskstate.task_read, taskstate.task_status):
            r = run_op(fn, self.ctx, TID)
            self.assertEqual(r["outcome"], "completed", r)
            self.assertEqual(r["data"]["reviews"], [])
            self.assertIn("повреждён", r["data"]["reviews_problem"])
            self.assertTrue(any("список проверок задачи недоступен" in w for w in r["warnings"]))
        self.journal.write_bytes(b"\xff\xfe")
        r = run_op(taskstate.task_read, self.ctx, TID)
        self.assertEqual(r["data"]["reviews"], [])
        self.assertTrue(r["data"]["reviews_problem"])

    def test_read_does_not_write_journal(self):
        self.write_reviews()
        before = self.journal.read_bytes()
        run_op(taskstate.task_read, self.ctx, TID)
        run_op(taskstate.task_status, self.ctx, TID)
        self.assertEqual(self.journal.read_bytes(), before)

    async def test_mcp_read_late_section_and_continue_at_same_version(self):
        long_section = "## Длинный\n" + "аб🙂" * 11000
        card = "\n\n".join(("## Уровень\nL1", "## Ранний\n" + "x" * 33000,
                            "```md\n## В блоке кода\n```", long_section, "## Поздний\nпоздно"))
        async with Client(build_server(self.ctx)) as client:
            created = await client.call_tool("task_create", {"next_step": "Проверить", "title": "Длинная карточка", "card": card})
            task_id = created.structured_content["data"]["task_id"]

            async def read(**kwargs):
                result = await client.call_tool("task_read", {"task_id": task_id, **kwargs})
                return result.structured_content

            legacy = await read()
            self.assertEqual(set(legacy["data"]), {"task_id", "path", "card_sha256", "plan_sha256",
                                                  "level", "chars", "text", "reviews", "card_schema",
                                                  "decision_count", "archive_count", "journal_count",
                                                  "reviews_problem", "status", "explanation",
                                                  "status_since"})
            self.assertEqual(len(legacy["data"]["text"]), 32000)
            self.assertNotIn("Поздний", legacy["data"]["text"])
            late = (await read(sections=["Поздний", "В блоке кода", "Ранний"]))["data"]
            self.assertEqual([s["heading"] for s in late["sections"]], ["Поздний", "Ранний"])
            self.assertEqual(late["sections"][0]["text"], "## Поздний\nпоздно\n")
            self.assertEqual(late["missing_sections"], ["В блоке кода"])

            address = {"sections": ["Длинный"]}
            first = (await read(sections=["Длинный", "Поздний"]))["data"]
            part, deferred = first["sections"]
            self.assertEqual(deferred["next_offset"], 0)
            self.assertEqual(part["next_offset"], 32000)
            continuation = dict(address, section_offset=part["next_offset"])
            self.assertEqual((await read(**continuation))["error"]["code"], "invalid_argument")
            continuation["expected_card_sha256"] = first["card_sha256"]
            tail = (await read(**continuation))["data"]["sections"][0]
            self.assertEqual(tail["start_char"], 32000)
            self.assertIsNone(tail["next_offset"])
            self.assertTrue(part["text"] + tail["text"] == long_section + "\n",
                            "склеенные фрагменты должны совпасть с текстом раздела")
            changed = await client.call_tool("task_update", {
                "task_id": task_id, "expected_card_sha256": first["card_sha256"],
                "changes": [{"section": "Прогресс", "append": "Новая запись"}]})
            conflict = await read(**continuation)
            self.assertEqual(conflict["error"]["code"], "version_conflict")
            self.assertEqual(conflict["error"]["object"]["card_sha256"],
                             changed.structured_content["data"]["card_sha256"])
            self.assertEqual(changed.structured_content["data"]["plan_sha256"], first["plan_sha256"])

    async def test_mcp_resume_flags_required_consent_reviews_and_unknown_outcomes(self):
        self.write_reviews()
        append(self.journal, parse_journal(self.journal), [{
            "type": "attempt", "event": "model_send", "scope": "consult", "target_id": TID,
            "review_id": "RV-20261120-003", "versions": {"content_sha256": self.content_sha},
            "mode": "standard"}])
        (self.td / "calc_records/C-001").mkdir(parents=True)
        async with Client(build_server(self.ctx)) as client:
            async def call(tool, **kwargs):
                reply = await client.call_tool(tool, {"task_id": TID, **kwargs})
                return reply.structured_content

            response = await call("task_read", mode="resume")
            data = response["data"]
            self.assertNotIn("text", data)
            self.assertNotIn("work_files", data)
            self.assertTrue(data["plan_confirmation_required"])
            self.assertTrue(data["result"]["acceptance_required"])
            self.assertEqual(data["result"]["content_sha256"], self.content_sha)
            self.assertTrue(any("требуется подтверждение текущего плана" in w
                                for w in response["warnings"]))
            self.assertTrue(any("требуется принятие владельца" in w for w in response["warnings"]))
            self.assertTrue(any("без отметки владельца" in w and "RV-20261120-001" in w
                                for w in response["warnings"]))
            self.assertTrue(any("неизвестным исходом" in w for w in response["warnings"]))
            reviews = {item["review_id"]: item for item in data["reviews"]}
            self.assertEqual(set(reviews), {"RV-20261120-001", "RV-20261120-002", "RV-20261120-003"})
            self.assertEqual(reviews["RV-20261120-001"]["unmarked"], 1)
            self.assertEqual(reviews["RV-20261120-002"]["status"], "unknown")
            expected = {"RV-20261120-002", "RV-20261120-003"}
            for view in (data, (await call("task_status"))["data"]):
                self.assertEqual({i["review_id"] for i in view["checks"]["unknown_paid_outcomes"]}, expected)
            full = (await call("task_read"))["data"]
            self.assertEqual({i["review_id"] for i in full["reviews"] if i["status"] == "unknown"}, expected)
            self.assertEqual(data["calculations_needing_status"][0]["calculation_id"], "C-001")
            confirmed = await call("task_confirm", expected_plan_sha256=data["plan_sha256"],
                                   scope="План работы", owner_statement="Подтверждаю план")
            accepted = await call("result_accept", expected_content_sha256=self.content_sha,
                                  scope="Публикация", owner_statement="Принимаю комплект")
            self.assertEqual((confirmed["outcome"], accepted["outcome"]), ("completed", "completed"))
            await call("handoff_save", expected_card_sha256=accepted["data"]["card_sha256"],
                       expected_result_sha256=self.content_sha, content="Тест")
            fresh = (await call("task_read", mode="resume"))["data"]
            self.assertTrue(fresh["plan_confirmed_current"])
            self.assertTrue(fresh["result"]["accepted_current_version"])
            self.assertEqual([c["scope"] for c in fresh["confirmations"]], ["План работы", "Публикация"])
            self.assertEqual(fresh["handoff"]["versions_changed_since"], [])

            changed = await call("task_update", expected_card_sha256=fresh["card_sha256"],
                                 changes=[{"section": "Цель", "content": "Новая цель"}])
            (self.td / "result.md").write_text("# Новый текст\n", encoding="utf-8")
            response = await call("task_read", mode="resume")
            stale = response["data"]
            self.assertTrue(stale["plan_confirmation_required"])
            self.assertTrue(any("прежние подтверждения не актуальны" in w for w in response["warnings"]))
            self.assertFalse(stale["result"]["working_files_match"])
            self.assertTrue(stale["result"]["accepted_current_version"])
            self.assertTrue(any("рабочие файлы комплекта изменились" in w for w in response["warnings"]))
            self.assertEqual(stale["handoff"]["versions_changed_since"], ["plan", "card"])
            await call("result_update", expected_card_sha256=changed["data"]["card_sha256"],
                       primary_file="result.md", attachments=[], basis_references=[])
            updated = (await call("task_read", mode="resume"))["data"]
            self.assertNotEqual(updated["result"]["content_sha256"], self.content_sha)
            self.assertTrue(updated["result"]["working_files_match"])
            self.assertFalse(updated["result"]["accepted_current_version"])
            self.assertTrue(updated["result"]["acceptance_required"])
            self.assertEqual(updated["handoff"]["versions_changed_since"], ["plan", "card", "result"])

    async def test_mcp_resume_shows_latest_progress_and_unreadable_journal(self):
        progress = "## Прогресс\n\n" + "А" * 3100 + "\nПоследний шаг\n"
        card_text = self.card_path.read_text(encoding="utf-8")
        sections = "\n## Границы\nТолько чтение\n\n## Существенные принятые решения\nСверить итог\n"
        self.card_path.write_text(card_text + sections + "\n" + progress, encoding="utf-8", newline="")
        self.journal.write_bytes(b"broken\n")
        async with Client(build_server(self.ctx)) as client:
            arguments = {"task_id": TID}
            result = await client.call_tool("task_read", {**arguments, "mode": "resume"})
            response = result.structured_content
            data = response["data"]
            self.assertEqual(data["reviews"], [])
            self.assertIn("повреждён", data["reviews_problem"])
            self.assertIn("problem", data["checks"])
            selected = {s["heading"]: s for s in data["sections"]}
            self.assertIn("ЦЕЛЬ", selected["Цель"]["text"])
            self.assertIn("Только чтение", selected["Границы"]["text"])
            self.assertIn("Сверить итог", selected["Существенные принятые решения"]["text"])
            last_progress = selected["Прогресс"]
            self.assertGreater(last_progress["start_char"], 0)
            self.assertTrue(last_progress["text"].endswith("Последний шаг\n"))
            self.assertTrue(any("дочитайте" in w for w in response["warnings"]))
            result = await client.call_tool("task_read", {**arguments, "sections": ["Прогресс"],
                                            "expected_card_sha256": data["card_sha256"]})
            self.assertEqual(result.structured_content["data"]["sections"][0]["text"], progress)


if __name__ == "__main__":
    unittest.main()
