
from testsupport.paths import vault_rules
"""Описание графики через Codex CLI: офлайн на подставном процессе.

Вместо codex.exe запускается короткий Python-скрипт: он записывает аргументы, stdin,
изображения из ключей -i и окружение, затем выдаёт заданные события JSONL. Настоящий CLI,
модель и сеть не используются. HTTP-вариант проверяют прежние наборы
(test_graphicsrequest_raw, test_graphicsdiagnostics, test_graphics_failed_groups и др.).
"""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from wikicore.external import modelcodex as MC
from wikicore.base.config import ConfigError, load
from wikicore.areas.conversion.conversiongraphics import finalize_graphics
from wikicore.areas.conversion.convertresponse import compact_convert
from wikicore.base.fsutil import sha256_file
from wikicore.areas.conversion.graphicsattempts import choose_attempt, processed_not_accepted, send_batch
from wikicore.areas.conversion.graphicsprovider import (asset_options, batch_timeout, graphics_enabled,
                                       graphics_model, min_call_budget)
from wikicore.areas.conversion.graphicsrequest import request_batch
from wikicore.areas.wiki.project_base import Ctx

LINT = vault_rules()
SERVERS = Path(__file__).resolve().parents[3] / 'config/servers.yaml'

FAKE = r'''
import hashlib, json, os, re, sys, time
SCEN = json.loads(%(scen)r)
REC = %(rec)r
args = sys.argv[1:]
data = sys.stdin.buffer.read().decode("utf-8")
images = [args[i + 1] for i, a in enumerate(args) if a == "-i"]
rec = {"argv": args, "cwd_entries": os.listdir("."), "env": sorted(os.environ),
       "codex_home": os.environ.get("CODEX_HOME"), "stdin": data,
       "images": [{"name": os.path.basename(p),
                   "sha256": hashlib.sha256(open(p, "rb").read()).hexdigest()} for p in images]}
if "--output-schema" in args:
    with open(args[args.index("--output-schema") + 1], encoding="utf-8") as f:
        rec["schema"] = json.load(f)
with open(REC, "w", encoding="utf-8") as f:
    json.dump(rec, f, ensure_ascii=False)
ids = re.findall(r"^id=(.*)$", data, re.M)
out = sys.stdout.buffer
def emit(ev):
    out.write((json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8")); out.flush()
mode = SCEN["mode"]
if mode == "exit_before":
    sys.exit(1)
emit({"type": "thread.started", "thread_id": "0199-graphics"})
emit({"type": "turn.started"})
if mode == "sleep":
    time.sleep(120)
elif mode == "fail":
    emit({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}})
    sys.exit(1)
elif mode == "user_input":
    emit({"type": "item.completed", "item": {"type": "request_user_input", "id": "x"}})
    emit({"type": "turn.completed", "usage": {}})
else:
    if mode == "bad_json":
        text = "не JSON"
    else:
        text = json.dumps({"descriptions": [
            {"id": i, "kind": "diagram", "topic": ["Схема процесса"],
             "structure": ["Три блока соединены стрелками слева направо"], "pattern": []}
            for i in ids]}, ensure_ascii=False)
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
    emit({"type": "turn.completed", "usage": {}})
'''

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32


def png(n):
    return PNG + bytes([n]) * 8


class Base(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(MC, "verified_cli", return_value=True))
        self.tmp = tempfile.TemporaryDirectory(prefix='product-agent-graphics-codex-')
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.home = self.dir / 'codex_home'
        self.home.mkdir()
        (self.home / 'auth.json').write_text('{}', encoding='utf-8')
        self.rec = self.dir / 'record.json'
        env = patch.dict(os.environ, {'ROUTERAI_API_KEY': 'sk-SECRET-router',
                                      'OPENAI_API_KEY': 'sk-SECRET-openai'})
        env.start()
        self.addCleanup(env.stop)
        # Прямой режим: запись модели из встроенного каталога CLI (подставной процесс его
        # не отдаёт).
        catalog = patch.object(MC, 'bundled_model_record',
                               return_value={'slug': 'gpt-test-astra', 'tool_mode': 'code_mode_only'})
        catalog.start()
        self.addCleanup(catalog.stop)

    def options(self, **extra):
        return {'provider_protocol': 'codex_cli', 'timeout_seconds': 30,
                'codex': {'model': 'gpt-test-astra', 'reasoning_effort': 'high',
                          'codex_home': str(self.home), 'context_window_tokens': 272000,
                          'effective_context_window_percent': 95,
                          'materials_limit_tokens': 200000, 'executable': None},
                **extra}

    def fake(self, mode='ok'):
        script = self.dir / 'fake_codex.py'
        script.write_text(FAKE % {'scen': json.dumps({'mode': mode}), 'rec': str(self.rec)},
                          encoding='utf-8')
        return [sys.executable, '-B', str(script)]

    def record(self):
        return json.loads(self.rec.read_text(encoding='utf-8'))

    def items(self, n=2):
        return [{'id': f'pdf-{i}', 'text': 'Схема процесса: приём, проверка, выдача',
                 'data': png(i)} for i in range(1, n + 1)]

    def batch(self, mode='ok', scope=None, items=None, options=None, finder=None):
        scope = scope or self.dir / 'attempt'
        cmd = self.fake(mode)
        return request_batch(scope, items or self.items(), 'gpt-test-astra',
                             options=options or self.options(),
                             finder=finder or (lambda cs: cmd))


