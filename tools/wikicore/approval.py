'''Утверждение определений и записи решений.

Операции вида op(res, ctx, ...) вызываются через errors.run_op. Записи решений лежат в
workspace/decisions, эталоны утверждённых страниц - в workspace/approved_copies. Двухфайловой
атомарности нет: порядок шагов фиксирован, сбой виден по outcome и шагам, а расхождение
страницы с эталоном обнаруживают wiki_approval_check и lint.
'''
from __future__ import annotations

import difflib
import json
import re
from itertools import islice

from . import catalog
from .pagecheck import page_receipt, unchecked
from .errors import OpError, run_op
from .fsutil import (atomic_create, atomic_replace, file_lock, local_date, lock_path_for,
                     sha256_bytes)
from .ledger import append_records, file_sha_or_none
from .lines import check_new_text, decode_utf8
from . import plantuml
from .lintrules import form_problems
from .markdown import as_list, page_kind, parse_meta, parse_page, split_frontmatter
from .project_base import READ_LIMIT_CHARS, reconcile_dangling, write_page
from .wikiops import _existing_stems, _rebuild_catalog, _sha_arg

NL = chr(10)
CR = chr(13)
DECISION_ID_RE = re.compile(r'^DR-(?:[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}|[0-9]{6}-[0-9]{2}(?:-[a-z0-9]{4})?)$')
FENCE_RE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
FIELDS = ('id', 'title', 'kind', 'status', 'date', 'decision_maker', 'scope', 'task',
          'artifact', 'affected_pages', 'sources', 'supersedes', 'superseded_by',
          'review_trigger')
KINDS = ('definition', 'formula', 'methodology', 'finding', 'conflict')
NEW_STATUSES = ('accepted', 'rejected')
SECTIONS = ('Контекст', 'Решение и обоснование', 'Последствия')
MAX_USER_DECISION = 256 * 1024
MAX_SERVER_DECISION = 3 * 1024 * 1024
PLACEHOLDER = 'DR-0000-00-00-00'
DECISIONS_PREFIX = 'workspace/decisions/'


# frontmatter

def _meta(text, what):
    fm, _ = split_frontmatter(text)
    if fm is None:
        raise OpError('invalid_argument', what + ': нет frontmatter')
    try:
        meta = parse_meta(fm)
    except Exception as e:
        raise OpError('invalid_argument',
                      what + ': frontmatter не разбирается (' + type(e).__name__ + ')') from None
    if not isinstance(meta, dict):
        raise OpError('invalid_argument', what + ': frontmatter должен быть словарём')
    return meta


def _fm_range(lines):
    if not lines or lines[0].rstrip(CR) != '---':
        raise OpError('invalid_argument', 'нет frontmatter')
    for i in range(1, len(lines)):
        if lines[i].rstrip(CR) == '---':
            return i
    raise OpError('invalid_argument', 'frontmatter не закрыт')


def _key_index(lines, end, key):
    pat = re.compile('^' + re.escape(key) + ':( |$)')
    for i in range(1, end):
        if pat.match(lines[i]):
            return i
    return None


def _continued(lines, end, i):
    return i + 1 < end and (lines[i + 1].startswith(' ') or lines[i + 1].startswith('- '))


def _fm_set(text, key, value, at_start=False):
    lines = text.split(NL)
    end = _fm_range(lines)
    i = _key_index(lines, end, key)
    new = key + ': ' + value
    if i is None:
        lines.insert(1 if at_start else end, new)
    else:
        if _continued(lines, end, i):
            raise OpError('invalid_argument', 'поле ' + key + ' занимает несколько строк; '
                          'безопасно изменить его нельзя')
        lines[i] = new
    return NL.join(lines)


def _fm_add_source(text, src):
    lines = text.split(NL)
    end = _fm_range(lines)
    i = _key_index(lines, end, 'sources')
    if i is None:
        raise OpError('invalid_argument', 'у страницы нет поля sources')
    rest = lines[i][len('sources:'):].strip()
    if rest.startswith('['):
        j = rest.rfind(']')
        if j < 0:
            raise OpError('invalid_argument', 'sources: список не закрыт в той же строке')
        inner = rest[1:j].strip()
        tail = rest[j + 1:]
        lines[i] = 'sources: [' + (inner + ', ' if inner else '') + src + ']' + tail
    elif rest == '':
        k = i + 1
        while k < end and (lines[k].startswith(' ') or lines[k].startswith('- ')):
            k += 1
        if k == i + 1:
            lines[i] = 'sources: [' + src + ']'
        else:
            m = re.match(r'^( *)- ', lines[i + 1])
            lines.insert(k, (m.group(1) if m else '') + '- ' + src)
    else:
        raise OpError('invalid_argument', 'sources должен быть списком')
    return NL.join(lines)


