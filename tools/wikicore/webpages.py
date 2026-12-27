"""Загруженные страницы первоисточников (web_page_fetch) как основания и цитаты.

Только чтение хранилища веб-сервера: workspace/web_search/pages и общий _ledger.jsonl.
Нормализация и поиск выдержки — общая реализация mcp_web_search.web_page (та же, что
у web_page_excerpt_check), чтобы verify, lint и веб-сервер давали одинаковый ответ.

Форма цитаты (.claude/skills/ingest/references/wiki-format.md, «Цитирование»):
    (record_id#n, страница P-…, строка N | стр. PDF N, «выдержка»)
"""
from __future__ import annotations

import re
from pathlib import Path

PAGE_ID_PATTERN = r"P-\d{8}-\d{6}-[0-9a-f]{6}"
_RID = r"\d{8}-\d{6}-[0-9a-f]{6}|WEB-[0-9A-Za-z_-]+"
PAGE_CITE_RE = re.compile(
    r"\(\s*`?(" + _RID + r")#(\d+)`?\s*,\s*страниц[аы]\s+`?(" + PAGE_ID_PATTERN + r")`?"
    r"\s*,\s*([^,«»()]*?)\s*,\s*«(.+?)»\s*\)", re.S)
LINE_PLACE_RE = re.compile(r"^строк[аи]\s+(\d+)$", re.I)
PDF_PLACE_RE = re.compile(r"^стр\.?\s*PDF\s+(\d+)$", re.I)
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class PageSet:
    """Кэш проверенных страниц одной операции; без записи и без сети."""

    def __init__(self, root: Path, *, shared_only=False):
        self.shared_only = shared_only
        self.root = Path(root)
        self._pages = None
        self._cache: dict[str, tuple] = {}

    def _store(self):
        if self._pages is None:
            from mcp_web_search.web_record_store import RecordStore
            from mcp_web_search.web_page import PageStore
            self._pages = PageStore(RecordStore(self.root, read_only=True, shared_only=self.shared_only))
        return self._pages

    def load(self, page_id: str) -> tuple:
        """(meta|None, text|None, проблемы). Проблемы — целостность страницы и её записи."""
        if page_id in self._cache:
            return self._cache[page_id]
        try:
            pages = self._store()
            meta, text, problems = pages.load(page_id)
            if meta is not None and not problems:
                src = meta.get("source_ref") or ""
                rid = src.split("#")[0]
                if rid not in pages.store._ledger_entries()[0]:
                    problems = [f"{page_id}: исходная веб-запись {src} не найдена в журнале"]
        except Exception as exc:  # содержимое исключения в журнал проверок не переносим
            meta, text, problems = None, None, [
                f"{page_id}: страница недоступна для проверенного чтения ({type(exc).__name__})"]
        v = (meta, text, list(problems))
        self._cache[page_id] = v
        return v


def reference_problem(pages: PageSet, ref: str, page_id, page_sha256) -> tuple | None:
    """Основание «страница записи»: (код, сообщение) или None.

    page_sha256 — хэш байтов исходника страницы (.src, поле bytes_sha256).
    """
    from mcp_web_search.web_record_store import WEB_CITE_RE
    if not isinstance(ref, str) or not WEB_CITE_RE.fullmatch(ref):
        return "invalid_argument", "для страницы ref должен быть record_id#n"
    if not isinstance(page_id, str) or not re.fullmatch(PAGE_ID_PATTERN, page_id):
        return "invalid_argument", "page_id: ожидалось P-ГГГГММДД-ЧЧММСС-xxxxxx"
    if not isinstance(page_sha256, str) or not SHA_RE.match(page_sha256):
        return "invalid_argument", "page_sha256: SHA-256 исходника страницы (bytes_sha256)"
    meta, text, problems = pages.load(page_id)
    if meta is None:
        code = "not_found" if any("не найдена в журнале" in p for p in problems) \
            else "invalid_content"
        return code, "; ".join(problems) or "страница недоступна"
    if problems or text is None:
        return "invalid_content", "целостность страницы не подтверждена: " + "; ".join(problems)
    if meta.get("bytes_sha256") != page_sha256:
        return "version_conflict", "хэш исходника страницы не совпадает с page_sha256"
    if meta.get("source_ref") != ref:
        return "invalid_argument", (f"страница загружена для {meta.get('source_ref')}, "
                                    f"а не для {ref}")
    return None


