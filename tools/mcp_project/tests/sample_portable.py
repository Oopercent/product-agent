"""Published pairs on a second machine. Real renders, offline descriptions."""
import json
import os
import unittest
from unittest.mock import patch

from conversion_samples import ConversionCase
from testsupport.paths import vault_rules
from wikicore.areas.conversion.conversion import provenance_header, pair_status, save_state, state_dir
from wikicore.areas.conversion.convertops import convert
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_file
from wikicore.areas.conversion.graphicsblocks import make_block
from wikicore.areas.conversion.graphicssummary import UNPROCESSED
from wikicore.areas.conversion.graphicsprovider import graphics_model
from wikicore.areas.wiki.project_base import Ctx
from synthetic_graphics import bar_chart

CHECK = dict(insertable=True, description=dict(kind="chart", topic=["График"],
                                              structure=[], pattern=[]))


class Portable(ConversionCase):
    def test_partial_then_last_description(self):
        source = self.pdf()
        rel = 'raw/report.pdf'
        digest = sha256_file(source)
        path = self.raw / 'report.pdf.md'
        ctx = Ctx(self.root, vault_rules(), conversion=self.programs)
        header = provenance_header(rel, digest)
        marked = header.replace('\n---\n', '\n'+UNPROCESSED+'\n---\n')
        body = ''.join(f'## Страница {i}\n\nТекст\n' for i in range(1, 6))
        body += ''.join(make_block(f'pdf-{i}', CHECK, 'old') for i in range(3, 6))
        path.write_bytes((marked + body).encode())
        with patch.dict(os.environ, ROUTERAI_API_KEY='fake'), patch(
                'wikicore.areas.conversion.paircompletion.request_batch',
                return_value=dict(status='completed', checks=[CHECK])) as send:
            for page in (1, 2):
                result = run_op(convert, ctx, rel, digest, mode='all', page_range=[page, page])
                self.assertEqual(result['outcome'], 'completed', result)
                self.assertEqual(result['data']['added_descriptions'], 1)
                self.assertTrue(path.read_bytes().startswith((marked if page == 1 else header).encode()))
            self.assertEqual(send.call_count, 2)

    def test_graphics_marker(self):
        source = self.pdf()
        rel = 'raw/report.pdf'
        digest = sha256_file(source)
        path = self.raw / 'report.pdf.md'
        ctx = Ctx(self.root, vault_rules(), conversion=self.programs)
        header = provenance_header(rel, digest).replace('\n---\n', '\nextra: keep  \n---\n')
        body = ''.join(f'## Страница {i}\n\nТекст\n' for i in range(1, 6))
        body += '\n' + UNPROCESSED + '\n'
        for recorded in (False, True):
            if recorded:
                save_state(self.root, rel, dict(revision=1, original_path=rel,
                           original_sha256=digest, status='completed', outputs=[rel+'.md']))
            for newline in ('\n', '\r\n'):
                with self.subTest(recorded=recorded, newline=newline):
                    def encode(text):
                        return text.replace('\n', newline).encode()

                    marked = header.replace('extra:', UNPROCESSED + '\nextra:')
                    old = make_block('pdf-1', CHECK, 'old')
                    original = encode(marked + body + old)
                    path.write_bytes(original)
                    with patch('wikicore.areas.conversion.paircompletion.request_batch',
                               side_effect=AssertionError('unexpected model request')):
                        result = run_op(convert, ctx, rel, digest, mode='all', page_range=[1, 1])
                        self.assertEqual(result['outcome'], 'completed', result)
                        self.assertEqual(path.read_bytes(), original)
                        blocks = old + ''.join(make_block(f'pdf-{i}', CHECK, 'old') for i in range(2, 6))
                        path.write_bytes(encode(marked + body + blocks))
                        result = run_op(convert, ctx, rel, digest, mode='all')
                        self.assertEqual(result['outcome'], 'completed', result)
                        self.assertEqual(path.read_bytes(), encode(header + body + blocks))

    def complete(self, source, output, text, identity):
        digest = sha256_file(source)
        rel = "raw/" + source.name
        header = provenance_header("raw/old/" + source.name, digest)
        original = (header + text).replace("\n", "\r\n").encode()
        if source.suffix == ".epub":
            output.write_bytes(original.replace(b"\r\n---\r\n", ("\r\n"+UNPROCESSED+"\r\n---\r\n").encode(), 1))
        else:
            output.write_bytes(original)
        self.assertEqual(pair_status(self.root, rel, "0"*64)["conversion_status"], "required")
        ctx = Ctx(self.root, vault_rules(), conversion=self.programs)
        with patch.dict(os.environ, ROUTERAI_API_KEY="fake"), patch(
                "wikicore.areas.conversion.paircompletion.request_batch",
                return_value=dict(status="completed", checks=[CHECK])) as send:
            for count in (1, 0):
                result = run_op(convert, ctx, rel, digest, mode="all", page_range=[1, 2])
                self.assertEqual(result["outcome"], "completed", result)
                self.assertEqual(result["data"]["added_descriptions"], count)
            send.assert_called_once()
            self.assertEqual([x["id"] for x in send.call_args.args[1]], [identity])
        insertion = ("\n" if source.suffix == ".pdf" else "\n\n") + make_block(
            identity, CHECK, graphics_model({}), values_absent=True)
        self.assertEqual(output.read_bytes().replace(insertion.encode(), b"", 1), original)

    def test_pdf(self):
        source = self.pdf()
        previous = make_block("pdf-1", CHECK, "old")
        self.complete(source, self.raw / "report.pdf.md",
                      "## Страница 1\n\n" + previous + "## Страница 2\n\nРучной текст\n", "pdf-2")

    def test_foreign_cache(self):
        source = self.pdf()
        digest = sha256_file(source)
        rel = "raw/report.pdf"
        save_state(self.root, rel, dict(revision=1, original_path=rel, original_sha256=digest,
                                      status="completed", outputs=[rel + ".md"]))
        work = state_dir(self.root, rel) / digest
        work.mkdir()
        (work / "assets-response.json").write_text(json.dumps({
            "assets": [{"image": "/old-machine/graphics-assets/page.png"}]}))
        self.complete(source, self.raw / "report.pdf.md",
                      "## Страница 1\n\n" + make_block("pdf-1", CHECK, "old")
                      + "## Страница 2\n\nТекст\n", "pdf-2")

    def test_epub(self):
        source = self.epub()
        book = self.raw / "book"
        book.mkdir()
        header = provenance_header("raw/book.epub", sha256_file(source))
        (book / "book.md").write_bytes(header.replace('\n---\n', '\n'+UNPROCESSED+'\n---\n').encode())
        (book / "chart.png").write_bytes(bar_chart())
        self.complete(source, book / "0001-test.md", "Текст\n\n![Chart](chart.png)\n\nКонец", "epub-1-1")
        self.assertEqual((book / "book.md").read_bytes(), header.encode())


if __name__ == "__main__":
    unittest.main()