def _body(text):
    lines = text.split(NL)
    return NL.join(lines[_fm_range(lines) + 1:])


def _checked(before, after, changes, what):
    '''Изменилось только заданное в frontmatter, тело не тронуто.'''
    expected = dict(_meta(before, what))
    expected.update(changes)
    if _meta(after, what) != expected or _body(before) != _body(after):
        raise OpError('invalid_argument', what + ': безопасное изменение служебных полей не удалось')


def _with_source(text, src, what):
    cur = list(as_list(_meta(text, what).get('sources')))
    if src in [str(x) for x in cur]:
        return text
    out = _fm_add_source(text, src)
    _checked(text, out, {'sources': cur + [src]}, what)
    return out


def _with_status(text, status, what):
    if _meta(text, what).get('status') == status:
        return text
    out = _fm_set(text, 'status', status)
    _checked(text, out, {'status': status}, what)
    return out


def _norm_for_approve(text, src, what):
    return _with_source(_with_status(text, 'approved', what), src, what)


def _sections(text):
    lines = text.split(NL)
    out = {}
    cur = None
    fence = None
    for ln in lines[_fm_range(lines) + 1:]:
        m = FENCE_RE.match(ln)
        if fence is None and m:
            fence = (m.group(1)[0], len(m.group(1)))
        elif (fence is not None and m and m.group(1)[0] == fence[0]
              and len(m.group(1)) >= fence[1] and ln.strip() == m.group(1)):
            fence = None
        elif fence is None and ln.startswith('## '):
            cur = ln[3:].strip()
            out.setdefault(cur, [])
            continue
        if cur is not None:
            out[cur].append(ln)
    return {k: NL.join(v).strip() for k, v in out.items()}


def _fenced(text):
    runs = [len(x) for x in re.findall(r'`+', text)]
    fence = '`' * max(3, (max(runs) if runs else 0) + 1)
    return fence + 'markdown' + NL + text.rstrip(NL) + NL + fence


def _diff_count(diff):
    # Только первые две строки unified_diff — заголовки файлов.
    return sum(line.startswith(('+', '-')) for line in islice(diff, 2, None))


def _excerpt(text, offset):
    end = offset + 16
    fragment = json.dumps(text[max(0, offset - 16):end], ensure_ascii=False)
    return fragment + (' <EOF>' if end >= len(text) else '')


def _approval_mismatch(current, submitted):
    """Оба текста нормализованы и различаются. Координаты в символах, с единицы."""
    offset = next((i for i, (a, b) in enumerate(zip(current, submitted)) if a != b),
                  min(len(current), len(submitted)))
    line = current.count(NL, 0, offset) + 1
    column = offset - current.rfind(NL, 0, offset)
    diff = difflib.unified_diff(current.split(NL), submitted.split(NL), n=0)
    details = {'line': line, 'column': column, 'changed_lines': _diff_count(diff),
               'current_length': len(current), 'approved_content_length': len(submitted),
               'current_excerpt': _excerpt(current, offset),
               'approved_content_excerpt': _excerpt(submitted, offset)}
    message = ('approved_content отличается от текущей страницы не только статусом и записью '
               f'решения. После нормализации первое различие в строке {line}, столбце {column}.')
    if offset == len(current) and not submitted[offset:].strip(CR + NL):
        message += ' В конце текста approved_content лишний перевод строки.'
    elif offset == len(submitted) and not current[offset:].strip(CR + NL):
        message += ' В конце текста approved_content недостаёт перевода строки.'
    else:
        message += ' Сначала внесите правку через ingest или review_correction.'
    return OpError('invalid_argument', message, details)


# записи решений

def _check_did(did):
    if not isinstance(did, str) or not DECISION_ID_RE.match(did):
        raise OpError('invalid_argument', 'decision_id: ожидалось DR-ГГММДД-NN[-код] или прежний номер')
    return did


def _decision_path(ctx, did):
    _check_did(did)
    return ctx.vault.resolve_in(ctx.vault.decisions, did + '.md')