class Adapter(Base):
    def test_success_launch_and_reuse(self):
        items = self.items(3)
        r = self.batch(items=items)
        self.assertEqual(r['status'], 'completed', r)
        self.assertEqual([c['id'] for c in r['checks']], ['pdf-1', 'pdf-2', 'pdf-3'])
        self.assertTrue(all(c['insertable'] for c in r['checks']))
        self.assertIsNone(r['usage'])
        d = r['diagnostics']
        self.assertEqual((d['provider_protocol'], d['image_count'], d['reasoning_effort']),
                         ('codex_cli', 3, 'high'))
        self.assertEqual(d['codex']['stage'], 'text_extracted')
        rec = self.record()
        argv = rec['argv']
        # изображения: по одному ключу -i, в порядке пачки, байты без изменений
        self.assertEqual([x['name'] for x in rec['images']],
                         ['image-1.png', 'image-2.png', 'image-3.png'])
        self.assertEqual([x['sha256'] for x in rec['images']],
                         [hashlib.sha256(i['data']).hexdigest() for i in items])
        self.assertLess(max(i for i, a in enumerate(argv) if a == '-i'), argv.index('-o'))
        self.assertEqual(argv[-1], '-')
        # Отключённые функции, модель и уровень усилий провайдера.
        disabled = [argv[i + 1] for i, a in enumerate(argv) if a == '--disable']
        self.assertEqual(disabled, list(MC.DISABLED_FEATURES))
        self.assertEqual(argv[argv.index('-m') + 1], 'gpt-test-astra')
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertEqual(argv[argv.index('-s') + 1], 'read-only')
        # прямой режим инструментов
        self.assertTrue(any(a.startswith('model_catalog_json=') for a in argv))
        self.assertEqual(d['codex']['tool_mode'], 'direct')
        self.assertEqual(rec['cwd_entries'], [])
        self.assertEqual(rec['codex_home'], str(self.home))
        for secret in ('ROUTERAI_API_KEY', 'OPENAI_API_KEY'):
            self.assertNotIn(secret, rec['env'])
        # текст: инструкция, порядок изображений, id и converter_text каждой записи
        self.assertIn('Изображение 3', rec['stdin'])
        self.assertNotIn('[Image #3]', rec['stdin'])
        self.assertIn('id=pdf-2', rec['stdin'])
        self.assertIn('converter_text:', rec['stdin'])
        self.assertNotIn('Читать числа по', rec['stdin'])
        # схема ответа строгая, id ограничены id пачки
        entry = rec['schema']['properties']['descriptions']['items']
        self.assertEqual(entry['properties']['id']['enum'], ['pdf-1', 'pdf-2', 'pdf-3'])
        self.assertFalse(entry['additionalProperties'])
        self.assertEqual(set(entry['required']), {'id', 'kind', 'topic', 'structure', 'pattern'})
        # повтор с той же папкой — готовый результат без нового процесса
        self.rec.unlink()
        again = self.batch(items=items)
        self.assertTrue(again['reused'])
        self.assertFalse(self.rec.exists())

    def test_preflight_without_intent(self):
        scope = self.dir / 'a'
        r = request_batch(scope, self.items(), 'gpt-test-astra', options=self.options(),
                          finder=lambda cs: None)
        self.assertEqual((r['status'], r['sent']), ('disabled', False))
        (self.home / 'auth.json').unlink()
        r = self.batch(scope=scope)
        self.assertEqual((r['status'], r['sent']), ('disabled', False))
        self.assertFalse((scope / 'intent.json').exists())
        self.assertFalse(self.rec.exists())

    def test_too_large_and_unsupported_image(self):
        scope = self.dir / 'b'
        r = self.batch(scope=scope, options=self.options(max_request_bytes=1024))
        self.assertEqual((r['status'], r['sent']), ('request_too_large', False))
        bad = [{'id': 'x', 'text': 'Схема', 'data': b'not an image'}]
        r = self.batch(scope=scope, items=bad)
        self.assertEqual((r['status'], r['sent']), ('not_processed', False))
        self.assertFalse((scope / 'intent.json').exists())
        self.assertFalse(self.rec.exists())

    def test_instruction_budget_and_cache(self):
        from wikicore.areas.conversion import graphicsprovider as gp
        items = self.items()
        req = MC.prepare(gp.build_messages(items))
        size = len(req.instruction.encode()) + len(req.package.encode()) + sum(len(i["data"]) for i in items)
        self.assertEqual(self.batch(options=self.options(max_request_bytes=size-1))["status"],
                         "request_too_large")
        old = self.batch(options=self.options(max_request_bytes=size))
        self.assertEqual(old["status"], "completed")
        path = gp.valid_path(self.dir, "image", self.options())
        with patch.object(gp, "IMAGE_ORDER", gp.IMAGE_ORDER + " Проверка."):
            self.assertNotEqual(path, gp.valid_path(self.dir, "image", self.options()))
            new = self.batch()
            self.assertFalse(new.get("reused"))
            self.assertNotEqual(old["diagnostics"]["instruction_sha256"],
                                new["diagnostics"]["instruction_sha256"])
            self.assertTrue(self.batch()["reused"])
        with patch.object(MC, "REQUEST_FORMAT", "new-version"):
            self.assertFalse(self.batch().get("reused"))

    def test_legacy_unknown_after_success(self):
        from wikicore.areas.conversion.graphicsattempts import current_request
        base = self.dir / "batch"
        scope = base / "manual-1"
        scope.mkdir(parents=True)
        (scope / "result.json").write_text('{"status":"completed"}')
        next_scope = current_request(scope, self.options())
        next_scope.mkdir(parents=True)
        (next_scope / "intent.json").write_text("{}")
        self.assertEqual(self.batch(scope=scope)["status"], "unknown")
        self.assertEqual(choose_attempt(base / "initial", base, options=self.options(),
                                        manual_retry=True, max_manual=1), next_scope)
        self.assertFalse(self.rec.exists())

    def test_model_mismatch(self):
        with self.assertRaises(ValueError):
            request_batch(self.dir / 'c', self.items(), 'other-model', options=self.options(),
                          finder=lambda cs: self.fake())

    def test_timeout_is_unknown_and_not_repeated(self):
        cache, attempt = self.dir / 'cache', self.dir / 'cache/attempts/k/initial'
        needed = [({'id': i['id']}, 'key-' + i['id']) for i in self.items()]
        cmd = self.fake('sleep')
        opts = self.options(timeout_seconds=2)
        with patch.object(MC, 'find_codex', return_value=cmd):
            start = time.monotonic()
            r = send_batch(request_batch, cache, attempt, needed, self.items(), 'gpt-test-astra',
                           options=opts)
            self.assertLess(time.monotonic() - start, 60)
            self.assertEqual(r['status'], 'unknown')
            self.assertTrue((attempt / 'intent.json').exists())
            self.assertEqual(r['diagnostics']['codex']['error_type'], 'Timeout')
            # картинки помечены: в пачке другого состава без manual_retry не уходят
            other = self.dir / 'cache/attempts/k2/initial'
            self.rec.unlink()
            r2 = send_batch(request_batch, cache, other, needed[:1], self.items(1),
                            'gpt-test-astra', options=opts)
            self.assertEqual((r2['status'], r2['sent']), ('unknown', False))
            self.assertFalse(self.rec.exists())

    def test_service_failure_and_exit_before_turn(self):
        r = self.batch('fail', scope=self.dir / 'f')
        self.assertEqual((r['status'], r['sent']), ('not_processed', True))
        self.assertEqual(r['diagnostics']['codex']['error_type'], 'UsageLimit')
        r = self.batch('exit_before', scope=self.dir / 'g')
        self.assertEqual((r['status'], r['sent']), ('not_processed', False))

    def test_unusable_answers(self):
        r = self.batch('bad_json', scope=self.dir / 'h')
        self.assertEqual((r['status'], r['processing_outcome']),
                         ('parse_error', 'processed_not_accepted'))
        self.assertIn('не JSON', r['raw_response'])
        self.assertTrue(processed_not_accepted(r))
        r = self.batch('user_input', scope=self.dir / 'i')
        self.assertEqual(r['status'], 'parse_error')
        self.assertEqual(r['diagnostics']['codex']['error_type'], 'RequestUserInput')
        # retry_failed после непринятого ответа Codex — ровно одна ручная попытка
        base = self.dir / 'j'
        first = choose_attempt(base / 'initial', base)
        self.batch('bad_json', scope=first)
        self.assertEqual(choose_attempt(base / 'initial', base, retry_failed=True).name,
                         'manual-1')
        # для HTTP прежнее правило: только parse_error при статусе 200
        self.assertFalse(processed_not_accepted({'status': 'parse_error',
                                                 'diagnostics': {'http_status': 500}}))


