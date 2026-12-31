"""Диагностика транспорта и разбора ответа без сети."""
import json
import os
import socket
import unittest
from unittest.mock import patch

import test_checker as T
from wikicore.areas.checks import checkops as K
from wikicore.areas.checks.modelcall import chat


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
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
        from wikicore.external.modelapi import request_body
        self.assertNotIn("response_format", request_body(T.model_service(), []))
        self.assertFalse(hasattr(K, "LINT_SYSTEM"))
        self.assertFalse(hasattr(K, "ingest_model_retry"))
        self.assertFalse(hasattr(K, "plan_review"))

    def test_parser_does_not_salvage_nested_report(self):
        from wikicore.areas.checks.modelcall import parse_json_diagnostic
        for text in ('[{"findings":[]}]', 'prefix {"findings":[]}',
                     '{"findings":[]} suffix', '{"findings":[]} {"findings":[]}'):
            self.assertIsNone(parse_json_diagnostic(text)[0])
        self.assertEqual(parse_json_diagnostic('```json\n{"findings":[]}\n```')[0],
                         {"findings": []})

if __name__ == "__main__":
    unittest.main()