def _dlock(ctx):
    return file_lock(lock_path_for(ctx.vault.root, 'decisions'))


def _parse_decision(text, max_bytes):
    check_new_text(text, 'content')
    if len(text.encode('utf-8')) > max_bytes:
        raise OpError('limit_exceeded', 'запись решения больше ' + str(max_bytes // 1024) + ' КиБ')
    meta = _meta(text, 'запись решения')
    unknown = sorted(set(meta) - set(FIELDS))
    if unknown:
        raise OpError('invalid_argument', 'недопустимые поля записи решения: ' + str(unknown))
    for f in ('title', 'kind', 'status', 'decision_maker', 'scope'):
        v = meta.get(f)
        if v is None or not str(v).strip():
            raise OpError('invalid_argument', 'нет обязательного поля ' + f)
    if meta['kind'] not in KINDS:
        raise OpError('invalid_argument', 'kind: одно из ' + str(list(KINDS)))
    if meta['status'] not in ('accepted', 'superseded', 'rejected'):
        raise OpError('invalid_argument', 'status: accepted, superseded или rejected')
    for f in ('affected_pages', 'sources'):
        if f in meta and not isinstance(meta[f], list):
            raise OpError('invalid_argument', f + ' должен быть списком')
    links = [x for x in as_list(meta.get('affected_pages')) + as_list(meta.get('sources'))
             if str(x).strip()]
    if not links:
        raise OpError('invalid_argument', 'нужна связь: affected_pages или sources')
    secs = _sections(text)
    missing = [h for h in SECTIONS if not secs.get(h)]
    if missing:
        raise OpError('invalid_argument', 'нет заполненных разделов: ' + ', '.join(missing))
    return meta


def _next_id(ctx, date):
    from .identifiers import short_day, suffix
    date = short_day(date)
    n = 0
    d = ctx.vault.decisions
    if d.is_dir():
        pat = re.compile('^DR-' + date + '-([0-9]{2})(?:-[a-z0-9]{4})?[.]md$')
        for p in d.iterdir():
            m = pat.match(p.name)
            if m:
                n = max(n, int(m.group(1)))
    if n >= 99:
        raise OpError('limit_exceeded', 'номера записей решений за день исчерпаны')
    return 'DR-' + date + '-' + format(n + 1, '02d') + suffix()


def _store(ctx, text, max_bytes):
    '''Присвоить id и дату и создать файл; блокировку decisions держит вызывающий.'''
    _parse_decision(text, max_bytes)
    if not text.endswith(NL):
        text += NL
    date = local_date()
    did = _next_id(ctx, date)
    stamped = _fm_set(_fm_set(text, 'id', did, at_start=True), 'date', date)
    meta = _meta(stamped, 'запись решения')
    if str(meta.get('id')) != did or str(meta.get('date')) != date:
        raise OpError('invalid_argument', 'id и дату записи решения проставить не удалось')
    data = stamped.encode('utf-8')
    atomic_create(_decision_path(ctx, did), data)
    return {'decision_id': did, 'path': DECISIONS_PREFIX + did + '.md',
            'sha256': sha256_bytes(data)}


def decision_create(res, ctx, content):
    if not isinstance(content, str):
        raise OpError('invalid_argument', 'content: ожидалась строка')
    meta = _parse_decision(content, MAX_USER_DECISION)
    if meta['status'] not in NEW_STATUSES:
        raise OpError('invalid_argument', 'status новой записи: accepted или rejected')
    if 'supersedes' in meta or 'superseded_by' in meta:
        raise OpError('invalid_argument', 'связи замены создаёт только decision_supersede')
    if 'id' in meta or 'date' in meta:
        res.warn('id и дату присваивает сервер; указанные значения заменены')
    if str(meta['decision_maker']) != 'owner':
        res.warn('decision_maker не owner (по заданию владелец записывается как owner)')
    res.plan('запись решения')
    with _dlock(ctx):
        out = _store(ctx, content, MAX_USER_DECISION)
    res.done('запись решения')
    res.data.update(out)


def decision_read(res, ctx, decision_id):
    p = _decision_path(ctx, decision_id)
    if not p.is_file():
        raise OpError('not_found', 'запись решения не найдена', decision_id)
    data = p.read_bytes()
    text = decode_utf8(data, decision_id)
    res.data.update({'decision_id': decision_id, 'path': DECISIONS_PREFIX + decision_id + '.md',
                     'sha256': sha256_bytes(data), 'chars': len(text)})
    try:
        res.data['status'] = _meta(text, decision_id).get('status')
    except OpError as e:
        res.warn('frontmatter записи не разбирается: ' + e.message)
    if len(text) > READ_LIMIT_CHARS:
        res.data['text'] = text[:READ_LIMIT_CHARS]
        res.data['truncated'] = True
        res.warn('текст записи усечён до ' + str(READ_LIMIT_CHARS) + ' символов')
    else:
        res.data['text'] = text


def _supersede_old(old_text, new_id, what):
    out = _fm_set(_fm_set(old_text, 'status', 'superseded'), 'superseded_by', new_id)
    _checked(old_text, out, {'status': 'superseded', 'superseded_by': new_id}, what)
    return out


def decision_supersede(res, ctx, decision_id, expected_sha256, content):
    _sha_arg(expected_sha256, 'expected_sha256')
    _check_did(decision_id)
    if not isinstance(content, str):
        raise OpError('invalid_argument', 'content: ожидалась строка')
    meta = _parse_decision(content, MAX_USER_DECISION)
    if meta['status'] not in NEW_STATUSES:
        raise OpError('invalid_argument', 'status новой записи: accepted или rejected')
    if 'superseded_by' in meta:
        raise OpError('invalid_argument', 'superseded_by в новой записи не задаётся')
    if meta.get('supersedes') not in (None, decision_id):
        raise OpError('invalid_argument', 'supersedes должен совпадать с заменяемой записью '
                      'или отсутствовать')
    res.plan('новая запись решения', 'обновление прежней записи')
    new_text = _fm_set(content, 'supersedes', decision_id)
    with _dlock(ctx):
        p = _decision_path(ctx, decision_id)
        if not p.is_file():
            raise OpError('not_found', 'заменяемая запись не найдена', decision_id)
        old_data = p.read_bytes()
        sha = sha256_bytes(old_data)
        if sha != expected_sha256:
            raise OpError('version_conflict', 'запись изменилась; перечитайте её',
                          {'decision_id': decision_id, 'current_sha256': sha})
        old_text = decode_utf8(old_data, decision_id)
        old_meta = _meta(old_text, decision_id)
        if old_meta.get('status') == 'superseded' or old_meta.get('superseded_by'):
            raise OpError('invalid_argument', 'запись уже заменена', decision_id)
        _supersede_old(old_text, PLACEHOLDER, decision_id)
        stored = _store(ctx, new_text, MAX_USER_DECISION)
        res.done('новая запись решения')
        try:
            after = _supersede_old(old_text, stored['decision_id'], decision_id)
            atomic_replace(p, after.encode('utf-8'))
        except Exception as e:
            raise OpError('operation_incomplete',
                          'новая запись создана, прежняя не обновлена: ' + type(e).__name__,
                          {'new_decision_id': stored['decision_id'],
                           'previous_decision_id': decision_id}) from None
    res.done('обновление прежней записи')
    res.data.update(stored)
    res.data['supersedes'] = decision_id


# сверка эталонов

def _approved_rows(ctx, pages=None):
    only = None if pages is None else {ctx.page_name(p) for p in pages}
    names = []
    if ctx.wiki.is_dir():
        names = sorted(n for n in catalog.list_wiki_files(ctx.wiki)
                       if n.endswith('.md') and n not in ctx.rules.service_files)
    rows, unparsed, approved, seen = [], [], set(), set()
    for name in names:
        wanted = only is None or name in only
        seen.add(name)
        try:
            data = ctx.page_path(name).read_bytes()
            row = page_receipt(ctx, name, sha256_bytes(data), data, check_baseline=wanted)
        except (OpError, OSError) as err:
            row = unchecked(name, reason=err)
        if row["status"] is None:
            unparsed.append(row["page"])
        if row["status"] == "approved":
            approved.add(name)
        if wanted and (only is not None or name in approved):
            rows.append(row)
    if only is not None:
        for n in sorted(only - seen):
            rows.append(dict(unchecked(n, reason='страница не найдена'), state='not_found'))
    return rows, unparsed, approved


def _orphans(ctx, approved):
    d = ctx.vault.approved_copies
    out = []
    if d.is_dir():
        for p in sorted(d.iterdir()):
            if p.is_file() and p.suffix == '.md' and p.name not in approved:
                out.append('workspace/approved_copies/' + p.name)
    return out


def wiki_approval_check(res, ctx, pages=None):
    if pages is not None and (not isinstance(pages, list) or not pages):
        raise OpError('invalid_argument', 'pages: непустой список имён страниц или не задавать')
    rows, unparsed, approved = _approved_rows(ctx, pages)
    orphans = _orphans(ctx, approved) if pages is None else []
    bad = [r for r in rows if r.get('problems')]
    res.data.update({'checked': len(rows), 'all_ok': not bad and not orphans, 'pages': rows,
                     'orphan_baselines': orphans, 'unparsed_pages': unparsed})
    if bad:
        res.warn('утверждённых страниц с проблемами: ' + str(len(bad)))
    if orphans:
        res.warn('эталоны без утверждённой страницы: ' + str(len(orphans)))
    if unparsed:
        res.warn('страницы, которые не разбираются и не сверены: ' + str(len(unparsed)))


# утверждение и правка

def _reason(v):
    if not isinstance(v, str) or not v.strip():
        raise OpError('invalid_argument', 'reason: причина обязательна')
    check_new_text(v, 'reason')
    v = v.strip()
    if len(v) > 2000:
        raise OpError('limit_exceeded', 'reason: не более 2000 символов')
    if any(ln.lstrip().startswith(('#', '`', '~')) for ln in v.split(NL)):
        raise OpError('invalid_argument', 'reason: строки не должны начинаться с #, ` или ~')
    return v


def _load_page(ctx, page, expected_sha256):
    _sha_arg(expected_sha256, 'expected_sha256')
    name = ctx.page_name(page)
    data = ctx.page_path(name, must_exist=True).read_bytes()
    sha = sha256_bytes(data)
    if sha != expected_sha256:
        raise OpError('version_conflict', 'страница изменилась; перечитайте текущую версию',
                      {'page': 'wiki/' + name, 'current_sha256': sha, 'content': data.decode('utf8')})
    return name, decode_utf8(data, 'wiki/' + name), sha


def _title(name, text):
    try:
        t = parse_page(name, text).title
    except Exception:
        t = None
    return t or name[:-3]


def _aff(meta):
    return [str(x).removeprefix('wiki/').removesuffix('.md') for x in as_list(meta.get('affected_pages'))]


def _suitable_decision(ctx, did, stem):
    p = _decision_path(ctx, did)
    if not p.is_file():
        raise OpError('not_found', 'запись решения не найдена', did)
    meta = _meta(decode_utf8(p.read_bytes(), did), did)
    if meta.get('status') != 'accepted':
        raise OpError('invalid_argument', 'запись решения не в статусе accepted', did)
    if stem not in _aff(meta):
        raise OpError('invalid_argument', 'запись решения не относится к странице', did)


def _decision_candidates(ctx, stem):
    out = []
    d = ctx.vault.decisions
    if not d.is_dir():
        return out
    for p in sorted(d.iterdir()):
        if p.suffix != '.md' or not DECISION_ID_RE.match(p.stem):
            continue
        try:
            meta = _meta(decode_utf8(p.read_bytes(), p.name), p.name)
        except OpError:
            continue
        if (meta.get('status') == 'accepted' and meta.get('kind') in ('definition', 'conflict')
                and stem in _aff(meta)):
            out.append(p.stem)
    return out


def _q(v):
    return json.dumps(v, ensure_ascii=False)


def _short_decision(title, stem, page_sources, reason, page_sha):
    head = ['---', 'title: ' + _q('Утверждение определения: ' + title), 'kind: definition',
            'status: accepted', 'decision_maker: owner', 'scope: ' + _q(stem),
            'affected_pages: ' + _q([stem]), 'sources: ' + _q([str(s) for s in page_sources]),
            '---']
    body = ['## Контекст', '',
            'Страница ' + stem + ' в статусе draft утверждается владельцем. Версия страницы '
            'до утверждения: ' + page_sha + '.', '',
            '## Решение и обоснование', '',
            'Страница получает статус approved. Причина: ' + reason, '',
            '## Последствия', '',
            'Создаётся эталон в workspace/approved_copies; текст страницы меняется только '
            'процедурой правки утверждённой страницы.', '']
    return NL.join(head + body)


def _amend_decision(title, stem, page_sources, reason, old_text, new_text, old_sha):
    head = ['---', 'title: ' + _q('Правка утверждённого определения: ' + title), 'kind: definition',
            'status: accepted', 'decision_maker: owner', 'scope: ' + _q(stem),
            'affected_pages: ' + _q([stem]), 'sources: ' + _q([str(s) for s in page_sources]),
            '---']
    body = ['## Контекст', '',
            'Утверждённое определение ' + stem + ' меняется по процедуре правки. Версия до '
            'правки: ' + old_sha + '.', '',
            '## Решение и обоснование', '',
            'Причина: ' + reason, '',
            '### Старый текст', '', _fenced(old_text), '',
            '### Новый текст (как подтверждён, без служебной строки sources с этой записью)', '',
            _fenced(new_text), '',
            '## Последствия', '',
            'Эталон заменяется; прежний текст сохранён в этой записи.', '']
    return NL.join(head + body)


def _write_baseline(bp, old_sha, data):
    try:
        if old_sha is None:
            atomic_create(bp, data)
        else:
            atomic_replace(bp, data)
    except OpError:
        raise
    except Exception as e:
        raise OpError('operation_incomplete', 'запись эталона не выполнена: ' + type(e).__name__,
                      {'baseline': bp.name}) from None


def _form_check(ctx, name, text):
    probs, _p = form_problems(name, text, ctx.rules, existing=_existing_stems(ctx))
    if probs:
        raise OpError('invalid_argument', 'страница не проходит проверку формы',
                      {'page': 'wiki/' + name, 'problems': probs})


def _finish_log(ctx, st, res, name, op, decision_id, receipt, before_sha):
    append_records(ctx.log_path, st, [{'type': 'approval', 'op': op, 'page': name,
                                       'decision_id': decision_id, 'page_before_sha256': before_sha,
                                       'page_sha256': receipt['sha256'],
                                       'baseline_sha256': receipt['sha256']}],
                   heading=('утверждение ' if op == 'approve' else 'правка утверждённой ') + name)
    cat = _rebuild_catalog(ctx, st, res, reason='approval')
    res.done('log и каталог')
    res.data.update(receipt)
    res.data['decision_id'] = decision_id
    res.data['baseline_sha256'] = receipt['sha256']
    res.data['graph_sha256'] = cat['graph_sha256']
    res.data['index_sha256'] = cat['index_sha256']


def wiki_page_approve(res, ctx, page, expected_sha256, approved_content, reason, decision_id=None):
    check_new_text(approved_content, 'approved_content')
    reason = _reason(reason)
    if decision_id is not None:
        _check_did(decision_id)
    res.plan('проверка')
    plantuml.preflight(ctx, approved_content)
    with ctx.wiki_lock():
        plantuml.preflight(ctx, approved_content)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        name, cur_text, cur_sha = _load_page(ctx, page, expected_sha256)
        stem = name[:-3]
        if page_kind(name) not in ctx.rules.approvable:
            raise OpError('invalid_argument', 'утверждаются только виды '
                          + str(sorted(ctx.rules.approvable)), 'wiki/' + name)
        cur_meta = _meta(cur_text, 'wiki/' + name)
        if cur_meta.get('status') != 'draft':
            raise OpError('invalid_argument', 'утверждается страница в статусе draft; текущий '
                          'статус: ' + str(cur_meta.get('status')) + ' (правка утверждённой - '
                          'wiki_page_amend)', 'wiki/' + name)
        new_decision = decision_id is None
        if new_decision:
            cands = _decision_candidates(ctx, stem)
            if cands:
                raise OpError('already_exists', 'найдены подходящие записи решения; передайте '
                              'decision_id, чтобы не создавать вторую', {'decision_ids': cands})
            src = DECISIONS_PREFIX + PLACEHOLDER + '.md'
        else:
            _suitable_decision(ctx, decision_id, stem)
            src = DECISIONS_PREFIX + decision_id + '.md'
        cand = _norm_for_approve(approved_content, src, 'approved_content')
        current = _norm_for_approve(cur_text, src, 'страница')
        if cand != current:
            raise _approval_mismatch(current, cand)
        _form_check(ctx, name, cand)
        res.done('проверка')
        res.plan(*((['запись решения'] if new_decision else []) + ['эталон', 'страница',
                                                                   'log и каталог']))
        if new_decision:
            page_sources = [str(s) for s in as_list(cur_meta.get('sources'))]
            with _dlock(ctx):
                stored = _store(ctx, _short_decision(_title(name, cur_text), stem, page_sources,
                                                     reason, cur_sha), MAX_SERVER_DECISION)
            decision_id = stored['decision_id']
            res.done('запись решения')
            res.data['decision'] = stored
            src = DECISIONS_PREFIX + decision_id + '.md'
        data = _norm_for_approve(approved_content, src, 'approved_content').encode('utf-8')
        bp = ctx.vault.resolve_in(ctx.vault.approved_copies, name)
        old_b = file_sha_or_none(bp)
        _write_baseline(bp, old_b, data)
        res.done('эталон')
        if old_b is not None:
            res.warn('ранее существовавший эталон заменён')
        receipt = write_page(ctx, res, st, name, cur_sha, data,
                             {'approval': {'op': 'approve', 'decision_id': decision_id}})
        res.done('страница')
        _finish_log(ctx, st, res, name, 'approve', decision_id, receipt, cur_sha)


def wiki_page_amend(res, ctx, page, expected_sha256, expected_baseline_sha256, approved_content,
                    reason, decision_id=None, content=None):
    if content is not None and content != approved_content:
        raise OpError('confirmation_required', 'текст правки не совпадает с approved_content')
    _sha_arg(expected_baseline_sha256, 'expected_baseline_sha256')
    check_new_text(approved_content, 'approved_content')
    reason = _reason(reason)
    if decision_id is not None:
        _check_did(decision_id)
    res.plan('проверка')
    plantuml.preflight(ctx, approved_content)
    with ctx.wiki_lock():
        plantuml.preflight(ctx, approved_content)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        name, cur_text, cur_sha = _load_page(ctx, page, expected_sha256)
        stem = name[:-3]
        cur_meta = _meta(cur_text, 'wiki/' + name)
        if cur_meta.get('status') != 'approved':
            raise OpError('invalid_argument', 'страница не утверждена; первое утверждение - '
                          'wiki_page_approve', 'wiki/' + name)
        bp = ctx.vault.resolve_in(ctx.vault.approved_copies, name)
        bsha = file_sha_or_none(bp)
        if bsha is None:
            raise OpError('protected_object', 'у утверждённой страницы нет эталона; правка '
                          'остановлена до разбора владельцем', 'wiki/' + name)
        if bsha != expected_baseline_sha256:
            raise OpError('version_conflict', 'эталон изменился; перечитайте сверку',
                          {'page': 'wiki/' + name, 'current_baseline_sha256': bsha})
        if bsha != cur_sha:
            raise OpError('protected_object', 'страница отличается от эталона; правка '
                          'остановлена до разбора владельцем', 'wiki/' + name)
        rows, _u, _a = _approved_rows(ctx)
        mism = [r['page'] for r in rows if r['page'] != 'wiki/' + name and r['state'] != 'match']
        if mism:
            raise OpError('protected_object', 'другие утверждённые страницы не совпадают с '
                          'эталонами; правка остановлена', {'pages': mism})
        new_decision = decision_id is None
        if new_decision:
            src = DECISIONS_PREFIX + PLACEHOLDER + '.md'
        else:
            _suitable_decision(ctx, decision_id, stem)
            src = DECISIONS_PREFIX + decision_id + '.md'
        if _meta(approved_content, 'approved_content').get('status') != 'approved':
            raise OpError('invalid_argument', 'approved_content должен сохранять status: approved')
        cand = _with_source(approved_content, src, 'approved_content')
        if cand == _with_source(cur_text, src, 'страница'):
            raise OpError('invalid_argument', 'новый текст совпадает с текущим после учёта '
                          'ссылки на запись решения', {'changed_lines': 0})
        _form_check(ctx, name, cand)
        diff = list(difflib.unified_diff(cur_text.split(NL), approved_content.split(NL), 'до',
                                         'после', lineterm='', n=0))
        res.data['changed_lines'] = _diff_count(diff)
        res.data['diff'] = diff[:200]
        if len(diff) > 200:
            res.data['diff_truncated'] = True
        res.done('проверка')
        res.plan(*((['запись решения'] if new_decision else []) + ['эталон', 'страница',
                                                                   'log и каталог']))
        if new_decision:
            page_sources = [str(s) for s in as_list(cur_meta.get('sources'))]
            text = _amend_decision(_title(name, cur_text), stem, page_sources, reason, cur_text,
                                   approved_content, cur_sha)
            with _dlock(ctx):
                stored = _store(ctx, text, MAX_SERVER_DECISION)
            decision_id = stored['decision_id']
            res.done('запись решения')
            res.data['decision'] = stored
            src = DECISIONS_PREFIX + decision_id + '.md'
        data = _with_source(approved_content, src, 'approved_content').encode('utf-8')
        _write_baseline(bp, bsha, data)
        res.done('эталон')
        receipt = write_page(ctx, res, st, name, cur_sha, data,
                             {'approval': {'op': 'amend', 'decision_id': decision_id}})
        res.done('страница')
        _finish_log(ctx, st, res, name, 'amend', decision_id, receipt, cur_sha)


# регистрация MCP

def register(m, ctx, tool, RO, WR):
    @tool('wiki_approval_check', 'Сверка утверждённых страниц с эталонами только чтением: '
          'для каждой approved-страницы совпадение с workspace/approved_copies, наличие записи '
          'решения в sources; также эталоны без утверждённой страницы. pages - имена страниц '
          'или не задавать (все). Ничего не меняет.', RO)
    def wiki_approval_check_tool(pages: list[str] | None = None) -> dict:
        return run_op(wiki_approval_check, ctx, pages)

    @tool('wiki_page_approve', 'Утвердить страницу вида DEF в статусе draft. approved_content - '
          'точный подтверждённый владельцем текст; он может отличаться от текущей страницы '
          'только статусом и строкой sources с записью решения (их сервер ставит сам). Без '
          'decision_id создаётся короткая запись решения; при наличии подходящей записи '
          'вторая не создаётся и нужен её decision_id. Шаги: запись решения, эталон, страница, '
          'log и каталог; двухфайловой атомарности нет, сбой виден по outcome и шагам.', WR)
    def wiki_page_approve_tool(page: str, expected_sha256: str, approved_content: str,
                               reason: str, decision_id: str | None = None) -> dict:
        return run_op(wiki_page_approve, ctx, page, expected_sha256, approved_content, reason,
                      decision_id)

    @tool('wiki_page_amend', 'Точная подтверждённая правка утверждённой страницы. Требует '
          'expected_sha256 страницы и expected_baseline_sha256 эталона; страница должна '
          'совпадать с эталоном, остальные утверждённые страницы - со своими эталонами. '
          'approved_content - полный подтверждённый новый текст со status: approved; сервер '
          'добавляет только ссылку на запись решения в sources. Без decision_id создаётся '
          'запись решения со старым и новым текстом. Шаги: решение, эталон, страница, '
          'каталог, log. Если передан content, он должен дословно совпадать с approved_content. '
          'В ответе diff подтверждённой правки. В командном ingest связанную страницу, '
          'решение и эталон сервер отправит при ingest_finish.', WR)
    def wiki_page_amend_tool(page: str, expected_sha256: str, expected_baseline_sha256: str,
                             approved_content: str, reason: str,
                             decision_id: str | None = None, content: str | None = None) -> dict:
        return run_op(wiki_page_amend, ctx, page, expected_sha256, expected_baseline_sha256,
                      approved_content, reason, decision_id, content)

    @tool('decision_read', 'Прочитать запись решения по id (DR-ГГММДД-NN[-код] или прежний номер): текст и '
          'sha256.', RO)
    def decision_read_tool(decision_id: str) -> dict:
        return run_op(decision_read, ctx, decision_id)

    @tool('decision_create', 'Создать запись решения из точного подтверждённого текста по '
          'шаблону config/templates/decision-record.md (правила — навык decision, '
          'раздел «Записи решений»). Сервер присваивает id, дату и путь. Обязательны title, '
          'kind, status (accepted или rejected), decision_maker, scope, связь (affected_pages '
          'или sources) и разделы Контекст, Решение и обоснование, Последствия.', WR)
    def decision_create_tool(content: str) -> dict:
        return run_op(decision_create, ctx, content)

    @tool('decision_supersede', 'Заменить запись решения новой: decision_id и expected_sha256 '
          'прежней записи, content - новый подтверждённый текст. У прежней записи меняются '
          'только status (superseded) и superseded_by; у новой ставится supersedes.', WR)
    def decision_supersede_tool(decision_id: str, expected_sha256: str, content: str) -> dict:
        return run_op(decision_supersede, ctx, decision_id, expected_sha256, content)
