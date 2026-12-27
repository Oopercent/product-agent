"""Извлечение текста источников: MD/TXT/CSV/XLSX/PDF/DOCX.

Результат — список сегментов с местом и признаки полноты. Неполное
извлечение (пустой текстовый слой, ошибка чтения) отделено от последующего
усечения ответа (continuation) и от ограниченного представления таблиц.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED = ("md", "txt", "csv", "xlsx", "pdf", "docx")
TABLE_PREVIEW_ROWS = 50


@dataclass
class Segment:
    location: str
    text: str


@dataclass
class Extraction:
    format: str
    segments: list[Segment] = field(default_factory=list)
    complete: bool = True               # извлечение полное (не про размер ответа)
    issues: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    full_text_for_search: str | None = None   # для таблиц — все значения ячеек
    structure: dict | None = None

    def search_text(self) -> str:
        if self.full_text_for_search is not None:
            return self.full_text_for_search
        return "\n".join(s.text for s in self.segments)


def fmt_of(path: Path) -> str | None:
    ext = path.suffix.lower().lstrip(".")
    return ext if ext in SUPPORTED else None


def _decode_text(data: bytes, ex: Extraction) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        text = data.decode("cp1251")
        ex.issues.append("файл не в UTF-8; прочитан как cp1251 — проверьте кодировку")
        return text
    except UnicodeDecodeError:
        ex.complete = False
        ex.issues.append("не удалось определить кодировку текста")
        return data.decode("utf-8", errors="replace")


def _text(data: bytes, fmt: str) -> Extraction:
    ex = Extraction(fmt)
    text = _decode_text(data, ex)
    lines = text.split("\n")
    # сегменты по 200 строк, место — номер первой строки
    step = 200
    for i in range(0, len(lines), step):
        chunk = lines[i:i + step]
        body = "\n".join(f"{i + j + 1}\t{l.rstrip(chr(13))}" for j, l in enumerate(chunk))
        ex.segments.append(Segment(f"строки {i + 1}-{i + len(chunk)}", body))
    ex.full_text_for_search = text
    if not text.strip():
        ex.complete = False
        ex.issues.append("файл пуст")
    return ex


def _csv(data: bytes, *, full_tables=False) -> Extraction:
    ex = Extraction("csv")
    text = _decode_text(data, ex)
    try:
        dialect = csv.Sniffer().sniff(text[:20000], delimiters=",;\t|")
        delim = dialect.delimiter
    except csv.Error:
        delim = ","
        ex.issues.append("разделитель не определён автоматически; принят ','")
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    n = len(rows)
    width = max((len(r) for r in rows), default=0)
    ex.structure = {"delimiter": delim, "rows": n, "max_columns": width,
                    "header": rows[0] if rows else []}
    shown = rows if full_tables else rows[:TABLE_PREVIEW_ROWS + 1]
    body = [f"Структура: строк {n}, столбцов до {width}, разделитель {delim!r}"]
    for i, r in enumerate(shown, 1):
        body.append(f"{i}\t" + " | ".join(r))
    ex.segments.append(Segment("таблица", "\n".join(body)))
    if n > len(shown):
        ex.limitations.append(f"представление таблицы ограничено: показано {len(shown)} из {n} "
                              "строк; полные данные обрабатываются кодом (calculation_run)")
    ex.full_text_for_search = text
    if n == 0:
        ex.complete = False
        ex.issues.append("таблица пуста")
    return ex


def _xlsx(data: bytes, *, full_tables=False) -> Extraction:
    import openpyxl
    from openpyxl.utils import get_column_letter
    ex = Extraction("xlsx")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:
        ex.complete = False
        ex.issues.append(f"книга не читается: {type(e).__name__}")
        return ex
    allvals, structure = [], {"sheets": []}
    formulas_missing = 0
    try:
        wb_f = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    except Exception:
        wb_f = None
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        n = len(rows)
        width = max((len(r) for r in rows), default=0)
        structure["sheets"].append({"name": ws.title, "rows": n, "max_columns": width})
        body = [f"Лист «{ws.title}»: строк {n}, столбцов до {width}"]
        for i, r in enumerate(rows, 1):
            vals = ["" if v is None else str(v) for v in r]
            allvals.extend(v for v in vals if v)
            if full_tables or i <= TABLE_PREVIEW_ROWS + 1:
                cells = [f"{get_column_letter(j)}{i}={v}" for j, v in enumerate(vals, 1) if v]
                if cells:
                    body.append("; ".join(cells))
        if not full_tables and n > TABLE_PREVIEW_ROWS + 1:
            ex.limitations.append(f"лист «{ws.title}»: показано {TABLE_PREVIEW_ROWS + 1} из {n} "
                                  "строк; полные данные обрабатываются кодом")
        ex.segments.append(Segment(f"лист «{ws.title}»", "\n".join(body)))
        if wb_f is not None:
            wsf = wb_f[ws.title]
            for rf, rv in zip(wsf.iter_rows(values_only=True), rows):
                for cf, cv in zip(rf, rv):
                    if isinstance(cf, str) and cf.startswith("=") and cv is None:
                        formulas_missing += 1
    if formulas_missing:
        ex.complete = False
        ex.issues.append(f"формул без сохранённого значения: {formulas_missing}; "
                         "книгу нужно пересохранить в Excel")
    ex.structure = structure
    ex.full_text_for_search = "\n".join(allvals)
    if not allvals:
        ex.complete = False
        ex.issues.append("книга без значений")
    return ex


def _pdf(data: bytes) -> Extraction:
    from pypdf import PdfReader
    ex = Extraction("pdf")
    ex.limitations.append("графики, рисунки и сканы PDF не извлекаются; таблицы могут "
                          "терять структуру")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                pass
        pages = reader.pages
    except Exception as e:
        ex.complete = False
        ex.issues.append(f"PDF не читается: {type(e).__name__}")
        return ex
    empty = []
    for i, p in enumerate(pages, 1):
        try:
            t = p.extract_text() or ""
        except Exception as e:
            t = ""
            ex.issues.append(f"стр. {i}: ошибка извлечения {type(e).__name__}")
        if not t.strip():
            empty.append(i)
        ex.segments.append(Segment(f"стр. {i}", t))
    if empty:
        ex.complete = False
        ex.issues.append(f"страницы без текстового слоя: {empty[:50]}"
                         + (" …" if len(empty) > 50 else ""))
    if not pages:
        ex.complete = False
        ex.issues.append("PDF без страниц")
    return ex


def _docx(data: bytes) -> Extraction:
    import docx
    ex = Extraction("docx")
    ex.limitations.append("из DOCX не извлекаются рисунки, диаграммы, колонтитулы, сноски и "
                          "примечания")
    try:
        d = docx.Document(io.BytesIO(data))
    except Exception as e:
        ex.complete = False
        ex.issues.append(f"DOCX не читается: {type(e).__name__}")
        return ex
    buf, start, n = [], 1, 0
    for n, para in enumerate(d.paragraphs, 1):
        buf.append(f"{n}\t{para.text}")
        if len(buf) >= 100:
            ex.segments.append(Segment(f"абзацы {start}-{n}", "\n".join(buf)))
            buf, start = [], n + 1
    if buf:
        ex.segments.append(Segment(f"абзацы {start}-{n}", "\n".join(buf)))
    for ti, tbl in enumerate(d.tables, 1):
        rows = []
        for ri, row in enumerate(tbl.rows, 1):
            rows.append(f"{ri}\t" + " | ".join(c.text for c in row.cells))
        ex.segments.append(Segment(f"таблица {ti}", "\n".join(rows)))
    if d.inline_shapes and len(d.inline_shapes):
        ex.issues.append(f"встроенных изображений: {len(d.inline_shapes)} (не извлечены)")
    if not any(s.text.strip() for s in ex.segments):
        ex.complete = False
        ex.issues.append("документ без текста")
    return ex


def extract(path: Path, data: bytes | None = None, *, full_tables=False) -> Extraction:
    fmt = fmt_of(path)
    if data is None:
        data = path.read_bytes()
    if fmt in ("md", "txt"):
        return _text(data, fmt)
    if fmt == "csv":
        return _csv(data, full_tables=full_tables)
    if fmt == "xlsx":
        return _xlsx(data, full_tables=full_tables)
    if fmt == "pdf":
        return _pdf(data)
    if fmt == "docx":
        return _docx(data)
    raise ValueError(f"неподдерживаемый формат {path.suffix}")


def normalize_ws(s: str) -> str:
    return " ".join(s.split())
