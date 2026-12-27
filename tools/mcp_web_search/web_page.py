"""web_page.py (v0.6.0) — загрузка страниц первоисточников и проверка выдержки.

Сначала прямая HTTP-загрузка сервером. Если HTML-страница без браузера не даёт текста
(no_text, вероятно JavaScript), сервер повторяет загрузку через Firecrawl scrape API
(сторонний сервис выполняет JS и возвращает rawHtml и markdown). Ключ — переменная
окружения FIRECRAWL_API_KEY; без ключа резервный путь отключён. URL берётся только из
сохранённой веб-записи (record_id#n); произвольные адреса не принимаются, и перед
отправкой в Firecrawl адрес проходит ту же проверку check_url.

Файлы (рядом с веб-записями, отдельный подкаталог):
  <root>/workspace/web_search_personal/pages/YYYY-MM-DD/<page_id>.src   исходные байты ответа
                                                              (Firecrawl: rawHtml, UTF-8)
  <root>/workspace/web_search_personal/pages/YYYY-MM-DD/<page_id>.md    markdown Firecrawl (только
                                                              для страниц через Firecrawl)
  <root>/workspace/web_search_personal/pages/YYYY-MM-DD/<page_id>.txt   плоский текст (UTF-8) для
                                                              проверки выдержек
  <root>/workspace/web_search_personal/pages/YYYY-MM-DD/<page_id>.json  метаданные (неизменяемые)
Журнал — общий _ledger.jsonl: status page_saved | page_failed (записи веб-поиска
со status ok эти строки не затрагивают).

Схема метаданных page-2 (новые страницы): поле retrieval {via: direct|firecrawl,
third_party, js_rendered, ...}; у страниц через Firecrawl также markdown_path и
markdown_sha256. Чтение и сверка принимают и прежние записи page-1.

Хэш метаданных: sha256 канонического JSON без поля sha256 (как у веб-записей).
Текст извлекается из сохранённого исходника: HTML — lxml, PDF — pypdf (постранично),
text/plain — декодированием; у страниц через Firecrawl — из markdown со снятой
разметкой (markdown_text). Конвертер сервера проекта (pymupdf4llm) не используется:
он работает отдельным процессом в своём окружении и пишет рядом с исходником в raw/.

Ограничения: только http/https на стандартных портах; адрес хоста должен быть публичным
(повторное разрешение имени самим HTTP-клиентом не контролируется); до MAX_REDIRECTS
редиректов, каждый адрес проверяется заново; тайм-аут; лимит размера; типы HTML, PDF,
текст. Редиректы внутри Firecrawl сервер не контролирует, только записывает итоговый URL.
Страница, текст которой не извлечён ни напрямую, ни через Firecrawl, получает статус
«недоступен» и не сохраняется; владелец сохраняет её вручную в workspace/incoming.
"""
from __future__ import annotations

import bisect
import codecs
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

from mcp_web_search.web_record_store import (
    RECORD_ID_FULL_RE, RecordStore, StoreError, canonical_json, sha256_of_record,
)

PAGE_VERSION = "0.6.0"
PAGE_SCHEMA = "page-2"
PAGE_SCHEMAS = {"page-1", "page-2"}
PAGES_DIR = "pages"
PAGE_ID_RE = re.compile(r"^P-\d{8}-\d{6}-[0-9a-f]{6}$")
MAX_BYTES = 10_000_000
MAX_REDIRECTS = 5
TIMEOUT_SECONDS = 30.0
DEADLINE_SECONDS = 90.0
MIN_HTML_TEXT = 200
MAX_EXCERPT = 2000
MIN_EXCERPT = 5
MAX_LOCATIONS = 5
CONTEXT_CHARS = 200
MAX_READ_CHARS = 50_000
USER_AGENT = "Mozilla/5.0 (compatible; product-agent-page-fetch/0.5)"
HTML_TYPES = {"text/html", "application/xhtml+xml"}
TEXT_TYPES = {"text/plain"}
PDF_TYPES = {"application/pdf", "application/x-pdf"}
REDIRECT_CODES = {301, 302, 303, 307, 308}
UNAVAILABLE_HINT = "страницу можно сохранить вручную в workspace/incoming"

FIRECRAWL_URL = "https://api.firecrawl.dev/v2/scrape"
FIRECRAWL_KEY_ENV = "FIRECRAWL_API_KEY"
FIRECRAWL_TIMEOUT_MS = 60_000          # срок загрузки страницы на стороне Firecrawl
FIRECRAWL_HTTP_TIMEOUT = 120.0         # тайм-аут HTTP-запроса к Firecrawl
FIRECRAWL_MAX_RESPONSE = 3 * MAX_BYTES  # rawHtml + markdown + метаданные в одном JSON
FIRECRAWL_ONLY_MAIN = False            # весь текст страницы: выдержка может быть вне «main»
VIEWS = ("text", "markdown")

SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "head", "iframe",
             "object", "canvas", "math"}
BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "dl", "dt", "dd", "h1", "h2", "h3", "h4",
              "h5", "h6", "tr", "td", "th", "table", "thead", "tbody", "tfoot", "caption",
              "section", "article", "header", "footer", "nav", "aside", "main", "blockquote",
              "pre", "figure", "figcaption", "hr", "address", "details", "summary", "form",
              "fieldset", "title", "body", "html"}


class PageUnavailable(Exception):
    """Загрузка или извлечение не удались; code — машинный код причины."""

    def __init__(self, code: str, msg: str, **extra):
        super().__init__(msg)
        self.code = code
        self.extra = extra


# проверка адреса

