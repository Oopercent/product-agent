"""Очистка не склеивает таблицы, списки и законченные абзацы."""
import sys
import unittest
from pathlib import Path

from wikicore.formats.pdfcleanup import clean_markdown


class CleanupTests(unittest.TestCase):
    def test_continuation(self):
        before = ('Our consumer has proven to be resilient and look \n\n'
                  'to brands that do have that value in the broadest sense.\n\nReport title\n\n112\n')
        after, audit = clean_markdown(before, {"Report title"}, {"112"})
        self.assertIn("and look to brands", after)
        self.assertNotIn("Report title", after)
        self.assertEqual(len(audit["paragraph_joins"]), 1)
        self.assertIn("112", after)  # номер не удаляем без повторяемости
        self.assertEqual(audit["paragraph_joins"][0]["after"], after.split("\n\n")[0])

    def test_structure(self):
        before = ('This paragraph is complete and must not merge.\n\n'
                  'another independent paragraph contains explanatory text.\n\n'
                  '|value|number|\n|---|---|\n|sample|112|\n\n'
                  '- a list item that should not merge across boundaries\n')
        after, audit = clean_markdown(before, set(), {"112"})
        self.assertIn("|sample|112|", after)
        self.assertEqual(audit["paragraph_joins"], [])


    def test_disabled(self):
        text = 'Header\r\n\r\noriginal text without changes'
        after, audit = clean_markdown(text, {"Header"}, enabled=False, page=1)
        self.assertEqual(after, text)
        self.assertEqual(audit["paragraph_joins"], [])

    def test_barriers(self):
        lead = 'A long unfinished explanatory paragraph ending with words'
        tail = 'another long paragraph starting with lowercase letters here'
        for barrier in ('# Section', '- list item', '1. list item', '|table|cell|',
                        'Figure 2. A caption', 'Source: example', '---', '![image](x.png)'):
            with self.subTest(barrier=barrier):
                text = lead + '\n\n' + barrier + '\n\n' + tail
                after, audit = clean_markdown(text, set(), page=4)
                self.assertEqual(audit['paragraph_joins'], [])
                self.assertIn(barrier, after)
        _, audit = clean_markdown(lead + '\n\n' + tail, set(), page=7,
                                 section_boundaries=(tail,))
        self.assertEqual(audit['paragraph_joins'], [])

    def test_audit(self):
        text = ('A long unfinished explanatory paragraph ending with words\n\n'
                'another long paragraph starting with lowercase letters here')
        after, audit = clean_markdown(text, set(), page=27)
        entry = audit['paragraph_joins'][0]
        self.assertEqual(entry['page'], 27)
        self.assertEqual(entry['before'], text.split('\n\n'))
        self.assertEqual(entry['after'], after.rstrip('\n'))


if __name__ == "__main__":
    unittest.main()
