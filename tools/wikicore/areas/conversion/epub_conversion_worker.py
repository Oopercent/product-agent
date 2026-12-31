"""EPUB -> главы через локальный pandoc, без API; возобновление по spine."""
from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from wikicore.formats.epubinspect import inspect_epub, local_name, member_path
from wikicore.formats.epublinks import LINK_VERSION, encoded_path, prepare_html, transform_ast, validate_bundle
from wikicore.areas.conversion.conversion import provenance_header
from wikicore.formats.conversionpaths import preflight_epub, check_path
from wikicore.base.fsutil import atomic_create, atomic_replace, canonical_json, sha256_file


def write_json(path, value):
    return atomic_replace(path, canonical_json(value).encode("utf-8"))


def run(request):
    source, work = Path(request["source"]), Path(request["work_dir"])
    expected = request["expected_sha256"]
    if sha256_file(source) != expected:
        raise ValueError("EPUB изменился")
    info = inspect_epub(source)
    if info["status"] == "unreadable":
        return info
    pandoc = Path(request["pandoc"])
    if not pandoc.is_file():
        raise ValueError("Pandoc не найден. Проверьте AGENT_PANDOC или PATH и перезапустите сервер.")
    version = subprocess.run([str(pandoc), "--version"], capture_output=True,
                             timeout=15, check=True).stdout.decode("utf-8").splitlines()[0]
    files, planned_titles = preflight_epub(source, work, info)
    work.mkdir(parents=True, exist_ok=True)
    budget = request.get("max_chapters", 5)
    if type(budget) is not int or not 1 <= budget <= 50:
        raise ValueError("max_chapters: 1–50")
    stem = source.stem
    # Коллизии PDF/EPUB с одним stem обрабатывает MCP-слой перед публикацией.
    directory = work / "book"
    directory.mkdir(exist_ok=True)
    book_name = stem + ".md"
    chapters = info["chapters"]
    # files назначены preflight: номер + очищенное, ограниченное название.
    plan = {"sha256": expected, "pandoc": version, "chapters": files, "links_version": LINK_VERSION}
    plan_file = work / "plan.json"
    if plan_file.exists():
        if json.loads(plan_file.read_text(encoding="utf-8")) != plan:
            raise ValueError("структура или конвертер изменились")
    else:
        atomic_create(plan_file, canonical_json(plan).encode("utf-8"))
    completed, new, titles = [], [], {}
    expected_ids = {}
    with zipfile.ZipFile(source) as archive:
        # Распаковка только безопасных проверенных членов, без ZIP symlink.
        unpacked = work / "unpacked"
        unpacked.mkdir(exist_ok=True)
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            if (entry.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("EPUB содержит symlink")
            relative = member_path("", entry.filename)
            target = unpacked / relative
            if not target.resolve().is_relative_to(unpacked.resolve()):
                raise ValueError("путь вне EPUB")
            data = archive.read(entry)
            if target.exists():
                if target.read_bytes() != data:
                    raise ValueError("распакованный ресурс изменён")
            else:
                atomic_create(target, data)
        for index, chapter in enumerate(chapters):
            name = files[chapter["path"]]
            prepared, expected_ids[name] = prepare_html(archive.read(chapter["path"]).decode('utf-8'))
            target = check_path(directory / name)
            receipt = work / f"chapter-{index:05d}.json"
            if receipt.exists():
                saved = json.loads(receipt.read_text(encoding="utf-8"))
                if sha256_file(target) != saved["sha256"]:
                    raise ValueError("готовая глава изменена")
                titles[name] = saved["title"]
                completed.append(index)
                continue
            if len(new) >= budget:
                break
            content = (unpacked / chapter["path"]).read_text(encoding="utf-8")
            tree = ET.fromstring(content)
            heading = next(("".join(n.itertext()).strip() for n in tree.iter()
                            if local_name(n.tag) in ("h1", "h2", "title") and "".join(n.itertext()).strip()),
                           f"Глава {index+1}")
            context_dir = (unpacked / chapter["path"]).parent
            process = subprocess.run([str(pandoc), "-f", "html", "-t", "json",
                                      "--extract-media=" + str(directory / "media")],
                                     input=prepared.encode('utf-8'), cwd=context_dir,
                                     capture_output=True, timeout=120, check=True)
            ast = transform_ast(json.loads(process.stdout), chapter['path'], files)
            process = subprocess.run([str(pandoc), '-f', 'json', '-t', 'gfm', '--wrap=none'],
                                     input=json.dumps(ast).encode('utf-8'), cwd=context_dir,
                                     capture_output=True, timeout=120, check=True)
            text = process.stdout.decode("utf-8")
            # Pandoc отдаёт путь extract-media абсолютным; сохраняем переносимый относительный.
            text = text.replace(str(directory / "media").replace("\\", "/"), "media")
            text = text.replace(str(directory / "media"), "media")
            rendered = (provenance_header(request["original_path"], expected)
                        + f"[К книге]({encoded_path(book_name)})\n\n" + text)
            if sha256_file(source) != expected:
                raise ValueError("EPUB изменился во время конвертации")
            digest = atomic_replace(target, rendered.encode("utf-8"))
            atomic_create(receipt, canonical_json({"sha256": digest, "title": heading}).encode("utf-8"))
            titles[name] = heading
            completed.append(index)
            new.append(index)
    complete = len(completed) == len(chapters)
    result = {"status": "text_complete" if complete else "pending", "chapters_total": len(chapters),
              "completed_chapters": completed, "newly_completed_chapters": new,
              "api_tokens": 0, "graphics_review": "not_executed", "pandoc": version}
    if complete:
        plain_size = sum(len((directory / n).read_text(encoding="utf-8")) for n in files.values())
        # Вторая линия защиты; крупные image-heavy EPUB дают предупреждение владельцу,
        # не создаём пустую книгу как читаемый источник.
        if plain_size < max(request.get("min_text_chars", 500), source.stat().st_size * request.get("min_text_ratio", 0.001)):
            return {"status": "unreadable", "reason": "подозрительно мало текста относительно размера EPUB"}
        title = info["title"][0] if info["title"] else stem
        book = provenance_header(request["original_path"], expected) + f"# {title}\n\n"
        book += "Автор: " + ", ".join(info["authors"]) + "\n\n## Оглавление\n\n"
        book += "\n".join(f"- [{titles[name]}]({encoded_path(name)})" for name in files.values()) + "\n"
        target = directory / book_name
        if not target.exists():
            atomic_create(target, book.encode("utf-8"))
        elif target.read_text(encoding="utf-8") != book:
            raise ValueError("файл книги изменён")
        result["outputs"] = [str(target)] + [str(directory / n) for n in files.values()]
        result["media"] = str(directory / "media")
        result['link_validation'] = validate_bundle(directory, expected_ids)
        if not result['link_validation']['integrity_checked']:
            result.update(status='failed', error='локальные ссылки или исходные якоря EPUB не прошли проверку')
    write_json(work / "progress.json", result)
    return result


def main():
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    try:
        result = run(request)
    except Exception as exc:
        result = {"status": "failed", "error_type": type(exc).__name__, "error": str(exc)[:1000]}
    write_json(Path(sys.argv[2]), result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
