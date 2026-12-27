"""Один диагностируемый запрос: не повторяет автоматически; отдельный тестовый scope."""
import base64
import json
import os
import time
from pathlib import Path

from .fsutil import atomic_create,canonical_json,file_lock,lock_path_for
from .graphicsenrichment import PROMPT,parse_enrichments,check_enrichment,FIELDS
from .graphicsdiagnostics import safe_error,repetition_score
from .modelhttp import chat_endpoint,not_sent_errors,post_chat


def check_batch(raw,items,options):
    """Разбор и проверка ответа модели на пачку (общая для HTTP и codex_cli).
    Исключения ValueError/KeyError/TypeError/IndexError — ответ не принят."""
    entries=parse_enrichments(raw,[i['id'] for i in items])
    checks=[]
    for item,entry in zip(items,entries):
        checked=check_enrichment(entry,item['text'])
        description=' '.join(line for field in FIELDS for line in checked['description'][field])
        score=repetition_score(description,item['text'],options.get('repetition_ngram',3))
        duplicate=score>=options.get('repetition_threshold',0.65)
        checked.update(id=item['id'],repetition_score=score,source_text_duplicate=duplicate)
        checked['insertable']=checked['insertable'] and not duplicate
        checks.append(checked)
    return entries,checks


def request_batch(scope,items,model,*,options=None,post=None,runner=None,finder=None):
    options=options or {}
    if not 1 <= len(items) <= 3:
        raise ValueError('пачка графики: 1–3 изображения')
    if options.get('provider_protocol')=='codex_cli':
        from .graphicsprovider import request_batch_codex
        return request_batch_codex(scope,items,model,options,runner=runner,finder=finder)
    base = options.get('base_url')
    if base is None:
        from .config import config_path, load_yaml, model_url
        base = model_url(load_yaml(config_path()))
    if not base.startswith('https://'):
        raise ValueError('base_url требует HTTPS')
    endpoint=chat_endpoint(base)
    folder=Path(scope)
    with file_lock(lock_path_for(folder,'request')):
        result_file=folder/'result.json';intent=folder/'intent.json'
        if result_file.exists():
            value=json.loads(result_file.read_text(encoding='utf-8'));value['reused']=True;return value
        if intent.exists():
            return {'status':'unknown','reason':'прежняя отправка без результата; повтор запрещён'}
        key_env=options.get('api_key_env','ROUTERAI_API_KEY')
        key=os.environ.get(key_env)
        if not key and post is None:
            return {'status':'disabled','reason':'нет ROUTERAI_API_KEY'}
        from .graphicsenrichment import language_of
        content=[{'type':'text','text':PROMPT}]
        for item in items:
            content.extend([{'type':'text','text':'id='+item['id']+'\nlanguage='+language_of(item['text'])+'\nconverter_text:\n'+item['text']},
                            {'type':'image_url','image_url':{'url':'data:image/png;base64,'+base64.b64encode(item['data']).decode()}}])
        body={'model':model,'max_tokens':8000,'messages':[{'role':'user','content':content}]}
        wire=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode('utf-8')
        limit=options.get('max_request_bytes',8*1024*1024)
        if len(wire)>limit:
            return {'status':'request_too_large','request_bytes':len(wire),'limit_bytes':limit,
                    'image_count':len(items),'sent':False}
        diag={'request_bytes':len(wire),'image_count':len(items),'http_status':None,
              'response_seconds':None,'error_body':None}
        from .fsutil import sha256_bytes
        atomic_create(intent,canonical_json({'model':model,'prompt_sha256':sha256_bytes(PROMPT.encode()),**diag}).encode())
        begin=time.perf_counter()
        try:
            response=post_chat(endpoint,key or 'stub',wire=wire,post=post,
                               timeout=options.get('timeout_seconds',180),follow_redirects=False)
        except Exception as exc:
            diag['response_seconds']=time.perf_counter()-begin
            # Текст системной ошибки (например, WinError 10054 — соединение закрыто
            # удалённой стороной) различает обрыв шлюзом, TLS и локальную сеть.
            text=str(exc)
            cause=exc.__cause__ or exc.__context__
            if cause is not None and str(cause) and str(cause) not in text:
                text=(text+' | '+type(cause).__name__+': '+str(cause)).strip(' |')
            if key:
                text=text.replace(key,'[REDACTED]')
            diag['error_text']=safe_error(text)
            # Connect/Pool timeout means no request was transmitted. Read/write
            # timeout remains unknown: provider may have received/processed it.
            not_sent=isinstance(exc,not_sent_errors(pool_timeout=True,connect_error=False))
            result={'status':'not_processed' if not_sent else 'unknown',
                    'reason':type(exc).__name__,'diagnostics':diag,'usage':None}
        else:
            diag['response_seconds']=time.perf_counter()-begin
            diag['http_status']=response.status_code
            if not 200<=response.status_code<300:
                diag['error_body']=safe_error(getattr(response,'text',''))
                result={'status':'not_processed','reason':'HTTP rejection without descriptions',
                        'diagnostics':diag,'usage':None}
            else:
                raw=None
                try:
                    payload=response.json();choice=payload['choices'][0]
                    usage={k:v for k,v in (payload.get('usage') or {}).items() if k in
                           ('prompt_tokens','completion_tokens','total_tokens') and type(v)is int}
                    raw=choice['message']['content']
                    if choice.get('finish_reason')!='stop':
                        raise ValueError('finish_reason is not stop')
                    entries,checks=check_batch(raw,items,options)
                    result={'status':'completed','model':model,'usage':usage,'checks':checks,
                            'descriptions':entries,'diagnostics':diag}
                except (ValueError,KeyError,TypeError,IndexError) as exc:
                    error_text=type(exc).__name__+': '+str(exc)
                    raw_text=raw if isinstance(raw,str) else getattr(response,'text','')
                    if key:
                        error_text=error_text.replace(key,'[REDACTED]')
                        raw_text=raw_text.replace(key,'[REDACTED]')
                    result={'status':'parse_error','processing_outcome':'processed_not_accepted',
                            'reason':safe_error(error_text,2000),'diagnostics':diag,
                            'raw_response':safe_error(raw_text,16384),
                            'raw_response_truncated':len(raw_text)>16384,
                            'usage':locals().get('usage')}
        atomic_create(result_file,canonical_json(result).encode())
        return result