class Selection(Base):
    def test_model_enabled_and_asset_options(self):
        opts = self.options()
        self.assertEqual(graphics_model(opts), 'gpt-test-astra')
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(graphics_enabled(opts))
            self.assertFalse(graphics_enabled({'model_id': 'm'}))
            self.assertEqual(graphics_model({'model_id': 'm'}), 'm')
        with patch.dict(os.environ, {'ROUTERAI_GRAPHICS_MODEL': 'env-model'}):
            self.assertEqual(graphics_model(opts), 'gpt-test-astra')
            self.assertEqual(graphics_model({'model_id': 'm'}), 'env-model')
        self.assertEqual(asset_options({**opts, 'mode': 'auto'}), {'mode': 'auto'})
        http = {'mode': 'auto', 'base_url': 'https://x', 'batch_size': 3}
        self.assertEqual(asset_options(http), http)

    def test_batch_timeout(self):
        now = 1000.0
        codex = self.options(timeout_seconds=480)
        self.assertEqual(batch_timeout(codex, now + 600, now), 480)
        self.assertIsNone(batch_timeout(codex, now + 489, now))
        self.assertEqual(batch_timeout(codex, None, now), 480)
        self.assertEqual(min_call_budget(codex), 540)
        # HTTP — прежнее правило convert
        self.assertIsNone(batch_timeout({}, now + 29, now))
        self.assertEqual(batch_timeout({}, now + 100, now), 90)
        self.assertEqual(batch_timeout({}, now + 500, now), 180)
        self.assertEqual(batch_timeout({}, None, now), 180)
        self.assertIsNone(min_call_budget({}))


