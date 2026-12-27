"""Проверка версии, адресата и доставки цитат result_verify на синтетической базе."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check_codex_verify as probe
from wikicore import checkops as K
from wikicore.errors import run_op
from wikicore.fsutil import sha256_file, sha256_bytes
from wikicore.modelcall import ModelReply
from wikicore.config import ModelService, Provider, CodexSettings


class VerifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tid, self.sha = probe.setup_case(self.root)
        cs = CodexSettings("gpt-6.2-astra", "high", str(self.root), 272000, 95, 200000)
        svc = ModelService(Provider("codex", "codex_cli", "", "", codex=cs), cs.model,
                           {}, 250000, 32000, 60, extra={"result_verify_wiki_tools": True})
        self.ctx = K.CheckerCtx(self.root, probe.fixture.T.RULES, model=svc)
        self.version = sha256_file(self.root / probe.PAGE)

    def verify(self, *, page=probe.PAGE, version=None, delivered=True, status="received",
               mode="standard", finding=probe.FINDING, text=probe.QUOTE):
        receipt = {"seq": 1, "op": "wiki_page_read", "receipt_id": "R1-test", "status": "ok",
                   "delivered": delivered, "pages": [{"page": page, "sha256": version or self.version,
                   "start_line": 1, "end_line": 9, "fragment": text,
                   "fragment_sha256": sha256_bytes(text.encode())}]}
        tr = {"receipts": [receipt], "problems": [], "client_calls": [], "attempt_id": "local"}
        body = {"findings": [finding] if finding else [], "limitations": [], "unverified_parts": []}
        scripts = None
        if mode == "script_review":
            script = self.root / "workspace/tasks" / self.tid / "probe.py"
            script.write_text("return_value = 1", encoding="utf-8")
            scripts = [{"path": script.name, "expected_sha256": sha256_file(script)}]
        with patch.object(K, "chat", return_value=ModelReply(status, json.dumps(body),
                                                             tool_receipts=tr)) as chat:
            result = run_op(K.result_verify, self.ctx, self.tid, self.sha, mode,
                            "Проверь скрипт" if scripts else None, scripts)
        self.assertIn("data", result, result)
        self.profile = chat.call_args.kwargs["profile"]
        rid = result["data"]["review_id"]
        return run_op(K.review_read, self.ctx, rid)["data"]

    def test_unknown_after_read(self):
        review = self.verify(status="unknown")
        self.assertEqual(review["model_request"], "unknown")
        self.assertIsNone(review["verdict"])
        self.assertEqual(review["wiki_reads"]["receipts"][0]["receipt_id"], "R1-test")

    def test_version_and_page(self):
        changed = self.verify(version="0" * 64)
        self.assertEqual(changed["findings"][0]["excerpt_check"], "not_found")
        self.assertIn("версия", changed["unverified_parts"][0])
        wrong = self.verify(page="wiki/DEF-0002-drugaya.md")
        self.assertEqual(wrong["findings"][0]["excerpt_check"], "not_found")
        self.assertIn(probe.PAGE, wrong["unverified_parts"][0])

    def test_delivery(self):
        review = self.verify(delivered=None)
        self.assertIsNone(review["findings"][0]["location"]["read"]["delivered"])
        self.assertTrue(review["unverified_parts"])
        denied = self.verify(delivered=False)
        self.assertEqual(denied["findings"][0]["excerpt_check"], "not_found")

    def test_script_review_and_empty(self):
        review = self.verify(mode="script_review")
        self.assertEqual(review["findings"][0]["location"]["read"]["receipt_id"], "R1-test")
        self.assertEqual(self.verify(finding=None)["verdict"], "passed")

    def test_package_match_and_empty_quote(self):
        review = self.verify(finding={**probe.FINDING, "basis_ref": "result:result.md",
                                      "excerpt": probe.CLAIM})
        self.assertEqual(review["findings"][0]["excerpt_check"], "found")
        self.assertEqual(self.verify(finding={**probe.FINDING, "excerpt": ""})
                         ["findings"][0]["excerpt_check"], "not_given")

    def test_small_budget(self):
        with patch("wikicore.secondopinion.wiki_budget_chars", return_value=0):
            review = self.verify(finding=None)
        self.assertTrue(self.profile.direct_tools)
        self.assertIsNone(self.profile.wiki_ro)
        self.assertIn(probe.PAGE, review["unverified_parts"][0])
        self.assertIsNone(review["wiki_reads"])


if __name__ == "__main__":
    unittest.main()
