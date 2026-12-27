
from testsupport.paths import vault_rules
"""Section edits through the public FastMCP API against temporary vaults."""
import hashlib
import tempfile
import unittest
from pathlib import Path

from fastmcp import Client
from mcp_project.project_server import build_server
from wikicore.project_base import Ctx


RULES = vault_rules()
MARKER = "<!-- product-agent:server -->"


class HandoffSections(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        ctx = Ctx(temp.name, RULES)
        self.client = await self.enterAsyncContext(Client(build_server(ctx)))
        card = await self.data("task_create", title="Передача", card="## Уровень\nL1")
        self.tid = card["task_id"]
        self.args = dict(task_id=self.tid, expected_card_sha256=card["card_sha256"],
                         purpose="continuation")
        self.path = ctx.vault.tasks / self.tid / "handoff.md"

    async def call(self, operation, **args):
        return (await self.client.call_tool(operation, args)).structured_content

    async def data(self, operation, **args):
        result = await self.call(operation, **args)
        self.assertEqual(result["outcome"], "completed", result)
        return result["data"]

    async def save(self, **args):
        return await self.data("handoff_save", **(self.args | args))

    async def reject(self, code, **args):
        original = self.path.read_bytes() if self.path.exists() else None
        result = await self.call("handoff_save", **(self.args | args))
        self.assertEqual(result["outcome"], "not_applied", result)
        self.assertEqual(result["error"]["code"], code, result)
        if original is None:
            self.assertFalse(self.path.exists())
        else:
            self.assertEqual(self.path.read_bytes(), original)

    def body(self):
        header, delimiter, body = self.path.read_bytes().partition(b"\n```\n\n")
        self.assertTrue(delimiter)
        self.assertIn(MARKER.encode(), header)
        return body

    async def test_byte_preservation_and_legacy_full_save(self):
        body = (f"# Handoff {self.tid}\n\nВступление  \n\n## Итог\n\t✓\n"
                "````md\n```\n## Следующий шаг\n````\n\n## Следующий шаг\n\n"
                "Старый текст\n \t\n### Условия\nВложенный раздел\n\n## Итоги\nКонец.  \n")
        created = await self.save(content=body)
        self.assertFalse(created["replaced"])
        self.assertEqual(self.body(), body.encode())
        read = await self.data("handoff_read", task_id=self.tid)
        expected = body.replace("Старый текст", "Строка один\nСтрока два🙂")
        edited = await self.save(expected_handoff_sha256=read["sha256"], section="Следующий шаг",
                                 new_text="Строка один\nСтрока два🙂", purpose="review")
        self.assertTrue(edited["replaced"])
        self.assertEqual(edited["header"]["purpose"], "review")
        self.assertEqual(edited["sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(self.body(), expected.encode())
        after = await self.data("handoff_read", task_id=self.tid)
        self.assertEqual(after["header"], edited["header"])
        await self.reject("version_conflict", expected_handoff_sha256=read["sha256"],
                          section="Следующий шаг", new_text="Другое")
        await self.save(content=expected, expected_handoff_sha256=after["sha256"])
        self.assertEqual(self.body(), expected.encode())

    async def test_missing_ambiguous_protected_and_structural_edits(self):
        await self.reject("not_found", section="Итог", new_text="текст",
                          expected_handoff_sha256="0" * 64)
        created = await self.save(content="## До\nа\n## Итог\nб\n### Итог\nв\n## После\nг")
        args = dict(expected_handoff_sha256=created["sha256"], section="До", new_text="текст")
        for overrides, code in [
                ({"section": "Итог"}, "invalid_argument"), ({"section": "Нет"}, "invalid_argument"),
                ({"section": f"Handoff {self.tid}"}, "invalid_argument"),
                ({"new_text": MARKER}, "protected_object"), ({"new_text": "# Ещё"}, "invalid_argument"),
                ({"new_text": "```md"}, "invalid_argument"), ({"content": "всё"}, "invalid_argument"),
                ({"expected_handoff_sha256": None}, "invalid_argument"),
                ({"section": None}, "invalid_argument"), ({"new_text": None}, "invalid_argument")]:
            with self.subTest(overrides=overrides):
                await self.reject(code, **(args | overrides))
        await self.reject("version_conflict", **args, expected_card_sha256="0" * 64)

    async def test_current_card_and_result_bound_into_header(self):
        old = await self.save(content="## Шаг\nсначала")
        await self.data("task_file_create", task_id=self.tid, relative_path="report.md", content="Итог")
        updated = await self.data("result_update", task_id=self.tid,
                                  expected_card_sha256=self.args["expected_card_sha256"],
                                  primary_file="report.md", attachments=[], basis_references=[])
        card = await self.data("task_read", task_id=self.tid)
        args = dict(expected_handoff_sha256=old["sha256"], section="Шаг", new_text="готово")
        await self.reject("version_conflict", **args)
        self.args["expected_card_sha256"] = card["card_sha256"]
        await self.reject("version_conflict", **args, expected_result_sha256="0" * 64)
        edited = await self.save(**args, expected_result_sha256=updated["content_sha256"])
        self.assertEqual(edited["header"]["content_sha256"], updated["content_sha256"])
        self.assertEqual(edited["header"]["card_sha256"], card["card_sha256"])
        self.assertEqual(edited["header"]["plan_sha256"], card["plan_sha256"])

    async def test_unsectioned_legacy_and_nested_text(self):
        old = await self.save(content="Порядок работы обычным текстом.")
        await self.reject("invalid_argument", section="Порядок работы", new_text="готово",
                          expected_handoff_sha256=old["sha256"])
        new = await self.save(content="## Итог\nтекст\n### Правило\nстарое",
                              expected_handoff_sha256=old["sha256"])
        await self.save(section="Правило", new_text="", expected_handoff_sha256=new["sha256"])
        self.assertEqual(self.body(), "## Итог\nтекст\n### Правило\n".encode())

    async def test_crlf_and_missing_trailing_newline_outside_target(self):
        await self.save(content="## До\nтекст\n## Шаг\nстарый\n## После\nконец")
        # A previously saved file may have different line endings from new MCP input.
        original = self.path.read_bytes().replace(b"\n", b"\r\n").rstrip(b"\r\n")
        self.path.write_bytes(original)
        original_body = original.partition(b"\r\n```\r\n\r\n")[2]
        expected = original_body.replace("старый\r\n".encode(), "новый\n".encode())
        read = await self.data("handoff_read", task_id=self.tid)
        await self.save(section="Шаг", new_text="новый", expected_handoff_sha256=read["sha256"])
        self.assertEqual(self.body(), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