def default_resolver(host: str, port: int) -> list:
    return [ai[4][0] for ai in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def check_url(url: str, resolver: Callable = default_resolver) -> str:
    """Разрешённый адрес для загрузки или PageUnavailable(not_allowed_url)."""
    if not isinstance(url, str) or not url.strip() or len(url) > 2000:
        raise PageUnavailable("not_allowed_url", "пустой или слишком длинный URL")
    url = url.strip()
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        raise PageUnavailable("not_allowed_url", "URL не разбирается") from None
    if p.scheme not in ("http", "https"):
        raise PageUnavailable("not_allowed_url", f"схема {p.scheme or '—'} не разрешена")
    if not p.hostname:
        raise PageUnavailable("not_allowed_url", "в URL нет хоста")
    if p.username or p.password:
        raise PageUnavailable("not_allowed_url", "учётные данные в URL не разрешены")
    if port not in (None, 80, 443):
        raise PageUnavailable("not_allowed_url", f"порт {port} не разрешён")
    host = p.hostname.lower()
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise PageUnavailable("not_allowed_url", "локальный хост не разрешён")
    try:
        ips = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            ips = [ipaddress.ip_address(a.split("%")[0]) for a in
                   resolver(host, port or (443 if p.scheme == "https" else 80))]
        except (OSError, ValueError) as e:
            raise PageUnavailable("connect", f"имя хоста не разрешается ({type(e).__name__})") \
                from None
    if not ips:
        raise PageUnavailable("connect", "имя хоста не разрешается")
    for ip in ips:
        if not ip.is_global or ip.is_multicast:
            raise PageUnavailable("not_allowed_url", "адрес хоста не публичный")
    return url


# загрузка

def _media_type(ct: str) -> str:
    return (ct or "").split(";")[0].strip().lower()


def _kind(media: str, head: bytes) -> Optional[str]:
    if media in PDF_TYPES or (media in ("", "application/octet-stream")
                              and head.startswith(b"%PDF-")):
        return "pdf"
    if media in HTML_TYPES:
        return "html"
    if media in TEXT_TYPES:
        return "text"
    return None


def fetch(url: str, *, client=None, resolver: Callable = default_resolver,
          max_bytes: int = MAX_BYTES, clock: Callable = time.monotonic) -> dict:
    """Загрузка с ручной обработкой редиректов. Возвращает dict или PageUnavailable."""
    import httpx
    own = client is None
    if own:
        client = httpx.Client(follow_redirects=False, timeout=TIMEOUT_SECONDS)
    start = clock()
    chain = []
    try:
        current = check_url(url, resolver)
        for _ in range(MAX_REDIRECTS + 1):
            chain.append(current)
            try:
                with client.stream("GET", current, headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml,application/pdf,"
                                  "text/plain;q=0.9,*/*;q=0.1"}) as r:
                    status = r.status_code
                    if status in REDIRECT_CODES:
                        loc = r.headers.get("location")
                        if not loc:
                            raise PageUnavailable("http_error", f"редирект {status} без Location",
                                                  http_status=status)
                        current = check_url(urljoin(current, loc), resolver)
                        continue
                    if status != 200:
                        code = "blocked" if status in (401, 403, 429, 451) else "http_error"
                        raise PageUnavailable(code, f"HTTP {status}", http_status=status)
                    ct = r.headers.get("content-type", "")
                    clen = r.headers.get("content-length")
                    if clen and clen.isdigit() and int(clen) > max_bytes:
                        raise PageUnavailable("too_large", f"размер {clen} байт больше "
                                              f"{max_bytes}", http_status=status)
                    media = _media_type(ct)
                    if media and media not in HTML_TYPES | TEXT_TYPES | PDF_TYPES | \
                            {"application/octet-stream"}:
                        raise PageUnavailable("type_not_allowed", f"тип {media} не разрешён",
                                              http_status=status)
                    buf = bytearray()
                    for chunk in r.iter_bytes():
                        buf += chunk
                        if len(buf) > max_bytes:
                            raise PageUnavailable("too_large", f"размер больше {max_bytes} байт",
                                                  http_status=status)
                        if clock() - start > DEADLINE_SECONDS:
                            raise PageUnavailable("timeout", "общий срок загрузки истёк",
                                                  http_status=status)
                    body = bytes(buf)
                    kind = _kind(media, body[:8])
                    if kind is None:
                        raise PageUnavailable("type_not_allowed",
                                              f"тип {media or 'не указан'} не разрешён",
                                              http_status=status)
                    return {"final_url": current, "redirects": chain[:-1],
                            "http_status": status, "content_type": ct, "kind": kind,
                            "body": body}
            except httpx.TimeoutException:
                raise PageUnavailable("timeout", "тайм-аут загрузки") from None
            except httpx.HTTPError as e:
                raise PageUnavailable("connect", f"сбой соединения ({type(e).__name__})") \
                    from None
        raise PageUnavailable("too_many_redirects", f"больше {MAX_REDIRECTS} редиректов")
    finally:
        if own:
            client.close()


# извлечение текста

def _decode(body: bytes, content_type: str, html: bool) -> str:
    if body.startswith(codecs.BOM_UTF8):
        return body[3:].decode("utf-8", errors="replace")
    enc = None
    m = re.search(r"charset=[\"']?([\w.:-]+)", content_type or "", re.I)
    if m:
        enc = m.group(1)
    elif html:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w.:-]+)", body[:8192], re.I)
        if m:
            enc = m.group(1).decode("ascii", "ignore")
    for e in ([enc] if enc else []) + ["utf-8"]:
        try:
            return body.decode(e)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("cp1252", errors="replace")


def _clean_lines(raw: str) -> str:
    lines = [" ".join(line.split()) for line in raw.split("\n")]
    return "\n".join(line for line in lines if line)


