"""Проверка длины путей и уникальности имён глав."""
import unittest
from pathlib import Path

from conversion_samples import ConversionCase
from wikicore.formats.conversionpaths import MAX_CHAPTER_NAME, MAX_PATH, check_path, preflight_epub
from wikicore.formats.epubinspect import inspect_epub


class ChapterPaths(ConversionCase):
    def test_chapter_names(self):
        source = self.epub()
        names, titles = preflight_epub(source, self.root / "work", inspect_epub(source))
        self.assertEqual(len(names), 2)
        self.assertEqual(len(set(names.values())), 2)
        for name in names.values():
            self.assertGreater(len(titles[name]), MAX_CHAPTER_NAME)
            self.assertLessEqual(len(name), MAX_CHAPTER_NAME)
            self.assertNotRegex(name, r'[<>:"/\\|?*]')

    def test_limit(self):
        root = Path(self.root.anchor)
        longest = root / ("x" * (MAX_PATH - len(str(root))))
        self.assertEqual(check_path(longest), longest)
        with self.assertRaisesRegex(ValueError, str(MAX_PATH)):
            check_path(Path(str(longest) + "x"))


if __name__ == "__main__":
    unittest.main()
