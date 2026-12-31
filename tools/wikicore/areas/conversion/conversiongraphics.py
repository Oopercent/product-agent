"""Просмотр внутри convert: кэш/попытки/маркированные вставки, без новых MCP инструментов."""
import json
import subprocess
import time
from pathlib import Path
from wikicore.base.fsutil import atomic_create,atomic_replace,canonical_json,sha256_bytes
from wikicore.formats.graphicsenrichment import PROMPT_VERSION
from .graphicsblocks import make_block
from .graphicsrequest import request_batch
from .graphicsattempts import choose_attempt,is_manual,processed_not_accepted,retry_info,send_batch
from .graphicsprovider import sum_usage,valid_path,asset_options,batch_timeout,graphics_enabled,graphics_model
from .conversion import WORKERS_DIR, worker_env


def prepare_assets(source,work,settings,mode,page_range,deadline,published=None):
    options=settings.get('graphics',{})
    inp=work/'assets-request.json';out=work/'assets-response.json'
    # Настройки поставщика (codex_cli) не нужны подготовке рендеров и не меняют ключ её кэша.
    req={'source':str(source),'work_dir':str(work),'mode':mode,'page_range':page_range,'graphics':asset_options(options)}
    if published:
        req['published'] = [str(p) for p in published]
        req['hashes'] = [sha256_bytes(p.read_bytes()) for p in published]
    atomic_replace(inp,canonical_json(req).encode())
    worker=WORKERS_DIR/'graphics_assets_worker.py'
    if deadline is not None and deadline-time.monotonic()<15:
        return {'status':'continue','phase':'assets','selected_images':None}
    # Проверяемый манифест переиспользуем только при совпадении settings/range
    # и хешей источника и каждого рендера.
    from wikicore.base.fsutil import sha256_file
    manifest_key=sha256_bytes(canonical_json([req,sha256_file(source)]).encode())
    manifest=work/'assets-cache.json'
    saved=json.loads(manifest.read_text(encoding='utf-8')) if manifest.exists() else None
    reusable=saved and saved.get('key')==manifest_key and all(
        Path(a['image']).parent == work/'graphics-assets'
        and Path(a['image']).is_file() and not Path(a['image']).is_symlink()
        and sha256_file(Path(a['image']))==a['image_sha256']
        for a in saved['result'].get('assets',[]))
    if reusable:
        assets_result=saved['result']
    else:
        timeout=300 if deadline is None else max(1,min(300,deadline-time.monotonic()-5))
        try:
            process=subprocess.run([settings['python'],str(worker),str(inp),str(out)],capture_output=True,timeout=timeout,env=worker_env())
        except subprocess.TimeoutExpired:
            return {'status':'continue','phase':'assets','selected_images':None}
        assets_result=json.loads(out.read_text(encoding='utf-8'))
        if process.returncode or assets_result['status']!='completed':
            raise ValueError('подготовка графики: '+assets_result.get('reason','worker failed'))
        atomic_replace(manifest,canonical_json({'key':manifest_key,'result':assets_result}).encode())
    if assets_result['status']!='completed':
        raise ValueError('подготовка графики: '+assets_result.get('reason','worker failed'))
    return assets_result


