"""Состояние пары и сохранение пачек на изолированном корне."""
import sys
import tempfile
import unittest
from pathlib import Path

from wikicore.areas.conversion.conversion import commit_unit, pair_status, read_units, save_state


class ConversionStateTests(unittest.TestCase):
    def test_resume_and_manual_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = "raw/book.pdf"
            digest = "a" * 64
            self.assertEqual(pair_status(root, original, digest)["conversion_status"], "required")
            state = {"revision": 1, "original_path": original, "original_sha256": digest,
                     "status": "pending", "units": {}, "outputs": ["raw/book.pdf.md"]}
            commit_unit(root, original, state, 0, "First batch")
            self.assertEqual(read_units(root, original, state), ["First batch"])
            self.assertEqual(pair_status(root, original, digest)["conversion_status"], "pending")
            output = root / "raw/book.pdf.md"
            output.parent.mkdir()
            output.write_text("manual edits", encoding="utf-8")
            state["status"] = "completed"
            save_state(root, original, state)
            self.assertEqual(pair_status(root, original, digest)["conversion_status"], "ready")
            output.write_text("new manual edits", encoding="utf-8")
            self.assertEqual(pair_status(root, original, digest)["conversion_status"], "ready")
            self.assertEqual(pair_status(root, original, "b" * 64)["conversion_status"], "required")


if __name__ == "__main__":
    unittest.main()
