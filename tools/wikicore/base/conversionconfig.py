"""Строгая необязательная конфигурация conversion; секреты только по имени env."""
from pathlib import Path
import os
import re
import shutil
import sys

from .errors import ConfigError

CODEX_BATCH_TIMEOUT = 480
# Запас бюджета вызова convert сверх тайм-аута пачки: подготовка рендеров из кэша,
# остановка дерева процессов при тайм-ауте и запись результата.
BUDGET_MARGIN = 60


def parse_conversion(value):
    if value is None:
        return {}
    def mapping(obj,allowed,where):
        if not isinstance(obj,dict) or set(obj)-allowed:
            raise ConfigError(where+': неизвестные поля или не словарь')
    def number(obj,name,default,low,high,integer=False):
        v=obj.get(name,default)
        if isinstance(v,bool) or not isinstance(v,(int,float)) or integer and not isinstance(v,int) or not low<=v<=high:
            raise ConfigError('conversion.'+name+': неверное число')
        return v
    mapping(value,{'batch_size','timeout_seconds','postprocess','margin_fraction','margin_min_pages','graphics','file_overrides','files','max_graphics_per_file','call_budget_seconds'},'conversion')
    result=dict(value)
    result['max_graphics_per_file']=number(value,'max_graphics_per_file',400,1,100000,True)
    result['call_budget_seconds']=number(value,'call_budget_seconds',240,45,600,True)
    result["python"] = sys.executable
    pandoc = os.environ.get("AGENT_PANDOC", "").strip()
    if pandoc and not Path(pandoc).is_absolute():
        raise ConfigError("AGENT_PANDOC: укажите абсолютный путь к программе")
    # Без Pandoc остаются доступны PDF и остальные операции проекта.
    result["pandoc"] = pandoc
    result['batch_size']=number(value,'batch_size',10,1,15,True)
    result['timeout_seconds']=number(value,'timeout_seconds',300,1,3600,True)
    result['margin_fraction']=number(value,'margin_fraction',0.5,0.01,1)
    result['margin_min_pages']=number(value,'margin_min_pages',10,3,10000,True)
    if type(value.get('postprocess',True)) is not bool:
        raise ConfigError('conversion.postprocess: bool')
    g=value.get('graphics',{})
    mapping(g,{'mode','model_id','model_env','api_key_env','batch_size','max_manual_retries','max_long_side_px','max_request_bytes',
               'repetition_ngram','repetition_threshold','epub_min_width','epub_min_height','epub_min_pixels',
               'provider','timeout_seconds'},'conversion.graphics')
    graphics=dict(g)
    # Имя провайдера Codex CLI разрешает config.load. Без provider используется HTTP.
    if 'provider' in g and (not isinstance(g['provider'],str) or not g['provider'].strip()):
        raise ConfigError('conversion.graphics.provider: имя провайдера')
    if 'timeout_seconds' in g:
        graphics['timeout_seconds']=number(g,'timeout_seconds',480,30,1800,True)
    if g.get('mode','auto') not in ('auto','all','off'):
        raise ConfigError('conversion.graphics.mode: auto/all/off')
    for name,default in (('model_env','ROUTERAI_GRAPHICS_MODEL'),('api_key_env','ROUTERAI_API_KEY')):
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',g.get(name,default)):
            raise ConfigError('conversion.graphics.'+name+': имя env')
    if not isinstance(g.get('model_id','anthropic/claude-sonnet-5.5'),str) or not g.get('model_id','anthropic/claude-sonnet-5.5').strip():
        raise ConfigError('conversion.graphics.model_id: непустая строка')
    for name,default,low,high in [('batch_size',3,1,3),('max_manual_retries',1,1,5),('max_long_side_px',1400,320,2000),
        ('max_request_bytes',8388608,1024,8388608),('repetition_ngram',3,1,10),
        ('epub_min_width',160,1,10000),('epub_min_height',120,1,10000),('epub_min_pixels',40000,1,100000000)]:
        graphics[name]=number(g,name,default,low,high,True)
    graphics['repetition_threshold']=number(g,'repetition_threshold',0.65,0,1)
    result['graphics']=graphics
    overrides=value.get('files',value.get('file_overrides',{}))
    if not isinstance(overrides,dict):
        raise ConfigError('conversion.file_overrides: словарь')
    for path,override in overrides.items():
        if not isinstance(path,str) or not path.startswith('raw/'):
            raise ConfigError('conversion.file_overrides: путь raw/')
        mapping(override,{'mode','model_id'},'file_override')
        if override.get('mode','auto') not in ('auto','all','off'):
            raise ConfigError('file_override.mode: auto/all/off')
        if 'model_id' in override and (not isinstance(override['model_id'],str) or not override['model_id'].strip()):
            raise ConfigError('file_override.model_id: непустая строка')
    return result