def html_text(body: bytes, content_type: str = "") -> str:
    from lxml import etree, html as lhtml
    text = _decode(body, content_type, True)
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    if not text.strip():
        return ""
    try:
        doc = lhtml.document_fromstring(text)
    except (etree.ParserError, ValueError):
        return ""
    # Комментарии и инструкции: текст отбросить, «хвост» после них сохранить.
    for c in list(doc.iter(etree.Comment, etree.ProcessingInstruction)):
        parent = c.getparent()
        if parent is None:
            continue
        prev = c.getprevious()
        if c.tail:
            if prev is not None:
                prev.tail = (prev.tail or "") + c.tail
            else:
                parent.text = (parent.text or "") + c.tail
        parent.remove(c)
    out, skip = [], 0
    for ev, el in etree.iterwalk(doc, events=("start", "end")):
        tag = el.tag.lower() if isinstance(el.tag, str) else None
        if ev == "start":
            if tag in SKIP_TAGS:
                skip += 1
                continue
            if skip or tag is None:
                continue
            if tag in BLOCK_TAGS:
                out.append("\n")
            if el.text:
                out.append(el.text)
        else:
            if tag in SKIP_TAGS:
                skip -= 1
            elif not skip and tag in BLOCK_TAGS:
                out.append("\n")
            if not skip and el.tail:
                out.append(el.tail)
    return _clean_lines("".join(out))


def pdf_text(body: bytes) -> tuple:
    """(текст, смещения начала страниц). Пустой текст — нет текстового слоя."""
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    try:
        reader = PdfReader(io.BytesIO(body))
        if reader.is_encrypted:
            raise PageUnavailable("no_text", "PDF зашифрован")
        parts, starts, pos = [], [], 0
        for page in reader.pages:
            t = _clean_lines(page.extract_text() or "")
            starts.append(pos)
            parts.append(t)
            pos += len(t) + 2
    except PageUnavailable:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, OSError) as e:
        raise PageUnavailable("no_text", f"PDF не читается ({type(e).__name__})") from None
    return "\n\n".join(parts), starts


def extract(kind: str, body: bytes, content_type: str) -> dict:
    """{text, pdf_page_starts?, extractor} или PageUnavailable(no_text)."""
    if kind == "pdf":
        import pypdf
        text, starts = pdf_text(body)
        if not text.strip():
            raise PageUnavailable("no_text", "в PDF нет текстового слоя")
        return {"text": text, "pdf_page_starts": starts,
                "extractor": {"name": "pypdf", "version": pypdf.__version__}}
    if kind == "html":
        import lxml
        text = html_text(body, content_type)
        if len(text) < MIN_HTML_TEXT:
            raise PageUnavailable("no_text", f"без браузера извлечено {len(text)} символов "
                                  "текста; вероятно, страница требует JavaScript")
        return {"text": text, "extractor": {"name": "lxml", "version": lxml.__version__}}
    text = _clean_lines(_decode(body, content_type, False))
    if not text:
        raise PageUnavailable("no_text", "пустой текст")
    return {"text": text, "extractor": {"name": "decode", "version": PAGE_VERSION}}


# markdown → текст

_MD_ESC = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~<])")
_MD_HOLD = re.compile("(\\d+)")
_MD_URL = r"\((?:[^()\s]|\([^()\s]*\))*(?:\s+\"[^\"]*\")?\)"
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]" + _MD_URL)
_MD_LINK = re.compile(r"\[([^\]]*)\]" + _MD_URL)
_MD_REFLINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_MD_EMPH = [re.compile(p) for p in (
    r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*", r"___(?=\S)(.+?)(?<=\S)___",
    r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"__(?=\S)(.+?)(?<=\S)__", r"~~(?=\S)(.+?)(?<=\S)~~",
    r"(?<![\w*])\*(?=\S)(.+?)(?<=\S)\*(?![\w*])", r"(?<![\w_])_(?=\S)(.+?)(?<=\S)_(?![\w_])")]
