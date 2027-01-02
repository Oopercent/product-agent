"""README новой базы и правка страницы в обход операций, которую он описывает."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

AGENT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(AGENT))
import launch
from wikicore.areas.checks.checkerlink import LocalChecker
from wikicore.areas.checks.checkops import CheckerCtx
from wikicore.areas.wiki import ingest, pageread, pagewrite, wikicatalog
from wikicore.areas.wiki.project_base import Ctx
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_file

SUM = "---\nstatus: draft\nsources: [{source}]\n---\n# {title}\n\nТекст.\n"
CON = ("---\nstatus: draft\nsources: [raw/first.md]\n---\n# Понятие\n\n"
       "Факт ([[SUM-0001-first]], абзац 1, «Первый документ»).\n")


class NewBase(unittest.TestCase):
    def setUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix="pa-"))
        self.root = Path(folder).resolve() / "base"

    def test_git_sees_readme(self) -> None:
        launch.new_base(self.root, AGENT, [])
        self.assertEqual((self.root / "README.md").read_bytes(),
                         (AGENT / "config/base-readme.md").read_bytes())
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        found = subprocess.run(["git", "ls-files", "-o", "--exclude-standard"], cwd=self.root,
                               check=True, capture_output=True, text=True).stdout.splitlines()
        self.assertIn("README.md", found)

    def test_occupied_folder(self) -> None:
        self.root.mkdir()
        (self.root / "README.md").write_bytes(b"mine")
        with self.assertRaises(SystemExit):
            launch.new_base(self.root, AGENT, [])
        self.assertEqual([p.name for p in self.root.iterdir()], ["README.md"])
        self.assertEqual((self.root / "README.md").read_bytes(), b"mine")


class DirectEdit(unittest.TestCase):
    def setUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix="pa-"))
        self.root = Path(folder).resolve() / "base"
        launch.new_base(self.root, AGENT, [])
        rules = self.root / "workspace/config/lint.yaml"
        self.ctx = Ctx(self.root, rules, checker=LocalChecker(CheckerCtx(self.root, rules)))
        reply = self.add("first", "Первый документ", CON)
        self.assertEqual(reply["outcome"], "completed", reply)
        self.page = self.root / "wiki/CON-0002-term.md"

    def add(self, slug: str, text: str, concept: str | None = None) -> dict:
        source = self.root / f"raw/{slug}.md"
        source.write_text(text + "\n", encoding="utf-8")
        ref = {"path": f"raw/{slug}.md", "expected_sha256": sha256_file(source)}
        iid = run_op(ingest.ingest_begin, self.ctx, [ref])["data"]["ingest_id"]
        page = SUM.format(source=ref["path"], title=text)
        for kind, name, content in (("SUM", slug, page), ("CON", "term", concept)):
            if content:
                reply = run_op(pagewrite.wiki_page_create, self.ctx, iid, kind, name, content)
                self.assertEqual(reply["outcome"], "completed", reply)
        return run_op(ingest.ingest_finish, self.ctx, iid)

    def edit(self, old: str, new: str) -> None:
        text = self.page.read_text(encoding="utf-8")
        self.assertIn(old, text)
        self.page.write_text(text.replace(old, new), encoding="utf-8", newline="")

    def test_edit_is_used(self) -> None:
        self.edit("# Понятие", "# Новое название")
        seen = run_op(pageread.wiki_page_read, self.ctx, "CON-0002-term")["data"]
        self.assertIn("# Новое название", str(seen))
        self.assertEqual(seen["sha256"], sha256_file(self.page))
        index = self.root / "wiki/index.md"
        self.assertNotIn("Новое название", index.read_text(encoding="utf-8"))
        reply = run_op(wikicatalog.wiki_catalog_rebuild, self.ctx)
        self.assertEqual(reply["outcome"], "completed", reply)
        self.assertIn("Новое название", index.read_text(encoding="utf-8"))

        content = self.page.read_text(encoding="utf-8").replace("Факт", "Вывод")
        change = {"page": "wiki/CON-0002-term.md", "expected_sha256": seen["sha256"],
                  "content": content}
        reply = run_op(pagewrite.wiki_page_replace, self.ctx, change["page"], seen["sha256"],
                       content, {"review_correction": {"basis": "Подтверждаю", "change": change}})
        self.assertEqual(reply["outcome"], "completed", reply)
        self.assertEqual(self.page.read_text(encoding="utf-8"), content)

    def test_broken_link_stops_other_documents(self) -> None:
        self.edit("[[SUM-0001-first]]", "[[SUM-0001-missing]]")
        reply = self.add("second", "Второй документ")
        self.assertEqual(reply["error"]["code"], "operation_incomplete", reply)
        self.assertNotIn("raw/second.md",
                         (self.root / "wiki/SOURCES.md").read_text(encoding="utf-8"))
        journal = (self.root / "workspace/verdicts/journal.jsonl").read_text(encoding="utf-8")
        self.assertIn("CON-0002-term.md", journal)


if __name__ == "__main__":
    unittest.main()
