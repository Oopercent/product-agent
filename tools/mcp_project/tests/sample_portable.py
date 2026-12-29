"""Published pairs on a second machine. Real renders, offline descriptions."""
import json
import os
import unittest
from unittest.mock import patch

from conversion_samples import ConversionCase
from testsupport.paths import vault_rules
from wikicore.conversion import provenance_header, pair_status, save_state, state_dir
from wikicore.convertops import convert
from wikicore.errors import run_op
from wikicore.fsutil import sha256_file
from wikicore.graphicsblocks import make_block
from wikicore.graphicsprovider import graphics_model
from wikicore.project_base import Ctx
from synthetic_graphics import bar_chart

CHECK = dict(insertable=True, description=dict(kind="chart", topic=["График"],
                                              structure=[], pattern=[]))


class Portable(ConversionCase):
    def complete(self, source, output, text, identity):
        digest = sha256_file(source)
        rel = "raw/" + source.name
        original = (provenance_header("raw/old/" + source.name, digest) + text).replace("\n", "\r\n").encode()
        output.write_bytes(original)
        self.assertEqual(pair_status(self.root, rel, "0"*64)["conversion_status"], "required")
        ctx = Ctx(self.root, vault_rules(), conversion=self.programs)
        with patch.dict(os.environ, ROUTERAI_API_KEY="fake"), patch(
                "wikicore.paircompletion.request_batch",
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
        (book / "book.md").write_bytes(provenance_header("raw/book.epub", sha256_file(source)).encode())
        (book / "chart.png").write_bytes(bar_chart())
        self.complete(source, book / "0001-test.md", "Текст\n\n![Chart](chart.png)\n\nКонец", "epub-1-1")


if __name__ == "__main__":
    unittest.main()
