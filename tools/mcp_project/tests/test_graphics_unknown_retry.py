"""Unknown-пачка графики: без разрешения не повторяется (и в пачке другого состава),
manual_retry даёт ровно одну повторную отправку в manual-1; batch_size из настроек."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wikicore.areas.conversion.conversiongraphics import finalize_graphics
from wikicore.areas.conversion.paircompletion import complete_pair
from wikicore.base.fsutil import sha256_file


def make_assets(work, count):
    assets = []
    for i in range(1, count + 1):
        image = work / f'{i}.png'
        image.write_bytes(bytes([i]))
        assets.append({'id': f'pdf-{i}', 'page': i, 'image': str(image),
                       'image_sha256': sha256_file(image), 'text': 'English page',
                       'values_absent': False})
    return assets


class FakeGateway:
    """Повторяет поведение request_batch: result → reused, intent без result → unknown."""

    def __init__(self, fail):
        self.fail = fail  # функция (ids, folder) -> True, если запрос «оборвался»
        self.calls = []

    def __call__(self, scope, items, model, **kwargs):
        scope = Path(scope)
        result_file, intent = scope / 'result.json', scope / 'intent.json'
        if result_file.exists():
            value = json.loads(result_file.read_text())
            value['reused'] = True
            return value
        if intent.exists():
            return {'status': 'unknown', 'reason': 'прежняя отправка без результата; повтор запрещён'}
        ids = [i['id'] for i in items]
        self.calls.append((ids, scope.name))
        scope.mkdir(parents=True, exist_ok=True)
        intent.write_text('{}')
        if self.fail(ids, scope):
            result = {'status': 'unknown', 'reason': 'ReadError', 'usage': None,
                      'diagnostics': {'http_status': None, 'error_text': 'reset'}}
        else:
            result = {'status': 'completed', 'usage': {'total_tokens': 1},
                      'checks': [{'id': i, 'description': {'kind': 'none', 'topic': [], 'structure': [], 'pattern': []},
                                  'insertable': True} for i in ids]}
        result_file.write_text(json.dumps(result))
        return result


class FinalizeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work = self.root / 'work'
        self.work.mkdir()
        self.source = self.root / 'book.pdf'
        self.source.write_bytes(b'pdf')
        self.assets = make_assets(self.work, 6)
        (self.work / 'assets-response.json').write_text(
            json.dumps({'status': 'completed', 'assets': self.assets}), encoding='utf-8')
        (self.work / 'converted.md').write_text(
            '---\noriginal_file: book.pdf\n---\n' + ''.join(f'## Страница {i}\n\nText\n' for i in range(1, 7)),
            encoding='utf-8')
        self.context = SimpleNamespace(vault=SimpleNamespace(root=self.root))

    def tearDown(self):
        self.tmp.cleanup()

    def run_graphics(self, gateway, batch_size=3, max_manual=None, **kwargs):
        settings = {'python': 'test', 'graphics': {'batch_size': batch_size}}
        if max_manual is not None:
            settings['graphics']['max_manual_retries'] = max_manual
        with patch('wikicore.areas.conversion.conversiongraphics.subprocess.run', return_value=SimpleNamespace(returncode=0)), \
                patch('wikicore.areas.conversion.conversiongraphics.request_batch', side_effect=gateway), \
                patch.dict('os.environ', {'ROUTERAI_API_KEY': 'fake'}):
            return finalize_graphics(self.context, self.source, self.work, settings, 'auto', **kwargs)

    def test_unknown_needs_manual_retry_once(self):
        state = {'manual_fails': False}

        def fail(ids, scope):
            if ids[0] != 'pdf-4':
                return False
            return scope.name == 'initial' or state['manual_fails']
        gateway = FakeGateway(fail)
        first = self.run_graphics(gateway)
        self.assertEqual(first['status'], 'unknown')
        self.assertFalse(first['manual_retry_used'])
        self.assertEqual(len(gateway.calls), 2)
        # Повтор без разрешения ничего не отправляет.
        again = self.run_graphics(gateway)
        self.assertEqual(again['status'], 'unknown')
        self.assertEqual(len(gateway.calls), 2)
        # Ручной повтор: одна отправка в manual-1, прежняя запись сохраняется.
        state['manual_fails'] = True
        manual = self.run_graphics(gateway, manual_retry=True)
        self.assertEqual(manual['status'], 'unknown')
        self.assertTrue(manual['manual_retry_used'])
        self.assertEqual(gateway.calls[-1], (['pdf-4', 'pdf-5', 'pdf-6'], 'manual-1'))
        self.assertEqual(len(gateway.calls), 3)
        attempts = self.root / 'workspace/conversion/enrichment-cache/attempts'
        initial = [p for p in attempts.rglob('result.json') if p.parent.name == 'initial']
        self.assertEqual(len(initial), 2)
        # Второго ручного повтора нет, и смена состава пачки его не открывает.
        self.run_graphics(gateway, manual_retry=True)
        blocked = self.run_graphics(gateway, batch_size=2, manual_retry=True)
        self.assertEqual(blocked['status'], 'unknown')
        self.assertFalse(blocked['error']['sent'])
        self.assertEqual(len(gateway.calls), 3)

    def test_max_manual_retries_three(self):
        gateway = FakeGateway(lambda ids, scope: ids[0] == 'pdf-4')
        self.assertEqual(self.run_graphics(gateway, max_manual=3)['status'], 'unknown')
        lefts = []
        for _ in range(4):
            result = self.run_graphics(gateway, max_manual=3, manual_retry=True)
            self.assertEqual(result['status'], 'unknown')
            lefts.append(result['manual_retries_left'])
        # Одна новая отправка на вызов; после manual-3 повторов больше нет.
        self.assertEqual([c[1] for c in gateway.calls],
                         ['initial', 'initial', 'manual-1', 'manual-2', 'manual-3'])
        self.assertEqual(lefts, [2, 1, 0, 0])
        # Без manual_retry ничего не отправляется даже при оставшемся лимите.
        self.run_graphics(gateway, max_manual=5)
        self.assertEqual(len(gateway.calls), 5)
        # Сверх лимита — и при другом составе пачки.
        blocked = self.run_graphics(gateway, batch_size=2, max_manual=3, manual_retry=True)
        self.assertFalse(blocked['error']['sent'])
        self.assertEqual(len(gateway.calls), 5)

    def test_legacy_marker_counts_as_one_manual_send(self):
        gateway = FakeGateway(lambda ids, scope: ids[0] == 'pdf-4')
        self.run_graphics(gateway, max_manual=3)
        self.run_graphics(gateway, max_manual=3, manual_retry=True)
        markers = self.root / 'workspace/conversion/enrichment-cache/unknown-images'
        for path in markers.glob('*.json'):
            mark = json.loads(path.read_text())
            path.write_text(json.dumps({'attempt': mark['attempt'], 'manual': True}))
        self.run_graphics(gateway, max_manual=3, manual_retry=True)
        self.assertEqual(gateway.calls[-1][1], 'manual-2')
        for path in markers.glob('*.json'):
            self.assertEqual(json.loads(path.read_text())['manual_sends'], 2)

    def test_manual_retry_completes(self):
        gateway = FakeGateway(lambda ids, scope: ids[0] == 'pdf-4' and scope.name == 'initial')
        self.assertEqual(self.run_graphics(gateway)['status'], 'unknown')
        done = self.run_graphics(gateway, manual_retry=True)
        self.assertEqual(done['status'], 'completed')
        self.assertEqual([c[1] for c in gateway.calls], ['initial', 'initial', 'manual-1'])
        markers = self.root / 'workspace/conversion/enrichment-cache/unknown-images'
        self.assertEqual(list(markers.glob('*.json')), [])

    def test_regrouped_unknown_images_are_blocked(self):
        gateway = FakeGateway(lambda ids, scope: 'pdf-4' in ids and scope.name == 'initial' and len(ids) == 3)
        self.assertEqual(self.run_graphics(gateway)['status'], 'unknown')
        sent = len(gateway.calls)
        # Пачки по 2: pdf-3/pdf-4 — другой ключ пачки, но pdf-4 был в unknown-отправке.
        regrouped = self.run_graphics(gateway, batch_size=2)
        self.assertEqual(regrouped['status'], 'unknown')
        self.assertFalse(regrouped['error']['sent'])
        self.assertIn('pdf-4', regrouped['error']['blocked_images'])
        self.assertEqual(len(gateway.calls), sent)
        allowed = self.run_graphics(gateway, batch_size=2, manual_retry=True)
        self.assertEqual(allowed['status'], 'completed')

    def test_batch_size_from_settings(self):
        gateway = FakeGateway(lambda ids, scope: False)
        self.assertEqual(self.run_graphics(gateway, batch_size=2)['status'], 'completed')
        self.assertEqual([len(ids) for ids, _ in gateway.calls], [2, 2, 2])


class CompletePairTests(unittest.TestCase):
    def test_legacy_missing_attempt_unknown_manual_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / 'work'
            work.mkdir()
            assets = make_assets(work, 6)
            (work / 'assets-cache.json').write_text(json.dumps({'result': {'assets': assets}}), encoding='utf-8')
            raw = root / 'raw'
            raw.mkdir()
            (raw / 'book.pdf.md').write_text(
                '---\noriginal_file: book.pdf\n---\n' + ''.join(f'## Страница {i}\n\nText\n' for i in range(1, 7)),
                encoding='utf-8')
            vault = SimpleNamespace(root=root, raw=raw,
                                    resolve_vault_rel=lambda rel, allowed, must_exist=False: root / rel)
            ctx = SimpleNamespace(vault=vault)
            state = {'outputs': ['raw/book.pdf.md']}
            gateway = FakeGateway(lambda ids, scope: ids[0] == 'pdf-4' and scope.name != 'manual-1')
            settings = {'graphics': {'batch_size': 3}}
            with patch('wikicore.areas.conversion.paircompletion.request_batch', side_effect=gateway), \
                    patch.dict('os.environ', {'ROUTERAI_API_KEY': 'fake'}):
                first = complete_pair(ctx, state, work, settings, 'auto')
                self.assertEqual(first['status'], 'unknown')
                again = complete_pair(ctx, state, work, settings, 'auto')
                self.assertEqual(again['status'], 'unknown')
                self.assertEqual(len(gateway.calls), 2)
                done = complete_pair(ctx, state, work, settings, 'auto', manual_retry=True)
                self.assertEqual(done['status'], 'completed')
                self.assertEqual(gateway.calls[-1], (['pdf-4', 'pdf-5', 'pdf-6'], 'manual-1'))
                self.assertEqual(len(gateway.calls), 3)
                # Готовые описания попали в общий кэш.
                cache = root / 'workspace/conversion/enrichment-cache'
                self.assertEqual(len(list(cache.glob('*.valid.json'))), 6)

    def test_unknown_from_first_pass_blocks_completion_path(self):
        """Обход через путь дополнения пары закрыт: картинки unknown из finalize не уходят снова."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / 'work'
            work.mkdir()
            source = root / 'book.pdf'
            source.write_bytes(b'pdf')
            assets = make_assets(work, 3)
            (work / 'assets-response.json').write_text(json.dumps({'status': 'completed', 'assets': assets}), encoding='utf-8')
            md = '---\noriginal_file: book.pdf\n---\n' + ''.join(f'## Страница {i}\n\nText\n' for i in range(1, 4))
            (work / 'converted.md').write_text(md, encoding='utf-8')
            raw = root / 'raw'
            raw.mkdir()
            (raw / 'book.pdf.md').write_text(md, encoding='utf-8')
            vault = SimpleNamespace(root=root, raw=raw,
                                    resolve_vault_rel=lambda rel, allowed, must_exist=False: root / rel)
            ctx = SimpleNamespace(vault=vault)
            gateway = FakeGateway(lambda ids, scope: scope.name == 'initial')
            with patch('wikicore.areas.conversion.conversiongraphics.subprocess.run', return_value=SimpleNamespace(returncode=0)), \
                    patch('wikicore.areas.conversion.conversiongraphics.request_batch', side_effect=gateway), \
                    patch('wikicore.areas.conversion.paircompletion.request_batch', side_effect=gateway), \
                    patch.dict('os.environ', {'ROUTERAI_API_KEY': 'fake'}):
                first = finalize_graphics(ctx, source, work, {'python': 'test'}, 'auto')
                self.assertEqual(first['status'], 'unknown')
                second = complete_pair(ctx, {'outputs': ['raw/book.pdf.md']}, work, {}, 'auto')
                self.assertEqual(second['status'], 'unknown')
                self.assertFalse(second['error']['sent'])
                self.assertEqual(len(gateway.calls), 1)


if __name__ == '__main__':
    unittest.main()