def _fence_ranges(text: str) -> list[tuple[int, int]]:
    out, start, pos = [], None, 0
    for ln in text.split("\n"):
        if ln.lstrip().startswith(("```", "~~~")):
            if start is None:
                start = pos
            else:
                out.append((start, pos + len(ln)))
                start = None
        pos += len(ln) + 1
    if start is not None:
        out.append((start, len(text)))
    return out


def find_page_citations(text: str) -> list[dict]:
    fences = _fence_ranges(text)
    out = []
    for m in PAGE_CITE_RE.finditer(text):
        if any(a <= m.start() < b for a, b in fences):
            continue
        out.append({"record_id": m.group(1), "n": int(m.group(2)),
                    "reference": f"{m.group(1)}#{m.group(2)}", "page_id": m.group(3),
                    "place": " ".join(m.group(4).split()), "excerpt": m.group(5),
                    "line": text.count("\n", 0, m.start()) + 1})
    return out


def check_page_citations(out, pages: PageSet, where: str, text: str) -> list[dict]:
    """Сверка цитат загруженных страниц; провал — error в out. Возвращает цитаты."""
    from mcp_web_search.web_page import find_excerpt
    cits = find_page_citations(text)
    for c in cits:
        frag = f"{c['reference']}, страница {c['page_id']}, «{c['excerpt'][:200]}»"
        meta, page_text, problems = pages.load(c["page_id"])
        if meta is None or problems or page_text is None:
            out.add("error", "grounding", "web_page_excerpt", where, c["line"], frag,
                    "страница недоступна или её целостность не подтверждена: "
                    + "; ".join(problems)[:300], "выдержка не подтверждена")
            continue
        if meta.get("source_ref") != c["reference"]:
            out.add("error", "grounding", "web_page_excerpt", where, c["line"], frag,
                    f"страница загружена для {meta.get('source_ref')}, а не для "
                    f"{c['reference']}", "основание цитаты указано неверно")
            continue
        try:
            found = find_excerpt(page_text, c["excerpt"], meta.get("pdf_page_starts"))
        except ValueError as exc:
            out.add("error", "grounding", "web_page_excerpt", where, c["line"], frag,
                    f"выдержка не проверяется: {exc}", "выдержка не подтверждена")
            continue
        if not found["found"]:
            out.add("error", "grounding", "web_page_excerpt", where, c["line"], frag,
                    f"выдержка не найдена в сохранённом тексте страницы {c['page_id']} "
                    "(нормализация пробелов, кавычек, тире, регистра, формата чисел)",
                    "утверждение не подтверждено первоисточником")
            continue
        c["verified"] = True
        lm, pm = LINE_PLACE_RE.match(c["place"]), PDF_PLACE_RE.match(c["place"])
        if lm and not any(x["line"] == int(lm.group(1)) for x in found["locations"]):
            out.add("note", "grounding", "web_page_place", where, c["line"], frag,
                    f"выдержка найдена, но не в строке {lm.group(1)}: строки "
                    + ", ".join(str(x["line"]) for x in found["locations"]),
                    "место цитаты указано неточно")
        elif pm and not any(x.get("pdf_page") == int(pm.group(1)) for x in found["locations"]):
            out.add("note", "grounding", "web_page_place", where, c["line"], frag,
                    f"выдержка найдена, но не на стр. PDF {pm.group(1)}: страницы "
                    + ", ".join(str(x.get("pdf_page")) for x in found["locations"]),
                    "место цитаты указано неточно")
        elif not lm and not pm:
            out.add("note", "grounding", "web_page_place", where, c["line"], frag,
                    "место не в форме «строка N» или «стр. PDF N»; не сверено",
                    "место цитаты не проверено")
    return cits
