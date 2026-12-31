"""Обратная связь sources из текущих страниц; без записи каталога."""
from __future__ import annotations

import json
import re

from wikicore.areas.audit.common import AuditError, Settings, digest, require
from wikicore.formats.catalog import build
from wikicore.areas.conversion.conversion import load_state, pair_status
from wikicore.formats.extract import extract, fmt_of
from wikicore.base.fsutil import sha256_bytes, sha256_file
from wikicore.formats.lintrules import load_rules
from wikicore.formats.markdown import as_list, parse_meta, split_frontmatter


def provenance(settings, path, data):
    if path.suffix.lower() != ".md":
        return {"converted": False, "provenance": "не указано"}
    try:
        fm, _ = split_frontmatter(data.decode("utf-8-sig"))
        meta = parse_meta(fm) if fm else {}
        if "original_file" not in meta and "original_sha256" not in meta:
            return {"converted": False, "provenance": "не указано"}
        original = settings.vault.resolve_vault_rel(meta.get("original_file"), [settings.vault.raw], must_exist=True)
        sha = meta.get("original_sha256")
        require(original.suffix.lower() in (".pdf", ".epub") and isinstance(sha, str)
                and re.fullmatch(r"[0-9a-f]{64}", sha), "Некорректное происхождение")
        require(sha256_file(original) == sha, "Оригинал изменился")
        # A portable header identifies a usable pair, but does not prove publication.
        relative = settings.vault.rel(original)
        require(load_state(settings.root, relative) is not None, "Нет записи о публикации")
        status = pair_status(settings.root, relative, sha)
        outputs = [settings.vault.resolve_vault_rel(p, [settings.vault.raw])
                   for p in status.get("converted_sources", [])]
        require(status.get("conversion_status") == "ready" and path in outputs, "Готовая пара не подтверждена")
        return {"converted": True, "provenance": "подтверждено", "original_path": settings.vault.rel(original),
                "original_sha256": sha}
    except Exception as exc:
        return {"converted": False, "provenance": "не подтверждено", "issue": f"Происхождение не подтверждено: {type(exc).__name__}"}


def discover_sources(settings: Settings):
    rules = load_rules(settings.root / "workspace/config/lint.yaml")
    # Проверка ссылок/реparse перед библиотечным чтением.
    for entry in settings.vault.wiki.iterdir():
        settings.vault.resolve_in(settings.vault.wiki, entry.name, must_exist=True)
    catalog = build(settings.vault.wiki, rules)
    issues = list(catalog.diagnostics)
    mapping = {}
    for name, page in catalog.parsed.items():
        if page is None:
            continue
        for value in as_list(page.meta.get("sources")):
            if not isinstance(value, str):
                issues.append({"page": name, "problem": "Некорректный путь sources"})
                continue
            if not value.replace("\\", "/").lower().startswith("raw/"):
                continue
            try:
                path = settings.vault.resolve_vault_rel(value, [settings.vault.raw], must_exist=True)
                require(path.is_file(), "Источник не файл")
                relative = settings.vault.rel(path)
                item = mapping.setdefault(relative, {"path": relative, "pages": []})
                if not any(p["name"] == name for p in item["pages"]):
                    item["pages"].append({"name": name, "title": page.title, "sha256": catalog.page_sha[name]})
            except Exception as exc:
                issues.append({"page": name, "source": value, "problem": f"Источник недоступен: {type(exc).__name__}"})
    items, excluded = [], []
    for relative, item in sorted(mapping.items()):
        path = settings.vault.resolve_vault_rel(relative, [settings.vault.raw], must_exist=True)
        fmt = fmt_of(path)
        if path.suffix.lower() in (".pdf", ".epub") or fmt not in ("md", "txt", "csv", "xlsx", "docx"):
            excluded.append({"path": relative, "reason": "Нужен конвертированный md" if path.suffix.lower() in (".pdf", ".epub") else "Неподдерживаемый формат"})
            continue
        data = path.read_bytes()
        item.update({"sha256": sha256_bytes(data), "size_bytes": len(data), "format": fmt,
                     "title": path.stem, **provenance(settings, path, data)})
        if item.get("issue"):
            issues.append({"source": relative, "problem": item["issue"]})
        item["pages"].sort(key=lambda p: p["name"])
        items.append(item)
    return {"sources": items, "excluded": excluded, "issues": issues, "complete": not issues}


def source_pages(settings, source, additional=()):
    discovered = discover_sources(settings)
    item = next((s for s in discovered["sources"] if s["path"] == source), None)
    require(item is not None, "Источник не обнаружен", "not_found")
    pages = []
    names = sorted(set(p["name"] for p in item["pages"]) | set(additional))
    for name in names:
        if not name.endswith(".md"):
            name += ".md"
        path = settings.vault.resolve_in(settings.vault.wiki, name, must_exist=True)
        require(path.is_file(), "Страница не файл")
        data = path.read_bytes()
        title = next((p["title"] for p in item["pages"] if p["name"] == name), None)
        body = data.decode("utf-8")
        if title is None:
            title = next((ln[2:].strip() for ln in body.splitlines() if ln.startswith("# ")), "Без названия")
        pages.append({"name": name, "title": title, "sha256": sha256_bytes(data), "text": body,
                      "related": name in {p["name"] for p in item["pages"]}})
    return item, pages


