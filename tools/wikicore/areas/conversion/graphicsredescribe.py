"""Переописание: только имеющиеся блоки текущих md, никакого пересчёта текста."""
import json
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_replace,canonical_json,sha256_bytes,sha256_file
from .graphicsblocks import BLOCK,edited_blocks,make_block,replace_blocks
from wikicore.formats.graphicsenrichment import PROMPT_VERSION
from .graphicsrequest import request_batch
from .graphicsprovider import graphics_model,sum_usage


def redescribe(ctx,relative,state,work,settings,page_range=None,confirmed_blocks=()):
    options=settings.get('graphics',{})
    model=graphics_model(options)
    files=[];items=[];assets_file=work/'assets-response.json'
    if not assets_file.is_file():
        raise OpError('operation_incomplete','первичные рендеры не сохранены; пересчёт текста не разрешён')
    saved=json.loads(assets_file.read_text(encoding='utf-8'))['assets']
    assets={a['id']:a for a in saved}
    start,end=page_range or (1,1000000)
    for rel in state['outputs']:
        path=ctx.vault.resolve_vault_rel(rel,[ctx.vault.raw],must_exist=True)
        text=path.read_text(encoding='utf-8')
        selected=[]
        for match in BLOCK.finditer(text):
            identity=json.loads(match.group(1))['id']
            asset=assets.get(identity)
            if not asset:
                raise OpError('operation_incomplete','не найдены рендер/контекст блока',identity)
            number=asset.get('page',asset.get('chapter',0))
            if start<=number<=end:
                selected.append(identity)
        if not selected:
            continue
        edited=set(edited_blocks(text)).intersection(selected)
        unconfirmed=[f'{rel}#{i}' for i in edited if f'{rel}#{i}' not in confirmed_blocks]
        if unconfirmed:
            raise OpError('confirmation_required','ручные правки внутри описаний; требуется подтверждение списка',unconfirmed)
        files.append({'path':path,'relative':rel,'text':text,'sha256':sha256_file(path),'ids':selected})
        for identity in selected:
            asset=assets[identity]
            if not Path(asset['image']).is_file():
                raise OpError('operation_incomplete', 'Изображение осталось на другом компьютере. '
                              'Запустите convert для дополнения пары и повторите переописание.')
            items.append({'id':f'{rel}#{identity}','block_id':identity,'asset':asset,
                          'data':Path(asset['image']).read_bytes(),'text':asset['text']})
    output={'status':'completed','selected_images':len(items),'model':model,'checks':[],'files':[]}
    # Идентичность операции включает текущие md, модель и версию промпта.
    operation=sha256_bytes(canonical_json([[(f['relative'],f['sha256']) for f in files],model,PROMPT_VERSION]).encode())
    replacements={};usages=[]
    for offset in range(0,len(items),3):
        group=items[offset:offset+3]
        result=request_batch(work/'redescribe'/operation/str(offset//3),group,model,options=options)
        if result['status']!='completed':
            return {'status':result['status'],'selected_images':len(items),'error':result,'model':model}
        if result.get('usage') and not result.get('reused'):
            usages.append(result['usage'])
        for item,check in zip(group,result['checks']):
            replacements[item['id']]=make_block(item['block_id'],check,model,
                                                values_absent=item['asset']['values_absent'])
            output['checks'].append(check)
    # Проверить все текущие файлы до первой записи. Повторная смена ручного текста — конфликт.
    for f in files:
        if sha256_file(f['path'])!=f['sha256']:
            raise OpError('version_conflict','файл изменён во время переописания',f['relative'])
    for f in files:
        replace={i:replacements[f['relative']+'#'+i] for i in f['ids']}
        confirmed=[i for i in f['ids'] if f['relative']+'#'+i in confirmed_blocks]
        updated=replace_blocks(f['text'],replace,confirmed_ids=confirmed)
        from .graphicssummary import update_graphics_summary
        updated=update_graphics_summary(updated)
        atomic_replace(f['path'],updated.encode())
        output['files'].append({'path':f['relative'],'sha256':sha256_file(f['path'])})
    output['usage']=sum_usage(usages)
    return output
