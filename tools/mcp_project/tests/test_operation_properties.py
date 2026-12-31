"""Контракт объявления операций всех серверов."""
from dataclasses import replace
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from mcp_audit import audit_server
from mcp_checker import checker_server
from mcp_project import project_server
from mcp_web_search import web_search_server
from wikicore import team, wikiro
from wikicore.mcpserver import OperationServer
from wikicore.operations import READ, WIKI, Queue, Sync


class OperationProperties(unittest.IsolatedAsyncioTestCase):
    def test_invalid_properties(self) -> None:
        server = OperationServer("test", ctx=object())
        with self.assertRaisesRegex(ValueError, "missing"):
            server.tool("missing", "Без свойств")
        with self.assertRaisesRegex(ValueError, "undeclared"):
            server.add_tool(self.undeclared)
        for invalid in (replace(READ, queue=Queue.SHORT), replace(READ, sync=Sync.AFTER_WRITE),
                        replace(WIKI, sync=Sync.AFTER_WRITE), replace(WIKI, queue=None)):
            with self.subTest(properties=invalid), self.assertRaisesRegex(ValueError, "bad"):
                server.tool("bad", "Несовместимые свойства", invalid)

    def undeclared(self) -> dict:
        return {}

    async def test_local(self) -> None:
        server = OperationServer("test", ctx=object())

        @server.tool("local", "Запись без общей базы", WIKI)
        def local() -> dict:
            return {"outcome": "completed"}

        with patch.dict(os.environ, KNOWLEDGE_GIT_URL=""), \
                patch.object(team, "Repo", side_effect=AssertionError):
            reply = await server.call_tool("local", {})
        self.assertEqual(reply.structured_content, {"outcome": "completed"})

    async def test_servers(self) -> None:
        stub = object()
        servers = {
            "project": project_server.build_server(stub),
            "checker": checker_server.build_server(stub),
            "web_search": web_search_server.build_server(stub, stub),
            "audit": audit_server.build_server(stub),
            "wiki_ro": wikiro.build_server(stub),
        }
        queued, allowed, after = {}, set(), set()
        for key, server in servers.items():
            tools = await server.list_tools()
            self.assertCountEqual(server.properties, [t.name for t in tools])
            for tool in tools:
                props = server.properties[tool.name]
                self.assertEqual(props.read_only, tool.annotations.readOnlyHint)
                self.assertEqual(props.external, tool.annotations.openWorldHint)
                if props.queue != Queue.NONE:
                    self.assertFalse(props.read_only)
                    queued[key, tool.name] = props.queue
                if props.sync == Sync.AFTER_WRITE:
                    after.add((key, tool.name))
                if key == "wiki_ro":
                    self.assertEqual(props, READ)
                elif props.read_only:
                    allowed.add(f"mcp__{key}__{tool.name}")
        self.assertEqual(queued, {
            ("project", "source_relink"): Queue.RELINK,
            ("project", "source_remove"): Queue.REMOVE,
            ("project", "wiki_catalog_rebuild"): Queue.SHORT,
            ("project", "wiki_page_create"): Queue.PAGE,
            ("project", "wiki_page_replace"): Queue.PAGE,
            ("project", "wiki_page_patch"): Queue.PAGE,
            ("project", "wiki_page_correct_batch"): Queue.SHORT,
            ("project", "wiki_page_approve"): Queue.SHORT,
            ("project", "wiki_page_amend"): Queue.AMEND,
            ("project", "ingest_begin"): Queue.BEGIN,
            ("project", "ingest_finish"): Queue.FINISH,
            ("project", "ingest_cancel"): Queue.CANCEL,
            ("checker", "ingest_budget_link"): Queue.BUDGET,
            ("checker", "review_mark"): Queue.MARK,
            ("checker", "review_extend"): Queue.EXTEND,
            ("checker", "wiki_lint_run"): Queue.SHORT,
        })
        self.assertEqual(after, {("project", n) for n in
                                 ("result_publish", "decision_create", "decision_supersede")})
        settings = Path(__file__).resolve().parents[3] / ".claude/settings.json"
        permissions = json.loads(settings.read_bytes())["permissions"]
        self.assertCountEqual(permissions["allow"], allowed)


if __name__ == "__main__":
    unittest.main()
