"""Локальный PDF-worker: без API/OCR, пачки с проверяемыми квитанциями.

Запуск отдельным Python с pymupdf4llm; запрос/ответ JSON — рабочие файлы.
Точки интеграции MCP реализуются отдельно. Пути задаёт вызывающий сервер.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from wikicore.areas.conversion.conversion import provenance_header
from wikicore.base.fsutil import atomic_create, atomic_replace, canonical_json, sha256_file
from wikicore.formats.pdfcleanup import clean_markdown, repeating_margins
from wikicore.formats.conversionpaths import check_path


def save(path, data):
    atomic_replace(path, canonical_json(data).encode("utf-8"))


def run(request):
    import pymupdf
    import pymupdf4llm

    source = Path(request["source"])
    root = Path(request["work_dir"])
    check_path(source.with_name(source.name + '.md'))
    check_path(root / 'converted.md')
    expected = request["expected_sha256"]
    if sha256_file(source) != expected:
        raise ValueError("версия оригинала изменилась")
    batch_size = request.get("batch_size", 10)
    budget = request.get("max_batches", 1)
    if type(batch_size) is not int or not 1 <= batch_size <= 15:
        raise ValueError("batch_size: целое 1–15")
    if type(budget) is not int or not 1 <= budget <= 100:
        raise ValueError("max_batches: целое 1–100")
    cleanup = request.get("postprocess", True)
    if type(cleanup) is not bool:
        raise ValueError("postprocess: bool")
    if pymupdf4llm.__version__ != "2.1":
        raise ValueError("worker проверен только с pymupdf4llm==2.1")
    settings = {"original_sha256": expected, "batch_size": batch_size,
                "postprocess": cleanup, "margin_fraction": request.get("margin_fraction", 0.5),
                "margin_min_pages": request.get("margin_min_pages", 10),
                "backend": "pymupdf4llm", "backend_version": pymupdf4llm.__version__}
    root.mkdir(parents=True, exist_ok=True)
    plan = root / "plan.json"
    if plan.exists():
        if json.loads(plan.read_text(encoding="utf-8")) != settings:
            raise ValueError("настройки незавершённой конвертации изменились")
    else:
        atomic_create(plan, canonical_json(settings).encode("utf-8"))
    committed, newly_done = [], []
    with pymupdf.open(source) as document:
        total = len(document)
        if document.needs_pass:
            return {"status": "unreadable", "reason": "PDF требует пароль"}
        if not total:
            return {"status": "unreadable", "reason": "PDF без страниц"}
        margins_file = root / "margins.json"
        if margins_file.exists():
            margins = set(json.loads(margins_file.read_text(encoding="utf-8")))
        else:
            margins = repeating_margins(document, settings["margin_fraction"],
                                        settings["margin_min_pages"]) if cleanup else set()
            save(margins_file, sorted(margins))
        batches = (total + batch_size - 1) // batch_size
        for index in range(batches):
            receipt_file = root / f"batch-{index:05d}.json"
            markdown_file = root / f"batch-{index:05d}.md"
            audit_file = root / f"batch-{index:05d}.audit.json"
            start, end = index * batch_size, min(total, (index + 1) * batch_size)
            if receipt_file.exists():
                receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
                if (receipt["original_sha256"] != expected or receipt["pages"] != [start + 1, end]
                        or sha256_file(markdown_file) != receipt["markdown_sha256"]
                        or sha256_file(audit_file) != receipt["audit_sha256"]):
                    raise ValueError("сохранённая пачка или квитанция изменена")
                committed.append(index)
                continue
            if len(newly_done) >= budget:
                break
            # При остановке до receipt сохраняем только незавершённую пачку,
            # она допустимо пересчитывается. Готовые receipt никогда не перезаписываем.
            chunks = pymupdf4llm.to_markdown(document, pages=list(range(start, end)),
                                            page_chunks=True, use_ocr=False, show_progress=False)
            if len(chunks) != end - start:
                raise ValueError("конвертер вернул неполную пачку")
            texts, audits = [], []
            for number, chunk in enumerate(chunks, start + 1):
                text, audit = clean_markdown(chunk["text"], margins,
                                             enabled=cleanup, page=number)
                texts.append(f"## Страница {number}\n\n{text}")
                audits.append({"page": number, **audit})
            if sha256_file(source) != expected:
                raise ValueError("оригинал изменился во время обработки пачки")
            digest = atomic_replace(markdown_file, "\n\n".join(texts).encode("utf-8"))
            audit_digest = atomic_replace(audit_file, canonical_json(audits).encode("utf-8"))
            receipt = {"original_sha256": expected, "pages": [start + 1, end],
                       "markdown_sha256": digest, "audit_sha256": audit_digest}
            atomic_create(receipt_file, canonical_json(receipt).encode("utf-8"))
            committed.append(index)
            newly_done.append(index)
        complete = len(committed) == batches
        result = {"status": "text_complete" if complete else "pending", "total_pages": total,
                  "batches_total": batches, "committed_batches": committed,
                  "newly_completed_batches": newly_done, "next_batch": len(committed),
                  "api_tokens": 0, "graphics_review": "not_executed"}
        if complete:
            combined = root / "converted.md"
            text = provenance_header(request["original_path"], expected) + "\n\n".join(
                (root / f"batch-{i:05d}.md").read_text(encoding="utf-8") for i in committed)
            data = text.encode("utf-8")
            if combined.exists():
                if combined.read_bytes() != data:
                    raise ValueError("собранный Markdown изменён")
            else:
                atomic_create(combined, data)
            result["markdown"] = str(combined)
            result["markdown_sha256"] = sha256_file(combined)
        save(root / "progress.json", result)
        return result


def main():
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    output = Path(sys.argv[2])
    try:
        result = run(request)
    except Exception as exc:
        result = {"status": "failed", "error_type": type(exc).__name__, "error": str(exc)[:1000]}
    save(output, result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
