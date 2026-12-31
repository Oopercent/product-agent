
from testsupport.paths import vault_rules
"""Регрессии ссылок/якорей EPUB; синтетические комплекты, без API."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wikicore.formats.epublinks import prepare_html, rewrite_target, transform_ast, validate_bundle
from wikicore.areas.conversion.convertops import convert
from wikicore.base.errors import run_op
from wikicore.areas.wiki.project_base import Ctx
from wikicore.base.fsutil import sha256_file


class Links(unittest.TestCase):
    def test_paths(self):
        files = {'OPS/Text/a.xhtml': '0007-Глава 1.md', 'OPS/notes/links.xhtml': '0018-Примечания.md',
                 'OPS/Text/глава с пробелом.xhtml': '0008-Глава 2.md', 'OPS/Text/100%.xhtml': '100%.md'}
        chapter = 'OPS/Text/a.xhtml'
        for before, after in (
            ('../notes/links.xhtml#footnote-009', '0018-%D0%9F%D1%80%D0%B8%D0%BC%D0%B5%D1%87%D0%B0%D0%BD%D0%B8%D1%8F.md#footnote-009'),
            ('глава%20с%20пробелом.xhtml#DOV', '0008-%D0%93%D0%BB%D0%B0%D0%B2%D0%B0%202.md#DOV'),
            ('#FIVE', '#FIVE'), ('100%25.xhtml', '100%25.md'),
            ('https://host/chapter.xhtml#DOV', 'https://host/chapter.xhtml#DOV'),
            ('//host/a', '//host/a'), ('mailto:owner@example.org', 'mailto:owner@example.org'),
            ('missing.xhtml', 'missing.xhtml')):
            self.assertEqual(rewrite_target(before, chapter, files), after)
        with self.assertRaises(Exception):
            rewrite_target('../../../escape.xhtml', chapter, files)

    def test_html_and_ast(self):
        prepared, ids = prepare_html('<h1 id="DOV">Title</h1><p id="FIVE">text<a name="footnote-008"></a></p>')
        self.assertEqual(ids, ['DOV', 'FIVE', 'footnote-008'])
        self.assertIn('<span id="FIVE"></span>', prepared)
        ast = {'blocks': [{'t': 'RawInline', 'c': ['html', '<a href="links.xhtml#footnote-008">note</a>']},
                          {'t': 'Span', 'c': [['DOV', [], []], []]}]}
        transformed = transform_ast(ast, 'OPS/a.xhtml', {'OPS/links.xhtml': '0018-Примечания.md'})
        self.assertIn('.md#footnote-008', transformed['blocks'][0]['c'][1])
        self.assertEqual(transformed['blocks'][1]['c'], ['html', '<a id="DOV"></a>'])

    def test_validator(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'0008-Глава 2.md').write_text('<a id="DOV"></a>\n<a id="FIVE"></a>\n<a id="footnote-009"></a>', encoding='utf-8')
            (root/'media').mkdir()
            (root/'media/картинка 1.jpg').write_bytes(b'image')
            (root/'index.md').write_text('''[chapter](0008-%D0%93%D0%BB%D0%B0%D0%B2%D0%B0%202.md#DOV)
<a href="0008-Глава%202.md#footnote-009">note</a>
![image](<media/картинка 1.jpg>)
<img src="media/%D0%BA%D0%B0%D1%80%D1%82%D0%B8%D0%BD%D0%BA%D0%B0%201.jpg">
[ref][x]
[x]: <0008-Глава 2.md#FIVE>
[web](https://host/a)
<a href="mailto:a@b">mail</a>
''', encoding='utf-8')
            report = validate_bundle(root, {'0008-Глава 2.md': ['DOV', 'FIVE', 'footnote-009']})
            self.assertTrue(report['integrity_checked'], report)
            self.assertEqual(report['checked_local_links'], 5)
            self.assertEqual(report['external_urls'], 2)
            (root/'bad.md').write_text('''<a href="cover.xhtml">cover</a>
<a href="t2.xhtml">title</a>
<a href="links.xhtml#footnote-009">note</a>
<a href="links.xhtml#footnote-008">note</a>
[bad](0008-%D0%93%D0%BB%D0%B0%D0%B2%D0%B0%202.md#missing)
<img src="%2e%2e/outside.jpg">
[absolute](%2Foutside.md)
[encoded separator](..%5Coutside.md)
''', encoding='utf-8')
            report = validate_bundle(root, {'0008-Глава 2.md': ['lost']})
            self.assertFalse(report['integrity_checked'])
            self.assertEqual(report['error_count'], 9, report)
            self.assertEqual({e['error'] for e in report['errors']}, {'missing_file', 'missing_anchor', 'path_outside_bundle', 'lost_source_anchor'})

    def test_encoded_fragments_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            document = root/'chapter.md'
            document.write_text('<a id="якорь 1"></a>\n[same](#%D1%8F%D0%BA%D0%BE%D1%80%D1%8C%201)\n', encoding='utf-8')
            self.assertTrue(validate_bundle(root)['integrity_checked'])
            document.write_text(document.read_text(encoding='utf-8') + '<a id="якорь 1"></a>\n[x](chapter with spaces.md)\n', encoding='utf-8')
            report = validate_bundle(root)
            self.assertEqual({e['error'] for e in report['errors']}, {'duplicate_anchor', 'unescaped_markdown_destination'})

    def test_code_not_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'test.md').write_text('```html\n<a href="missing">x</a>\n```\n`[x](missing)`\n', encoding='utf-8')
            self.assertEqual(validate_bundle(root)['checked_local_links'], 0)

    def test_statuses(self):
        import json
        from types import SimpleNamespace
        for status in ('completed', 'unknown', 'error', 'completed_with_failures', 'needs_confirmation', 'continue'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root/'raw').mkdir(); (root/'wiki').mkdir()
                source = root/'raw/test.pdf'; source.write_bytes(b'pdf')
                ctx = Ctx(root, vault_rules(), conversion={'python': 'stub'})
                def worker(args, **kwargs):
                    request = json.loads(Path(args[2]).read_text())
                    md = Path(request['work_dir'])/'converted.md'
                    md.write_text('TEXT', encoding='utf-8')
                    Path(args[3]).write_text(json.dumps({'status': 'text_complete', 'markdown': str(md)}))
                    return SimpleNamespace(returncode=0)
                with patch('wikicore.areas.conversion.convertops.subprocess.run', side_effect=worker), patch('wikicore.areas.conversion.conversiongraphics.finalize_graphics', return_value={'status': status, 'selected_images': 0}):
                    response = run_op(convert, ctx, 'raw/test.pdf', sha256_file(source), mode='all')
                self.assertEqual(response['data']['status'], status, response)


if __name__ == '__main__':
    unittest.main()
