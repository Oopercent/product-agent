"""Offline Chat Completions acceptance tests."""
import json
import os
import unittest
from unittest.mock import patch
import httpx
import result_fixture as probe
import tempfile
from pathlib import Path
from wikicore.areas.checks.secondopinion import second_opinion
from wikicore.base.config import ModelService, Provider
from wikicore.base.errors import run_op
from wikicore.areas.checks import checkops as K
from wikicore.areas.checks.apitools import conversation
from wikicore.external.modelcodex import WikiRoSpec



def call(name="wiki_page_read", **args):
    return {"tool_calls": [{"type": "function", "id": "request",
            "function": {"name": name, "arguments": json.dumps(args or {"page": probe.PAGE})}}]}


answer = {"content": json.dumps({"findings": [dict(type="ошибка", summary=probe.CLAIM,
          material=probe.PAGE, excerpt=probe.QUOTE)], "limitations": []})}


class Api(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tid, self.sha = probe.setup_case(self.root)
        self.ctx = K.CheckerCtx(self.root, probe.test_checker.RULES)
        self.version = probe.sha256_file(self.root / probe.PAGE)
        self.ctx.model = ModelService(Provider("routerai", "openai_chat_completions",
            "https://example.invalid", "TEST_ACCESS"), "demo", {}, 250000, 32000, 50,
            extra={"api_max_requests": 8, "second_opinion_wiki_tools": True})
        env = patch.dict(os.environ, TEST_ACCESS="test")
        env.start()
        self.addCleanup(env.stop)
        self.calls = []
        self.ctx.post = self.post

    def post(self, url, **kwargs):
        self.calls.append(kwargs["json"])
        message = self.responses.pop(0)
        if message is None:
            raise httpx.ReadTimeout("timeout")
        if message == "denied":
            return httpx.Response(400, json={"error": {"message": "Tools not supported"}})
        return httpx.Response(200, json={"choices": [{"message": message}],
                             "usage": {"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50}})

    def opinion(self, *messages):
        self.responses = list(messages)
        materials = [dict(kind="result", ref=self.tid, expected_sha256=self.sha)]
        return run_op(second_opinion, self.ctx, self.tid, "Что проверить?", materials, "Спроси")

    def test_journal(self):
        result = self.opinion(call(), answer)
        self.assertEqual(len(self.calls), 2, result)
        self.assertEqual(len(self.calls[0]["tools"]), 4)
        self.assertIn(probe.QUOTE, self.calls[1]["messages"][-1]["content"])
        rid = result["data"]["review_id"]
        review = run_op(K.review_read, self.ctx, rid)["data"]
        self.assertEqual(review["findings"][0]["excerpt_check"], "found_in_read")
        self.assertEqual(review["findings"][0]["location"]["read"]["sha256"], self.version)
        rows = [r for r in self.ctx.journal().records if r.get("review_id") == rid]
        self.assertEqual(sum(r.get("event") == "model_send" for r in rows), 1)
        outcome, = [r for r in rows if r.get("event") == "model_outcome"]
        self.assertEqual(outcome["diagnostics"]["requests"], 2)
        self.assertEqual(outcome["usage"]["total_tokens"], 100)
        reads, = [r for r in rows if r.get("event") == "wiki_reads"]
        self.assertNotIn('"fragment":', json.dumps(reads))

    def test_unknown(self):
        result = self.opinion(call(), None)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result["error"]["code"], "outcome_unknown")

    def test_no_retry_after_loss(self):
        result = self.opinion(None, "denied", answer)
        self.assertEqual(result["error"]["code"], "outcome_unknown")
        self.assertEqual(len(self.calls), 1)

    def test_limits(self):
        self.opinion(*([call()] * 7), answer)
        self.assertEqual(len(self.calls), 8)
        self.assertNotIn("tools", self.calls[-1])
        self.responses = [call(), answer]
        conversation(self.ctx.model, [{"role": "system", "content": "test"}],
                     WikiRoSpec(str(self.root), 1, rules=str(self.ctx.rules_path)), self.post, {})
        self.assertNotIn("tools", self.calls[-1])
        self.assertIn("limit_exceeded", self.calls[-1]["messages"][-2]["content"])

    def test_fallback(self):
        result = self.opinion("denied", answer)
        self.assertIn("отказал", str(result.get("warnings")), result)
        self.assertNotIn("tools", self.calls[1])

    def test_other_profiles(self):
        from wikicore.areas.checks.consult import codex_consult
        from wikicore.areas.checks.secondopinion import second_opinion
        self.ctx.model.extra.update(consult_enabled=True, second_opinion_wiki_tools=True)
        for fn, body in [(second_opinion, dict(findings=[], limitations=[])),
                         (codex_consult, dict(answer="Готово", claims=[], limitations=[], open_questions=[]))]:
            self.responses = [call(), {"content": json.dumps(body)}]
            materials = [dict(kind="result", ref=self.tid, expected_sha256=self.sha)]
            out = run_op(fn, self.ctx, self.tid, "Что проверить?", materials, "Спроси")
            self.assertEqual(out["outcome"], "completed", out)
            self.assertFalse(self.responses)
            self.assertIn(self.version, str(out))
            self.assertIn(probe.CLAIM, self.calls[-1]["messages"][1]["content"])

    def test_denied(self):
        self.opinion(call(page="../raw/test.md"), call("task_read"), answer)
        self.assertIn("error", self.calls[1]["messages"][-1]["content"])
        self.assertIn("unknown_operation", self.calls[2]["messages"][-1]["content"])


if __name__ == "__main__":
    unittest.main()
