"""Имена глав и предварительный предел путей Windows, без изменения ОС."""
import re
from pathlib import Path
from xml.etree import ElementTree as ET
from .epubinspect import local_name

MAX_PATH = 240
MAX_CHAPTER_NAME = 80


def check_path(path):
    path = Path(path).absolute()
    if len(str(path)) > MAX_PATH:
        raise ValueError(f'Путь превышает {MAX_PATH} символов ({len(str(path))}): {path.name}; {path}')
    return path


def chapter_names(archive,chapters,max_name=MAX_CHAPTER_NAME):
    if max_name < 16:
        raise ValueError('Недостаточно места для имени главы в пути длиной 240 символов')
    names={};titles={}
    for index,chapter in enumerate(chapters,1):
        tree=ET.fromstring(archive.read(chapter['path']))
        title=next((''.join(n.itertext()).strip() for n in tree.iter()
                    if local_name(n.tag) in ('h1','h2') and ''.join(n.itertext()).strip()),None)
        if not title:
            title=next((''.join(n.itertext()).strip() for n in tree.iter()
                        if local_name(n.tag)=='title' and ''.join(n.itertext()).strip()),f'Глава {index}')
        safe=re.sub(r'[<>:"/\\|?*\x00-\x1f]','_',title)
        safe=re.sub(r'\s+',' ',safe).strip(' .') or 'Глава'
        prefix=f'{index:04d}-'
        name=prefix+safe[:max_name-len(prefix)-3].rstrip(' .')+'.md'
        names[chapter['path']]=name
        titles[name]=title
    return names,titles


def preflight_epub(source,work,info):
    import zipfile
    source,work=Path(source),Path(work)
    budget=min(MAX_CHAPTER_NAME,MAX_PATH-len(str(work/'book'))-1,
               MAX_PATH-len(str(source.with_suffix('')))-1)
    with zipfile.ZipFile(source) as archive:
        names,titles=chapter_names(archive,info['chapters'],budget)
        for member in archive.infolist():
            if not member.is_dir():
                check_path(Path(work)/'unpacked'/member.filename)
    book=Path(source).with_suffix('')
    for name in [Path(source).stem+'.md',*names.values()]:
        check_path(book/name)
        check_path(Path(work)/'book'/name)
    return names,titles
