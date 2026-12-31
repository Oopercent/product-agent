"""Диагностика утверждения и сохранность исходного текста. Все записи во временной базе."""
import tempfile
import unittest
from pathlib import Path

from test_approval_tasks import DECISION, DEF, RULES, SUM
from wikicore.areas.wiki import approval
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_file
from wikicore.areas.wiki.project_base import Ctx


class ApprovalDiagnostics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = Ctx(Path(tmp.name), RULES)
        self.ctx.wiki.mkdir()
        (self.ctx.wiki / 'SUM-0001-spec.md').write_bytes(SUM.encode())
        self.page = self.ctx.wiki / 'DEF-0002-klient.md'
        self.baseline = self.ctx.vault.approved_copies / self.page.name
        self.decisions = self.ctx.vault.decisions

    def approve(self, draft, submitted, decision_id=None):
        self.page.write_bytes(draft.encode())
        return run_op(approval.wiki_page_approve, self.ctx, self.page.name,
                      sha256_file(self.page), submitted, 'Утверждаю', decision_id)

    def reject(self, draft, submitted):
        result = self.approve(draft, submitted)
        self.assertEqual(result['outcome'], 'not_applied', result)
        error = result['error']
        self.assertEqual(error['code'], 'invalid_argument')
        self.assertEqual(self.page.read_bytes(), draft.encode())
        self.assertFalse(self.baseline.exists())
        self.assertFalse(list(self.decisions.glob('*.md')))
        return error

    def test_sources_and_status(self):
        paths = ['raw/a.md', 'raw/b.md', 'raw/c.md']
        for count in (1, 2, 3):
            bare = paths[:count]
            quoted = [f'"{p}"' for p in bare]
            styles = [bare, quoted]
            if count > 1:
                styles.append([quoted[0], *bare[1:]])
            for entries in styles:
                sources = ', '.join(entries)
                draft = DEF.replace('sources: [SUM-0001-spec]', f'sources: [{sources}]')
                for status in ('draft', 'approved'):
                    with self.subTest(sources=sources, status=status):
                        # Разные имена дают независимые страницы и записи решения.
                        decision_count = len(list(self.decisions.glob('*.md')))
                        seq = 2 + decision_count
                        self.page = self.ctx.wiki / f'DEF-{seq:04d}-klient.md'
                        submitted = draft.replace('status: draft', f'status: {status}')
                        result = self.approve(draft, submitted)
                        self.assertEqual(result['outcome'], 'completed', result)
                        did = result['data']['decision_id']
                        self.assertTrue((self.decisions / f'{did}.md').is_file())
                        self.assertEqual(len(list(self.decisions.glob('*.md'))), decision_count + 1)
                        expected = draft.replace('status: draft', 'status: approved').replace(
                            f'sources: [{sources}]', f'sources: [{sources}, workspace/decisions/{did}.md]')
                        self.assertEqual(self.page.read_bytes(), expected.encode())
                        baseline = self.ctx.vault.approved_copies / self.page.name
                        self.assertEqual(baseline.read_bytes(), expected.encode())

    def test_existing_decision(self):
        decision = DECISION.replace('sources:', f'affected_pages: [{self.page.stem}]\nsources:')
        did = run_op(approval.decision_create, self.ctx, decision)['data']['decision_id']
        result = self.approve(DEF, DEF, did)
        self.assertEqual(result['outcome'], 'completed', result)
        self.assertEqual(result['data']['decision_id'], did)
        self.assertEqual(list(self.decisions.glob('*.md')), [self.decisions / f'{did}.md'])
        page = self.page.read_bytes()
        self.assertEqual(page.count(f'workspace/decisions/{did}.md'.encode()), 1)
        self.assertNotIn(approval.PLACEHOLDER.encode(), page)
        self.assertEqual(self.baseline.read_bytes(), page)

    def test_final_newline(self):
        short = DEF.rstrip('\n')
        # Блочный список при нормализации получает дополнительную строку источника.
        short = short.replace('sources: [SUM-0001-spec]', 'sources:\n  - SUM-0001-spec')
        normalized = short.replace('status: draft', 'status: approved').replace(
            '  - SUM-0001-spec', '  - SUM-0001-spec\n  - workspace/decisions/DR-0000-00-00-00.md')
        for extra in (True, False):
            with self.subTest(extra=extra):
                draft = short if extra else short + '\n'
                submitted = short + '\n' if extra else short
                error = self.reject(draft, submitted.replace('status: draft', 'status: approved'))
                self.assertIn('конце текста', error['message'])
                self.assertIn('лишний' if extra else 'недостаёт', error['message'])
                d = error['object']
                self.assertEqual((d['line'], d['column']),
                                 (normalized.count('\n') + 1, len(normalized.split('\n')[-1]) + 1))
                self.assertEqual(d['current_length'], len(normalized) + (not extra))
                self.assertEqual(d['approved_content_length'], len(normalized) + extra)
                self.assertEqual(d['changed_lines'], 1)
                longer = d['approved_content_excerpt'] if extra else d['current_excerpt']
                shorter = d['current_excerpt'] if extra else d['approved_content_excerpt']
                self.assertTrue(longer.endswith(r'\n" <EOF>'), longer)
                self.assertTrue(shorter.endswith('." <EOF>'), shorter)

    def test_body_and_sources(self):
        draft = DEF.replace('sources: [SUM-0001-spec]', 'sources: ["raw/a.md", raw/b.md]')
        for old, new in [('См.', 'См!'), ('"raw/a.md", raw/b.md', 'raw/b.md, "raw/a.md"'),
                         ('"raw/a.md"', 'raw/a.md'), ('См.', 'См. ')]:
            with self.subTest(new=new):
                submitted = draft.replace(old, new).replace('status: draft', 'status: approved')
                d = self.reject(draft, submitted)['object']
                self.assertEqual(d['line'], draft[:draft.index(old)].count('\n') + 1)
                self.assertEqual(d['changed_lines'], 2)
                if new == 'См!':
                    self.assertEqual(d['column'], 3)
                    self.assertIn('См.', d['current_excerpt'])
                    self.assertIn('См!', d['approved_content_excerpt'])

    def test_carriage_return_in_current_body(self):
        d = self.reject(DEF.replace('См.', 'См.\r'), DEF)['object']
        self.assertIn(r'\r', d['current_excerpt'])
        self.assertNotIn(r'\r', d['approved_content_excerpt'])

    def test_plus_minus_lines(self):
        draft = DEF + '+a\n++b\n+++c\n-d\n--e\n---f\n'
        submitted = DEF + '+A\n++B\n+++C\n-D\n--E\n---F\n'
        self.assertEqual(self.reject(draft, submitted)['object']['changed_lines'], 12)

    def test_amend_and_baseline(self):
        result = self.approve(DEF, DEF)
        self.assertEqual(result['outcome'], 'completed', result)
        data = self.page.read_bytes()
        sha = sha256_file(self.page)
        amend_args = (self.ctx, self.page.name, sha, sha)
        text = data.decode()
        equal = run_op(approval.wiki_page_amend, *amend_args, text, 'Правка')
        self.assertEqual(equal['error']['object']['changed_lines'], 0)
        changed = run_op(approval.wiki_page_amend, *amend_args, text + '+++строка\n', 'Правка')
        self.assertEqual(changed['outcome'], 'completed', changed)
        self.assertEqual(changed['data']['changed_lines'], 1)
        check_args = (approval.wiki_approval_check, self.ctx, [self.page.name])
        row = run_op(*check_args)['data']['pages'][0]
        self.assertTrue(row['success'])
        self.assertEqual(row['state'], 'match')
        self.assertEqual(row['page_sha256'], row['baseline_sha256'])
        data = self.page.read_bytes()
        self.page.write_bytes(data[:-1] + b'!')
        row = run_op(*check_args)['data']['pages'][0]
        self.assertFalse(row['success'])
        self.assertEqual(row['state'], 'differs')
        self.assertNotEqual(row['page_sha256'], row['baseline_sha256'])


if __name__ == '__main__':
    unittest.main()
