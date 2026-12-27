"""Диагностика модельного ответа result_verify: синтетический vault, сеть запрещена.

Прежде эти проверки шли через ingest_model_retry; после удаления модельной части
ingest общий разбор ответа проверяется на result_verify.
"""
import asyncio
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

import test_checker as T
from wikicore import checkops as K
from wikicore.journal import personal_path
from wikicore.errors import run_op
from wikicore.modelcall import chat
from wikicore.taskmodel import Card, SEC_RESULT, content_sha256


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-diag-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {T.KEY_ENV: T.KEY})
        env.start()
        self.addCleanup(env.stop)
        original_connect = socket.socket.connect
        def local_only(sock, address):
            if not isinstance(address, tuple) or address[0] not in ("127.0.0.1", "::1"):
                raise AssertionError("external network forbidden")
            return original_connect(sock, address)
        for guard in (patch.object(socket.socket, "connect", local_only),
                      patch("httpx.post", side_effect=AssertionError("HTTP forbidden"))):
            guard.start()
            self.addCleanup(guard.stop)
        T.make_vault(self.root)
        self.fake = T.FakeModel()
        self.ctx = K.CheckerCtx(self.root, T.RULES, model=T.model_service(), post=self.fake)
        self.tid = "T-20261107-001"
        td = self.root / "workspace/tasks" / self.tid
        td.mkdir(parents=True)
        p = td / "result.md"
        p.write_text("# Итог\n\nКраткий результат без чисел.\n", encoding="utf-8", newline="")
        files = [{"role": "primary", "relative_name": p.name, "sha256": T.sha256_file(p)}]
        self.sha = content_sha256(files)
        card = Card("# T\n\n## Цель\nЦель\n\n## Уровень\nL1\n")
        (td / "task_card.md").write_text(card.with_server(SEC_RESULT, {
            "files": files, "content_sha256": self.sha, "basis_references": []}),
            encoding="utf-8", newline="")

    def verify(self):
        run_op(K.review_extend, self.ctx, "verify", self.tid, "Тестовое разрешение")
        return run_op(K.result_verify, self.ctx, self.tid, self.sha)

    def test_mcp_review_read_finding_and_full_history(self):
        from fastmcp import Client

        model_findings = [
            {"category": "method", "location": "result.md:3", "claim_or_fragment": f"Вывод {n}",
             "basis": "Основание", "basis_ref": "", "excerpt": "",
             "reason": "Проверить допущение", "consequence": "Уточнить вывод"}
            for n in range(1, 36)
        ]
        reply = json.dumps({"findings": model_findings, "limitations": ["Ограничение"],
                            "unverified_parts": ["Непроверенная часть"]}, ensure_ascii=False)
        self.ctx.post = lambda *a, **kw: T.Resp(200, {"choices": [
            {"finish_reason": "stop", "message": {"content": reply}}]})
        verified = self.verify()
        self.assertEqual(len(verified["data"]["findings"]), 30)
        rid = verified["data"]["review_id"]
        run_op(K.review_mark, self.ctx, rid, "M1", "ложно", "Первое замечание ложно")
        run_op(K.review_mark, self.ctx, rid, "M35", "верно", "Последнее замечание верно")
        before = personal_path(self.ctx.journal_path).read_bytes()

        async def read():
            async with Client(T.CS.build_server(self.ctx)) as client:
                args = {"review_id": rid}
                full = (await client.call_tool("review_read", args)).structured_content["data"]
                self.assertEqual([x["finding_id"] for x in full["findings"]],
                                 [f"M{i}" for i in range(1, 36)])
                self.assertEqual(full["findings"][0]["owner_mark"]["mark"], "false")
                self.assertEqual(full["findings"][-1]["owner_mark"]["mark"], "correct")
                self.assertIn("Ограничение", full["limitations"])
                self.assertIn("Непроверенная часть", full["unverified_parts"])
                selected = (await client.call_tool("review_read", {
                    **args, "finding_id": "M35", "diagnostics": [],
                })).structured_content["data"]
                expected = {k: v for k, v in full.items()
                            if k not in ("model_diagnostics", "wiki_reads")}
                expected["findings"] = [full["findings"][-1]]
                self.assertEqual(selected, expected)
                missing = await client.call_tool("review_read", {**args, "finding_id": "M99"})
                self.assertEqual(T.code(missing.structured_content), "not_found")

        with patch.object(self.ctx, "post", side_effect=AssertionError("unexpected provider")) as post:
            asyncio.run(read())
            post.assert_not_called()
        self.assertEqual(personal_path(self.ctx.journal_path).read_bytes(), before)

    def test_mcp_review_read_diagnostics_and_unknown(self):
        from fastmcp import Client

        self.fake.mode = "junk"
        incomplete = self.verify()
        self.fake.mode = "timeout"
        unknown = self.verify()
        self.assertEqual(T.code(unknown), "outcome_unknown")
        before = personal_path(self.ctx.journal_path).read_bytes()
        calls = len(self.fake.calls)

        async def read():
            async with Client(T.CS.build_server(self.ctx)) as client:
                args = {"review_id": incomplete["data"]["review_id"]}
                only_model = (await client.call_tool("review_read", {
                    **args, "diagnostics": ["model_diagnostics"],
                })).structured_content["data"]
                self.assertTrue(only_model["model_diagnostics"])
                self.assertNotIn("wiki_reads", only_model)
                only_wiki = (await client.call_tool("review_read", {
                    **args, "diagnostics": ["wiki_reads"],
                })).structured_content["data"]
                self.assertIn("wiki_reads", only_wiki)
                self.assertNotIn("model_diagnostics", only_wiki)
                self.assertNotIn("diagnostics", only_wiki["coverage"]["model_check"])
                self.assertEqual(only_wiki["coverage"]["model_check"]["status"], "incomplete")
                status = (await client.call_tool("review_status", args)).structured_content["data"]
                self.assertEqual(status["status"], "verdict_recorded")

                args = {"review_id": unknown["data"]["review_id"]}
                status = (await client.call_tool("review_status", args)).structured_content["data"]
                self.assertEqual(status["status"], "unknown")
                details = (await client.call_tool("review_read", {
                    **args, "diagnostics": [],
                })).structured_content["data"]
                self.assertEqual(details["model_request"], "unknown")
                self.assertIsNone(details["verdict"])
                self.assertTrue(details["unverified_parts"])

        asyncio.run(read())
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(personal_path(self.ctx.journal_path).read_bytes(), before)

    def test_diagnostics(self):
        for text, error in (("", "EmptyContent"), ('{"findings":}', "JSONDecodeError"),
                            ('{"findings":42}', "InvalidReviewSchema"), ("junk", "MissingObject")):
            with self.subTest(error=error):
                self.ctx.post = lambda *a, **kw: T.Resp(200, {"id": "resp-test", "choices": [
                    {"finish_reason": "stop", "message": {"content": text}}]})
                r = self.verify()
                check = r["data"]["coverage"]["model_check"]
                self.assertEqual(check["diagnostics"]["error_type"], error, r)
                self.assertEqual((check["status"], check["request"]), ("incomplete", "received"))
                self.assertEqual(r["data"]["verdict"], "passed_with_notes")
                rr = run_op(K.review_read, self.ctx, r["data"]["review_id"])
                self.assertEqual(rr["data"]["model_diagnostics"][0]["response_id"], "resp-test")

    def test_schema_failure_details_without_content(self):
        good = {"category": "grounding", "location": "p:1", "basis_ref": "", "excerpt": "",
                "claim_or_fragment": "SECRET", "basis": "SECRET", "reason": "SECRET",
                "consequence": "SECRET"}
        missing = dict(good)
        del missing["basis"]
        cases = [
            ({"findings": [missing]}, "$.findings[0].basis", "missing", "required"),
            ({"findings": [dict(good, reason=42)]}, "$.findings[0].reason", "number", "type"),
            ({"findings": [dict(good, category="SECRET")]}, "$.findings[0].category", "string", "enum"),
            ({"findings": [dict(good, location=None)]}, "$.findings[0].location", "null", "type"),
            ({"findings": [], "limitations": [{"SECRET": "SECRET"}]}, "$.limitations[0]", "object", "type"),
            ({}, "$.findings", "missing", "required"),
            ([{"findings": []}], "$", "array", "type"),
        ]
        for obj, path, actual, constraint in cases:
            with self.subTest(path=path):
                text = json.dumps(obj)
                self.ctx.post = lambda *a, **kw: T.Resp(200, {"choices": [
                    {"finish_reason": "stop", "message": {"content": text}}]})
                r = self.verify()
                check = r["data"]["coverage"]["model_check"]
                self.assertEqual((check["status"], check["request"]), ("incomplete", "received"))
                error = check["diagnostics"]["schema_error"]
                self.assertEqual((error["path"], error["actual_type"], error["constraint"]),
                                 (path, actual, constraint))
                self.assertNotIn("SECRET", json.dumps(check))
                self.assertEqual(r["data"]["findings_count"]["model"], 0)
        self.assertNotIn("SECRET", personal_path(self.ctx.journal_path).read_text(encoding="utf-8"))

    def test_empty_and_refusal_never_pass(self):
        for message, error in (({"content": ""}, "EmptyContent"),
                               ({"content": None, "refusal": "SECRET"}, "Refusal"),
                               ({"content": '{"findings":[]}', "refusal": "SECRET"}, "Refusal")):
            with self.subTest(error=error):
                self.ctx.post = lambda *a, **kw: T.Resp(200, {"choices": [
                    {"finish_reason": "stop", "message": message}]})
                r = self.verify()
                check = r["data"]["coverage"]["model_check"]
                self.assertEqual(check["diagnostics"]["error_type"], error)
                self.assertEqual((check["status"], check["request"]), ("incomplete", "received"))
                self.assertEqual(r["data"]["verdict"], "passed_with_notes")
                self.assertNotIn("SECRET", json.dumps(r))

    def test_transport_metadata_no_content(self):
        for finish, message, expected in (
            ("length", {"content": "SECRET"}, "IncompleteCompletion"),
            ("stop", {"content": None, "refusal": "SECRET"}, "Refusal"),
            ("stop", {"content": "SECRET", "refusal": "SECRET"}, "Refusal")):
            reply = chat(T.model_service(), [], post=lambda *a, **k: T.Resp(200, {
                "id": "resp-123", "choices": [{"finish_reason": finish, "message": message}]}))
            self.assertEqual(reply.status, "received")
            self.assertEqual(reply.diagnostics["error_type"], expected)
            self.assertEqual(reply.diagnostics["response_id"], "resp-123")
            self.assertNotIn("SECRET", json.dumps(reply.diagnostics))

    def test_prompt_contract(self):
        from wikicore.reviewschema import REVIEW_SCHEMA
        from wikicore.modelcall import request_body
        schema = K.VERIFY_SYSTEM.split("по JSON Schema: ", 1)[1].split(". Все текстовые", 1)[0]
        self.assertEqual(json.loads(schema), REVIEW_SCHEMA)
        self.assertNotIn("response_format", request_body(T.model_service(), []))
        self.assertFalse(hasattr(K, "LINT_SYSTEM"))
        self.assertFalse(hasattr(K, "ingest_model_retry"))
        self.assertFalse(hasattr(K, "plan_review"))

    def test_parser_does_not_salvage_nested_report(self):
        from wikicore.modelcall import parse_json_diagnostic
        for text in ('[{"findings":[]}]', 'prefix {"findings":[]}',
                     '{"findings":[]} suffix', '{"findings":[]} {"findings":[]}'):
            self.assertIsNone(parse_json_diagnostic(text)[0])
        self.assertEqual(parse_json_diagnostic('```json\n{"findings":[]}\n```')[0],
                         {"findings": []})

    def test_schema_matches_prompt(self):
        self.assertTrue(K._valid_model_result({"findings": [{"category": "grounding",
            "location": "p:1", "basis_ref": "", "excerpt": "", "claim_or_fragment": "c", "basis": "b",
            "reason": "r", "consequence": "c"}], "unverified_parts": [], "limitations": []}))


if __name__ == "__main__":
    unittest.main()
