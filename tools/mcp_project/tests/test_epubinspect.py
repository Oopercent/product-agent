"""Синтетические DRM-контейнеры: без платных вызовов и изменений оригиналов."""
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from wikicore.formats.epubinspect import inspect_epub

CONTAINER = '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>'
OPF = '''<package><metadata><title>Test</title><creator>Author</creator></metadata>
<manifest><item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>
<item id="font" href="font.otf" media-type="font/otf"/></manifest>
<spine><itemref idref="chapter"/></spine></package>'''


class EpubInspectionTests(unittest.TestCase):
    def make_book(self, directory, extra):
        path = Path(directory) / "test.epub"
        with zipfile.ZipFile(path, "w") as archive:
            for name, body in {"META-INF/container.xml": CONTAINER, "book.opf": OPF,
                               "chapter.xhtml": "<html><p>Text</p></html>",
                               "font.otf": "font", **extra}.items():
                archive.writestr(name, body)
        return path

    def test_markers(self):
        for marker in ("rights.xml", "license.lcpl", "sinf.xml"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                result = inspect_epub(self.make_book(tmp, {"META-INF/" + marker: "test"}))
                self.assertEqual(result["status"], "unreadable")
                self.assertIn(marker, result["reason"])

    def test_encryption(self):
        for target, algorithm, expected in (
                ("chapter.xhtml", "http://www.w3.org/2001/04/xmlenc#aes128-cbc", "unreadable"),
                ("font.otf", "http://www.idpf.org/2008/embedding", "readable")):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                encryption = f'''<encryption><EncryptedData>
<EncryptionMethod Algorithm="{algorithm}"/><CipherData>
<CipherReference URI="{target}"/></CipherData></EncryptedData></encryption>'''
                result = inspect_epub(self.make_book(tmp, {"META-INF/encryption.xml": encryption}))
                self.assertEqual(result["status"], expected)

    def test_plain(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = inspect_epub(self.make_book(tmp, {}))
            self.assertEqual(result["status"], "readable")
            self.assertEqual(len(result["chapters"]), 1)


if __name__ == "__main__":
    unittest.main()
