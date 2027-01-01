"""Публикация без модели и сохранение ручных правок при повторе."""
import unittest
from pathlib import Path

from conversion_samples import ConversionCase
from wikicore.areas.conversion.convertops import convert
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_file
from wikicore.areas.wiki.project_base import Ctx
from wikicore.areas.wiki import approval, ingest, pagewrite
from test_project import RULES, SUM, FakeChecker
from testsupport.checker_stub import CheckerClient


class Publication(ConversionCase):
    def test_epub_changed_chapter_name(self):
        for folder in ('workspace/verdicts', 'workspace/approved_copies', 'workspace/decisions'):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        ctx = Ctx(self.root, RULES, conversion=self.programs,
                  checker=CheckerClient('http://127.0.0.1:1', 10, post=FakeChecker()))

        def ok(fn, *args, **kwargs):
            result = run_op(fn, ctx, *args, **kwargs)
            self.assertEqual(result['outcome'], 'completed', result)
            return result['data']

        def begin(paths):
            return ok(ingest.ingest_begin, [
                dict(path=p, expected_sha256=sha256_file(self.root / p)) for p in paths])

        source = self.epub(second_title='Before')
        first = ok(convert, 'raw/book.epub', sha256_file(source), mode='off')
        old = next(p for p in first['outputs'] if p.endswith('-Before.md'))
        iid = begin(first['outputs'])['ingest_id']
        summary = ok(pagewrite.wiki_page_create, iid, 'SUM', 'chapter', SUM.format(src=old))['page']
        ok(ingest.ingest_finish, iid)
        name = 'DEF-0002-chapter.md'
        page = self.root / 'wiki' / name
        draft = (f'---\nstatus: draft\naliases: [Глава]\nsources: [{old}]\n---\n'
                 f'# Глава\n\nТекст ([[{Path(summary).stem}]], раздел, «Last paragraph»).\n')
        page.write_bytes(draft.encode())
        ok(approval.wiki_page_approve, name, sha256_file(page), draft, 'Подтверждаю')
        source = self.epub(second_title='After')
        new = ok(convert, 'raw/book.epub', sha256_file(source), mode='off')
        self.assertNotIn(old, new['outputs'])
        self.assertEqual(new['approved_pages'][0]['current_sha256'], sha256_file(page))
        data = begin(new['outputs'])
        info, = data['approved_pages']
        self.assertEqual(info['missing_citations'][0]['excerpt'], 'Last paragraph')
        error = run_op(ingest.ingest_finish, ctx, data['ingest_id'])['error']
        self.assertIn(info, error['object'])

    def test_repeat_after_manual_edit(self):
        ctx = Ctx(self.root, RULES,
                  conversion={**self.programs, "batch_size": 10, "timeout_seconds": 300})
        for source in (self.epub(), self.pdf()):
            with self.subTest(format=source.suffix):
                args = (convert, ctx, source.relative_to(self.root).as_posix(), sha256_file(source))
                result = run_op(*args, max_batches=20, mode="off")
                self.assertEqual(result["outcome"], "completed", result)
                self.assertTrue(result["data"]["complete"])
                target = self.root / result["data"]["outputs"][0]
                with target.open("a", encoding="utf-8") as file:
                    file.write("\nManual text outside markers\n")
                expected = target.read_bytes()
                again = run_op(*args, max_batches=20, mode="off")
                self.assertEqual(again["data"]["conversion_status"], "ready")
                self.assertEqual(target.read_bytes(), expected)


if __name__ == "__main__":
    unittest.main()