class Config(unittest.TestCase):
    def write(self, mutate):
        raw = yaml.safe_load(SERVERS.read_text(encoding='utf-8'))
        raw["providers"]["codex"].update(executable=str(Path(__file__).resolve()),
                                          codex_home=str(Path(__file__).resolve().parent))
        mutate(raw)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'servers.yaml'
        path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding='utf-8')
        return path

    def conv(self, raw):
        return raw['services']['project']['conversion']

    def test_codex_provider(self):
        def m(raw):
            self.conv(raw)['call_budget_seconds'] = 600
            self.conv(raw)['graphics']['provider'] = 'codex'
            self.conv(raw)['graphics']['timeout_seconds'] = 480
            raw['providers']['codex'].update(model='test-graphics', reasoning_effort='high')
        g = load('project', self.write(m)).project['conversion']['graphics']
        self.assertEqual(g['provider_protocol'], 'codex_cli')
        self.assertEqual(g['timeout_seconds'], 480)
        self.assertEqual((g['codex']['model'], g['codex']['reasoning_effort']),
                         ('test-graphics', 'high'))
        self.assertTrue(Path(g['codex']['codex_home']).is_absolute())

    def test_rejections(self):
        def small_budget(raw):
            self.conv(raw)['call_budget_seconds'] = 240
            self.conv(raw)['graphics']['provider'] = 'codex'
        with self.assertRaises(ConfigError):
            load('project', self.write(small_budget))

        def http_provider(raw):
            self.conv(raw)['call_budget_seconds'] = 600
            self.conv(raw)['graphics']['provider'] = 'routerai'
        with self.assertRaises(ConfigError):
            load('project', self.write(http_provider))

        def unknown_provider(raw):
            self.conv(raw)['graphics']['provider'] = 'nope'
        with self.assertRaises(ConfigError):
            load('project', self.write(unknown_provider))

    def test_http_unchanged(self):
        def m(raw):
            self.conv(raw)['graphics'].pop('provider', None)
            self.conv(raw)['graphics'].pop('timeout_seconds', None)
        g = load('project', self.write(m)).project['conversion']['graphics']
        self.assertNotIn('provider_protocol', g)
        self.assertNotIn('codex', g)
        self.assertNotIn('timeout_seconds', g)


