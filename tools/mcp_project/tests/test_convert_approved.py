"""Локальные публикации с подставным извлечением текста и без платных вызовов."""
import json
import unittest
from unittest.mock import patch

from test_source_updates import SourceFixture, SUM, A, op, run_lint, sha256_file
from wikicore.areas.conversion.conversion import save_state, state_dir, provenance_header
from wikicore.areas.conversion.convertresponse import compact_convert
from wikicore.areas.conversion.graphicsblocks import make_block
from wikicore.formats.ledger import parse_sources
from wikicore.areas.wiki import ingest, pageread, pagewrite
from wikicore.areas.wiki.wikilog import write_sources


class PairFixture(SourceFixture):
    def setUp(self):
        super().setUp()
        self.ctx.conversion = {'graphics': {'mode': 'off'}}
        self.put(self.book, 'v2')
        self.digest = sha256_file(self.root / self.book)
        self.work = state_dir(self.root, self.book) / self.digest
        self.work.mkdir(parents=True)
        save_state(self.root, self.book, dict(revision=1, original_path=self.book,
                   original_sha256='a'*64, status='completed', outputs=[self.old],
                   published_files={self.old: self.old_sha}))

    def convert(self, body='Новая версия', pending=False):
        md = self.work / 'book' / 'next.md'
        md.parent.mkdir(exist_ok=True)
        md.write_text(provenance_header(self.book, self.digest) + body, encoding='utf8')
        result = dict(status='pending' if pending else 'text_complete',
                      markdown=str(md), book_dir=str(md.parent))
        with patch('wikicore.areas.conversion.convertops._run_text_worker', return_value=(self.work, result)):
            return compact_convert(self.ctx, self.book, self.digest, mode='off')

    def publish(self, body='Новая версия'):
        self.definition()
        before = self.target.read_bytes()
        data = self.ok(self.convert(body))
        self.assertEqual(data['status'], 'completed')
        self.assertEqual(data['approved_pages'], [
            dict(page='wiki/'+self.name, current_sha256=sha256_file(self.target))])
        self.assertIn('ingest', data['approved_message'])
        self.assertEqual(before, self.target.read_bytes())
        self.assertEqual(before, self.base.read_bytes())
        return self.ok(op(ingest.ingest_begin, self.ctx, self.sources(data['outputs'])))

    def finish(self, iid):
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        read = self.ok(op(pageread.wiki_page_read, self.ctx, self.name))
        self.assertTrue(read['approval_check']['success'])
        lint = run_lint(self.root, self.ctx.rules, ingest_id=iid)
        self.assertFalse([f for f in lint.findings if f['severity'] == 'error'])

    def missing(self, data):
        info, = data['approved_pages']
        self.assertEqual(info['page'], 'wiki/'+self.name)
        self.assertEqual(info['missing_citations'][0]['excerpt'], 'Прежняя версия')
        refused = op(ingest.ingest_finish, self.ctx, data['ingest_id'])
        self.assertEqual(refused['error']['code'], 'operation_incomplete')
        self.assertIn(info, refused['error']['object'])


class PdfTests(PairFixture):
    book = 'raw/report.pdf'
    source_path = book + '.md'

    def test_kept(self):
        data = self.publish('Дополнение. Прежняя версия')
        self.assertEqual(data['approved_pages'][0]['missing_citations'], [])
        self.ok(self.review(data['ingest_id']))
        self.finish(data['ingest_id'])

    def test_missing(self):
        data = self.publish()
        iid = data['ingest_id']
        self.ok(self.review(iid))
        self.missing(data)
        sha = sha256_file(self.target)
        text = self.target.read_text(encoding='utf8').replace('Прежняя', 'Новая')
        self.ok(op(A.wiki_page_amend, self.ctx, self.name, sha, sha, text,
                   'Новая выдержка', content=text))
        self.finish(iid)

    def test_original_and_batches(self):
        self.definition(False)
        self.draft = self.draft.replace(self.old, self.book)
        self.target.write_bytes(self.draft.encode())
        self.approve()
        first = self.ok(self.convert(pending=True))
        self.assertEqual(first['status'], 'continue')
        data = self.ok(self.convert())
        self.assertEqual(data['approved_pages'], first['approved_pages'])
        self.assertEqual(self.ok(self.convert())['approved_pages'], first['approved_pages'])
        self.missing(self.ok(op(ingest.ingest_begin, self.ctx, self.sources(data['outputs']))))

    def test_redescribe(self):
        self.definition()
        check = dict(insertable=True, description=dict(kind='chart', topic=['График'],
                     structure=[], pattern=[]))
        self.ok(self.convert(make_block('x', check, 'old')))
        asset = dict(id='x', page=1, image=str(self.root/self.book), text='', values_absent=False)
        (self.work/'assets-response.json').write_text(json.dumps(dict(assets=[asset])))
        with patch('wikicore.areas.conversion.graphicsredescribe.request_batch',
                   return_value=dict(status='completed', checks=[check])):
            data = self.ok(compact_convert(self.ctx, self.book, self.digest, action='redescribe'))
        self.assertEqual(data['selected_images'], 1)
        self.assertEqual(data['approved_pages'][0]['page'], 'wiki/'+self.name)

    def test_guards(self):
        self.definition()
        self.assertEqual(compact_convert(self.ctx, self.book, '0'*64)['data']['error']['code'],
                         'version_conflict')
        self.begin([self.old])
        self.assertEqual(self.convert()['data']['error']['code'], 'version_conflict')
        entries = parse_sources(self.ctx.sources_path)[0]
        entries[self.book] = dict(path=self.book, sha256=self.digest, ingest_id=self.original)
        write_sources(self.ctx.sources_path, entries)
        self.assertEqual(self.convert()['data']['error']['code'], 'protected_object')

    def test_no_approved(self):
        data = self.ok(self.convert())
        self.assertNotIn('approved_pages', data)
        self.assertNotIn('approved_message', data)
        self.assertEqual(data['outputs'], [self.old])


class EpubTests(PairFixture):
    book = 'raw/book.epub'
    source_path = 'raw/book/old.md'

    def test_removed_chapter(self):
        data = self.publish()
        self.assertTrue((self.root/self.old).exists())
        self.assertEqual(data['approved_pages'][0]['removed_sources'], [self.old])
        self.missing(data)
        iid = data['ingest_id']
        new = 'raw/book/next.md'
        page = self.ok(op(pagewrite.wiki_page_create, self.ctx, iid, 'SUM', 'next',
                          SUM.format(src=new).replace('Текст.', 'Новая версия.')))['page']
        sha = sha256_file(self.target)
        text = self.target.read_text(encoding='utf8').replace(self.old, new)
        text = text.replace(self.page[5:-3], page[5:-3]).replace('Прежняя', 'Новая')
        self.ok(op(A.wiki_page_amend, self.ctx, self.name, sha, sha, text,
                   'Замена выбывшей главы', content=text))
        self.finish(iid)

    def test_registered_composition_without_approved(self):
        self.assertEqual(self.convert()['data']['error']['code'], 'confirmation_required')


if __name__ == '__main__':
    unittest.main()
