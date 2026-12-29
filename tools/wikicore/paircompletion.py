"""Дополнение только отсутствующих модельных блоков текущей пары, без worker текста."""
import json
from pathlib import Path
from .fsutil import sha256_bytes,canonical_json,atomic_create,atomic_replace,sha256_file
from .graphicsattempts import choose_attempt,retry_info,send_batch
from .graphicsblocks import BLOCK,make_block
from .graphicsenrichment import PROMPT_VERSION,check_enrichment
from .graphicsrequest import request_batch
from .graphicsprovider import sum_usage,valid_path,batch_timeout,graphics_enabled,graphics_model,is_codex
from .errors import OpError


def complete_pair(ctx,state,work,settings,mode,allow_large=False,deadline=None,*,manual_retry=False,retry_failed=False,post=None,page_range=None):
    options=settings.get('graphics',{})
    model=graphics_model(options)
    asset_path=work/'assets-cache.json'
    portable = state.get('portable', False)
    if portable:
        assets = None
    elif asset_path.exists():
        assets=json.loads(asset_path.read_text(encoding='utf-8'))['result']['assets']
    elif (work/'assets-response.json').exists():
        assets=json.loads((work/'assets-response.json').read_text(encoding='utf-8'))['assets']
    else:
        return {'status':'completed','graphics_status':'not_processed','reason':'сохранённых рендеров нет; текст не пересчитан'}
    stale = assets and any(Path(a['image']).parent not in (work, work/'graphics-assets')
                           or Path(a['image']).is_symlink()
                           or not Path(a['image']).is_file()
                           or sha256_file(Path(a['image'])) != a['image_sha256']
                           for a in assets)
    if portable or stale:
        from .conversiongraphics import prepare_assets
        source = ctx.vault.resolve_vault_rel(state['original_path'], [ctx.vault.raw], must_exist=True)
        published = [ctx.vault.resolve_vault_rel(p, [ctx.vault.raw], must_exist=True)
                     for p in state['outputs']]
        if source.suffix.lower() == '.epub':
            index = source.with_suffix('') / (source.stem + '.md')
            published.sort(key=lambda p: (p != index, p.name))
        work.mkdir(parents=True, exist_ok=True)
        try:
            result = prepare_assets(source, work, settings, mode, page_range, deadline, published)
        except (ValueError, OSError) as exc:
            raise OpError('operation_incomplete', 'Не удалось подготовить картинки. Проверьте разделы '
                          'страниц или ссылки EPUB и повторите convert: ' + str(exc)) from exc
        if result['status'] != 'completed':
            return result
        assets = result['assets']
    if len(assets)>settings.get('max_graphics_per_file',400) and not allow_large:
        return {'status':'needs_confirmation','selected_images':len(assets)}
    files={}
    for rel in state['outputs']:
        p=ctx.vault.resolve_vault_rel(rel,[ctx.vault.raw],must_exist=True)
        text=p.read_bytes().decode('utf-8')
        files[rel]={'path':p,'text':text,'before':sha256_file(p),'ids':{json.loads(m.group(1))['id'] for m in BLOCK.finditer(text.replace('\r\n', '\n'))}}
    missing=[]
    for a in assets:
        if page_range and not page_range[0] <= a.get('page', a.get('chapter', 0)) <= page_range[1]:
            continue
        if a['id'] not in set().union(*(f['ids'] for f in files.values())):
            missing.append(a)
    cache=ctx.vault.root/'workspace/conversion/enrichment-cache';blocks={};usage=[];failed=[];needed=[]
    size=options.get('batch_size',3)
    for offset in range(0,len(missing),size):
        import time
        if deadline and not is_codex(options) and deadline-time.monotonic()<30:
            return {'status':'continue','selected_images':len(assets),'missing_images':len(missing)-offset}
        group=missing[offset:offset+size];needed=[];ready={}
        for a in group:
            k=sha256_bytes(canonical_json([a.get('original_image_sha256',a['image_sha256']),model,PROMPT_VERSION]).encode())
            valid=valid_path(cache,k,options)
            if valid.exists():
                ready[a['id']]=check_enrichment({**json.loads(valid.read_text(encoding='utf-8'))['description'],'id':a['id']},a['text'])
                from .graphicsdiagnostics import repetition_score
                entry=ready[a['id']]['description']
                score=repetition_score(' '.join(s for f in ('topic','structure','pattern') for s in entry[f]),a['text'],options.get('repetition_ngram',3))
                ready[a['id']]['insertable']=ready[a['id']]['insertable'] and score<options.get('repetition_threshold',0.65)
            else:
                needed.append((a,k))
        if needed and graphics_enabled(options,post):
            request_options=options
            if is_codex(options):
                # Пачка Codex начинается, только если её тайм-аут умещается в срок вызова.
                timeout=batch_timeout(options,deadline)
                if timeout is None:
                    return {'status':'continue','selected_images':len(assets),'missing_images':len(missing)-offset}
                request_options={**options,'timeout_seconds':timeout}
            key=sha256_bytes(canonical_json([k for a,k in needed]).encode())
            # Прежняя раскладка: первая попытка лежит прямо в missing-attempts/<key>,
            # ручной повтор — в подпапке manual-1; прежние записи не удаляются.
            base=cache/'missing-attempts'/key
            attempt=choose_attempt(base,base,options=options,manual_retry=manual_retry,retry_failed=retry_failed,
                                   max_manual=options.get('max_manual_retries',1))
            items=[{'id':a['id'],'text':a['text'],'data':Path(a['image']).read_bytes()} for a,k in needed]
            result=send_batch(request_batch,cache,attempt,needed,items,model,options=request_options,
                              post=post,manual_retry=manual_retry)
            if result['status']!='completed':
                return {'status':result['status'],'error':result,'selected_images':len(assets),
                        **retry_info(attempt,options),'record':str(attempt/'result.json')}
            for (a,k),c in zip(needed,result['checks']):
                ready[a['id']]=c
                # Общий кэш описаний, как в finalize_graphics: готовое не запрашивается
                # повторно при другом составе пачки.
                valid=valid_path(cache,k,options)
                if not valid.exists():
                    atomic_create(valid,canonical_json({'description':c['description'],'model':model,'prompt_version':PROMPT_VERSION}).encode())
            if not result.get('reused'): usage.append(result.get('usage') or {})
        for a in group:
            if a['id'] in ready:
                b=make_block(a['id'],ready[a['id']],model,values_absent=a.get('values_absent',False))
                if b: blocks[a['id']]=b
    for rel,f in files.items():
        updated=f['text']
        for a in missing:
            block=blocks.get(a['id'],'')
            if not block: continue
            if 'page' in a and len(files)==1:
                marker=f"## Страница {a['page']}\n";start=updated.find(marker)
                if start < 0:
                    marker = marker.replace('\n', '\r\n')
                    start = updated.find(marker)
                if start<0: raise OpError('operation_incomplete','не найден раздел страницы',a['id'])
                end = updated.find('\n## Страница ', start + len(marker) - 1)
                if end < 0:
                    end = len(updated)
                elif updated[end-1] == '\r':
                    end -= 1
                updated=updated[:end]+'\n'+block+updated[end:]
            elif 'file' in a and Path(a['file']).name==f['path'].name:
                if updated.count(a['reference'])!=1: raise OpError('operation_incomplete','неоднозначная ссылка картинки',a['id'])
                updated=updated.replace(a['reference'],a['reference']+'\n\n'+block,1)
        if updated!=f['text']:
            if sha256_file(f['path'])!=f['before']: raise OpError('version_conflict','md изменился')
            if not portable and not stale and '\r' not in updated:
                from .graphicssummary import update_graphics_summary
                updated=update_graphics_summary(updated)
            atomic_replace(f['path'],updated.encode())
    return {'status':'completed','selected_images':len(assets),'added_descriptions':len(blocks),
            'graphics_status':'not_processed' if needed and not graphics_enabled(options) else 'completed',
            'usage':sum_usage(usage)}
