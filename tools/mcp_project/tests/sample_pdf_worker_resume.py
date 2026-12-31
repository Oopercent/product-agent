"""Возобновление PDF сохраняет обработанные страницы и квитанции."""
import unittest

from conversion_samples import ConversionCase
from wikicore.base.fsutil import sha256_file


class PdfResume(ConversionCase):
    def test_resume_and_reuse(self):
        source = self.pdf()
        work = self.root / "work"
        first = self.worker(source, work, batch_size=2, max_batches=1)
        self.assertEqual(first["status"], "pending")
        self.assertEqual(first["committed_batches"], [0])
        saved = {p: (p.stat().st_mtime_ns, sha256_file(p)) for p in work.glob("batch-*")}
        self.assertTrue(saved)

        second = self.worker(source, work, batch_size=2, max_batches=2)
        self.assertEqual(second["status"], "text_complete")
        self.assertEqual(second["total_pages"], 5)
        self.assertEqual(second["newly_completed_batches"], [1, 2])
        cached = self.worker(source, work, batch_size=2)
        self.assertEqual(cached["newly_completed_batches"], [])
        for path, identity in saved.items():
            self.assertEqual((path.stat().st_mtime_ns, sha256_file(path)), identity)


if __name__ == "__main__":
    unittest.main()
