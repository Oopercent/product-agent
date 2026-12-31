"""Публикация учтённых PDF/EPUB-пар. Регистрацию SOURCES не меняет.

Вызывающий держит conversion/wiki locks и проверяет ingest/approved.
План сохраняется до записи целей; многофайловая публикация возобновляема.
"""
from pathlib import Path
import json

from wikicore.base.errors import OpError
from wikicore.formats.ledger import parse_sources
from wikicore.base.fsutil import atomic_create,atomic_replace,canonical_json,sha256_file
from .conversion import state_dir


def publish_pair(ctx,source,relative,digest,result,previous,*,review_approved=False):
    root=ctx.vault.root
    if sha256_file(source)!=digest:
        raise OpError('version_conflict','оригинал изменился до публикации')
    work=state_dir(root,relative)/digest
    prior=(previous or {}).get('outputs',[])
    if previous and previous.get('original_sha256')==digest and previous.get('status')=='completed':
        return {'outputs':prior,'unchanged':True}
    if previous and previous.get('original_sha256')!=digest:
        from datetime import datetime
        stamp=datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        backup_receipt=work/'backups.json'
        if not backup_receipt.exists():
            saved=[]
            for old in prior:
                p=ctx.vault.resolve_vault_rel(old,[ctx.vault.raw],must_exist=True)
                backup=root/'workspace/conversion/backups'/(p.stem+'-'+stamp+'.md')
                atomic_create(backup,p.read_bytes())
                saved.append({'source':old,'backup':str(backup),'sha256':sha256_file(backup)})
            atomic_create(backup_receipt,canonical_json(saved).encode())
    sources=[]
    if source.suffix.lower()=='.pdf':
        sources=[(Path(result['markdown']),source.with_name(source.name+'.md'))]
    elif source.suffix.lower()=='.epub':
        book=Path(result.get('book_dir',work/'book'))
        if not book.is_dir():
            raise OpError('operation_incomplete','папка EPUB не подготовлена')
        target=source.with_suffix('')
        for src in sorted(book.rglob('*')):
            if src.is_file():
                if src.is_symlink():
                    raise OpError('path_forbidden','ссылка внутри результата EPUB')
                sources.append((src,target/src.relative_to(book)))
    else:
        raise OpError('unsupported_format','пара только PDF/EPUB')
    if not sources:
        raise OpError('operation_incomplete','нет файлов пары')
    plan_path=work/'publication-plan.json'
    receipt_path=work/'publication-receipts.json'
    if plan_path.exists():
        plan=json.loads(plan_path.read_text(encoding='utf-8'))
        if plan['original_sha256']!=digest:
            raise OpError('version_conflict','план публикации другой версии')
    else:
        files=[]
        registered,_=parse_sources(ctx.sources_path)
        output_names=[ctx.vault.rel(dst) for src,dst in sources if dst.suffix.lower()=='.md']
        if not review_approved and set(prior)!=set(output_names) and any(p in registered for p in prior):
            raise OpError('confirmation_required','состав зарегистрированных глав изменился',
                          {'previous':prior,'next':output_names})
        prior_files=(previous or {}).get('published_files',{})
        for src,dst in sources:
            rel=ctx.vault.rel(dst)
            # Проверка пути и всех существующих компонентов штатным resolver.
            ctx.vault.resolve_vault_rel(rel,[ctx.vault.raw],must_exist=False)
            if not src.resolve().is_relative_to(work.resolve()):
                raise OpError('path_forbidden','результат вне папки конвертации')
            if dst.exists() and rel not in prior_files:
                raise OpError('already_exists','цель не принадлежит учтённой паре',rel)
            files.append({'source':str(src.relative_to(work)),'target':rel,
                          'sha256':sha256_file(src),'before':sha256_file(dst) if dst.exists() else None})
        plan={'original_sha256':digest,'files':files}
        atomic_create(plan_path,canonical_json(plan).encode())
    receipts=json.loads(receipt_path.read_text(encoding='utf-8')) if receipt_path.exists() else {}
    for item in plan['files']:
        src = work / item['source'].replace('\\', '/')
        if not src.resolve().is_relative_to(work.resolve()) or not src.is_file():
            raise OpError('operation_incomplete', 'План публикации ссылается на прежнюю папку. '
                          'Завершите convert на исходном компьютере и перенесите готовую пару.')
        dst=ctx.vault.resolve_vault_rel(item['target'],[ctx.vault.raw],must_exist=False)
        if sha256_file(src)!=item['sha256'] or sha256_file(source)!=digest:
            raise OpError('version_conflict','входы публикации изменились')
        current=sha256_file(dst) if dst.exists() else None
        if item['target'] in receipts:
            if current!=item['sha256']:
                raise OpError('version_conflict','опубликованная цель изменена',item['target'])
            continue
        if current==item['sha256']:
            pass  # восстановление после записи до квитанции
        elif current!=item['before']:
            raise OpError('version_conflict','цель изменена после подготовки плана',item['target'])
        elif item['before'] is None:
            atomic_create(dst,src.read_bytes())
        else:
            if previous and previous.get('original_sha256')!=digest and dst.suffix.lower()=='.md':
                from datetime import datetime
                backup_dir=root/'workspace/conversion/backups'
                backup=backup_dir/(dst.stem+'-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.md')
                atomic_create(backup,dst.read_bytes())
            atomic_replace(dst,src.read_bytes())
        if sha256_file(dst)!=item['sha256']:
            raise OpError('operation_incomplete','цель не совпала после записи')
        receipts[item['target']]=item['sha256']
        atomic_replace(receipt_path,canonical_json(receipts).encode())
    return {'outputs':[i['target'] for i in plan['files'] if i['target'].endswith('.md')],
            'published_files':receipts,'complete':True,'ingest_pending':True}
