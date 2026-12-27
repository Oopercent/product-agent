"""Проверки допуска на входах checker с подставным транспортом."""
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import os
from pathlib import Path
import shutil
import tempfile
from threading import Event
import unittest
from wikicore.journal import personal_path
from unittest.mock import patch

import check_codex_verify as fixture
import test_checker
from wikicore import checkops, consult, journal, modelcall, secondopinion
from wikicore.config import CodexSettings, ModelService, Provider
from wikicore.errors import run_op
from wikicore.taskmodel import load_card


def interrupted_verify(root, svc, task_id, version, started, release):
    ctx = checkops.CheckerCtx(root, test_checker.RULES, model=svc)
    def unavailable_reply(*args, **kwargs):
        started.set()
        release.wait(15)
        # Имитируем аварийное завершение сразу после отправки в подставной транспорт.
        os._exit(7)
    with patch.object(checkops, "chat", side_effect=unavailable_reply):
        run_op(checkops.result_verify, ctx, task_id, version)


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
                                   limits={"verify_attempts_per_task": 1, "lint_script_runs_per_ingest": 1})

    def call(self, scope, task=None, question="Первый вопрос", ctx=None, **args):
        ctx, task = ctx or self.ctx, task or self.tid
        if scope == "verify":
            return run_op(checkops.result_verify, ctx, task, self.sha, **args)
        if scope == "consult":
            return run_op(consult.codex_consult, ctx, task, question, [], "Запрос", **args)
        mat = dict(kind="plan", ref=task, expected_sha256=load_card(self.root, task).plan_sha256)
        return run_op(secondopinion.second_opinion, ctx, task, question, [mat], "Запрос", **args)

    def status(self, rid):
        return run_op(checkops.review_status, self.ctx, rid)["data"]

    def extend(self, token):
        return run_op(checkops.review_extend, self.ctx, "verify", self.tid, "Повтори",
                      token, token["review_id"])

    def records(self, event, scope):
        return [r for r in self.ctx.journal().records if r.get("event") == event and r["scope"] == scope]

    def intent(self, scope, rid):
        with self.ctx.lock():
            journal.append(self.ctx.journal_path, self.ctx.journal(), [
                dict(type="attempt", event="model_send", scope=scope, target_id=self.tid,
                     review_id=rid)])

    def test_verify_multiple_unknown_restart_and_one_shot(self):
        rids = ["RV-20000101-001", "RV-20000101-002"]
        for rid in rids:
            self.intent("verify", rid)
        self.ctx = self.client()
        before = personal_path(self.ctx.journal_path).read_bytes()
        tokens = [self.status(rid)["retry_receipt"] for rid in rids]
        self.assertEqual(personal_path(self.ctx.journal_path).read_bytes(), before)
        with patch.object(checkops, "chat", return_value=modelcall.ModelReply("not_sent")) as chat:
            self.assertEqual(self.call("verify")["error"]["code"], "outcome_unknown")
            self.assertEqual(run_op(checkops.review_extend, self.ctx, "verify", self.tid, "да")
                             ["error"]["code"], "confirmation_required")
            self.assertEqual(self.extend(tokens[0])["outcome"], "completed")
            self.assertEqual(self.extend(tokens[0])["outcome"], "completed")
            self.assertEqual(len(self.records("extension", "verify")), 1)
            self.assertEqual(self.call("verify")["error"]["code"], "outcome_unknown")
            chat.assert_not_called()
            self.assertEqual(self.extend(tokens[1])["outcome"], "completed")
            data = self.call("verify")["data"]
            self.assertEqual(chat.call_count, 1)
            self.assertEqual(self.status(data["review_id"])["review_read"], {"review_id": data["review_id"]})
            send = self.records("model_send", "verify")[-1]
            self.assertEqual(send["retry_of"], rids)
            self.assertEqual(send["retry_extensions"], [r["sha256"] for r in self.records("extension", "verify")])
            self.extend(tokens[0])
            self.assertEqual(len(self.records("extension", "verify")), 2)
            # not_sent освобождает попытку; новая отправка уже без прежнего разрешения.
            chat.return_value = modelcall.ModelReply("error")
            self.assertEqual(self.call("verify")["outcome"], "completed")
            self.assertNotIn("retry_of", self.records("model_send", "verify")[-1])
            self.assertEqual(self.call("verify")["error"]["code"], "limit_exceeded")
            self.assertEqual(chat.call_count, 2)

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
        for scope in ("verify", "second_opinion", "consult"):
            started, release = Event(), Event()
            def transport(*args, **kwargs):
                started.set()
                if not release.wait(5):
                    raise RuntimeError("барьер не снят")
                return modelcall.ModelReply("error")
            module = checkops if scope == "verify" else modelcall
            with self.subTest(scope=scope), patch.object(module, "chat", side_effect=transport) as chat:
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
                        args = {} if scope == "verify" else dict(retry_receipt=token,
                                                               retry_owner_statement="Разрешаю")
                        if scope == "verify":
                            self.assertIn("error", self.extend(token))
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
        child = mp.Process(target=interrupted_verify,
                           args=(self.root, self.svc, self.tid, self.sha, started, release))
        child.start()
        try:
            self.assertTrue(started.wait(15))
            rec, = self.records("model_send", "verify")
            rid = rec["review_id"]
            self.assertEqual(self.status(rid)["status"], "in_progress")
            with patch.object(checkops, "chat") as transport:
                self.assertEqual(self.call("verify")["error"]["object"]["status"], "in_progress")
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
        with patch.object(checkops, "chat", return_value=modelcall.ModelReply("error")) as transport:
            self.assertEqual(self.call("verify")["error"]["code"], "outcome_unknown")
            self.extend(status["retry_receipt"])
            self.assertEqual(self.call("verify")["outcome"], "completed")
            self.assertEqual(transport.call_count, 1)

    def test_legacy_extension_and_corrupted_journal(self):
        self.intent("verify", "RV-20000101-001")
        with self.ctx.lock():
            journal.append(self.ctx.journal_path, self.ctx.journal(), [
                dict(type="attempt", event="extension", scope="verify", target_id=self.tid)])
        self.assertEqual(journal.unknown_outcomes(self.ctx.journal(), "verify", self.tid), [])
        with personal_path(self.ctx.journal_path).open("ab") as file:
            file.write(b"{corrupt\n")
        with patch.object(modelcall, "chat") as direct, patch.object(checkops, "chat") as verify:
            for scope in ("verify", "consult", "second_opinion"):
                self.assertIn("error", self.call(scope))
            direct.assert_not_called()
            verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
