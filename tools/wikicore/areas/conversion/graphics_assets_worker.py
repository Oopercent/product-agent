"""Подготовка изображений/контекста для convert. Без сети; runtime PyMuPDF."""
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote,urlsplit
import pymupdf
from wikicore.base.fsutil import atomic_create,canonical_json,sha256_file
from wikicore.formats.graphicsauto import pdf_auto
from wikicore.formats.conversionpaths import check_path


def render(page,long_side):
    scale=(long_side-1)/max(page.rect.width,page.rect.height)
    return page.get_pixmap(matrix=pymupdf.Matrix(scale,scale),alpha=False)


def prepare(request):
    source=Path(request['source']);work=Path(request['work_dir'])
    output=work/'graphics-assets'
    options=request.get('graphics',{})
    mode=request.get('mode','auto')
    start,end=request.get('page_range') or (1,1000000)
    long_side=options.get('max_long_side_px',1400)
    assets=[]
    if source.suffix.lower()=='.pdf':
        if request.get('published'):
            batches = [Path(request['published'][0])]
        else:
            text_result=json.loads((work/'progress.json').read_text(encoding='utf-8'))
            if text_result['status']!='text_complete':
                raise ValueError('PDF текст не завершён')
            batches = sorted(work.glob('batch-*.md'))
        # Отдельные сохранённые пачки уже содержат разделители страниц.
        texts={}
        for file in batches:
            for number,text in re.findall(r'^## Страница (\d+)\n(.*?)(?=^## Страница \d+\n|\Z)',file.read_text(encoding='utf-8'),re.M|re.S):
                texts[int(number)]=text.removeprefix('\n').rstrip('\n')
        with pymupdf.open(source) as doc:
            for number in range(1,len(doc)+1):
                if not start<=number<=end:
                    continue
                page=doc[number-1];selection=pdf_auto(page,mode)
                if not selection['selected']:
                    continue
                image=check_path(output/f'p{number:04d}.png')
                if image.is_symlink():
                    raise ValueError('Ссылка вместо изображения PDF')
                if not image.exists():
                    atomic_create(image,render(page,long_side).tobytes('png'))
                assets.append({'id':f'pdf-{number}','page':number,'image':str(image),
                    'image_sha256':sha256_file(image),'media_type':'image/png','text':texts[number],
                    'selection':selection,'values_absent':not bool(re.search(r'\d',texts[number]))})
    else:
        if request.get('published'):
            chapters = [Path(p) for p in request['published'][1:]]
            book = source.with_suffix('')
        else:
            progress=json.loads((work/'progress.json').read_text(encoding='utf-8'))
            if progress['status']!='text_complete':
                raise ValueError('EPUB текст не завершён')
            chapters=[Path(p) for p in progress['outputs'][1:]]
            book = work/'book'
        for chapter_number,path in enumerate(chapters,1):
            if not start<=chapter_number<=end or mode=='off':
                continue
            text=path.read_text(encoding='utf-8')
            refs=list(re.finditer(r'!\[[^\]]*\]\(([^)]+)\)|<img\b[^>]*\bsrc=["\']([^"\']+)["\'][^>]*>',text))
            for index,match in enumerate(refs):
                href=match.group(1) or match.group(2)
                href=href.strip().strip('<>')
                url=urlsplit(href)
                if url.scheme or url.netloc:
                    raise ValueError('внешнее изображение EPUB не передаётся автоматически')
                original=(path.parent/unquote(url.path)).resolve()
                if not original.is_relative_to(book.resolve()) or not original.is_file():
                    raise ValueError('отсутствует безопасная локальная картинка EPUB: '+href)
                # PyMuPDF открывает raster/svg для нормализации в PNG; исходник media не меняется.
                with pymupdf.open(original) as image_doc:
                    p=image_doc[0]
                    raster=p.get_pixmap()
                    width,height=raster.width,raster.height
                    large=(width>=options.get('epub_min_width',160) and height>=options.get('epub_min_height',120)
                           and width*height>=options.get('epub_min_pixels',40000))
                    if mode=='auto' and not large:
                        continue
                    identity=f'epub-{chapter_number}-{index+1}'
                    target=check_path(output/(identity+'.png'))
                    if request.get('published'):
                        target = check_path(output/(sha256_file(original)[:24]+'.png'))
                    if target.is_symlink():
                        raise ValueError('Ссылка вместо изображения EPUB')
                    if not target.exists():
                        atomic_create(target,render(p,long_side).tobytes('png'))
                before=text[:match.start()].split('\n\n')[-1]
                after=text[match.end():].split('\n\n')[:2]
                context=(before+'\n\n'+'\n\n'.join(after)).strip()
                assets.append({'id':identity,'chapter':chapter_number,'file':str(path),
                    'reference':match.group(0),'image':str(target),'image_sha256':sha256_file(target),
                    'original_image_sha256':sha256_file(original),'media_type':'image/png','text':context,
                    'values_absent':not bool(re.search(r'\d',context))})
    return {'status':'completed','assets':assets,'selected_images':len(assets),'mode':mode}


if __name__=='__main__':
    request=json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    try:
        result=prepare(request)
    except Exception as exc:
        result={'status':'failed','reason':type(exc).__name__+': '+str(exc)}
    from wikicore.base.fsutil import atomic_replace
    atomic_replace(Path(sys.argv[2]),canonical_json(result).encode())
    sys.exit(1 if result['status']=='failed' else 0)
