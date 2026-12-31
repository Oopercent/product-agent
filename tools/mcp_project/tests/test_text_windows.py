
from testsupport.paths import vault_rules
"""Budgeted text contracts through the public FastMCP tools on an isolated vault."""
import tempfile
import unittest
from pathlib import Path

from fastmcp import Client
from mcp_project.project_server import build_server
from wikicore.areas.wiki.project_base import Ctx


RULES = vault_rules()
PAGE = "DEF-0001-test.md"


class TextWindows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = Ctx(tmp.name, RULES)
        ctx.wiki.mkdir()
        self.page = ctx.wiki / PAGE
        self.client = await self.enterAsyncContext(Client(build_server(ctx)))
        task = await self.data("task_create", next_step="Проверить", title="Тест", card="## Цель\nТест")
        self.task_args = {"task_id": task["task_id"], "relative_path": "note.md"}
        self.note = ctx.vault.tasks / task["task_id"] / "note.md"

    async def call(self, operation, **args):
        return (await self.client.call_tool(operation, args)).structured_content

    async def data(self, operation, **args):
        result = await self.call(operation, **args)
        self.assertEqual(result["outcome"], "completed", result.get("error"))
        return result["data"]

    async def conflict(self, operation, **args):
        result = await self.call(operation, **args)
        self.assertEqual(result["error"]["code"], "version_conflict", result.get("error"))

    async def collect(self, operation, **args):
        chunks = []
        cursor = None
        while True:
            data = await self.data(operation, **args, cursor=cursor)
            self.assertLessEqual(len(data["text"]), args["max_chars"])
            chunks.append(data["text"])
            self.assertEqual(data["truncated"], bool(data["continuation"]))
            if not data["truncated"]:
                return "".join(chunks)
            self.assertTrue(data["text"])
            self.assertNotEqual(data["continuation"], cursor)
            cursor = data["continuation"]

    async def test_single_line_and_versioned_continuation(self):
        text = "Я🙂e\u0301\t" * 8000
        for op, path, args in [("wiki_page_read", self.page, {"page": PAGE}),
                               ("task_file_read", self.note, self.task_args)]:
            path.write_bytes(text.encode())
            legacy = await self.data(op, **args)
            self.assertEqual(legacy["text"], ("1\t" if op == "wiki_page_read" else "") + text)
            self.assertEqual(await self.collect(op, **args, max_chars=5001), text)
            data = await self.data(op, **args, max_chars=101)
            self.assertEqual(data["span"], {"start_line": 1, "start_char": 0,
                                            "last_line": 1, "end_char": 101})
            cursor = data["continuation"]
            await self.conflict(op, **args, max_chars=102, cursor=cursor)
            await self.conflict(op, **args, range={"start_line": 1}, max_chars=101, cursor=cursor)
            path.write_bytes((text + "x").encode())
            await self.conflict(op, **args, max_chars=101, cursor=cursor)

    async def test_empty_lines_and_range_ends(self):
        for text in ["", "\n", "\n\n", "а\r\n\nя🙂\n", "а\r\n\nя🙂"]:
            for op, path, args in [("wiki_page_read", self.page, {"page": PAGE}),
                                   ("task_file_read", self.note, self.task_args)]:
                path.write_bytes(text.encode())
                self.assertEqual(await self.collect(op, **args, max_chars=1), text)
        rng = {"start_line": 1, "end_line": 2}
        self.assertEqual(await self.collect("wiki_page_read", page=PAGE, range=rng, max_chars=1),
                         "а\r\n")
        self.assertEqual(await self.collect("task_file_read", **self.task_args, range=rng,
                                            max_chars=1), "а\r\n")
        for path in (self.note, self.page):
            path.write_bytes(b"a\nb\nc\n")
        self.assertEqual(await self.collect("wiki_page_read", page=PAGE, range=rng, max_chars=2),
                         "a\n")
        self.assertEqual(await self.collect("task_file_read", **self.task_args, range=rng,
                                            max_chars=2), "a\nb")

    async def test_cursor_object_and_budget_validation(self):
        self.page.write_bytes(b"identical")
        self.note.write_bytes(b"identical")
        args = {"page": PAGE, "max_chars": 3}
        chunk = await self.data("wiki_page_read", **args)
        cursor = chunk["continuation"]
        second = self.page.with_name("DEF-0002-test.md")
        second.write_bytes(self.page.read_bytes())
        await self.conflict("wiki_page_read", page=second.name, max_chars=3, cursor=cursor)
        await self.conflict("task_file_read", **self.task_args, max_chars=3, cursor=cursor)
        for op, query in (("wiki_page_read", {"page": PAGE}),
                          ("task_file_read", self.task_args),
                          ("wiki_page_search", {"literal": "x"})):
            for budget in (0, 32001):
                result = await self.call(op, **query, max_chars=budget)
                self.assertEqual(result["error"]["code"], "invalid_argument")

    async def test_multiple_snippets_share_one_budget(self):
        self.page.write_bytes(b"x\nx\nx\nx")
        args = {"literal": "x", "max_chars": 10}
        data = await self.data("wiki_page_search", **args)
        self.assertEqual([h["text"] for h in data["matches"]], ["x\nx\n", "x\nx\nx\n"])
        self.assertTrue(data["truncated"])
        data = await self.data("wiki_page_search", **args, cursor=data["continuation"])
        self.assertEqual([h["text"] for h in data["matches"]], ["x\nx\nx", "x\nx"])
        self.assertFalse(data["truncated"])

    async def test_search_context_budget_references_and_conflicts(self):
        head = "ßЯ🙂" * 14000
        text = head + "Straße\n\n" + "STRASSE рядом\nStraße конец"
        self.page.write_bytes(text.encode())
        args = {"literal": "strasse", "scope": [PAGE]}
        legacy = await self.data("wiki_page_search", **args)
        self.assertEqual(legacy["matches"][0]["text"], head + "Straße")
        self.assertEqual(legacy["matches"][0]["after"], "")
        args["max_chars"] = 9
        first = await self.data("wiki_page_search", **args)
        self.assertTrue(first["truncated"])
        hit = first["matches"][0]
        self.assertEqual((hit["match_start_char"], hit["match_end_char"]), (len(head), len(head)+6))
        self.assertIn("Straße", hit["text"])
        ref = hit["read_ref"]
        self.assertTrue((await self.data("wiki_page_read", **ref))["text"].startswith("Straße\n"))
        seen, data = [], first
        while True:
            self.assertLessEqual(sum(len(h["text"]) for h in data["matches"]), 9)
            seen.extend(h["line"] for h in data["matches"])
            if not data["continuation"]:
                break
            data = await self.data("wiki_page_search", **args, cursor=data["continuation"])
        self.assertEqual(seen, [1, 3, 4])
        cursor = first["continuation"]
        for change in ({"scope": ["DEF"]}, {"literal": "STRASSE"}, {"max_chars": 8}):
            await self.conflict("wiki_page_search", **(args | change), cursor=cursor)
        tiny = await self.data("wiki_page_search", **(args | {"max_chars": 1}))
        self.assertEqual(tiny["matches"][0]["text"], "S")
        self.page.write_bytes((text + ".").encode())
        await self.conflict("wiki_page_read", **ref)
        await self.conflict("wiki_page_search", **args, cursor=cursor)


if __name__ == "__main__":
    unittest.main()
