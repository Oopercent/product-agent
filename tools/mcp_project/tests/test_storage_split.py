"""Storage boundaries and restart of publication and migration. No network."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wikicore.areas.web.web_record_store import RECORD_REF_RE, RecordStore
from wikicore.areas.checks import reviewlog
from wikicore.formats import journal
from wikicore.areas.web import split
from wikicore.areas.checks.reviewlog import new_review_id as _new_review_id
from wikicore.areas.wiki.lintcheck import LintOutput, check_web_citations
from wikicore.areas.wiki.wikireader import WikiReader


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="База отдельно ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.ws = self.root / "workspace"
        lint = self.ws / "config/lint.yaml"
        lint.parent.mkdir(parents=True)
        lint.write_bytes((Path(os.environ["KNOWLEDGE_ROOT"]) / "workspace/config/lint.yaml").read_bytes())
        self.shared = RecordStore(self.root, shared_only=True)
        self.j = self.ws / "verdicts/journal.jsonl"

    def record(self, store, query):
        return store.save({"query": query}, {"choices": [{"message": {"content": "Answer [1]"}}],
                                            "citations": ["https://example.invalid/a"]})

    def test_interrupted_migration(self):
        public = self.record(self.shared, "published")
        private = self.record(self.shared, "never share this")
        (self.root / "raw/a.md").write_text(public.record_id + "#1", encoding="utf-8")
        original = self.shared.ledger.read_bytes()
        reviewlog._append_local(self.j, journal.JournalState(), [
            dict(type="attempt", scope="verify", review_id="RV-20260101-001"),
            dict(type="finding", review_id="RV-20260101-001"),
            dict(type="mark", review_id="RV-20260101-001"),
            dict(type="verdict", scope="wiki", review_id="RV-20260101-002")])
        history = self.j.read_bytes()
        snapshot = self.snapshot()
        self.assertEqual(split.migrate(self.root)["records"], [1, 1])
        self.assertEqual(snapshot, self.snapshot())
        with patch.object(split, "replace_if_changed", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                split.migrate(self.root, True)
        split.migrate(self.root, True)
        self.assertEqual((self.ws / "verdicts_personal/journal.original.jsonl").read_bytes(), history)
        self.assertEqual((self.ws / "web_search_personal/ledger.original.jsonl").read_bytes(), original)
        self.assertNotIn(b"never share this", self.shared.ledger.read_bytes())
        self.assertTrue(RecordStore(self.root).read(private.record_id)["integrity_ok"])
        self.assertEqual(len(journal.parse_single(self.j).records), 1)
        self.assertEqual(len(journal.parse_single(journal.personal_path(self.j)).records), 3)
        snapshot = self.snapshot()
        split.migrate(self.root, True)
        self.assertEqual(snapshot, self.snapshot())

    def snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.rglob("*") if p.is_file()}

    def test_lint_only_shared(self):
        private = RecordStore(self.root)
        rid = self.record(private, "private").record_id
        text = rid + "#1"
        out = LintOutput()
        check_web_citations(out, self.root, "wiki/SUM-1000-demo.md", text)
        self.assertTrue(out.failed)
        self.assertIn(rid, str(out.findings))
        self.assertIn("SUM-1000-demo", str(out.findings))
        with self.assertRaises(ValueError):
            split.promote(self.root, {"20990101-000000-000000"})
        with patch.object(split, "replace_if_changed", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                split.promote(self.root, {rid})
        split.promote(self.root, {rid})
        out = LintOutput()
        check_web_citations(out, self.root, "wiki/SUM-1000-demo.md", text)
        self.assertFalse(out.failed)
        self.assertTrue(private.check()["all_ok"])

    def test_standalone_page_reference(self):
        pid = "P-20261226-000000-123abc"
        rid = "20261226-000000-abc123"
        entries = [{"page_id": pid, "source": rid + "#1"}]
        text = f"Ссылка на страницу {pid}."
        self.assertEqual(split.resolve_ids(entries, set(RECORD_REF_RE.findall(text))), {rid})
        out = LintOutput()
        check_web_citations(out, self.root, "wiki/SUM-1000-demo.md", text)
        self.assertTrue(out.failed)
        self.assertIn(pid, str(out.findings))

    def test_ids_across_scopes(self):
        ids = []
        for scope in ("wiki", "consult", "verify", "ingest", "second_opinion"):
            state = journal.parse_journal(self.j)
            rid = _new_review_id(state)
            reviewlog.append(self.j, state, [dict(type="verdict", scope=scope, review_id=rid)])
            reviewlog.append(self.j, state, [dict(type="mark", review_id=rid)])
            ids.append(rid)
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(len(journal.parse_single(self.j).records), 4)
        self.assertEqual(len(journal.parse_single(journal.personal_path(self.j)).records), 6)

    def test_persistent_reader_limit(self):
        reader = WikiReader(self.root, persistent=True)
        with patch("wikicore.areas.wiki.wikireader.run_op", return_value={"data": "A" * 1000001}):
            self.assertEqual(reader.call("wiki_page_list")["error"]["code"], "limit_exceeded")
        self.assertEqual(reader.used_chars, 0)


if __name__ == "__main__":
    unittest.main()
