"""Компактная оболочка рабочего convert: подробности в conversion, ключи не выводятся."""
import time
from wikicore.base.errors import OpError,run_op
from .graphicsprovider import min_call_budget
from .convertops import convert
from .conversion import state_dir
from wikicore.base.fsutil import atomic_replace,canonical_json


def _budget_refused(res,message):
    raise OpError('invalid_argument',message)


def compact_convert(ctx,path,expected_sha256,*,run=run_op,call_budget_seconds=None,**kwargs):
    budget=call_budget_seconds or ctx.conversion.get('call_budget_seconds',240)
    started=time.monotonic()
    graphics=ctx.conversion.get('graphics') or {}
    need=min_call_budget(graphics)
    mode=kwargs.get('mode') or graphics.get('mode','auto')
    if need and mode!='off' and budget<need:
        # Пачка Codex не начинается, если её тайм-аут не умещается в срок вызова: при таком
        # бюджете convert возвращал бы continue без отправки бесконечно.
        result=run_op(_budget_refused,f'call_budget_seconds={budget}: для описания графики через '
                      f'codex_cli нужно не меньше {need} с; не передавайте аргумент, чтобы взять '
                      'бюджет из конфигурации')
        return {'outcome':result['outcome'],'data':{'status':'error','error':result.get('error'),
                'elapsed_seconds':time.monotonic()-started},'error':result.get('error')}
    result=run(convert,ctx,path,expected_sha256,deadline=started+budget,**kwargs)
    details=state_dir(ctx.vault.root,path)/'last-result.json'
    atomic_replace(details,canonical_json(result).encode())
    data=result.get('data',{});graphics=data.get('graphics',{})
    status=data.get('status')
    if graphics.get('status')=='continue': status='continue'
    elif graphics.get('status')=='completed_with_failures': status='completed_with_failures'
    elif graphics.get('status')=='unknown': status='unknown'
    elif graphics.get('status') in ('parse_error','not_processed','api_error','request_too_large'): status='error'
    elif not status: status='completed' if data.get('complete') else 'continue'
    if result.get('error'): status='error'
    return {'outcome':result['outcome'],'data':{'status':status,
            'text_status':data.get('worker_result',{}).get('status',data.get('status')),
            'graphics_status':graphics.get('status',data.get('graphics_status')),
            'selected_images':graphics.get('selected_images',data.get('selected_images')),
            'usage_known':graphics.get('usage',data.get('usage')),
            'failed_groups':graphics.get('failed_groups',[]),'error':result.get('error'),
            'graphics_error':_graphics_error(graphics.get('error') or data.get('error'),
                                             graphics if 'manual_retries_left' in graphics else data),
            'outputs':data.get('outputs',data.get('converted_sources',[])),
            **{k:data[k] for k in ('approved_pages','approved_message') if k in data},
            'elapsed_seconds':time.monotonic()-started,'details_path':str(details)}}


def _graphics_error(error,source):
    """Кратко: почему остановилась графика и сколько осталось ручных повторов. Без тела запроса."""
    if not isinstance(error,dict):
        return None
    value={k:error[k] for k in ('status','reason','sent','blocked_images') if k in error}
    diag=error.get('diagnostics') or {}
    value.update({k:diag[k] for k in ('request_bytes','image_count','error_text') if k in diag})
    value.update({k:source[k] for k in ('manual_retry_used','manual_retries_used','manual_retries_left') if k in source})
    return value
