"""Переописание с ручной правкой обязано остановиться до API."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from wikicore.areas.conversion.graphicsblocks import make_block
from wikicore.areas.conversion.graphicsredescribe import redescribe
from wikicore.base.paths import Vault
from wikicore.base.errors import OpError
from wikicore.base.fsutil import sha256_file


class Tests(unittest.TestCase):
    def test_manual_block_before_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'raw').mkdir();work=root/'work';work.mkdir()
            check={'description':{'kind':'diagram','topic':['Test'],'structure':[],'pattern':[]},'insertable':True}
            block=make_block('pdf-1',check,'old')
            path=root/'raw/book.pdf.md'
            path.write_text('---\noriginal_file: book.pdf\n---\nmanual outside\n'+block.replace('Test','Edited'),encoding='utf-8')
            saved=path.read_bytes()
            (work/'assets-response.json').write_text(json.dumps({'assets':[{'id':'pdf-1','page':1,'image':'unused',
                'text':'English','values_absent':False}]}),encoding='utf-8')
            ctx=SimpleNamespace(vault=Vault(root))
            with patch('wikicore.areas.conversion.graphicsredescribe.request_batch',side_effect=AssertionError('API forbidden')):
                with self.assertRaises(OpError) as error:
                    redescribe(ctx,'raw/book.pdf',{'outputs':['raw/book.pdf.md']},work,{})
            self.assertEqual(error.exception.code,'confirmation_required')
            self.assertEqual(path.read_bytes(),saved)


if __name__=='__main__':
    unittest.main()
