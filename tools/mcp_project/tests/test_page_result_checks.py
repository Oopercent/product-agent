"""Публичные пути сверки, карточка и предупреждения об объёме."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_approval_tasks import RULES
from wikicore.areas.wiki import approval, pageread
from wikicore.formats import pagecheck
from wikicore.areas.tasks import results, taskcard
from wikicore.base.errors import run_op
from wikicore.areas.wiki.project_base import Ctx
from wikicore.formats.taskmodel import load_card
from wikicore.areas.wiki.wikireader import WikiReader


class Checks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = Ctx(self.root, RULES)
        self.ctx.wiki.mkdir()
        self.page = self.ctx.wiki / "DEF-0001-example.md"
        self.ref = "wiki/" + self.page.name
        self.decision = self.root / "workspace/decisions/DR-2026-01-01-01.md"
        self.decision.parent.mkdir(parents=True)
        self.decision.touch()
        self.data = ("---\nstatus: approved\nsources: [workspace/decisions/" +
                     self.decision.name + "]\n---\n# Test\nneedle one\nneedle two\n").encode()
        self.page.write_bytes(self.data)
        self.baseline = self.ctx.vault.approved_copies / self.page.name
        self.baseline.parent.mkdir()
        self.baseline.write_bytes(self.data)
        cmp = self.ctx.wiki / "CMP-0002-example.md"
        cmp.write_bytes(b"---\nstatus: draft\n---\n# CMP\n[[DEF-0001-example]]\n")

    def read(self, **args):
        return run_op(pageread.wiki_page_read, self.ctx, self.ref, **args)["data"]

    def test_windows_search_budget(self):
        row = self.read()["approval_check"]
        self.assertTrue(row["success"])
        check = run_op(approval.wiki_approval_check, self.ctx, [self.ref])
        self.assertEqual(row, check["data"]["pages"][0])
        args = dict(range={"start_line": 6, "end_line": 8})
        self.assertEqual(self.read(**args)["approval_check"], row)
        args["max_chars"] = 4
        chunk = self.read(**args)
        self.assertEqual(chunk["approval_check"], row)
        self.assertEqual(self.read(**args, cursor=chunk["continuation"])["approval_check"], row)
        with patch.object(pagecheck, "file_sha_or_none", wraps=pagecheck.file_sha_or_none) as hashes:
            result = run_op(pageread.wiki_page_search, self.ctx, "needle")
            self.assertEqual(hashes.call_count, 1)
        self.assertEqual(result["data"]["approval_checks"], {self.ref: row})
        self.assertEqual(len(result["data"]["matches"]), 2)
        for hit in result["data"]["matches"]:
            self.assertEqual(hit["open_comparisons"], ["wiki/CMP-0002-example.md"])
            self.assertEqual(hit["status"], "approved")
        self.assertTrue(result["warnings"])
        reader = WikiReader(self.root, rules_path=RULES)
        reply = reader.call("wiki_page_read", page=self.ref)
        self.assertEqual(reply["data"]["approval_check"], row)
        budget = reader.used_chars
        for size in (budget, budget - 1):
            reader = WikiReader(self.root, rules_path=RULES, budget_chars=size)
            out = reader.call("wiki_page_read", page=self.ref)
            self.assertEqual("data" in out, size == budget)

    def test_only_approved_in_current_search_window(self):
        second = self.ctx.wiki / "DEF-0003-other.md"
        second.write_bytes(self.data)
        opts = {"max_chars": 3}
        for expected in (self.ref, self.ref, "wiki/" + second.name):
            with patch.object(pagecheck, "file_sha_or_none", wraps=pagecheck.file_sha_or_none) as baseline:
                out = run_op(pageread.wiki_page_search, self.ctx, "needle", **opts)["data"]
                baseline.assert_called_once_with(self.ctx.vault.approved_copies / Path(expected).name)
            self.assertEqual(list(out["approval_checks"]), [expected])
            opts["cursor"] = out["continuation"]

    def test_states(self):
        self.decision.unlink()
        check = self.read()["approval_check"]
        self.assertEqual(check["state"], "match")
        self.assertFalse(check["success"])
        self.baseline.write_bytes(b"change")
        self.assertEqual(self.read()["approval_check"]["state"], "differs")
        self.baseline.write_bytes(self.data)
        self.page.write_bytes(self.data + b"change")
        self.assertEqual(self.read()["approval_check"]["state"], "differs")
        self.baseline.unlink()
        self.assertEqual(self.read()["approval_check"]["state"], "missing_baseline")
        for raw in (b"---\nstatus: [\n---\n", b"---\nstatus: approved", b"\xff"):
            self.page.write_bytes(raw)
            self.assertEqual(self.read()["approval_check"]["state"], "not_checked")
        self.page.write_bytes(b"---\nstatus: draft\n---\n")
        self.assertEqual(self.read()["approval_check"]["state"], "not_approved")
        self.page.write_bytes(b"---\nstatus: superseded\nsuperseded_by: DEF-0003-new\n---\n")
        self.assertEqual(self.read()["superseded_by"], "DEF-0003-new")
        (self.ctx.wiki / "log.md").touch()
        self.assertEqual(run_op(pageread.wiki_page_read, self.ctx, "log.md")["data"]
                         ["approval_check"]["state"], "not_applicable")

    def test_card_and_primary(self):
        body = "## Уровень\nL1\n## Метод\n## Метод\nM\n## Тип результата\nСинтез\n"
        res = run_op(taskcard.task_create, self.ctx, "Тест", body, next_step="Проверить")
        warnings = res["warnings"]
        for warning in ("Пустой раздел «Метод»", "Повторяется раздел «Метод»",
                        "Отсутствует раздел «Каркас и формат результата»",
                        "Отсутствует раздел «Цель»"):
            self.assertIn(warning, warnings)
        self.assertNotIn("Отсутствует раздел «План проекта»", warnings)
        tid = res["data"]["task_id"]
        res = run_op(taskcard.task_update, self.ctx, tid, res["data"]["card_sha256"],
                     [{"section": "Оценка сложности", "content": "проект"}])
        self.assertIn("Отсутствует раздел «План проекта»", res["warnings"])
        card_sha = res["data"]["card_sha256"]
        d = self.ctx.vault.tasks / tid
        (d / "annex.txt").write_bytes(b"x" * 25000)
        for data, phrase in [(("я" * 15000).encode(), None),
                             (("я" * 15001).encode(), "15 001"),
                             (("|x|y|\n" + "я" * 14995).encode(), "15 001"),
                             (b"\x00\x01", "двоичный")]:
            (d / "report").write_bytes(data)
            res = run_op(results.result_update, self.ctx, tid, card_sha, "report",
                         ["annex.txt"], [{"kind": "wiki", "ref": self.ref}])
            self.assertEqual(res["outcome"], "completed", res)
            card_sha = res["data"]["card_sha256"]
            warnings = " ".join(res.get("warnings", []))
            if phrase:
                self.assertIn(phrase, warnings)
            else:
                self.assertNotIn("знаков", warnings)
            basis, = load_card(self.root, tid).result["basis_references"]
            self.assertEqual(basis["approval_check"], self.read()["approval_check"])


if __name__ == "__main__":
    unittest.main()
