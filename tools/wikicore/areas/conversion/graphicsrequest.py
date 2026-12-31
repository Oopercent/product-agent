"""Один диагностируемый запрос: не повторяет автоматически; отдельный тестовый scope."""
import base64
import json
import os
import time
from pathlib import Path

from wikicore.base.fsutil import atomic_create, canonical_json, file_lock, lock_path_for, sha256_bytes
from wikicore.formats.graphicsenrichment import PROMPT,parse_enrichments,check_enrichment,FIELDS
from wikicore.formats.graphicsdiagnostics import safe_error,repetition_score
from wikicore.external.modelhttp import chat_endpoint,not_sent_errors,post_chat
from wikicore.base.conversionconfig import CODEX_BATCH_TIMEOUT
from .graphicsprovider import (CODEX_PROTOCOL, build_messages, codex_service, graphics_profile,
                               output_schema)

DIAG_KEYS = ("stage", "error_type", "thread_id", "tool_mode", "exit_code", "duration_seconds", "events",
             "item_types", "unexpected_items", "warning_texts", "last_message_file",
             "content_chars", "text_source", "error_events", "error_event_kind")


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
        return request_batch_codex(scope,items,model,options,runner=runner,finder=finder)
    base = options.get('base_url')
    if base is None:
        from wikicore.base.config import config_path, load_yaml, model_url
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
        from wikicore.formats.graphicsenrichment import language_of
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


def request_batch_codex(scope, items, model, options, *, runner=None, finder=None):
    """Одна пачка через codex exec. Запись попытки — как у HTTP: intent.json до возможной
    отправки, result.json после; готовый результат переиспользуется, намерение без
    результата — unknown без повтора."""
    from wikicore.external import modelcodex as MC
    messages = build_messages(items)
    prepared = MC.prepare(messages, graphics_profile())
    identity = prepared.identity()
    from .graphicsattempts import current_request
    with file_lock(lock_path_for(Path(scope), "request")):
        folder = current_request(scope, options)
        result_file, intent = folder / "result.json", folder / "intent.json"
        if result_file.exists():
            value = json.loads(result_file.read_text(encoding="utf-8"))
            value["reused"] = True
            return value
        if intent.exists():
            return {"status": "unknown", "reason": "прежняя отправка без результата; повтор запрещён"}
        timeout = options.get("timeout_seconds", CODEX_BATCH_TIMEOUT)
        svc = codex_service(options, timeout)
        cs = svc.provider.codex
        if model != cs.model:
            raise ValueError("модель пачки не совпадает с моделью провайдера codex_cli")
        exe = (finder or MC.find_codex)(cs)
        if not exe:
            return {"status": "disabled", "reason": "Codex CLI не найден", "sent": False}
        if not (Path(cs.codex_home) / "auth.json").is_file():
            return {"status": "disabled", "reason": "нет входа Codex в отдельной папке настроек",
                    "sent": False}
        images = [item["data"] for item in items]
        if any(MC.image_suffix(b) is None for b in images):
            return {"status": "not_processed", "reason": "формат изображения не распознан",
                    "sent": False, "usage": None}
        request_bytes = (len(prepared.instruction.encode()) + len(prepared.package.encode())
                         + sum(map(len, images)))
        limit = options.get("max_request_bytes", 8 * 1024 * 1024)
        if request_bytes > limit:
            return {"status": "request_too_large", "request_bytes": request_bytes,
                    "limit_bytes": limit, "image_count": len(items), "sent": False}
        size = MC.estimate(svc, messages)
        if size["over_limit"]:
            return {"status": "request_too_large", "reason": size["over_limit"],
                    "request_bytes": request_bytes, "image_count": len(items), "sent": False}
        diag = {**identity, "provider_protocol": CODEX_PROTOCOL, "request_bytes": request_bytes,
                "image_count": len(items), "http_status": None, "response_seconds": None,
                "error_body": None, "reasoning_effort": cs.reasoning_effort,
                "timeout_seconds": timeout}
        folder.mkdir(parents=True, exist_ok=True)
        atomic_create(intent, canonical_json({"model": model,
                                              "prompt_sha256": sha256_bytes(PROMPT.encode()),
                                              **diag}).encode())
        begin = time.perf_counter()
        try:
            reply = MC.chat(svc, messages, output_schema=output_schema([i["id"] for i in items]),
                            profile=graphics_profile(), images=images, runner=runner,
                            finder=lambda _cs: exe)
        except Exception as exc:  # сбой адаптера после записи намерения: исход неизвестен
            diag["response_seconds"] = time.perf_counter() - begin
            diag["error_text"] = safe_error(type(exc).__name__ + ": " + str(exc))
            result = {"status": "unknown", "reason": type(exc).__name__, "diagnostics": diag,
                      "usage": None}
            atomic_create(result_file, canonical_json(result).encode())
            return result
        diag["response_seconds"] = time.perf_counter() - begin
        diag["codex"] = {k: reply.diagnostics[k] for k in DIAG_KEYS if k in reply.diagnostics}
        if reply.status in ("not_sent", "error"):
            diag["error_text"] = safe_error(reply.detail or reply.status)
            result = {"status": "not_processed", "reason": reply.detail, "diagnostics": diag,
                      "usage": None, "sent": reply.status != "not_sent"}
        elif reply.status != "received":
            diag["error_text"] = safe_error(reply.detail or reply.status)
            result = {"status": "unknown", "reason": reply.detail, "diagnostics": diag,
                      "usage": None}
        elif reply.text is None:
            result = {"status": "parse_error", "processing_outcome": "processed_not_accepted",
                      "reason": safe_error(reply.detail or "нет ответа модели", 2000),
                      "diagnostics": diag, "raw_response": "", "raw_response_truncated": False,
                      "usage": None}
        else:
            try:
                entries, checks = check_batch(reply.text, items, options)
                result = {"status": "completed", "model": model, "usage": None,
                          "checks": checks, "descriptions": entries, "diagnostics": diag}
            except (ValueError, KeyError, TypeError, IndexError) as exc:
                result = {"status": "parse_error", "processing_outcome": "processed_not_accepted",
                          "reason": safe_error(type(exc).__name__ + ": " + str(exc), 2000),
                          "diagnostics": diag, "raw_response": safe_error(reply.text, 16384),
                          "raw_response_truncated": len(reply.text) > 16384, "usage": None}
        result["usage"] = reply.usage or None
        atomic_create(result_file, canonical_json(result).encode())
        return result
