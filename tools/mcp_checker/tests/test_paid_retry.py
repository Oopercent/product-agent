"""Проверки допуска на входах checker с подставным транспортом."""
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import os
from pathlib import Path
import shutil
import tempfile
from threading import Event
import unittest
from wikicore.formats.journal import personal_path
from unittest.mock import patch

import result_fixture as fixture
import test_checker
from wikicore.areas.checks import reviewlog
from wikicore.areas.checks import checkops, consult, modelcall, secondopinion
from wikicore.formats import journal
from wikicore.base.config import CodexSettings, ModelService, Provider
from wikicore.base.errors import run_op
from wikicore.formats.taskmodel import load_card


def interrupted_consult(root, svc, task_id, started, release):
    ctx = checkops.CheckerCtx(root, test_checker.RULES, model=svc)
    def unavailable_reply(*args, **kwargs):
        started.set()
        release.wait(15)
        # Имитируем аварийное завершение сразу после отправки в подставной транспорт.
        os._exit(7)
    with patch.object(modelcall, "chat", side_effect=unavailable_reply):
        run_op(consult.codex_consult, ctx, task_id, "Вопрос", [], "Запрос")


class RetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tid, self.sha = fixture.setup_case(self.root)
        cs = CodexSettings("test", "high", str(self.root), 272000, 95, 200000)
        self.svc = ModelService(Provider("codex", "codex_cli", "", "", codex=cs),
                                cs.model, {}, 250000, 32000, 60, extra={"consult_enabled": True})
        self.ctx = self.client()
        self.other = "T-20000101-001"
        tasks = self.root / "workspace/tasks"
        shutil.copytree(tasks / self.tid, tasks / self.other)

    def client(self):
        return checkops.CheckerCtx(self.root, test_checker.RULES, model=self.svc,
                                   limits={"lint_script_runs_per_ingest": 1})

    def call(self, scope, task=None, question="Первый вопрос", ctx=None, **args):
        ctx, task = ctx or self.ctx, task or self.tid
        if scope == "consult":
            return run_op(consult.codex_consult, ctx, task, question, [], "Запрос", **args)
        mat = dict(kind="plan", ref=task, expected_sha256=load_card(self.root, task).plan_sha256)
        return run_op(secondopinion.second_opinion, ctx, task, question, [mat], "Запрос", **args)

    def status(self, rid):
        return run_op(checkops.review_status, self.ctx, rid)["data"]

    def records(self, event, scope):
        return [r for r in self.ctx.journal().records if r.get("event") == event and r["scope"] == scope]

    def intent(self, scope, rid):
        with self.ctx.lock():
            reviewlog.append(self.ctx.journal_path, self.ctx.journal(), [
                dict(type="attempt", event="model_send", scope=scope, target_id=self.tid,
                     review_id=rid)])

    def test_shared_id_arrives_during_model_call(self):
        path = self.ctx.journal_path
        for scope, text in (
            ("consult", '{"answer":"saved","claims":[],"open_questions":[],"limitations":[]}'),
            ("second_opinion", '{"findings":[],"limitations":["saved"]}'),
        ):
            def transport(*args, **kwargs):
                private = personal_path(path)
                self.prefix = private.read_bytes()
                self.original = journal.parse_single(private).records[-1]["review_id"]
                path.parent.mkdir(parents=True, exist_ok=True)
                reviewlog.append(path, journal.parse_single(path), [
                    dict(type="attempt", event="script_run", scope="wiki",
                         review_id=self.original, target_id="wiki")])
                self.shared = path.read_bytes()
                return modelcall.ModelReply("received", text)

            with self.subTest(scope=scope), patch.object(modelcall, "chat", side_effect=transport):
                reply = self.call(scope)
                self.assertEqual(reply["outcome"], "completed", reply)
                data = reply["data"]
                self.assertNotEqual(data["review_id"], self.original)
                saved = run_op(checkops.review_read, self.ctx, data["review_id"])["data"]
                self.assertEqual(saved["scope"], scope)
                self.assertEqual(saved["status"], "received")
                for result in (data, saved):
                    self.assertIn("saved", result["answer" if scope == "consult" else "limitations"])
                self.assertTrue(personal_path(path).read_bytes().startswith(self.prefix))
                self.assertEqual(path.read_bytes(), self.shared)
                self.assertTrue(self.ctx.journal().ok)

    def test_direct_unknown_and_restart(self):
        for scope in ("consult", "second_opinion"):
            with self.subTest(scope=scope), patch.object(modelcall, "chat") as chat:
                chat.return_value = modelcall.ModelReply("unknown")
                rid = self.call(scope)["data"]["review_id"]
                self.assertEqual(self.call(scope, question="Новый вопрос")["error"]["code"], "outcome_unknown")
                token = self.status(rid)["retry_receipt"]
                self.assertEqual(self.call(scope, retry_receipt=token)["error"]["code"], "outcome_unknown")
                self.assertEqual(chat.call_count, 1)
                self.ctx = self.client()
                retry = dict(retry_receipt=token, retry_owner_statement="Разрешаю повтор")
                chat.return_value = modelcall.ModelReply("not_sent")
                self.assertEqual(self.call(scope, task=self.other, **retry)["error"]["code"], "version_conflict")
                self.assertEqual(self.call(scope, task=self.other)["outcome"], "completed")
                self.assertEqual(self.call(scope, **retry)["outcome"], "completed")
                self.assertEqual(self.call(scope, **retry)["error"]["code"], "version_conflict")
                self.assertEqual(chat.call_count, 3)
                self.assertEqual(self.records("model_send", scope)[-1]["retry_of"], [rid])
                self.assertEqual(self.call(scope)["outcome"], "completed")

    def test_direct_old_intents_are_individually_authorized(self):
        for scope, rid in (("consult", "RV-20000101-001"), ("consult", "RV-20000101-002")):
            self.intent(scope, rid)
        retry = dict(retry_receipt=self.status(rid)["retry_receipt"], retry_owner_statement="Разрешаю")
        with patch.object(modelcall, "chat", return_value=modelcall.ModelReply("error")) as chat:
            self.assertIn("error", self.call("second_opinion", **retry))
            chat.assert_not_called()
            self.assertEqual(self.call("second_opinion")["outcome"], "completed")
            self.assertEqual(self.call("consult", **retry)["outcome"], "completed")
            self.assertIn("error", self.call("consult"))
            self.assertIn("error", self.call("consult", **retry))
            self.assertEqual(chat.call_count, 2)
            remaining = journal.unknown_outcomes(self.ctx.journal(), "consult", self.tid)
            self.assertEqual([row["review_id"] for row in remaining], ["RV-20000101-001"])

    def test_live_call_blocks_another_client(self):
        for scope in ("second_opinion", "consult"):
            started, release = Event(), Event()
            def transport(*args, **kwargs):
                started.set()
                if not release.wait(5):
                    raise RuntimeError("барьер не снят")
                return modelcall.ModelReply("error")
            with self.subTest(scope=scope), patch.object(modelcall, "chat", side_effect=transport) as chat:
                with ThreadPoolExecutor(1) as pool:
                    active = pool.submit(self.call, scope)
                    try:
                        self.assertTrue(started.wait(5))
                        rec, = self.records("model_send", scope)
                        status = self.status(rec["review_id"])
                        self.assertEqual(status["status"], "in_progress", status)
                        self.assertNotIn("retry_receipt", status)
                        token = dict(scope=scope, target_id=self.tid, review_id=rec["review_id"],
                                     state_version=rec["sha256"])
                        args = dict(retry_receipt=token,
                                    retry_owner_statement="Разрешаю")
                        self.assertIn("error", self.call(scope, ctx=self.client(), **args))
                        self.assertEqual(chat.call_count, 1)
                        self.assertEqual(len(self.records("model_send", scope)), 1)
                    finally:
                        release.set()
                    self.assertEqual(active.result()["outcome"], "completed")
                self.assertEqual(len(self.records("model_outcome", scope)), 1)

    def test_process_exit_leaves_retryable_intent(self):
        mp = multiprocessing.get_context("spawn")
        started, release = mp.Event(), mp.Event()
        child = mp.Process(target=interrupted_consult,
                           args=(self.root, self.svc, self.tid, started, release))
        child.start()
        try:
            self.assertTrue(started.wait(15))
            rec, = self.records("model_send", "consult")
            rid = rec["review_id"]
            self.assertEqual(self.status(rid)["status"], "in_progress")
            with patch.object(modelcall, "chat") as transport:
                self.assertEqual(self.call("consult")["error"]["object"]["status"], "in_progress")
                transport.assert_not_called()
        finally:
            release.set()
            child.join(20)
            if child.is_alive():
                child.terminate()
                child.join()
        self.assertEqual(child.exitcode, 7)
        status = self.status(rid)
        self.assertEqual(status["status"], "unknown")
        with patch.object(modelcall, "chat", return_value=modelcall.ModelReply("error")) as transport:
            self.assertEqual(self.call("consult")["error"]["code"], "outcome_unknown")
            retry = self.call("consult", retry_receipt=status["retry_receipt"], retry_owner_statement="Повтори")
            self.assertEqual(retry["outcome"], "completed", retry)
            self.assertEqual(transport.call_count, 1)

    def test_legacy_extension_and_corrupted_journal(self):
        self.intent(scope="verify", rid="RV-20000101-001")
        old = self.status("RV-20000101-001")
        self.assertEqual(old["status"], "unknown")
        self.assertNotIn("retry_receipt", old)
        with self.ctx.lock():
            reviewlog.append(self.ctx.journal_path, self.ctx.journal(), [
                dict(type="attempt", event="extension", scope="verify", target_id=self.tid)])
        self.assertEqual(journal.unknown_outcomes(self.ctx.journal(), "verify", self.tid), [])
        with personal_path(self.ctx.journal_path).open("ab") as file:
            file.write(b"{corrupt\n")
        with patch.object(modelcall, "chat") as direct:
            for scope in ("consult", "second_opinion"):
                self.assertIn("error", self.call(scope))
            direct.assert_not_called()


if __name__ == "__main__":
    unittest.main()
