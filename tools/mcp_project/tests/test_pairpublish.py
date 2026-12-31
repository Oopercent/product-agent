"""Публикация пары и ручная правка при неизменном оригинале: изолированный raw."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from wikicore.base.paths import Vault
from wikicore.areas.conversion.conversion import state_dir
from wikicore.base.fsutil import sha256_file
from wikicore.areas.conversion.pairpublish import publish_pair
from wikicore.base.errors import OpError


class Tests(unittest.TestCase):
    def test_pdf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'raw').mkdir();(root/'wiki').mkdir()
            source=root/'raw/book.pdf';source.write_bytes(b'original')
            digest=sha256_file(source);work=state_dir(root,'raw/book.pdf')/digest;work.mkdir(parents=True)
            md=work/'converted.md';md.write_text('original_file: book.pdf\noriginal_sha256: '+digest,encoding='utf-8')
            ctx=SimpleNamespace(vault=Vault(root),sources_path=root/'wiki/SOURCES.md')
            result=publish_pair(ctx,source,'raw/book.pdf',digest,{'markdown':str(md)},None)
            target=root/'raw/book.pdf.md';self.assertTrue(target.is_file())
            target.write_text('manual',encoding='utf-8')
            prior={**result,'original_sha256':digest,'status':'completed'}
            self.assertTrue(publish_pair(ctx,source,'raw/book.pdf',digest,{'markdown':str(md)},prior)['unchanged'])
            self.assertEqual(target.read_text(),'manual')

    def test_foreign_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'raw').mkdir();(root/'wiki').mkdir()
            source=root/'raw/book.pdf';source.write_bytes(b'original')
            digest=sha256_file(source);work=state_dir(root,'raw/book.pdf')/digest;work.mkdir(parents=True)
            md=work/'converted.md';md.write_text('new')
            (root/'raw/book.pdf.md').write_text('foreign')
            ctx=SimpleNamespace(vault=Vault(root),sources_path=root/'wiki/SOURCES.md')
            with self.assertRaises(OpError):
                publish_pair(ctx,source,'raw/book.pdf',digest,{'markdown':str(md)},None)


if __name__=='__main__':
    unittest.main()
