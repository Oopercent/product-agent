
from testsupport.paths import vault_rules
"""Точечная правка файла и дописывание в карточку на временной базе."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wikicore.areas.tasks import results, taskcard, taskfiles
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_bytes
from wikicore.formats.lines import split_lines
from wikicore.areas.wiki.project_base import Ctx
from wikicore.formats.taskmodel import CARD_NAME, SEC_CONFIRM, SEC_RESULT, SERVER_MARK, Card

RULES = vault_rules()
PROGRESS = "Оставшаяся работа, блокеры и следующий шаг"


def edit(start, end, text):
    return {"start_line": start, "end_line": end, "new_text": text}


class TaskEdits(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ctx = Ctx(temp.name, RULES)
        body = f"## Цель\n\nГотовый отчёт\n\n## {PROGRESS}\n\nНачато\n"
        created = run_op(taskcard.task_create, self.ctx, "Правка", body, next_step="Проверить")
        self.assertEqual(created["outcome"], "completed", created)
        self.tid = created["data"]["task_id"]
        self.folder = self.ctx.vault.tasks / self.tid
        self.card_path = self.folder / CARD_NAME
        # Эти тесты проверяют прежнюю схему, в которой дописывание состояния разрешено.
        self.card_path.write_bytes(("# Правка\n\n" + body).encode("utf-8"))
        self.file = self.folder / "notes.md"
        self.file.write_bytes(b"a\nb\nc\n")

    def patch_file(self, edits, *, path=None, sha=None):
        path = self.file if path is None else path
        rel = str(path.relative_to(self.folder))
        if sha is None:
            sha = sha256_bytes(path.read_bytes())
        return run_op(taskfiles.task_file_patch, self.ctx, self.tid, rel, sha, edits)

    def reject_file(self, edits, code, *, path=None, sha=None):
        path = self.file if path is None else path
        before = path.read_bytes()
        result = self.patch_file(edits, path=path, sha=sha)
        self.assertEqual(result["outcome"], "not_applied", result)
        self.assertEqual(result["error"]["code"], code)
        self.assertEqual(path.read_bytes(), before)
        return result["error"]

    def update(self, changes, sha=None):
        if sha is None:
            sha = sha256_bytes(self.card_path.read_bytes())
        return run_op(taskcard.task_update, self.ctx, self.tid, sha, changes)

    def reject_update(self, changes, code, sha=None):
        before = self.card_path.read_bytes()
        result = self.update(changes, sha)
        self.assertEqual(result["outcome"], "not_applied", result)
        self.assertEqual(result["error"]["code"], code)
        self.assertEqual(self.card_path.read_bytes(), before)

    def test_01_success(self):
        nested = self.folder / "docs" / "notes"  # файл без расширения
        nested.parent.mkdir()
        nested.write_bytes(b"a\nb\nc\n")
        previous = sha256_bytes(nested.read_bytes())
        result = self.patch_file([edit(3, 4, ""), edit(1, 2, "A")], path=nested)
        self.assertEqual(result["outcome"], "completed", result)
        self.assertEqual(nested.read_bytes(), b"A\nb\n")
        self.assertEqual(result["data"], {
            "task_id": self.tid, "relative_path": "docs/notes", "previous_sha256": previous,
            "sha256": sha256_bytes(nested.read_bytes()), "line_count": 2, "replacements_applied": 2})

    def test_02_stale_sha(self):
        error = self.reject_file([edit(1, 2, "x")], "version_conflict", sha="0" * 64)
        self.assertEqual(error["object"]["sha256"], sha256_bytes(self.file.read_bytes()))

    def test_03_overlap(self):
        for first, second in [((1, 3), (2, 4)), ((2, 2), (2, 2)),
                              ((1, 2), (1, 1)), ((1, 2), (2, 2))]:
            with self.subTest(first=first, second=second):
                self.reject_file([edit(*first, "x"), edit(*second, "y")], "invalid_argument")

    def test_04_invalid_ranges_and_fields(self):
        for replacement in [edit(0, 1, ""), edit(2, 1, ""), edit(3, 5, ""),
                            edit(1.5, 2, "x"), edit(1, True, "x"),
                            {**edit(1, 2, "x"), "extra": 1}, {"start_line": 1, "end_line": 2}]:
            with self.subTest(replacement=replacement):
                self.reject_file([replacement], "invalid_argument")

    def test_05_protected_paths(self):
        for name in [CARD_NAME, "handoff.md", "calc_records/id/x.txt", ".tmp-product-agent-test",
                     "docs/.product-agent-private.txt"]:
            path = self.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_bytes(b"original")
            self.reject_file([edit(1, 2, "x")], "protected_object", path=path)
        for rel in ["../sibling.md", str(self.file.resolve())]:
            before = self.file.read_bytes()
            result = run_op(taskfiles.task_file_patch, self.ctx, self.tid, rel, sha256_bytes(before),
                            [edit(1, 2, "x")])
            self.assertEqual(result["error"]["code"], "path_forbidden")
            self.assertEqual(self.file.read_bytes(), before)

    def test_06_atomic_batch(self):
        self.reject_file([edit(1, 2, "x"), edit(2, 3, "y"), edit(4, 5, "z")], "invalid_argument")

    def test_07_encoding_and_separators(self):
        for value in ["x\r\n", "x\x00"]:
            self.reject_file([edit(1, 2, value)], "invalid_argument")
        for raw in [b"\xff", b"\xef\xbb\xbfabc"]:
            self.file.write_bytes(raw)
            error = self.reject_file([edit(1, 2, "x")], "unsupported_format")
            self.assertIn("task_file_replace", error["message"])
        self.file.write_bytes(b"a\r\nb\r\nc\r\n")
        result = self.patch_file([edit(2, 3, "x")])
        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(self.file.read_bytes(), b"a\r\nx\nc\r\n")

    def test_08_append_at_eof(self):
        for raw, expected in [(b"a\n", b"a\nx"), (b"a", b"a\nx"), (b"", b"x")]:
            with self.subTest(raw=raw):
                self.file.write_bytes(raw)
                read = run_op(taskfiles.task_file_read, self.ctx, self.tid, self.file.name)["data"]
                eof = read["line_count"] + 1
                result = self.patch_file([edit(eof, eof, "x")], sha=read["sha256"])
                self.assertEqual(result["outcome"], "completed")
                self.assertEqual(self.file.read_bytes(), expected)

    def test_09_binary_formats(self):
        for suffix in [".pdf", ".docx", ".xlsx", ".bin"]:
            path = self.file.with_suffix(suffix)
            path.write_bytes(b"binary")
            self.reject_file([edit(1, 2, "x")], "unsupported_format", path=path)

    def test_10_size_and_unchanged(self):
        with patch.object(taskfiles, "MAX_TASK_FILE", len(self.file.read_bytes())):
            self.reject_file([edit(4, 4, "x")], "limit_exceeded")
        self.reject_file([edit(2, 3, "b")], "invalid_argument")

    def test_11_result_warning(self):
        sha = sha256_bytes(self.card_path.read_bytes())
        result = run_op(results.result_update, self.ctx, self.tid, sha, self.file.name, [], [])
        self.assertEqual(result["outcome"], "completed", result)
        changed = self.patch_file([edit(2, 3, "x")])
        replaced = run_op(taskfiles.task_file_replace, self.ctx, self.tid, self.file.name,
                          changed["data"]["sha256"], "new")
        self.assertEqual(changed["warnings"], replaced["warnings"])
        self.assertIn("result_update", changed["warnings"][0])

    def test_12_read_and_patch_coordinates(self):
        for text in ["a\n\nb\n", "a\n\nb", ""]:
            lines = split_lines(text)
            self.file.write_bytes(text.encode())
            read = run_op(taskfiles.task_file_read, self.ctx, self.tid, self.file.name)["data"]
            self.assertEqual(read["total_lines"], len(text.split("\n")))
            self.assertEqual(read["line_count"], len(lines))
            for k, line in enumerate(lines, 1):
                self.file.write_bytes(text.encode())
                read = run_op(taskfiles.task_file_read, self.ctx, self.tid, self.file.name,
                              {"start_line": k, "end_line": k})["data"]
                self.assertEqual(read["text"], line.rstrip("\n"))
                result = self.patch_file([edit(k, k + 1, "X\n")], sha=read["sha256"])
                self.assertEqual(result["outcome"], "completed")
                self.assertEqual(self.file.read_bytes(),
                                 "".join(lines[:k-1] + ["X\n"] + lines[k:]).encode())

    def test_13_missing_file(self):
        path = self.file.with_name("missing.md")
        result = self.patch_file([edit(1, 1, "x")], path=path, sha="0" * 64)
        self.assertEqual(result["error"]["code"], "not_found")
        self.assertFalse(path.exists())

    def test_14_append_preserves_confirmation(self):
        plan = Card(self.card_path.read_text(encoding="utf-8")).plan_sha256
        confirmed = run_op(taskcard.task_confirm, self.ctx, self.tid, "план", plan, "Подтверждаю")
        result = self.update([{"section": PROGRESS, "append": "\nЗавершено\n"}],
                             confirmed["data"]["card_sha256"])
        self.assertEqual(result["data"]["applied"], [{"section": PROGRESS, "action": "appended"}])
        card = Card(self.card_path.read_text(encoding="utf-8"))
        self.assertEqual(card.section(PROGRESS).rstrip("\n"), f"## {PROGRESS}\n\nНачато\n\nЗавершено")
        self.assertEqual(card.plan_sha256, plan)
        self.assertTrue(card.plan_confirmed(card.confirmations[0]))
        self.reject_update([{"section": PROGRESS, "append": "Ещё"},
                            {"section": "Цель", "content": "Иная"}], "operation_incomplete")
        with patch.object(taskcard, "MAX_CARD", len(self.card_path.read_bytes())):
            self.reject_update([{"section": PROGRESS, "append": "Ещё"}], "limit_exceeded")
        write = taskcard.write_card
        def wrong_plan(path, text):
            return write(path, text.replace("Готовый отчёт", "Другой план") if "Ещё" in text else text)
        with patch.object(taskcard, "write_card", side_effect=wrong_plan):
            self.reject_update([{"section": PROGRESS, "append": "Ещё"}], "operation_incomplete")

    def test_15_append_scope(self):
        for section in ["Цель", SEC_RESULT, SEC_CONFIRM]:
            self.reject_update([{"section": section, "append": "x"}], "invalid_argument")

    def test_16_append_shape_and_version(self):
        self.reject_update([{"section": PROGRESS, "append": "x", "content": None}], "invalid_argument")
        self.reject_update([{"section": PROGRESS, "append": None}], "invalid_argument")
        self.reject_update([{"section": PROGRESS, "append": "x"}], "version_conflict", "0" * 64)

    def test_17_append_invalid_text(self):
        for value in ["x\n## Раздел", "x\n# Заголовок", "x\r\n", "x\x00"]:
            self.reject_update([{"section": PROGRESS, "append": value}], "invalid_argument")
        self.reject_update([{"section": PROGRESS, "append": SERVER_MARK}], "protected_object")
        result = self.update([{"section": PROGRESS, "append": "```md\n# Пример\n## Раздел\n```"}])
        self.assertEqual(result["outcome"], "completed", result)

    def test_18_append_missing_sections(self):
        for section in ["Прогресс", "Выполнено", "Блокеры", "Следующий шаг", "Оставшаяся работа"]:
            result = self.update([{"section": section, "append": "Запись"}])
            self.assertEqual(result["data"]["applied"], [{"section": section, "action": "appended"}])
            card = Card(self.card_path.read_text(encoding="utf-8"))
            self.assertEqual(card.section(section).rstrip("\n"), f"## {section}\n\nЗапись")

    def test_patch_receipt_reuse_and_conflict(self):
        read = run_op(taskfiles.task_file_read, self.ctx, self.tid, self.file.name,
                      {"start_line": 2, "end_line": 2})
        self.assertEqual(read["data"]["text"], "b")
        first = self.patch_file([edit(2, 3, "B\n")], sha=read["data"]["sha256"])
        self.assertEqual(first["outcome"], "completed", first)

        receipt = first["data"]
        end = receipt["line_count"] + 1
        second = self.patch_file([edit(end, end, "d\n")], sha=receipt["sha256"])
        self.assertEqual(second["outcome"], "completed", second)
        self.assertEqual(self.file.read_bytes(), b"a\nB\nc\nd\n")

        receipt = second["data"]
        end = receipt["line_count"] + 1
        external = self.patch_file([edit(end, end, "external\n")], sha=receipt["sha256"])
        self.assertEqual(external["outcome"], "completed", external)
        error = self.reject_file([edit(end, end, "e\n")], "version_conflict",
                                 sha=receipt["sha256"])
        self.assertEqual(error["object"]["sha256"], external["data"]["sha256"])


if __name__ == "__main__":
    unittest.main()