class Convert(Base):
    def prepare(self):
        root = self.dir / 'vault'
        work = root / 'work'
        work.mkdir(parents=True)
        source = root / 'book.pdf'
        source.write_bytes(b'pdf')
        assets = []
        for i in (1, 2):
            image = work / f'{i}.png'
            image.write_bytes(png(i))
            assets.append({'id': f'pdf-{i}', 'page': i, 'image': str(image),
                           'image_sha256': sha256_file(image),
                           'text': 'Схема процесса: приём, проверка, выдача',
                           'values_absent': False})
        (work / 'assets-response.json').write_text(
            json.dumps({'status': 'completed', 'assets': assets}), encoding='utf-8')
        (work / 'converted.md').write_text(
            '---\noriginal_file: book.pdf\n---\n'
            + ''.join(f'## Страница {i}\n\nТекст\n' for i in (1, 2)), encoding='utf-8')
        return SimpleNamespace(vault=SimpleNamespace(root=root)), source, work

    def test_finalize_graphics_budget_and_result(self):
        ctx, source, work = self.prepare()
        settings = {'python': 'test', 'graphics': self.options(timeout_seconds=480)}
        cmd = self.fake()
        with patch('wikicore.areas.conversion.conversiongraphics.subprocess.run',
                   return_value=SimpleNamespace(returncode=0)), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(MC, 'find_codex', return_value=cmd):
            # остаток срока меньше тайм-аута пачки — продолжение до отправки
            r = finalize_graphics(ctx, source, work, settings, 'auto',
                                  deadline=time.monotonic() + 300)
            self.assertEqual(r['status'], 'continue')
            self.assertFalse(self.rec.exists())
            self.assertFalse((ctx.vault.root / 'workspace/conversion/enrichment-cache/attempts')
                             .exists())
            r = finalize_graphics(ctx, source, work, settings, 'auto',
                                  deadline=time.monotonic() + 600)
        self.assertEqual(r['status'], 'completed', r)
        self.assertEqual(r['model'], 'gpt-test-astra')
        self.assertEqual(len(self.record()['images']), 2)
        enriched = (work / 'enriched.md').read_text(encoding='utf-8')
        self.assertIn('Три блока соединены стрелками', enriched)
        self.assertIn('gpt-test-astra', enriched)
        req = json.loads((work / 'assets-request.json').read_text(encoding='utf-8'))
        self.assertNotIn('codex', req['graphics'])
        self.assertNotIn('provider_protocol', req['graphics'])

    def test_compact_convert_refuses_small_budget(self):
        root = self.dir / 'v2'
        (root / 'raw').mkdir(parents=True)
        (root / 'wiki').mkdir()
        ctx = Ctx(root, LINT, conversion={'python': 'stub', 'pandoc': 'stub',
                                          'call_budget_seconds': 600,
                                          'graphics': self.options(timeout_seconds=480)})
        with patch('wikicore.areas.conversion.convertresponse.convert',
                   side_effect=AssertionError('convert не должен запускаться')):
            r = compact_convert(ctx, 'raw/x.pdf', '0' * 64, call_budget_seconds=240)
        self.assertEqual(r['data']['status'], 'error')
        self.assertEqual(r['error']['code'], 'invalid_argument')
        # mode=off графику не описывает — малый бюджет допустим
        called = []
        with patch('wikicore.areas.conversion.convertresponse.convert',
                   side_effect=lambda res, *a, **k: called.append(k.get('deadline'))):
            compact_convert(ctx, 'raw/x.pdf', '0' * 64, call_budget_seconds=240, mode='off')
        self.assertEqual(len(called), 1)


if __name__ == '__main__':
    unittest.main()
