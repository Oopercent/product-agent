"""Попытки пачек графики: выбор папки (initial/manual-N) и учёт картинок с исходом unknown.

Правила:
- запись прежней попытки не удаляется; каждый ручной повтор пишется в свою папку
  manual-1, manual-2, … не дальше graphics.max_manual_retries (по умолчанию 1);
- последняя созданная попытка authoritative;
- unknown (запрос мог быть исполнен и оплачен) повторяется только при manual_retry,
  одна новая отправка пачки на вызов;
- картинка из unknown-пачки не уходит повторно и в пачке другого состава
  (смена batch_size, другой путь convert) без manual_retry и сверх лимита повторов;
- retry_failed (parse_error при HTTP 200 или завершённом ходе codex_cli) создаёт только
  manual-1, как раньше.
"""
import json
from pathlib import Path

from wikicore.base.fsutil import atomic_replace, canonical_json

MANUAL = 'manual-1'
RETRYABLE = ('not_processed', 'unknown')


def manual_folder(base, number):
    return Path(base) / f'manual-{number}'


def is_manual(folder):
    return Path(folder).name.startswith('manual-')


def _status(folder):
    """Статус записи попытки: dict результата, {'status':'unknown'} для intent без результата, None."""
    folder = Path(folder)
    result = folder / 'result.json'
    if result.exists():
        return json.loads(result.read_text(encoding='utf-8'))
    if (folder / 'intent.json').exists():
        return {'status': 'unknown', 'reason': 'intent без результата'}
    return None


def processed_not_accepted(result):
    """Ответ модели получен, но описания не приняты: parse_error при HTTP 200 или при
    завершённом ходе codex_cli (у него нет HTTP-статуса)."""
    if not isinstance(result, dict) or result.get('status') != 'parse_error':
        return False
    diag = result.get('diagnostics') or {}
    return diag.get('http_status') == 200 or diag.get('provider_protocol') == 'codex_cli'


def is_fresh(folder):
    """True — в папке нет ни намерения, ни результата: вызов request_batch отправит запрос."""
    return _status(folder) is None


def latest_manual(base):
    """Номер последней созданной ручной попытки (0 — ручных попыток нет)."""
    number = 0
    while _status(manual_folder(base, number + 1)) is not None:
        number += 1
    return number


def current_request(folder, options):
    """Сменить запись только после успешного ответа. Любой unknown остаётся последним."""
    from .graphicsprovider import is_codex, request_identity
    folder = Path(folder)
    if not is_codex(options):
        return folder
    identity = request_identity()
    current = folder
    # Внутри прежней попытки. Сохраняем номер manual-N и не обходим её лимит.
    name = folder.name if is_manual(folder) else "initial"
    version = 1
    while True:
        prior = _status(current)
        if not prior or prior.get("status") != "completed":
            return current
        following = folder / f"v{version}" / name
        diag = prior.get("diagnostics") or {}
        if _status(following) is None and all(diag.get(k) == v for k, v in identity.items()):
            return current
        current = following
        version += 1


def choose_attempt(initial, base, *, manual_retry=False, retry_failed=False, max_manual=1,
                   options=None):
    """Папка попытки для пачки. initial — папка первой попытки, base — где лежат manual-N."""
    initial, base = Path(initial), Path(base)
    last = latest_manual(base)
    current = manual_folder(base, last) if last else initial
    current = current_request(current, options)
    prior = _status(current)
    if prior is None:
        return current
    if not last and retry_failed and processed_not_accepted(prior):
        return manual_folder(base, 1)
    if manual_retry and prior.get('status') in RETRYABLE and last < max_manual:
        return manual_folder(base, last + 1)
    return current


def retry_info(attempt, options):
    """Для ответа convert: использован ли ручной повтор и сколько ещё осталось."""
    attempt = Path(attempt)
    limit = options.get('max_manual_retries', 1)
    used = int(attempt.name.split('-')[1]) if is_manual(attempt) else 0
    return {'manual_retry_used': used > 0, 'manual_retries_used': used,
            'manual_retries_left': max(0, limit - used)}


def _marker(cache, image_key):
    return Path(cache) / 'unknown-images' / (image_key + '.json')


def _manual_sends(mark):
    value = mark.get('manual_sends')
    if isinstance(value, int):
        return value
    return 1 if mark.get('manual') else 0  # прежний формат отметки


def blocked_images(cache, image_keys, *, manual_retry=False, max_manual=1):
    """Ключи картинок, которым запрещена новая отправка из-за прежнего unknown."""
    blocked = []
    for key in image_keys:
        path = _marker(cache, key)
        if not path.exists():
            continue
        mark = json.loads(path.read_text(encoding='utf-8'))
        if not manual_retry or _manual_sends(mark) >= max_manual:
            blocked.append(key)
    return blocked


def has_markers(cache, image_keys):
    return any(_marker(cache, k).exists() for k in image_keys)


def mark_unknown(cache, image_keys, attempt, *, repeat):
    """Запомнить картинки пачки с исходом unknown; repeat — это была ручная повторная отправка."""
    for key in image_keys:
        path = _marker(cache, key)
        old = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        sends = _manual_sends(old) + (1 if repeat else 0)
        value = {'attempt': str(attempt), 'manual_sends': sends}
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_replace(path, canonical_json(value).encode())


def clear_markers(cache, image_keys):
    """Описание получено: отметка unknown больше не нужна (запись попытки остаётся)."""
    for key in image_keys:
        _marker(cache, key).unlink(missing_ok=True)


def send_batch(request_batch, cache, attempt, needed, items, model, *, options, post=None,
               manual_retry=False):
    """Общая отправка пачки для обоих путей convert с учётом отметок unknown.

    needed — список (asset, image_key). Возвращает результат request_batch либо отказ
    без отправки {'status':'unknown','sent':False,...}.
    """
    keys = [k for a, k in needed]
    attempt = Path(attempt)
    max_manual = options.get('max_manual_retries', 1)
    fresh = is_fresh(attempt)
    repeat = fresh and (is_manual(attempt) or has_markers(cache, keys))
    if fresh:
        blocked = blocked_images(cache, keys, manual_retry=manual_retry, max_manual=max_manual)
        if blocked:
            return {'status': 'unknown', 'sent': False, 'usage': None,
                    'reason': 'в пачке есть изображения из прежней отправки с неизвестным исходом; '
                              'повтор только по разрешению владельца (manual_retry=true), '
                              f'не более {max_manual} ручных повторов',
                    'blocked_images': [a['id'] for a, k in needed if k in blocked]}
    kwargs = {'options': options}
    if post is not None:
        kwargs['post'] = post
    result = request_batch(attempt, items, model, **kwargs)
    if result.get('status') == 'unknown':
        if fresh:
            mark_unknown(cache, keys, attempt, repeat=repeat)
        elif not has_markers(cache, keys):
            # Запись unknown из версии до отметок: восстановить отметку без новой отправки.
            mark_unknown(cache, keys, attempt, repeat=is_manual(attempt))
    elif result.get('status') == 'completed':
        clear_markers(cache, keys)
    return result
