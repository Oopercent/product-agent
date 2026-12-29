"""Уведомления о ходе работы во время долгих операций MCP.

Проверяется через клиент FastMCP в памяти: платные операции checker и ingest_audit
выполняются в потоке, а сервер раз в интервал шлёт notifications/progress (при
progressToken клиента) и notifications/message. Модель не вызывается: операция заменена
задержкой.
"""
import asyncio
import time
import unittest
from unittest.mock import patch

from wikicore import mcpheartbeat as HB
from wikicore import secondopinion as SO
from mcp_checker import checker_server as CS

OK = {"outcome": "completed", "data": {"marker": "ok"}}


def slow(seconds, value=OK):
    def fn(res, *args, **kwargs):
        time.sleep(seconds)
        return value
    return fn


async def call(server, tool, args, *, with_progress=True):
    from fastmcp import Client
    progress, logs = [], []

    async def on_progress(p, total, message):
        progress.append((p, message))

    async def on_log(msg):
        logs.append(msg)

    async with Client(server, log_handler=on_log) as client:
        result = await client.call_tool(
            tool, args, progress_handler=on_progress if with_progress else None)
    return result, progress, logs


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(HB, "HEARTBEAT_SECONDS", 0.1)
        p.start()
        self.addCleanup(p.stop)
        self.server = CS.build_server(object())

    def test_second_opinion_sends_progress_and_log(self):
        with patch.object(SO, "second_opinion", slow(0.55)):
            result, progress, logs = asyncio.run(call(
                self.server, "second_opinion",
                {"task_id": "T-1", "question": "q", "materials": [], "owner_statement": "да"}))
        self.assertFalse(result.is_error)
        self.assertEqual(result.data, OK)
        self.assertGreaterEqual(len(progress), 3, progress)
        self.assertEqual([p for p, _ in progress], list(range(1, len(progress) + 1)))
        self.assertTrue(all("прошло" in m for _, m in progress))
        self.assertGreaterEqual(len(logs), 3, logs)

    def test_without_progress_token_log_still_sent(self):
        with patch.object(SO, "second_opinion", slow(0.35)):
            result, progress, logs = asyncio.run(call(
                self.server, "second_opinion",
                {"task_id": "T-1", "question": "q", "materials": [], "owner_statement": "да"},
                with_progress=False))
        self.assertEqual(result.data, OK)
        self.assertEqual(progress, [])
        self.assertGreaterEqual(len(logs), 2, logs)

    def test_fast_call_sends_nothing(self):
        # The call finishes before the first tick regardless of thread scheduling.
        # Keep the real heartbeat task and both notification handlers active.
        with patch.object(HB, "HEARTBEAT_SECONDS", float("inf")), \
                patch.object(SO, "second_opinion", return_value=OK):
            result, progress, logs = asyncio.run(call(
                self.server, "second_opinion",
                {"task_id": "T-1", "question": "q", "materials": [], "owner_statement": "да"}))
        self.assertEqual(result.data, OK)
        self.assertEqual((progress, logs), ([], []))

    def test_exception_becomes_run_op_error(self):
        def boom(res, *a, **k):
            time.sleep(0.25)
            raise RuntimeError("сбой")
        with patch.object(SO, "second_opinion", boom):
            result, progress, _ = asyncio.run(call(
                self.server, "second_opinion",
                {"task_id": "T-1", "question": "q", "materials": [], "owner_statement": "да"}))
        self.assertEqual(result.data["error"]["code"], "operation_incomplete")
        self.assertGreaterEqual(len(progress), 1)

    def test_tool_schema_unchanged(self):
        async def schemas():
            from fastmcp import Client
            async with Client(self.server) as client:
                return {t.name: sorted(t.inputSchema.get("properties", {}))
                        for t in await client.list_tools()}
        s = asyncio.run(schemas())
        self.assertEqual(s["review_extend"], ["owner_statement", "scope", "target_id"])
        self.assertEqual(s["second_opinion"], sorted(["task_id", "question", "materials",
                                                      "owner_statement", "retry_receipt",
                                                      "retry_owner_statement"]))

    def test_audit_tool_sends_progress(self):
        from mcp_ingest_audit import audit_server as AS

        class FakeAudit:
            def result(self, operation, iteration=None, data=None):
                time.sleep(0.35)
                return {"outcome": "completed", "data": {"operation": operation}}

        server = AS.build_server(FakeAudit())
        result, progress, _ = asyncio.run(call(server, "ingest_audit",
                                               {"operation": "status", "iteration": "x"}))
        self.assertEqual(result.data["data"]["operation"], "status")
        self.assertGreaterEqual(len(progress), 2, progress)

    def test_no_context_runs_plain(self):
        out = asyncio.run(HB.run_with_heartbeat(lambda a, b=0: a + b, 2, b=3))
        self.assertEqual(out, 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