_MD_TABLE_SEP = re.compile(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?")
_MD_HR = re.compile(r"([-*_])(\s*\1){2,}")


def markdown_text(md: str) -> str:
    """Плоский текст из markdown: разметка снята, текст ссылок и подписи картинок сохранены.

    Нужен для дословной проверки выдержек: «**12 %**» и «[отчёт](url)» в markdown
    должны совпадать с выдержкой «12 %», «отчёт». Ячейки таблиц — через пробел.
    """
    held: list = []

    def hold(m):
        held.append(m.group(1))
        return f"{len(held) - 1}"

    s = md.replace("\r\n", "\n").replace("\r", "\n")
    s = _MD_ESC.sub(hold, s)
    lines, fence = [], False
    for line in s.split("\n"):
        st = line.strip()
        if st.startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            lines.append(line)
            continue
        if ("|" in st and _MD_TABLE_SEP.fullmatch(st)) or _MD_HR.fullmatch(st) or \
                re.fullmatch(r"=+", st) or re.fullmatch(r"\[[^\]]+\]:\s*\S+.*", st):
            continue  # разделитель таблицы, линия, подчёркивание заголовка, сноска-ссылка
        line = re.sub(r"^\s*(?:>\s?)+", "", line)
        if re.match(r"^\s{0,3}#{1,6}\s", line):
            line = re.sub(r"\s+#+\s*$", "", re.sub(r"^\s{0,3}#{1,6}\s+", "", line))
        line = re.sub(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+(?:\[[ xX]\]\s+)?", "", line)
        if st.startswith("|") and st.count("|") >= 2:
            line = " ".join(c.strip() for c in line.strip().strip("|").split("|"))
        lines.append(line)
    s = "\n".join(lines)
    s = _MD_IMAGE.sub(r"\1", s)
    for _ in range(3):  # вложенные ссылки [![…](…)](…) и т. п.
        s2 = _MD_REFLINK.sub(r"\1", _MD_LINK.sub(r"\1", s))
        if s2 == s:
            break
        s = s2
    s = re.sub(r"<(https?://[^>\s]+)>", r"\1", s)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</?[A-Za-z][\w-]*(?:\s[^<>\n]*)?/?>", "", s)
    s = re.sub(r"``(.+?)``", r"\1", s)
    s = re.sub(r"`([^`\n]+)`", r"\1", s)
    for pat in _MD_EMPH:
        s = pat.sub(r"\1", s)
    s = _MD_HOLD.sub(lambda m: held[int(m.group(1))], s)
    return _clean_lines(s)


# Firecrawl

def firecrawl_key() -> Optional[str]:
    return os.environ.get(FIRECRAWL_KEY_ENV) or None


def firecrawl_scrape(url: str, key: str, *, client=None,
                     resolver: Callable = default_resolver) -> dict:
    """Загрузка через Firecrawl scrape API: dict как у fetch() плюс markdown и firecrawl.

    Адрес проверяется check_url до отправки. Ошибка — PageUnavailable с кодом
    firecrawl_error | firecrawl_limit | firecrawl_timeout | blocked | http_error |
    too_large | no_text; extra['sent'] — запрос ушёл в Firecrawl (кредит мог списаться).
    Ключ не попадает в сообщения.
    """
    import httpx
    url = check_url(url, resolver)

    def fail(code, msg, **extra):
        return PageUnavailable(code, msg.replace(key, "***"), **extra)

    own = client is None
    if own:
        client = httpx.Client(follow_redirects=False, timeout=FIRECRAWL_HTTP_TIMEOUT)
    body = {"url": url, "formats": ["markdown", "rawHtml"],
            "onlyMainContent": FIRECRAWL_ONLY_MAIN, "timeout": FIRECRAWL_TIMEOUT_MS,
            "maxAge": 0}
    try:
        try:
            r = client.post(FIRECRAWL_URL, json=body, timeout=FIRECRAWL_HTTP_TIMEOUT,
                            headers={"Authorization": f"Bearer {key}",
                                     "Content-Type": "application/json"})
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise fail("firecrawl_error", f"Firecrawl: соединение не установлено "
                       f"({type(e).__name__})", sent=False) from None
        except httpx.TimeoutException:
            raise fail("firecrawl_timeout", "Firecrawl: тайм-аут ответа", sent=True) from None
        except httpx.HTTPError as e:
            raise fail("firecrawl_error", f"Firecrawl: ответ не получен ({type(e).__name__})",
                       sent=True) from None
        raw = r.content
        if r.status_code != 200:
            detail = ""
            try:
                err = r.json().get("error")
                if isinstance(err, str):
                    detail = ": " + " ".join(err.split())[:200]
            except (ValueError, AttributeError):
                pass
            code = {402: "firecrawl_limit", 429: "firecrawl_limit",
                    408: "firecrawl_timeout"}.get(r.status_code, "firecrawl_error")
            what = {402: "кредиты исчерпаны", 429: "превышен лимит запросов",
                    401: "ключ не принят", 403: "ключ не принят",
                    408: "тайм-аут загрузки страницы"}.get(r.status_code, "ошибка")
            raise fail(code, f"Firecrawl: {what} (HTTP {r.status_code}){detail}", sent=True)
        if len(raw) > FIRECRAWL_MAX_RESPONSE:
            raise fail("too_large", f"Firecrawl: ответ больше {FIRECRAWL_MAX_RESPONSE} байт",
                       sent=True)
        try:
            j = r.json()
        except ValueError:
            raise fail("firecrawl_error", "Firecrawl: тело ответа не JSON", sent=True) from None
        data = j.get("data") if isinstance(j, dict) else None
        if not isinstance(j, dict) or j.get("success") is not True or not isinstance(data, dict):
            raise fail("firecrawl_error", "Firecrawl: неожиданная структура ответа", sent=True)
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        status = meta.get("statusCode")
        status = status if isinstance(status, int) and not isinstance(status, bool) else None
        if status is not None and status != 200:
            code = "blocked" if status in (401, 403, 429, 451) else "http_error"
            raise fail(code, f"Firecrawl: сайт вернул HTTP {status}", sent=True,
                       http_status=status)
        md, html = data.get("markdown"), data.get("rawHtml")
        if not isinstance(md, str) or not md.strip() or not isinstance(html, str):
            raise fail("no_text", "Firecrawl не вернул текст страницы", sent=True,
                       http_status=status)
        html_bytes = html.encode("utf-8")
        if len(html_bytes) > MAX_BYTES:
            raise fail("too_large", f"Firecrawl: rawHtml больше {MAX_BYTES} байт", sent=True,
                       http_status=status)
        final = meta.get("url") or meta.get("sourceURL") or url
        ct = meta.get("contentType")
        info = {k: meta.get(src) for k, src in (
            ("scrape_id", "scrapeId"), ("credits_used", "creditsUsed"),
            ("cache_state", "cacheState"), ("cached_at", "cachedAt"))
            if meta.get(src) is not None}
        return {"final_url": final if isinstance(final, str) else url, "redirects": [],
                "http_status": status, "kind": "html",
                "content_type": ct if isinstance(ct, str) and ct else "text/html; charset=utf-8",
                "body": html_bytes, "markdown": md, "firecrawl": info}
    finally:
        if own:
            client.close()


def extract_firecrawl(fetched: dict) -> dict:
    """{text, markdown, extractor}: текст — markdown Firecrawl со снятой разметкой."""
    md = fetched["markdown"]
    text = markdown_text(md)
    if not text:
        raise PageUnavailable("no_text", "Firecrawl: после снятия разметки текст пуст",
                              sent=True, http_status=fetched.get("http_status"))
    return {"text": text, "markdown": md,
            "extractor": {"name": "firecrawl", "api": "v2/scrape",
                          "formats": ["markdown", "rawHtml"],
                          "only_main_content": FIRECRAWL_ONLY_MAIN,
                          "text_from": "markdown", "markdown_text_version": PAGE_VERSION}}


# выдержка

_QUOTES = dict.fromkeys("«»„“”‟″〝〞＂", '"')
_QUOTES.update(dict.fromkeys("‘’‚‛′＇`", "'"))
_DASHES = dict.fromkeys("‐‑‒–—―−﹘﹣－", "-")
_DROP = set("­​‌‍⁠﻿")
_DIGITS = set("0123456789")


def normalize(text: str) -> tuple:
    """(нормализованная строка, индексы исходных символов).

    Пробелы любого вида — один пробел; кавычки и тире — к одному виду; нижний регистр;
    пробел-разделитель разрядов (группа из 3 цифр) убирается; запятая между цифрами —
    точка. Мягкие переносы и символы нулевой ширины удаляются.
    """
    chars, idx = [], []
    space = True
    for i, ch in enumerate(text):
        if ch in _DROP:
            continue
        if ch.isspace():
            if not space:
                chars.append(" ")
                idx.append(i)
                space = True
            continue
        space = False
        ch = _QUOTES.get(ch) or _DASHES.get(ch) or ch
        low = ch.lower()
        chars.append(low if len(low) == 1 else ch)
        idx.append(i)
    if chars and chars[-1] == " ":
        chars.pop()
        idx.pop()
    n = len(chars)

    def group3(j):  # chars[j] — разделитель, за ним ровно 3 цифры
        return j + 3 < n and all(x in _DIGITS for x in chars[j + 1:j + 4]) and \
            (j + 4 >= n or chars[j + 4] not in _DIGITS)

    # Разделители разрядов «,» и «.»: серия «,ddd» перед «.d» (1,234.5) или «.ddd» перед
    # «,d» (1.234,5), либо две и более одинаковых групп подряд (1,234,567).
    drop = set()
    k = 0
    while k < n:
        c = chars[k]
        if c in ",." and k and chars[k - 1] in _DIGITS and group3(k):
            j, run = k, []
            while j < n and chars[j] == c and group3(j):
                run.append(j)
                j += 4
            other = "." if c == "," else ","
            if len(run) >= 2 or (j + 1 < n and chars[j] == other and chars[j + 1] in _DIGITS):
                drop.update(run)
            k = j
            continue
        k += 1
    out_c, out_i = [], []
    for k, c in enumerate(chars):
        if k in drop:
            continue
        prev_digit = bool(out_c) and out_c[-1] in _DIGITS
        if c == " " and prev_digit and group3(k):
            continue
        if c == "," and prev_digit and k + 1 < n and chars[k + 1] in _DIGITS:
            c = "."
        out_c.append(c)
        out_i.append(idx[k])
    return "".join(out_c), out_i


def find_excerpt(text: str, excerpt: str, pdf_page_starts: Optional[list] = None) -> dict:
    if not isinstance(excerpt, str):
        raise ValueError("excerpt: ожидалась строка")
    ex, _ = normalize(excerpt)
    if len(ex) < MIN_EXCERPT or len(excerpt) > MAX_EXCERPT:
        raise ValueError(f"excerpt: от {MIN_EXCERPT} до {MAX_EXCERPT} символов")
    norm, idx = normalize(text)
    locs, pos, count = [], 0, 0
    while True:
        s = norm.find(ex, pos)
        if s < 0:
            break
        count += 1
        if len(locs) < MAX_LOCATIONS:
            a, b = idx[s], idx[s + len(ex) - 1] + 1
            loc = {"start": a, "end": b, "line": text.count("\n", 0, a) + 1,
                   "matched_text": text[a:b],
                   "context": text[max(0, a - CONTEXT_CHARS):b + CONTEXT_CHARS]}
            if pdf_page_starts:
                loc["pdf_page"] = bisect.bisect_right(pdf_page_starts, a)
            locs.append(loc)
        pos = s + 1
    return {"found": count > 0, "matches": count, "locations": locs,
            "status": "found" if count else "not_found"}


# хранилище страниц

class PageStore:
    """Страницы рядом с веб-записями; журнал общий с RecordStore."""

    def __init__(self, store: RecordStore):
        self.store = store
        self.root = store.web_root / PAGES_DIR

    def _rel(self, path: Path) -> str:
        return self.store._rel(path)

    def save(self, *, task_id: str, source_ref: str, source_url: str, fetched: dict,
             extracted: dict, retrieval: Optional[dict] = None) -> dict:
        now = datetime.now().astimezone()
        page_id = f"P-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        day = self.root / f"{now:%Y-%m-%d}"
        day.mkdir(parents=True, exist_ok=True)
        src = day / f"{page_id}.src"
        txt = day / f"{page_id}.txt"
        mdp = day / f"{page_id}.md"
        meta_path = day / f"{page_id}.json"
        body = fetched["body"]
        text_bytes = extracted["text"].encode("utf-8")
        md = extracted.get("markdown")
        md_bytes = md.encode("utf-8") if md is not None else None
        meta = {
            "schema": PAGE_SCHEMA, "server_version": PAGE_VERSION, "page_id": page_id,
            "task_id": task_id, "source_ref": source_ref, "source_url": source_url,
            "final_url": fetched["final_url"], "redirects": fetched["redirects"],
            "http_status": fetched["http_status"], "content_type": fetched["content_type"],
            "kind": fetched["kind"], "fetched_at": now.isoformat(timespec="seconds"),
            "bytes_len": len(body), "bytes_sha256": _sha(body),
            "source_path": self._rel(src), "text_path": self._rel(txt),
            "text_sha256": _sha(text_bytes), "text_chars": len(extracted["text"]),
            "extractor": extracted["extractor"],
            "pdf_page_starts": extracted.get("pdf_page_starts"),
            "retrieval": retrieval or {"via": "direct", "third_party": False,
                                       "js_rendered": False},
            "markdown_path": self._rel(mdp) if md_bytes is not None else None,
            "markdown_sha256": _sha(md_bytes) if md_bytes is not None else None,
            "markdown_chars": len(md) if md is not None else None,
        }
        meta["sha256"] = sha256_of_record(meta)
        files = [(src, body), (txt, text_bytes)]
        if md_bytes is not None:
            files.append((mdp, md_bytes))
        files.append((meta_path, json.dumps(meta, ensure_ascii=False, indent=2,
                                            sort_keys=True).encode("utf-8")))
        written = []
        try:
            for path, data in files:
                _atomic_write(path, data)
                written.append(path)
            self.store._append_ledger({
                "status": "page_saved", "page_id": page_id, "path": self._rel(meta_path),
                "sha256": meta["sha256"], "retrieved_at": meta["fetched_at"],
                "task_id": task_id, "source": source_ref, "url": fetched["final_url"]})
        except Exception as exc:
            for path in written:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise StoreError(f"Не удалось сохранить страницу: {exc}") from exc
        return meta

    def log_failure(self, *, task_id: str, source_ref: str, url: Optional[str], code: str,
                    message: str, http_status=None, via: Optional[str] = None) -> None:
        entry = {
            "status": "page_failed", "page_id": None, "path": None, "sha256": None,
            "retrieved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "task_id": task_id, "source": source_ref, "url": url, "reason_code": code,
            "error": message[:300], "http_status": http_status}
        if via:
            entry["via"] = via
        try:
            self.store._append_ledger(entry)
        except Exception:
            pass

    def _entries(self) -> tuple:
        known, problems = {}, []
        for n, line in enumerate(self.store.ledger_lines(), 1):
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue  # строку-не-JSON сообщает сверка веб-записей
            if not isinstance(e, dict) or e.get("status") != "page_saved":
                continue
            pid = e.get("page_id")
            if not isinstance(pid, str) or not PAGE_ID_RE.match(pid):
                problems.append(f"ledger:{n}: неверный page_id")
                continue
            if pid in known:
                problems.append(f"{pid}: дубликат в журнале")
                continue
            known[pid] = e
        return known, problems

    def _inside(self, rel) -> Optional[Path]:
        if not isinstance(rel, str):
            return None
        path = (self.store.vault_root / rel).resolve()
        return path if any(root / PAGES_DIR in path.parents for root in self.store.roots) else None

    def load(self, page_id: str, entry: Optional[dict] = None, view: str = "text") -> tuple:
        """(meta|None, содержимое|None, проблемы).

        view="text" — плоский текст (.txt); view="markdown" — markdown (.md), если он есть
        (иначе содержимое None без отдельной проблемы). Хэши проверяются у всех файлов.
        """
        if entry is None:
            entry = self._entries()[0].get(page_id)
            if entry is None:
                return None, None, [f"{page_id}: страница не найдена в журнале"]
        problems = []
        mp = self._inside(entry.get("path"))
        if mp is None:
            return None, None, [f"{page_id}: путь журнала вне каталога страниц"]
        if not mp.is_file():
            return None, None, [f"{page_id}: файл метаданных отсутствует"]
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None, None, [f"{page_id}: метаданные не JSON"]
        if not isinstance(meta, dict):
            return None, None, [f"{page_id}: метаданные должны быть объектом"]
        if sha256_of_record(meta) != entry.get("sha256") or meta.get("sha256") != \
                entry.get("sha256"):
            problems.append(f"{page_id}: хэш метаданных не совпадает")
        if meta.get("page_id") != page_id or meta.get("schema") not in PAGE_SCHEMAS:
            problems.append(f"{page_id}: page_id или схема в файле иные")
        # Old metadata is signed. Map its original logical path to the ledger location.
        def asset(key):
            rel = meta.get(key)
            if not isinstance(rel, str):
                return None
            for folder in ("web_search", "web_search_personal"):
                prefix = Path("workspace") / folder / PAGES_DIR
                if Path(rel).is_relative_to(prefix):
                    part = Path(rel).relative_to(prefix)
                    if part.parent != Path(mp.parent.name) or part.stem != page_id:
                        return None
                    return self._inside(str(mp.parent / part.name))
            return self._inside(rel)

        sp, tp = asset("source_path"), asset("text_path")
        text = None
        if sp is None or not sp.is_file():
            problems.append(f"{page_id}: исходник отсутствует")
        elif _sha(sp.read_bytes()) != meta.get("bytes_sha256"):
            problems.append(f"{page_id}: хэш исходника не совпадает")
        if tp is None or not tp.is_file():
            problems.append(f"{page_id}: текст отсутствует")
        else:
            raw = tp.read_bytes()
            if _sha(raw) != meta.get("text_sha256"):
                problems.append(f"{page_id}: хэш текста не совпадает")
            else:
                text = raw.decode("utf-8", errors="replace")
        markdown = None
        if meta.get("markdown_path") is not None or meta.get("markdown_sha256") is not None:
            mdp = asset("markdown_path")
            if mdp is None or not mdp.is_file():
                problems.append(f"{page_id}: markdown отсутствует")
            else:
                raw = mdp.read_bytes()
                if _sha(raw) != meta.get("markdown_sha256"):
                    problems.append(f"{page_id}: хэш markdown не совпадает")
                else:
                    markdown = raw.decode("utf-8", errors="replace")
        return meta, markdown if view == "markdown" else text, problems

    def for_record(self, record_id: str) -> list:
        known, _ = self._entries()
        out = []
        for pid, e in known.items():
            src = e.get("source") or ""
            if src.split("#")[0] == record_id:
                meta, _, pr = self.load(pid, e)
                out.append({"page_id": pid, "source_ref": src,
                            "fetched_at": e.get("retrieved_at"), "url": e.get("url"),
                            "kind": (meta or {}).get("kind"), "via": _via(meta),
                            "integrity_ok": not pr, "problems": pr})
        return out

    def check(self, record_ids: Optional[list] = None) -> dict:
        known, problems = self._entries()
        rows = []
        for pid, e in known.items():
            src = e.get("source") or ""
            if record_ids is not None and src.split("#")[0] not in record_ids:
                continue
            meta, _, pr = self.load(pid, e)
            rid = src.split("#")[0]
            if not RECORD_ID_FULL_RE.match(rid) or rid not in self.store._ledger_entries()[0]:
                pr.append(f"{pid}: исходная веб-запись {src} не найдена в журнале")
            rows.append({"page_id": pid, "source_ref": src,
                         "state": "ok" if not pr else "problem", "problems": pr})
        orphans = []
        if record_ids is None:
            for f in (p for root in self.store.roots for p in (root / PAGES_DIR).rglob("*")):
                if f.is_file() and not f.name.startswith(".") and \
                        f.name.split(".")[0] not in known:
                    orphans.append(self._rel(f))
        return {"checked": len(rows), "pages": rows, "ledger_problems": problems,
                "orphan_files": sorted(orphans),
                "all_ok": not problems and not orphans and all(r["state"] == "ok"
                                                                for r in rows)}


def _sha(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _via(meta: Optional[dict]) -> Optional[str]:
    """Способ получения страницы; у page-1 поля retrieval нет — это прямая загрузка."""
    if not meta:
        return None
    r = meta.get("retrieval")
    return r.get("via") if isinstance(r, dict) else "direct"


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            raise StoreError("файл уже существует")
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


# операции

def page_fetch(store: RecordStore, pages: PageStore, task_id: str, record_id: str,
               citation_number: int, *, client=None,
               resolver: Callable = default_resolver) -> dict:
    """Загрузка источника record_id#n. task_id проверяет вызывающий."""
    ref = f"{record_id}#{citation_number}"
    try:
        rec = store.read(record_id, citation_number)
    except LookupError as e:
        code = "invalid_argument" if "ожидалось" in str(e) else "not_found"
        return {"outcome": "not_applied", "error": {"code": code, "message": str(e)}}
    except StoreError as e:
        return {"outcome": "not_applied",
                "error": {"code": "operation_incomplete", "message": str(e)}}
    if not rec["integrity_ok"]:
        return {"outcome": "not_applied", "error": {
            "code": "integrity_failed",
            "message": "целостность веб-записи не подтверждена: " + "; ".join(rec["problems"])}}
    url = rec["citation"]["url"]
    retrieval = {"via": "direct", "third_party": False, "js_rendered": False}
    firecrawl = "not_needed"  # not_needed | not_configured | failed | used
    direct = None
    try:
        fetched = fetch(url, client=client, resolver=resolver)
        try:
            extracted = extract(fetched["kind"], fetched["body"], fetched["content_type"])
        except PageUnavailable as e:
            # Резерв только для HTML без текста (вероятно, JS); blocked/http_error и прочие
            # отказы прямой загрузки сюда не попадают.
            if e.code != "no_text" or fetched["kind"] != "html":
                raise
            key = firecrawl_key()
            if not key:
                firecrawl = "not_configured"
                raise
            direct = {"reason_code": e.code, "reason": str(e),
                      "final_url": fetched["final_url"], "redirects": fetched["redirects"],
                      "http_status": fetched["http_status"],
                      "content_type": fetched["content_type"],
                      "bytes_len": len(fetched["body"]),
                      "bytes_sha256": _sha(fetched["body"])}
            firecrawl = "failed"
            fetched = firecrawl_scrape(fetched["final_url"], key, client=client,
                                       resolver=resolver)
            extracted = extract_firecrawl(fetched)
            firecrawl = "used"
            retrieval = {"via": "firecrawl", "third_party": True, "js_rendered": True,
                         "service": urlsplit(FIRECRAWL_URL).hostname, "endpoint": FIRECRAWL_URL,
                         "requested_url": direct["final_url"], "direct_attempt": direct,
                         **fetched.get("firecrawl", {})}
    except PageUnavailable as e:
        msg = str(e)
        if firecrawl == "failed":
            msg = f"прямая загрузка: {direct['reason']}; {msg}"
        pages.log_failure(task_id=task_id, source_ref=ref, url=url, code=e.code,
                          message=msg, http_status=e.extra.get("http_status"),
                          via="firecrawl" if firecrawl == "failed" else None)
        data = {"status": "unavailable", "reason_code": e.code, "reason": msg,
                "source_ref": ref, "url": url, "http_status": e.extra.get("http_status"),
                "firecrawl": firecrawl, "hint": UNAVAILABLE_HINT}
        warnings = ["страница не сохранена; " + UNAVAILABLE_HINT]
        if firecrawl == "not_configured":
            warnings.append(f"резервная загрузка через Firecrawl не настроена (нет "
                            f"{FIRECRAWL_KEY_ENV} в окружении сервера)")
        if firecrawl == "failed":
            data["direct_reason_code"] = direct["reason_code"]
            if e.extra.get("sent", True):
                warnings.append("запрос к Firecrawl мог израсходовать кредит; "
                                "автоматически не повторять")
        return {"outcome": "not_applied",
                "error": {"code": "page_unavailable", "message": msg},
                "data": data, "warnings": warnings}
    try:
        meta = pages.save(task_id=task_id, source_ref=ref, source_url=url, fetched=fetched,
                          extracted=extracted, retrieval=retrieval)
    except StoreError as e:
        pages.log_failure(task_id=task_id, source_ref=ref, url=url, code="store",
                          message=str(e), via=retrieval["via"])
        return {"outcome": "not_applied",
                "error": {"code": "operation_incomplete", "message": str(e)}}
    if firecrawl == "used":
        warnings = ["страница получена через сторонний сервис Firecrawl после выполнения "
                    "JavaScript: исходник (.src) — rawHtml от Firecrawl, а не ответ сайта "
                    "серверу; прямая загрузка дала no_text",
                    "текст (.txt) — markdown Firecrawl со снятой разметкой; дословность "
                    "выдержки проверяй web_page_excerpt_check"]
        if retrieval.get("cache_state") == "hit":
            warnings.append("Firecrawl отдал копию страницы из своего кэша")
    else:
        warnings = ["текст извлечён скриптом из сохранённого исходника; дословность выдержки "
                    "проверяй web_page_excerpt_check"]
    if meta["final_url"] != url:
        warnings.append("итоговый URL после редиректов отличается от URL источника")
    steps = ["загрузка", "извлечение текста", "запись и журнал"]
    if firecrawl == "used":
        steps = ["прямая загрузка (no_text)", "загрузка через Firecrawl",
                 "текст из markdown", "запись и журнал"]
    return {"outcome": "completed",
            "data": {"status": "available", "page_id": meta["page_id"], "source_ref": ref,
                     "url": url, "final_url": meta["final_url"], "via": retrieval["via"],
                     "redirects": meta["redirects"], "http_status": meta["http_status"],
                     "content_type": meta["content_type"], "kind": meta["kind"],
                     "bytes_len": meta["bytes_len"], "bytes_sha256": meta["bytes_sha256"],
                     "text_chars": meta["text_chars"], "sha256": meta["sha256"],
                     "fetched_at": meta["fetched_at"], "path": meta["text_path"],
                     "markdown_path": meta["markdown_path"],
                     "pdf_pages": len(meta["pdf_page_starts"] or []) or None},
            "completed_steps": steps, "warnings": warnings}


def _bad_page_id(page_id) -> Optional[dict]:
    if not isinstance(page_id, str) or not PAGE_ID_RE.match(page_id):
        return {"outcome": "not_applied", "error": {
            "code": "invalid_argument", "message": "page_id: ожидалось P-ГГГГММДД-ЧЧММСС-xxxxxx"}}
    return None


def _public_meta(meta: dict) -> dict:
    keep = ("page_id", "schema", "task_id", "source_ref", "source_url", "final_url",
            "redirects", "http_status", "content_type", "kind", "fetched_at", "bytes_len",
            "bytes_sha256", "text_sha256", "text_chars", "extractor", "source_path",
            "text_path", "markdown_path", "markdown_sha256", "markdown_chars", "retrieval",
            "sha256")
    out = {k: meta.get(k) for k in keep}
    out["via"] = _via(meta)
    out["pdf_pages"] = len(meta.get("pdf_page_starts") or []) or None
    return out


def page_read(pages: PageStore, page_id: str, offset: int = 0,
              max_chars: int = 20000, view: str = "text") -> dict:
    bad = _bad_page_id(page_id)
    if bad:
        return bad
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or \
            isinstance(max_chars, bool) or not isinstance(max_chars, int) or \
            not 1 <= max_chars <= MAX_READ_CHARS:
        return {"outcome": "not_applied", "error": {
            "code": "invalid_argument",
            "message": f"offset ≥ 0, max_chars 1..{MAX_READ_CHARS}"}}
    if view not in VIEWS:
        return {"outcome": "not_applied", "error": {
            "code": "invalid_argument", "message": f"view: одно из {', '.join(VIEWS)}"}}
    meta, text, problems = pages.load(page_id, view=view)
    if meta is None:
        code = "not_found" if any("не найдена" in p for p in problems) else \
            "operation_incomplete"
        return {"outcome": "not_applied", "error": {"code": code,
                                                    "message": "; ".join(problems)}}
    if view == "markdown" and meta.get("markdown_path") is None:
        return {"outcome": "not_applied", "error": {
            "code": "invalid_argument",
            "message": "у страницы нет markdown (есть только у страниц через Firecrawl); "
                       "используй view=text"}}
    data = {**_public_meta(meta), "view": view, "integrity_ok": not problems,
            "problems": problems, "trust": "недоверенный внешний материал"}
    if text is not None:
        data.update({"offset": offset, "text": text[offset:offset + max_chars],
                     "next_offset": offset + max_chars if offset + max_chars < len(text)
                     else None})
    out = {"outcome": "completed", "data": data}
    if problems:
        out["warnings"] = ["целостность страницы не подтверждена: " + "; ".join(problems)]
    return out


def excerpt_check(pages: PageStore, page_id: str, excerpt: str) -> dict:
    bad = _bad_page_id(page_id)
    if bad:
        return bad
    meta, text, problems = pages.load(page_id)
    if meta is None or problems or text is None:
        code = "not_found" if any("не найдена" in p for p in problems) else "integrity_failed"
        return {"outcome": "not_applied", "error": {
            "code": code, "message": "проверка не выполнена: " + "; ".join(problems)}}
    try:
        res = find_excerpt(text, excerpt, meta.get("pdf_page_starts"))
    except ValueError as e:
        return {"outcome": "not_applied", "error": {"code": "invalid_argument",
                                                    "message": str(e)}}
    warnings = ["found — дословное наличие выдержки в извлечённом тексте страницы, а не "
                "подтверждение утверждения"]
    if _via(meta) == "firecrawl":
        warnings.append("текст страницы — markdown Firecrawl со снятой разметкой (сторонний "
                        "сервис, после выполнения JavaScript)")
    if res["matches"] > 1:
        warnings.append(f"выдержка встречается {res['matches']} раз; уточни выдержку")
    if not res["found"]:
        warnings.append("выдержка не найдена: статус «подтверждено» по этой странице "
                        "невозможен")
    return {"outcome": "completed",
            "data": {"page_id": page_id, "source_ref": meta.get("source_ref"),
                     "final_url": meta.get("final_url"), "page_sha256": meta.get("sha256"),
                     "via": _via(meta),
                     "normalization": "пробелы, кавычки, тире, регистр, разделители разрядов, "
                                      "десятичная запятая",
                     **res},
            "warnings": warnings}
