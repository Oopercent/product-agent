"""Пишущая конвертация: подготовка worker; регистрация ingest не меняется."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from .conversion import WORKERS_DIR, load_state, pair_status, save_state, state_dir, worker_env
from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_replace, canonical_json, file_lock, lock_path_for, sha256_file
from wikicore.formats.ledger import parse_sources


def _check_convert_args(ctx, path, expected_sha256, max_batches, mode, page_range,
                        manual_retry):
    """Проверка аргументов и оригинала до блокировки; возвращает параметры конвертации."""
    if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
            or any(c not in '0123456789abcdef' for c in expected_sha256)):
        raise OpError('invalid_argument', 'expected_sha256: SHA-256')
    source = ctx.vault.resolve_vault_rel(path, [ctx.vault.raw], must_exist=True)
    relative = ctx.vault.rel(source)
    if source.suffix.lower() not in ('.pdf', '.epub'):
        raise OpError('unsupported_format', 'convert поддерживает только PDF/EPUB')
    import platform
    if source.suffix.lower() == '.pdf' and platform.system() == 'Darwin' and platform.machine() == 'x86_64':
        raise OpError('dependency_unavailable', 'На Mac с Intel чтение PDF недоступно')
    settings = getattr(ctx, 'conversion', {})
    if not settings:
        raise OpError('dependency_unavailable', 'конвертация не настроена')
    if type(max_batches) is not int or not 1 <= max_batches <= 100:
        raise OpError('invalid_argument', 'max_batches: 1–100')
    override=settings.get('files',settings.get('file_overrides',{})).get(relative,{})
    selected_mode = mode or override.get('mode') or settings.get('graphics',{}).get('mode','auto')
    if page_range is not None and (not isinstance(page_range,(list,tuple)) or len(page_range)!=2
            or any(type(v)is not int for v in page_range) or not 1<=page_range[0]<=page_range[1]):
        raise OpError('invalid_argument','page_range: [начало, конец] включительно')
    if type(manual_retry)is not bool:
        raise OpError('invalid_argument','manual_retry: bool')
    if selected_mode not in ('auto', 'all', 'off'):
        raise OpError('invalid_argument', 'mode: auto/all/off')
    entries, problems = parse_sources(ctx.sources_path)
    if problems:
        raise OpError('operation_incomplete', 'SOURCES не разбирается', problems)
    if relative in entries:
        raise OpError('protected_object', 'уже зарегистрирован, миграция заблокирована', relative)
    digest = sha256_file(source)
    if digest != expected_sha256:
        raise OpError('version_conflict', 'оригинал изменился')
    return source, relative, settings, override, selected_mode, digest


def _report_approved(res, pages):
    if pages:
        res.data.update(approved_pages=pages, approved_message=(
            'Согласуйте утверждённые страницы при ingest новой пары. '
            'Если выдержка исчезла, обновите страницу через wiki_page_amend.'))
    else:
        res.data.pop('approved_pages', None)
        res.data.pop('approved_message', None)


def _guard(res, ctx, relative, previous):
    from .conversionguards import guard_pair
    with ctx.wiki_lock():
        _report_approved(res, guard_pair(ctx, relative, previous))


def _redescribe(res, ctx, relative, previous, digest, status, settings, page_range,
                confirmed_blocks):
    if status['conversion_status'] != 'ready':
        raise OpError('operation_incomplete','переописание требует готовой пары')
    from .graphicsredescribe import redescribe
    _guard(res, ctx, relative, previous)
    work=state_dir(ctx.vault.root,relative)/digest
    result=redescribe(ctx,relative,previous,work,settings,page_range,confirmed_blocks or ())
    res.data.update(result)


def _complete_ready_pair(res, ctx, source, relative, previous, digest, status, settings,
                         selected_mode, allow_large, deadline, manual_retry=False,
                         retry_failed=False, page_range=None):
    """Пара уже опубликована: проверка ссылок EPUB и дополнение недостающей графики."""
    if source.suffix.lower() == '.epub':
        from wikicore.formats.epublinks import validate_bundle
        validation = validate_bundle(source.with_suffix(''))
        res.data['link_validation'] = validation
        if not validation['integrity_checked']:
            raise OpError('operation_incomplete', 'опубликованный EPUB содержит неразрешённые ссылки; автоматическая перегенерация запрещена', validation)
    res.data.update(status)
    _guard(res, ctx, relative, previous)
    if selected_mode!='off':
        from .paircompletion import complete_pair
        completed=complete_pair(ctx,previous,state_dir(ctx.vault.root,relative)/digest,
                                settings,selected_mode,allow_large,deadline,
                                manual_retry=manual_retry,retry_failed=retry_failed,page_range=page_range)
        res.data.update(completed)
    else:
        res.data['status']='completed'


def _run_text_worker(res, ctx, source, relative, digest, settings, max_batches, deadline):
    """Очередная порция текста во worker. None — бюджет вызова исчерпан, продолжить позже."""
    if source.suffix.lower() == ".epub" and not Path(settings.get("pandoc", "")).is_file():
        raise OpError("dependency_unavailable", "Для EPUB нужен Pandoc (AGENT_PANDOC)")
    work = state_dir(ctx.vault.root, relative) / digest
    work.mkdir(parents=True, exist_ok=True)
    # Прежняя версия дописывала метку графики прямо в файлы worker, и повтор падал
    # на сверке («собранный Markdown изменён»). Снимаем только эту метку; итог сверяет worker.
    from .graphicssummary import restore_unprocessed
    if source.suffix.lower() == '.pdf':
        restore_unprocessed(work / 'converted.md')
    else:
        for file in (work / 'book').glob('*.md'):
            restore_unprocessed(file)
    request = {'source': str(source), 'work_dir': str(work), 'expected_sha256': digest,
               'original_path': relative, 'batch_size': settings.get('batch_size', 10),
               'max_batches': max_batches, 'max_chapters': min(50, max_batches * 5),
               'postprocess': settings.get('postprocess', True),
               'margin_fraction': settings.get('margin_fraction', 0.5),
               'margin_min_pages': settings.get('margin_min_pages', 10),
               'pandoc': settings.get('pandoc', '')}
    inp, out = work / 'request.json', work / 'response.json'
    atomic_replace(inp, canonical_json(request).encode('utf-8'))
    # Удалять старый ответ не надо: отдельная квитанция запроса будет проверена
    # при завершённом subprocess. При timeout ответ не используем.
    worker = WORKERS_DIR / (
        'pdf_conversion_worker.py' if source.suffix.lower() == '.pdf' else 'epub_conversion_worker.py')
    if deadline is not None and deadline-time.monotonic()<15:
        res.data.update(status='continue',phase='text')
        return None
    timeout=settings.get('timeout_seconds',300)
    if deadline is not None:
        timeout=max(1,min(timeout,deadline-time.monotonic()-5))
    try:
        process = subprocess.run([settings['python'], str(worker), str(inp), str(out)],
                                 capture_output=True, timeout=timeout, env=worker_env())
    except subprocess.TimeoutExpired as exc:
        if deadline is not None:
            res.data.update(status='continue',phase='text',reason='call_budget')
            return None
        raise OpError('operation_incomplete', 'worker остановлен по таймауту; продолжите convert') from exc
    if not out.is_file():
        raise OpError('operation_incomplete', 'worker не сохранил ответ')
    result = json.loads(out.read_text(encoding='utf-8'))
    if process.returncode or result['status'] == 'failed':
        raise OpError('operation_incomplete', 'конвертация не завершена', result)
    return work, result


def _text_state(relative, digest, selected_mode, result) -> dict:
    state = {'revision': 1, 'original_path': relative, 'original_sha256': digest,
             'status': 'unreadable' if result['status'] == 'unreadable' else 'pending',
             'outputs': [], 'mode': selected_mode, 'worker_result': result}
    if state['status'] == 'unreadable':
        state['reason'] = result['reason']
    return state


def _process_graphics(res, ctx, source, relative, work, settings, override, selected_mode,
                      page_range, state, result, *, manual_retry, deadline, retry_failed,
                      allow_large):
    """Описание графики после готового текста. None — нужно подтверждение выбора изображений."""
    from .conversiongraphics import finalize_graphics
    graphics_settings={**settings,'graphics':{**settings.get('graphics',{}),
        **({'model_id':override['model_id'],'model_env':'AGENT_NO_FILE_MODEL_OVERRIDE'} if override.get('model_id') else {})}}
    graphics=finalize_graphics(ctx,source,work,graphics_settings,selected_mode,page_range,
                              manual_retry=manual_retry,deadline=deadline,retry_failed=retry_failed,allow_large=allow_large)
    res.data['graphics']=graphics
    state['graphics']=graphics
    save_state(ctx.vault.root,relative,state)
    if graphics['status']=='needs_confirmation':
        res.data.update(status='needs_confirmation',selected_images=graphics['selected_images'])
        return None
    if graphics['status'] not in ('completed','continue'):
        # Пара публикуется без графики: метка идёт в копию. Файлы worker не трогаем,
        # иначе повторный convert не пройдёт сверку собранного текста.
        from .graphicssummary import unprocessed_book, unprocessed_copy
        if source.suffix.lower()=='.pdf':
            result['markdown']=str(unprocessed_copy(work/'converted.md',work/'unprocessed.md'))
        else:
            result['book_dir']=str(unprocessed_book(work/'book',work/'unprocessed-book'))
    if graphics.get('markdown'):
        result['markdown']=graphics['markdown']
    if graphics.get('book_dir'):
        result['book_dir']=graphics['book_dir']
    if page_range:
        res.warn('охват графики ограничен page_range; вне диапазона описания не заявлены')
    return graphics


def _publish_converted(res, ctx, source, relative, digest, result, previous, state, work):
    """Публикация пары под wiki-lock; регистрация оригинала не должна измениться."""
    from .conversionguards import guard_pair
    from .pairpublish import publish_pair
    if source.suffix.lower() == '.epub':
        from wikicore.formats.epublinks import validate_bundle
        validation = validate_bundle(Path(result.get('book_dir', work / 'book')))
        res.data['link_validation'] = validation
        if not validation['integrity_checked']:
            raise OpError('operation_incomplete', 'локальные ссылки EPUB не прошли проверку до публикации', validation)
    with ctx.wiki_lock():
        if source.suffix.lower() == '.epub':
            book = Path(result.get('book_dir', work / 'book'))
            outputs = [ctx.vault.rel(source.with_suffix('') / p.relative_to(book))
                       for p in book.rglob('*.md') if p.is_file()]
        else:
            outputs = [relative + '.md']
        approved = guard_pair(ctx, relative, previous, outputs)
        _report_approved(res, approved)
        current_entries, current_problems = parse_sources(ctx.sources_path)
        if current_problems or relative in current_entries:
            raise OpError('protected_object', 'регистрация оригинала изменилась')
        receipt = publish_pair(ctx, source, relative, digest, result, previous,
                               review_approved=bool(approved))
        removed = set((previous or {}).get('removed_outputs', []))
        removed.update((previous or {}).get('outputs', []))
        state['removed_outputs'] = sorted(removed.difference(receipt['outputs']))
        state.pop('last_publication', None)
        state.update(status='completed', outputs=receipt['outputs'],
                     published_files=receipt['published_files'])
        save_state(ctx.vault.root, relative, state)
    res.data.update(receipt)


def convert(res, ctx, path, expected_sha256, *, max_batches=1, mode=None,
            page_range=None, manual_retry=False, action='convert', confirmed_blocks=None, deadline=None, retry_failed=False, allow_large=False):
    source, relative, settings, override, selected_mode, digest = _check_convert_args(
        ctx, path, expected_sha256, max_batches, mode, page_range, manual_retry)
    from wikicore.base.config import checks_problem
    problem = checks_problem()
    if problem and (action == "redescribe" or mode in ("auto", "all") or manual_retry or retry_failed):
        raise OpError("dependency_unavailable", problem)
    if problem and selected_mode != "off":
        res.warn(problem + ". Конвертация без описаний картинок.")
        selected_mode = "off"
    work_dir = state_dir(ctx.vault.root, relative) / digest
    for target in (work_dir / 'graphics-assets', work_dir / 'assets-cache.json', work_dir / 'assets-request.json',
                   work_dir / 'assets-response.json', work_dir.parent / 'state.json'):
        ctx.vault.resolve_in(ctx.vault.workspace, target.relative_to(ctx.vault.workspace).as_posix())
    with file_lock(lock_path_for(ctx.vault.root, 'conversion-' + relative)):
        status = pair_status(ctx.vault.root, relative, digest)
        if action not in ('convert','redescribe'):
            raise OpError('invalid_argument','action: convert/redescribe')
        previous = load_state(ctx.vault.root, relative)
        if previous is None and status['conversion_status'] == 'ready':
            # Only in memory. A header does not grant permission to replace a publication.
            previous = {'original_path': relative, 'original_sha256': digest,
                        'outputs': status['converted_sources'], 'portable': True}
        if action == 'redescribe':
            _redescribe(res, ctx, relative, previous, digest, status, settings, page_range,
                        confirmed_blocks)
            return
        if status['conversion_status'] == 'ready':
            _complete_ready_pair(res, ctx, source, relative, previous, digest, status, settings,
                                 selected_mode, allow_large, deadline,
                                 manual_retry=manual_retry, retry_failed=retry_failed, page_range=page_range)
            return
        # Промежуточные пачки не должны терять принадлежность файлов прошлой версии.
        if previous and previous.get('status') != 'completed':
            previous = previous.get('last_publication', previous)
        _guard(res, ctx, relative, previous)
        text = _run_text_worker(res, ctx, source, relative, digest, settings, max_batches,
                                deadline)
        if text is None:
            return
        work, result = text
        state = _text_state(relative, digest, selected_mode, result)
        if previous and previous.get('outputs'):
            state['last_publication'] = {k: previous[k] for k in (
                'original_sha256', 'outputs', 'published_files', 'removed_outputs') if k in previous}
        save_state(ctx.vault.root, relative, state)
        res.data.update(result)
        graphics = None
        graphics_ready = selected_mode == 'off'
        if result['status'] == 'text_complete' and selected_mode != 'off':
            graphics = _process_graphics(
                res, ctx, source, relative, work, settings, override, selected_mode, page_range,
                state, result, manual_retry=manual_retry, deadline=deadline,
                retry_failed=retry_failed, allow_large=allow_large)
            if graphics is None:
                return
            graphics_ready = graphics['status'] != 'continue'
        if result['status'] == 'text_complete' and graphics_ready:
            _publish_converted(res, ctx, source, relative, digest, result, previous, state, work)
            res.data['status'] = 'completed'
            if selected_mode != 'off' and graphics.get('status') in ('unknown', 'error', 'completed_with_failures', 'needs_confirmation'):
                res.data['status'] = graphics['status']
        elif result['status'] == 'text_complete':
            res.data['status'] = 'continue'
            res.data['graphics_status'] = 'pending'
            res.warn('текст готов; просмотр графики не завершён, пара не публикуется')
        elif result['status'] == 'pending':
            res.data['status'] = 'continue'
