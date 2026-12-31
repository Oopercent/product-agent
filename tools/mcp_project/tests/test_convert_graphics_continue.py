
from testsupport.paths import vault_rules
"""Повтор convert после status=continue на этапе графики не ломает сверку текста.

Прежде метка «графика: не обработана» дописывалась прямо в converted.md worker даже при
continue, и следующий вызов падал: «собранный Markdown изменён». Проверяем: при continue
файл worker не меняется; метка попадает только в публикуемую копию; рабочая папка,
испорченная прежней версией, восстанавливается и конвертация завершается.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wikicore.areas.conversion.convertops import convert
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_file
from wikicore.areas.conversion.graphicssummary import restore_unprocessed, unprocessed_text
from wikicore.areas.wiki.project_base import Ctx

LINT = vault_rules()


def expected_text(digest):
    return ('---\noriginal_file: "raw/test.pdf"\noriginal_sha256: ' + digest
            + '\n---\n\n## Страница 1\n\nTEXT\n')


def strict_worker(args, **kwargs):
    """Как pdf_conversion_worker: собранный Markdown создаётся один раз и далее сверяется."""
    request = json.loads(Path(args[2]).read_text(encoding='utf-8'))
    work = Path(request['work_dir'])
    md = work / 'converted.md'
    data = expected_text(request['expected_sha256']).encode('utf-8')
    if md.exists() and md.read_bytes() != data:
        result = {'status': 'failed', 'error_type': 'ValueError',
                  'error': 'собранный Markdown изменён'}
    else:
        if not md.exists():
            md.write_bytes(data)
        result = {'status': 'text_complete', 'markdown': str(md),
                  'markdown_sha256': sha256_file(md)}
    Path(args[3]).write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    return SimpleNamespace(returncode=1 if result['status'] == 'failed' else 0)


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'raw').mkdir()
        (self.root / 'wiki').mkdir()
        self.source = self.root / 'raw/test.pdf'
        self.source.write_bytes(b'pdf')
        self.digest = sha256_file(self.source)
        self.ctx = Ctx(self.root, LINT, conversion={'python': 'stub', 'pandoc': 'stub'})

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, graphics):
        with patch.dict(os.environ, {}, clear=True), \
                patch('httpx.post', side_effect=AssertionError('API forbidden')), \
                patch('wikicore.areas.conversion.convertops.subprocess.run', side_effect=strict_worker), \
                patch('wikicore.areas.conversion.conversiongraphics.finalize_graphics', return_value=graphics):
            return run_op(convert, self.ctx, 'raw/test.pdf', self.digest)

    def converted(self):
        found = list((self.root / 'workspace/conversion').rglob('converted.md'))
        self.assertEqual(len(found), 1)
        return found[0]

    def test_continue_then_publish(self):
        first = self.call({'status': 'continue', 'phase': 'assets', 'selected_images': None})
        self.assertFalse(first.get('error'), first)
        self.assertEqual(first['data']['status'], 'continue')
        pristine = expected_text(self.digest).encode('utf-8')
        self.assertEqual(self.converted().read_bytes(), pristine)
        self.assertFalse((self.root / 'raw/test.pdf.md').exists())

        second = self.call({'status': 'disabled', 'selected_images': 1})
        self.assertFalse(second.get('error'), second)
        target = (self.root / 'raw/test.pdf.md').read_text(encoding='utf-8')
        self.assertIn('графика: не обработана', target)
        self.assertIn('TEXT', target)
        self.assertEqual(self.converted().read_bytes(), pristine)

    def test_legacy_marked_workdir_recovers(self):
        first = self.call({'status': 'continue', 'phase': 'assets', 'selected_images': None})
        self.assertFalse(first.get('error'), first)
        md = self.converted()
        pristine = md.read_bytes()
        # Состояние после прежней версии: метка дописана прямо в файл worker.
        md.write_bytes(unprocessed_text(pristine.decode('utf-8')).encode('utf-8'))
        self.assertNotEqual(md.read_bytes(), pristine)

        second = self.call({'status': 'disabled', 'selected_images': 1})
        self.assertFalse(second.get('error'), second)
        self.assertEqual(md.read_bytes(), pristine)
        self.assertIn('графика: не обработана',
                      (self.root / 'raw/test.pdf.md').read_text(encoding='utf-8'))

    def test_restore_only_exact_marker(self):
        md = self.root / 'other.md'
        body = '---\noriginal_file: "x"\nграфика: вручную\n---\n\nTEXT\n'
        md.write_bytes(body.encode('utf-8'))
        self.assertFalse(restore_unprocessed(md))
        self.assertEqual(md.read_bytes(), body.encode('utf-8'))
        plain = '---\noriginal_file: "x"\n---\n\nTEXT\n'
        md.write_bytes(plain.encode('utf-8'))
        self.assertFalse(restore_unprocessed(md))
        md.write_bytes(unprocessed_text(plain).encode('utf-8'))
        self.assertTrue(restore_unprocessed(md))
        self.assertEqual(md.read_bytes(), plain.encode('utf-8'))


if __name__ == '__main__':
    unittest.main()
