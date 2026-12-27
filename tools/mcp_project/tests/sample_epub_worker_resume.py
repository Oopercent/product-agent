"""Возобновление EPUB сохраняет главы, иллюстрации и внутренние ссылки."""
import unittest

from conversion_samples import ConversionCase


class EpubResume(ConversionCase):
    def test_resume_and_reuse(self):
        source = self.epub()
        work = self.root / "work"
        first = self.worker(source, work, max_chapters=1)
        self.assertEqual(first["status"], "pending")
        self.assertEqual(first["newly_completed_chapters"], [0])
        second = self.worker(source, work, max_chapters=1)
        self.assertEqual(second["status"], "text_complete")
        self.assertEqual(second["newly_completed_chapters"], [1])
        self.assertTrue(second["link_validation"]["integrity_checked"])
        self.assertTrue(any((work / "book" / "media").rglob("*.png")))
        cached = self.worker(source, work, max_chapters=1)
        self.assertEqual(cached["status"], "text_complete")
        self.assertEqual(cached["newly_completed_chapters"], [])


if __name__ == "__main__":
    unittest.main()
