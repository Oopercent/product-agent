"""Независимые образцы PDF и EPUB для локальных проверок конвертера."""
import json
import os
import platform
from unittest.mock import patch
import subprocess
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

import pymupdf

from synthetic_graphics import bar_chart
from wikicore.config import load
from wikicore.conversion import worker_env
from wikicore.fsutil import sha256_file

PROJECT = Path(__file__).resolve().parents[1]


class ConversionCase(unittest.TestCase):
    def setUp(self):
        # Под каталогом теста конвертер добавляет два SHA-256 и путь главы EPUB.
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="")))
        self.raw = self.root / "raw"
        self.raw.mkdir()
        (self.root / "wiki").mkdir()
        with patch.dict(os.environ, AGENT_CHECKS="off"):
            settings = load("project").project["conversion"]
        self.programs = {key: settings[key] for key in ("python", "pandoc")}

    def pdf(self):
        if platform.system() == "Darwin" and platform.machine() == "x86_64":
            self.skipTest("На Mac с Intel нет библиотеки чтения PDF")
        path = self.raw / "report.pdf"
        with pymupdf.open() as doc:
            for n in range(1, 6):
                page = doc.new_page()
                page.insert_text((60, 110), f"Section {n} of the sample report")
                if n == 1:
                    page.insert_image(pymupdf.Rect(60, 150, 510, 450), stream=bar_chart())
            doc.save(path)
        return path

    def epub(self, second_title=None):
        path = self.raw / "book.epub"
        with ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr("META-INF/container.xml",
                             '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>')
            archive.writestr("book.opf", """<package>
                <metadata><title>Book</title><creator>Author</creator></metadata>
                <manifest>
                  <item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>
                  <item id="b" href="b.xhtml" media-type="application/xhtml+xml"/>
                  <item id="chart" href="chart.png" media-type="image/png"/>
                </manifest>
                <spine><itemref idref="a"/><itemref idref="b"/></spine></package>""")
            archive.writestr("chart.png", bar_chart())
            for chapter, body in (
                ("a", '<a href="b.xhtml#end">Next</a><img src="chart.png" alt="Chart"/>'),
                ("b", '<p id="end">Last paragraph</p>'),
            ):
                # Совпадающие длинные заголовки с запрещёнными в Windows символами.
                title = "Глава: " + "пример / " * 12
                if chapter == "b" and second_title:
                    title = second_title
                archive.writestr(f"{chapter}.xhtml",
                                 f'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                                 f'<h1>{title}</h1>{body}<p>{"Sample text. " * 30}</p></body></html>')
        return path

    def worker(self, source, work, **limits):
        worker = PROJECT / f"{source.suffix[1:]}_conversion_worker.py"
        work.mkdir(parents=True, exist_ok=True)
        request = {"source": str(source), "work_dir": str(work),
                   "original_path": source.relative_to(self.root).as_posix(),
                   "expected_sha256": sha256_file(source), **limits}
        if source.suffix == ".epub":
            request["pandoc"] = self.programs["pandoc"]
        inp, out = work / "in.json", work / "out.json"
        inp.write_text(json.dumps(request), encoding="utf-8")
        proc = subprocess.run([self.programs["python"], "-B", worker, inp, out],
                              env=worker_env(), capture_output=True, timeout=180)
        self.assertEqual(proc.returncode, 0, (proc.stderr, proc.stdout))
        return json.loads(out.read_text(encoding="utf-8"))