def validate_evidence(pages, evidence):
    from wikicore.formats.extract import normalize_ws
    from wikicore.formats.markdown import parse_page
    by_name = {p["name"]: p for p in pages}
    for entry in evidence:
        name = entry["page"] if entry["page"].endswith(".md") else entry["page"] + ".md"
        require(name in by_name, "Страница основания не прочитана")
        page = by_name[name]
        if not normalize_ws(entry["quote"]) or normalize_ws(entry["quote"]) not in normalize_ws(page["text"]):
            raise AuditError("version_conflict", "Выдержка отсутствует на странице основания",
                             {"stage": "evidence_validation", "page": name,
                              "quote_sha256": digest(entry["quote"]), "normalization": "unicode_whitespace_v1"})
        parsed = parse_page(name, page["text"])
        require(entry["section"] in {h.text for h in parsed.headings} or entry["section"] == "весь текст",
                "Раздел основания отсутствует на странице")
        # Человеческое название берётся из текущей страницы, а не выдумывается моделью.
        entry["title"] = page["title"]
        entry["page"] = name


def snapshot(item, model, additional=None):
    return {"source_sha256": item["sha256"], "pages": {p["name"]: p["sha256"] for p in item["pages"]},
            "model": model, "additional_pages": additional or {}}


def read_material(settings, store, source, *, kind="source", cursor=None, full_tables=False, additional=()):
    item, pages = source_pages(settings, source, additional)
    if kind == "source":
        path = settings.vault.resolve_vault_rel(source, [settings.vault.raw], must_exist=True)
        data = path.read_bytes()
        require(sha256_bytes(data) == item["sha256"], "Источник изменился", "version_conflict")
        ex = extract(path, data, full_tables=full_tables)
        if ex.format in ("md", "txt"):
            # Номера строк относятся к месту, а не к дословному тексту источника.
            blocks = [{"location": s.location, "text": re.sub(r"(?m)^\d+\t", "", s.text)} for s in ex.segments]
        else:
            blocks = [{"location": s.location, "text": s.text} for s in ex.segments]
        coverage = {"extraction_complete": ex.complete, "limitations": ex.limitations, "issues": ex.issues,
                    "structure": ex.structure, "presentation_complete": not ex.limitations if ex.format in ("xlsx", "csv") else True}
        version = digest([item["sha256"], full_tables, "audit_presentation_v2"])
    else:
        require(kind == "pages", "kind: source/pages")
        blocks = [{"location": p["name"], "title": p["title"], "sha256": p["sha256"], "text": p["text"]} for p in pages]
        coverage = {"extraction_complete": True, "presentation_complete": True, "limitations": [], "issues": []}
        version = digest([(p["name"], p["sha256"]) for p in pages])
    pos, offset = 0, 0
    if cursor:
        require(isinstance(cursor, dict) and cursor.get("version") == version, "Версия продолжения изменилась", "version_conflict")
        pos, offset = cursor.get("index"), cursor.get("offset")
        require(isinstance(pos, int) and isinstance(offset, int) and 0 <= pos < len(blocks)
                and 0 <= offset < len(blocks[pos]["text"]), "Неверное продолжение")
    output, remaining = [], settings.read_chars
    while pos < len(blocks) and remaining:
        block = blocks[pos]
        chunk = block["text"][offset:offset + remaining]
        output.append({**block, "text": chunk, "from_char": offset})
        offset += len(chunk)
        remaining -= len(chunk)
        if offset >= len(block["text"]):
            pos, offset = pos + 1, 0
    continuation = {"version": version, "index": pos, "offset": offset} if pos < len(blocks) else None
    receipt_name = "reads/" + store.key(source) + "-" + kind + ".json"
    previous = store.read(receipt_name) if store.exists(receipt_name) else {}
    sequential = (cursor is None) or (previous.get("continuation") == cursor and previous.get("sequential"))
    receipt = {"version": version, "sequential": sequential, "continuation": continuation,
               "complete": bool(sequential and continuation is None and coverage["extraction_complete"]
                                and coverage["presentation_complete"]), "coverage": coverage,
               "snapshot": snapshot(item, settings.model), "additional_pages": {p["name"]: p["sha256"] for p in pages if not p["related"]}}
    store.write(receipt_name, receipt)
    return {"content": output, "continuation": continuation, "coverage": coverage,
            "read_complete": receipt["complete"], "source": item}
