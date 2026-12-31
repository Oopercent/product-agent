"""Сводка моделей блоков, изменяет только служебные поля frontmatter."""
import json
from .graphicsblocks import BLOCK


def update_graphics_summary(text):
    if not text.startswith('---\n'):
        raise ValueError('нет frontmatter для сводки графики')
    end=text.find('\n---\n',4)
    if end<0:
        raise ValueError('не закрыт frontmatter')
    header=text[4:end]
    body=text[end+5:]
    profiles=sorted({(meta['model'],meta['prompt_version'])
                     for meta in [json.loads(m.group(1)) for m in BLOCK.finditer(body)]})
    kept=[line for line in header.splitlines() if not line.startswith(
        ('graphics_model:','graphics_prompt_version:','graphics_profiles:'))]
    kept.append('graphics_profiles: '+json.dumps([{'model':m,'prompt_version':v} for m,v in profiles],ensure_ascii=False))
    return '---\n'+'\n'.join(kept)+'\n---\n'+body


UNPROCESSED='графика: не обработана'


def clear_unprocessed(text):
    """Drop only the marker line in a closed header, retaining original line endings."""
    if UNPROCESSED not in text:
        return text
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip('\r\n') != '---':
        return text
    for i, line in enumerate(lines[1:], 1):
        if line.rstrip('\r\n') == '---':
            return ''.join(s for s in lines[:i] if s.rstrip('\r\n') != UNPROCESSED) + ''.join(lines[i:])
    return text


def unprocessed_text(text):
    """Текст с меткой необработанной графики во frontmatter; без frontmatter не меняется."""
    if not text.startswith('---\n'):
        return text
    end=text.find('\n---\n',4)
    if end<0:
        return text
    header=[line for line in text[4:end].splitlines() if not line.startswith('графика:')]
    header.append(UNPROCESSED)
    return '---\n'+'\n'.join(header)+'\n---\n'+text[end+5:]


def mark_unprocessed(path):
    from wikicore.base.fsutil import atomic_replace
    text=path.read_text(encoding='utf-8')
    updated=unprocessed_text(text)
    if updated!=text:
        atomic_replace(path,updated.encode())


def unprocessed_copy(src,dst):
    """Метка пишется в копию для публикации; файлы worker не меняются (их сверяет повтор)."""
    from wikicore.base.fsutil import atomic_replace
    atomic_replace(dst,unprocessed_text(src.read_text(encoding='utf-8')).encode('utf-8'))
    return dst


def unprocessed_book(src_dir,dst_dir):
    """Копия папки EPUB для публикации с меткой в md верхнего уровня."""
    from wikicore.base.fsutil import atomic_replace
    for src in sorted(src_dir.rglob('*')):
        if src.is_file():
            dst=dst_dir/src.relative_to(src_dir)
            if src.parent==src_dir and src.suffix.lower()=='.md':
                unprocessed_copy(src,dst)
            else:
                atomic_replace(dst,src.read_bytes())
    return dst_dir


def restore_unprocessed(path):
    """Снимает метку, которую прежняя версия convert дописывала прямо в файл worker.

    Снимается только последняя строка frontmatter, точно равная метке, и только если
    повторная пометка даёт исходные байты. Итог сверяет сам worker по своей квитанции.
    """
    from wikicore.base.fsutil import atomic_replace
    if not path.is_file():
        return False
    text=path.read_bytes().decode('utf-8')
    if not text.startswith('---\n'):
        return False
    end=text.find('\n---\n',4)
    if end<0:
        return False
    lines=text[4:end].split('\n')
    if lines[-1]!=UNPROCESSED or any(line.startswith('графика:') for line in lines[:-1]):
        return False
    restored='---\n'+'\n'.join(lines[:-1])+'\n---\n'+text[end+5:]
    if unprocessed_text(restored)!=text:
        return False
    atomic_replace(path,restored.encode('utf-8'))
    return True