def finalize_graphics(ctx,source,work,settings,mode,page_range=None,*,manual_retry=False,post=None,deadline=None,retry_failed=False,allow_large=False):
    options=settings.get('graphics',{})
    model=graphics_model(options)
    assets_result=prepare_assets(source,work,settings,mode,page_range,deadline)
    if assets_result['status'] != 'completed':
        return assets_result
    assets=assets_result['assets']
    if len(assets)>settings.get('max_graphics_per_file',400) and not allow_large:
        return {'status':'needs_confirmation','selected_images':len(assets),'limit':settings.get('max_graphics_per_file',400)}
    # Число выбрано до отправки; сообщается серверной progress-нотификацией вызывающего слоя.
    results=[];usages=[];failed_groups=[];cache=ctx.vault.root/'workspace/conversion/enrichment-cache'
    if not graphics_enabled(options,post):
        return {'status':'disabled','selected_images':len(assets),'reason':'нет переменной окружения ключа','assets':assets}
    size=options.get('batch_size',3)
    for offset in range(0,len(assets),size):
        group=assets[offset:offset+size]
        needed=[];ready={}
        for asset in group:
            key=sha256_bytes(canonical_json([asset.get('original_image_sha256',asset['image_sha256']),model,PROMPT_VERSION]).encode())
            valid=valid_path(cache,key,options)
            if valid.exists():
                entry=json.loads(valid.read_text(encoding='utf-8'))['description']
                from wikicore.formats.graphicsenrichment import check_enrichment
                checked=check_enrichment({**entry,'id':asset['id']},asset['text'])
                from wikicore.formats.graphicsdiagnostics import repetition_score
                checked['source_text_duplicate']=repetition_score(' '.join(s for f in ('topic','structure','pattern') for s in checked['description'][f]),asset['text'])>=options.get('repetition_threshold',0.65)
                checked['insertable']=checked['insertable'] and not checked['source_text_duplicate']
                ready[asset['id']]={'id':asset['id'],**checked}
            else:
                needed.append((asset,key))
        if needed:
            # HTTP: продолжение при остатке меньше 30 с, тайм-аут до 180 с.
            # codex_cli: пачка начинается, только если тайм-аут пачки целиком умещается в срок.
            timeout=batch_timeout(options,deadline)
            if timeout is None:
                return {'status':'continue','phase':'graphics','selected_images':len(assets),
                        'completed_images':len(results),'checks':results,'failed_groups':failed_groups,'usage':sum_usage(usages),'model':model}
            batch_key=sha256_bytes(canonical_json([k for a,k in needed]).encode())
            base=cache/'attempts'/batch_key
            attempt=choose_attempt(base/'initial',base,options=options,manual_retry=manual_retry,retry_failed=retry_failed,
                                   max_manual=options.get('max_manual_retries',1))
            items=[{'id':a['id'],'text':a['text'],'data':Path(a['image']).read_bytes()} for a,k in needed]
            request_options=dict(options)
            if deadline is not None:
                request_options['timeout_seconds']=timeout
            result=send_batch(request_batch,cache,attempt,needed,items,model,options=request_options,
                              post=post,manual_retry=manual_retry)
            if result.get('usage') and not result.get('reused'):
                usages.append(result['usage'])
            if processed_not_accepted(result):
                failed_groups.append({'ids':[a['id'] for a,k in needed],
                    'pages':[a.get('page',a.get('chapter')) for a,k in needed],
                    'status':'processed_not_accepted','reason':result.get('reason'),
                    'record':str(attempt/'result.json'),'manual_retry_used':is_manual(attempt)})
                continue
            if result['status']!='completed':
                return {'status':result['status'],'selected_images':len(assets),'checks':results,
                        'failed_groups':failed_groups,'error':result,'usage':sum_usage(usages),'model':model,
                        **retry_info(attempt,options),'record':str(attempt/'result.json')}
            for (asset,key),checked in zip(needed,result['checks']):
                ready[asset['id']]=checked
                valid=valid_path(cache,key,options)
                if not valid.exists():
                    atomic_create(valid,canonical_json({'description':checked['description'],'model':model,'prompt_version':PROMPT_VERSION}).encode())
        results.extend(ready[a['id']] for a in group)
    if failed_groups:
        summary={'status':'completed_with_failures','selected_images':len(assets),
                 'completed_images':len(results),'checks':results,'failed_groups':failed_groups,
                 'model':model,'usage':sum_usage(usages)}
        atomic_replace(work/'graphics-summary.json',canonical_json(summary).encode())
        return summary
    checked_by={c['id']:c for c in results}
    summary={'status':'completed','selected_images':len(assets),'checks':results,'model':model,
             'prompt_version':PROMPT_VERSION,'usage':sum_usage(usages)}
    # Сохраняем готовые описания отдельно: публикация далее берёт финальную копию.
    if source.suffix.lower()=='.pdf':
        original=(work/'converted.md').read_text(encoding='utf-8')
        for asset in reversed(assets):
            block=make_block(asset['id'],checked_by[asset['id']],model,values_absent=asset['values_absent'])
            marker=f"## Страница {asset['page']}\n"
            start=original.find(marker)
            if start<0:
                raise ValueError('не найден маркер PDF страницы')
            next_page=original.find('\n## Страница ',start+len(marker))
            end=len(original) if next_page<0 else next_page
            original=original[:end]+'\n'+block+original[end:]
        text=add_summary(original,model)
        target=work/'enriched.md';atomic_replace(target,text.encode())
        summary['markdown']=str(target)
    else:
        for path in {a['file'] for a in assets}:
            original=Path(path).read_text(encoding='utf-8')
            for asset in [a for a in assets if a['file']==path]:
                block=make_block(asset['id'],checked_by[asset['id']],model,values_absent=asset['values_absent'])
                original=original.replace(asset['reference'],asset['reference']+'\n\n'+block,1)
            # Не изменяем worker receipt-файлы: enriched книга отдельно.
            dest=work/'enriched-book'/Path(path).relative_to(work/'book')
            atomic_replace(dest,add_summary(original,model).encode())
        import shutil
        for src in (work/'book').rglob('*'):
            if src.is_file():
                dst=work/'enriched-book'/src.relative_to(work/'book')
                if not dst.exists():
                    atomic_create(dst,src.read_bytes())
        summary['book_dir']=str(work/'enriched-book')
    atomic_replace(work/'graphics-summary.json',canonical_json(summary).encode())
    return summary


def add_summary(text,model):
    if text.startswith('---\n'):
        return text.replace('---\n','---\ngraphics_model: '+json.dumps(model)+'\ngraphics_prompt_version: '+str(PROMPT_VERSION)+'\n',1)
    return text
