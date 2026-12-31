
from testsupport.paths import vault_rules
"""A2: без ключа и при parse_error текстовая пара публикуется, без API."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from wikicore.areas.wiki.project_base import Ctx
from wikicore.base.errors import run_op
from wikicore.areas.conversion.convertops import convert
from wikicore.base.fsutil import sha256_file
import json


class Tests(unittest.TestCase):
    def test_fallback(self):
        for graphics_status in ('disabled','parse_error'):
            with self.subTest(status=graphics_status),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);(root/'raw').mkdir();(root/'wiki').mkdir()
                source=root/'raw/test.pdf';source.write_bytes(b'pdf')
                ctx=Ctx(root,vault_rules(),conversion={'python':'stub','pandoc':'stub'})
                def worker(args,**kwargs):
                    request=json.loads(Path(args[2]).read_text())
                    work=Path(request['work_dir']);md=work/'converted.md'
                    md.write_text('---\noriginal_file: test.pdf\n---\nTEXT\n',encoding='utf-8')
                    Path(args[3]).write_text(json.dumps({'status':'text_complete','markdown':str(md)}))
                    from types import SimpleNamespace
                    return SimpleNamespace(returncode=0)
                with patch.dict(os.environ,{},clear=True),patch('httpx.post',side_effect=AssertionError('API forbidden')),patch('wikicore.areas.conversion.convertops.subprocess.run',side_effect=worker),patch('wikicore.areas.conversion.conversiongraphics.finalize_graphics',return_value={'status':graphics_status,'selected_images':1}):
                    result=run_op(convert,ctx,'raw/test.pdf',sha256_file(source))
                self.assertFalse(result.get('error'),result)
                target=root/'raw/test.pdf.md'
                self.assertIn('графика: не обработана',target.read_text(encoding='utf-8'))
                self.assertIn('TEXT',target.read_text(encoding='utf-8'))


if __name__=='__main__':unittest.main()
