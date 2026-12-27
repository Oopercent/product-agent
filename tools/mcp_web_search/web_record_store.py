"""web_record_store.py (v0.4.0)

Сохранение ответов веб-поиска как неизменяемых записей.
Только стандартная библиотека. Python 3.9+.

Файлы:
  <root>/workspace/web_search_personal/YYYY-MM-DD/<record_id>.json   запись (неизменяемая)
  <root>/workspace/web_search_personal/_ledger.jsonl                 журнал (только добавление)

Хэш записи:
  sha256 = SHA-256(canonical_json(запись без поля sha256))
  canonical_json: sort_keys=True, ensure_ascii=False, separators=(",", ":"), UTF-8.

Схема 2 (v0.3.0) добавляет task_id и sources[{n, url, title, date, material_type,
material_type_origin}]. Тип материала определяет модель поиска в том же ответе; при
недостатке данных — «не определён». Тип не доказывает достоверность. Записи схемы 1
читаются; тип для них не сохранялся. Ссылки record_id#n сохраняют прежний смысл.

Схема 3 (v0.4.0) связывает номера [n] текста с источниками (поле citation_link):
  native_citations / native_search_results — номера по родному списку API (как раньше);
  url_matched — модель указала URL для каждого номера в блоке product-agent-sources, номер
    сопоставлен с источником из annotations по URL; URL вне ответа API отклоняется;
  order_only — привязки нет, номера по порядку annotations: «нумерация не связана с текстом»;
  no_sources — источников в ответе нет.
Номера источников в схеме 3 строго возрастают, но могут идти с пропусками. Дополнительно
сохраняются truncated/finish_reason (обрезка по лимиту), unlinked_urls (источники
annotations без номера модели) и rejected_citations. Записи схем 1–2 читаются и сверяются
по прежним правилам; отметки привязки и обрезки для них вычисляются из сохранённого ответа.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit, urlunsplit

SCHEMA_VERSION = 3
SUPPORTED_SCHEMAS = (1, 2, 3)
SERVER_VERSION = "0.4.0"
LINK_NATIVE = "native_citations"
LINK_SEARCH_RESULTS = "native_search_results"
LINK_URL = "url_matched"
LINK_ORDER = "order_only"
LINK_NONE = "no_sources"
TRUNCATED_REASONS = {"length", "max_tokens"}
TEXT_CITE_RE = re.compile(r"\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]")
MAX_URL_LEN = 2000
SHARED = "workspace/web_search"
DEFAULT_WEB_DIR = SHARED + "_personal"
LEDGER_NAME = "_ledger.jsonl"
UNDETERMINED = "не определён"
MAX_MATERIAL_LEN = 80
from wikicore.legacy import NAMES
SOURCES_BLOCK_RE = re.compile(r"```(?:" + "|".join(NAMES) + r")-sources[ \t]*\r?\n(.*?)\r?\n```", re.S)
RECORD_ID_FULL_RE = re.compile(r"^(?:\d{8}-\d{6}-[0-9a-f]{6}|WEB-[0-9A-Za-z_-]+)$")
WEB_CITE_RE = re.compile(r"\b(\d{8}-\d{6}-[0-9a-f]{6}|WEB-[0-9A-Za-z_-]+)#(\d+)\b")
MAX_QUERY_LEN = 1000
MAX_RECORD_BYTES = 5_000_000
ALLOWED_PARAMS = {"search_recency_filter", "search_domain_filter", "web_search_options"}
SEARCH_TYPES = ("pro", "fast", "auto")
MAX_DOMAINS = 10
RECORD_ID_RE = re.compile(r"\b\d{8}-\d{6}-[0-9a-f]{6}\b")
DOMAIN_RE = re.compile(r"^-?[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")

# Шаблоны, которые нельзя отправлять во внешний поиск. Возможны ложные срабатывания.
BLOCK_PATTERNS = {
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "phone_ru": re.compile(r"(?<!\d)(?:\+7|8|7)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)"),
    "phone_intl": re.compile(r"\+\d[\d\s\-()]{9,}\d"),
    "card": re.compile(r"(?<!\d)(?:\d{4}[\s\-]){3}\d{4}(?!\d)"),
    "long_digits": re.compile(r"\d{11,}"),
}


class StoreError(RuntimeError):
    pass


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_of_record(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "sha256"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


@contextmanager
def _file_lock(path: Path):
    lock_path = path.with_name(path.name + ".product-agent.lock")
    fh = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def check_query(query: str, block_patterns: Optional[dict] = None) -> str:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Пустой запрос.")
    query = query.strip()
    if len(query) > MAX_QUERY_LEN:
        raise ValueError(f"Запрос длиннее {MAX_QUERY_LEN} символов.")
    for name, pattern in (block_patterns or BLOCK_PATTERNS).items():
        if pattern.search(query):
            raise ValueError(f"Запрос отклонён: найден шаблон '{name}'. Уберите персональные данные.")
    return query


def clean_params(allowed: Optional[Iterable] = None, **params: Any) -> dict:
    """Проверка фильтров. allowed — фильтры, проверенные на шлюзе (servers.yaml)."""
    allowed_set = ALLOWED_PARAMS if allowed is None else set(allowed) & ALLOWED_PARAMS
    out: dict = {}
    for key, value in params.items():
        if value in (None, "", []):
            continue
        if key not in allowed_set:
            raise ValueError(f"Фильтр '{key}' не поддерживается: в конфигурации отмечены "
                             f"проверенными только {sorted(allowed_set) or 'нет'}.")
        if key == "search_recency_filter":
            if value not in ("hour", "day", "week", "month", "year"):
                raise ValueError("search_recency_filter: hour | day | week | month | year")
        if key == "search_domain_filter":
            if not isinstance(value, list) or len(value) > MAX_DOMAINS:
                raise ValueError("search_domain_filter: список не длиннее %d." % MAX_DOMAINS)
            for d in value:
                if not isinstance(d, str) or not DOMAIN_RE.match(d.lower()):
                    raise ValueError(f"Некорректный домен: {d!r}")
            value = [d.lower() for d in value]
        if key == "web_search_options":
            if not isinstance(value, dict) or set(value) != {"search_type"} or \
                    value["search_type"] not in SEARCH_TYPES:
                raise ValueError("web_search_options: только {\"search_type\": "
                                 + " | ".join(SEARCH_TYPES) + "}")
            value = {"search_type": value["search_type"]}
        out[key] = value
    return out


def extract_citations(response: dict) -> list:
    """Нумерованные источники из ответа API.

    Порядок: поле citations (на него ссылаются маркеры [n] в тексте), иначе search_results,
    иначе url_citation из annotations. Заголовки и даты берутся из search_results и annotations.
    """
    try:
        msg = response["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        msg = {}
    if not isinstance(msg, dict):
        msg = {}
    meta: dict = {}

    def put(url, title=None, date=None):
        if not isinstance(url, str) or not url:
            return None
        m = meta.setdefault(url, {})
        if title and not m.get("title"):
            m["title"] = title
        if date and not m.get("date"):
            m["date"] = date
        return url

    sr_urls = []
    for item in response.get("search_results") or []:
        if isinstance(item, dict):
            u = put(item.get("url"), item.get("title"), item.get("date"))
            if u:
                sr_urls.append(u)
    ann_urls = []
    for a in msg.get("annotations") or []:
        uc = a.get("url_citation") if isinstance(a, dict) else None
        if isinstance(uc, dict):
            u = put(uc.get("url"), uc.get("title"))
            if u:
                ann_urls.append(u)
    cit_urls = []
    for c in response.get("citations") or []:
        u = put(c.get("url") if isinstance(c, dict) else c)
        if u:
            cit_urls.append(u)

    order = cit_urls or sr_urls or ann_urls
    seen, result = set(), []
    for u in order:
        if u in seen:
            continue
        seen.add(u)
        result.append({"n": len(result) + 1, "url": u,
                       "title": meta[u].get("title", ""), "date": meta[u].get("date", "")})
    return result


def response_text(response: dict) -> str:
    try:
        t = response["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    return t if isinstance(t, str) else ""


def parse_sources_block(text: str) -> tuple:
    """Разбор блока ```product-agent-sources``` из ответа модели поиска.

    Возвращает ({n: {"url": str|None, "material_type": str|None}}, проблема|None).
    Для повторного номера действует первая запись.
    """
    blocks = SOURCES_BLOCK_RE.findall(text or "")
    if not blocks:
        return {}, "в ответе нет блока источников"
    items = []
    for block in blocks:
        try:
            rows = json.loads(block)
        except json.JSONDecodeError:
            return {}, "блок источников не разбирается как JSON"
        if not isinstance(rows, list):
            return {}, "блок источников не является списком"
        items.extend(rows)
    out: dict = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        n, t, u = it.get("n"), it.get("material_type"), it.get("url")
        if isinstance(n, bool) or not isinstance(n, int) or n < 1 or n in out:
            continue
        t = " ".join(t.split())[:MAX_MATERIAL_LEN] if isinstance(t, str) else ""
        u = u.strip() if isinstance(u, str) else ""
        if len(u) > MAX_URL_LEN:
            u = ""
        if t or u:
            out[n] = {"url": u or None, "material_type": t or None}
    return out, None


def parse_material_types(text: str) -> tuple:
    """Совместимый разбор: ({n: тип}, проблема|None)."""
    entries, problem = parse_sources_block(text)
    return {n: e["material_type"] for n, e in entries.items() if e["material_type"]}, problem


def strip_sources_block(text: str) -> str:
    text = text or ""
    out = SOURCES_BLOCK_RE.sub("", text)
    if text.lstrip().startswith(tuple("```"+n+"-sources" for n in NAMES)):
        out = out.lstrip()
    return out.rstrip() + "\n"


def url_key(url: str) -> str:
    """Ключ сравнения URL: без пробелов по краям, фрагмента и завершающего «/»;
    схема и хост в нижнем регистре."""
    u = url.strip()
    try:
        p = urlsplit(u)
    except ValueError:
        return u
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))


def text_citation_numbers(text: str) -> list:
    """Номера [n] (и [n, m]) в тексте ответа без служебного блока, по возрастанию."""
    found = set()
    for m in TEXT_CITE_RE.finditer(strip_sources_block(text)):
        for part in m.group(1).split(","):
            n = int(part)
            if n >= 1:
                found.add(n)
    return sorted(found)


USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens", "cost")


def usage_summary(response: dict) -> Optional[dict]:
    """Токены и стоимость из usage ответа API (стоимость — в единицах шлюза)."""
    u = response.get("usage") if isinstance(response, dict) else None
    if not isinstance(u, dict):
        return None
    out = {k: u[k] for k in USAGE_KEYS
           if isinstance(u.get(k), (int, float)) and not isinstance(u.get(k), bool)}
    return out or None


def finish_reason(response: dict) -> Optional[str]:
    try:
        ch = response["choices"][0]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(ch, dict):
        return None
    for key in ("finish_reason", "native_finish_reason"):
        v = ch.get(key)
        if isinstance(v, str) and v.lower() in TRUNCATED_REASONS:
            return v
    v = ch.get("finish_reason")
    return v if isinstance(v, str) else None


def _pool(response: dict) -> tuple:
    """(источники ответа API в порядке extract_citations, есть citations, есть search_results)."""
    has_cit = bool(isinstance(response, dict) and response.get("citations"))
    has_sr = bool(isinstance(response, dict) and any(
        isinstance(x, dict) and isinstance(x.get("url"), str) and x.get("url")
        for x in (response.get("search_results") or [])))
    return extract_citations(response), has_cit, has_sr


def _typed(src: dict, t: Optional[str]) -> dict:
    return {**src, "material_type": t if t else UNDETERMINED,
            "material_type_origin": "search_model" if t else "not_provided"}


def analyze_response(response: dict) -> dict:
    """Источники с номерами модели, способ привязки, обрезка и замечания.

    Без сети и модели; детерминированно по сохранённому ответу API.
    """
    if not isinstance(response, dict):
        response = {}
    text = response_text(response)
    entries, block_problem = parse_sources_block(text)
    pool, has_cit, has_sr = _pool(response)
    problems: list = []
    rejected: list = []
    unlinked: list = []
    if has_cit or has_sr:
        link = LINK_NATIVE if has_cit else LINK_SEARCH_RESULTS
        by_url = {url_key(e["url"]): e["material_type"] for e in entries.values()
                  if e["url"] and e["material_type"]}
        sources = []
        for c in pool:
            t = by_url.get(url_key(c["url"]))
            if t is None:
                e = entries.get(c["n"])
                t = e["material_type"] if e and not e["url"] else None
            sources.append(_typed(c, t))
    elif any(e["url"] for e in entries.values()):
        link = LINK_URL
        index = {}
        for c in pool:
            index.setdefault(url_key(c["url"]), c)
        sources, used = [], set()
        for n in sorted(entries):
            e = entries[n]
            if not e["url"]:
                problems.append(f"номер {n}: в блоке источников нет URL")
                continue
            c = index.get(url_key(e["url"]))
            if c is None:
                rejected.append({"n": n, "url": e["url"]})
                continue
            used.add(c["url"])
            sources.append(_typed({"n": n, "url": c["url"], "title": c["title"],
                                   "date": c["date"]}, e["material_type"]))
        unlinked = [c["url"] for c in pool if c["url"] not in used]
        if rejected:
            problems.append("отклонены номера с URL вне ответа API: "
                            + str([r["n"] for r in rejected]))
    else:
        link = LINK_ORDER if pool else LINK_NONE
        sources = []
        for c in pool:
            e = entries.get(c["n"])
            sources.append(_typed(c, e["material_type"] if e else None))
    type_problems = []
    if block_problem:
        type_problems.append(block_problem)
    if link != LINK_URL:
        ns = {s["n"] for s in sources}
        typed = {n for n, e in entries.items() if e["material_type"] and not e["url"]}
        extra = sorted(typed - ns)
        if extra:
            type_problems.append(f"типы указаны для отсутствующих номеров {extra}")
        if sources and typed and not (typed & ns):
            type_problems.append("типы не сопоставлены ни одному источнику")
    cited = text_citation_numbers(text)
    have = {s["n"] for s in sources}
    missing = [n for n in cited if n not in have]
    if missing:
        problems.append(f"номера в тексте без источника в списке: {missing}")
    fr = finish_reason(response)
    truncated = bool(fr and fr.lower() in TRUNCATED_REASONS)
    if truncated:
        problems.append(f"ответ обрезан по лимиту (finish_reason={fr})")
    if link == LINK_ORDER:
        problems.append("нумерация не связана с текстом: номера по порядку annotations")
    return {"sources": sources, "citation_link": link, "unlinked_urls": unlinked,
            "rejected_citations": rejected, "cited_numbers": cited,
            "missing_numbers": missing, "truncated": truncated, "finish_reason": fr,
            "type_problems": type_problems, "problems": problems}


def link_warnings(link: str, sources_count: int, missing: list, truncated: bool,
                  finish: Optional[str] = None, rejected: Optional[list] = None) -> list:
    """Предупреждения о привязке номеров и обрезке для агента."""
    out = []
    if link == LINK_ORDER and sources_count:
        out.append("нумерация не связана с текстом: номер [n] в ответе может указывать на "
                   "другой источник, чем record_id#n; сверяйте источник по URL и содержанию")
    if rejected:
        out.append("отклонены номера, чьи URL отсутствуют в ответе API: "
                   + str([r["n"] for r in rejected]))
    if missing:
        out.append(f"номера в тексте без источника в списке: {missing}; на них нельзя "
                   "ссылаться как record_id#n")
    if truncated:
        out.append(f"ответ обрезан по лимиту токенов (finish_reason={finish or 'length'}); "
                   "текст и список источников могут быть неполными")
    return out


def record_flags(record: dict) -> dict:
    """Отметки привязки и обрезки для сохранённой записи любой схемы."""
    response = record.get("response") if isinstance(record.get("response"), dict) else {}
    a = analyze_response(response)
    schema = record.get("schema_version", 1)
    sources = record.get("sources")
    if schema == 3 and isinstance(record.get("citation_link"), str):
        link = record["citation_link"]
    else:
        pool, has_cit, has_sr = _pool(response)
        link = LINK_NATIVE if has_cit else LINK_SEARCH_RESULTS if has_sr else \
            (LINK_ORDER if pool else LINK_NONE)
    if not isinstance(sources, list):
        sources = extract_citations(response)
    ns = {s.get("n") for s in sources if isinstance(s, dict)}
    missing = [n for n in a["cited_numbers"] if n not in ns]
    rejected = record.get("rejected_citations") if schema == 3 else None
    return {"citation_link": link, "truncated": a["truncated"],
            "finish_reason": a["finish_reason"],
            "max_cited_number": max(a["cited_numbers"]) if a["cited_numbers"] else None,
            "sources_count": len(sources), "missing_numbers": missing,
            "warnings": link_warnings(link, len(sources), missing, a["truncated"],
                                      a["finish_reason"],
                                      rejected if isinstance(rejected, list) else None)}


def build_sources(response: dict) -> tuple:
    """Нумерованные источники с типом материала. Возвращает (sources, проблема типов|None)."""
    a = analyze_response(response)
    return a["sources"], ("; ".join(a["type_problems"]) or None)


@dataclass(frozen=True)
class Receipt:
    saved: bool
    record_id: str
    path: str
    sha256: str
    retrieved_at: str


class RecordStore:
    def __init__(self, vault_root: Path, web_dir: str = DEFAULT_WEB_DIR, *, read_only=False, shared_only=False):
        self.vault_root = Path(vault_root).resolve()
        if not self.vault_root.is_dir():
            raise StoreError(f"VAULT_ROOT не каталог: {self.vault_root}")
        if shared_only:
            web_dir = SHARED
        self.web_root = (self.vault_root / web_dir).resolve()
        if self.vault_root not in self.web_root.parents:
            raise StoreError("WEB_DIR должен находиться внутри VAULT_ROOT.")
        self.ledger = self.web_root / LEDGER_NAME
        self.roots = [self.web_root]
        if web_dir == DEFAULT_WEB_DIR:
            self.roots.append(self.vault_root / SHARED)
        if any(not p.resolve().is_relative_to(self.vault_root) for p in self.roots):
            raise StoreError("Папка веб-записей вне базы")
        if not read_only:
            self.web_root.mkdir(parents=True, exist_ok=True)
            self._check_writable()

    @classmethod
    def from_env(cls) -> "RecordStore":
        root = os.environ.get("VAULT_ROOT")
        if not root:
            raise StoreError("Не задана переменная окружения VAULT_ROOT.")
        return cls(Path(root), os.environ.get("WEB_DIR", DEFAULT_WEB_DIR))

    def _check_writable(self) -> None:
        try:
            with tempfile.NamedTemporaryFile(dir=self.web_root, prefix=".tmp-probe-", delete=True):
                pass
        except OSError as exc:
            raise StoreError(f"Каталог записи недоступен: {exc}") from exc

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.vault_root).as_posix()

    def _record_files(self):
        """*.json веб-записей; каталог страниц (pages/) сверяет web_page.PageStore."""
        for root in self.roots:
            for f in root.rglob("*.json"):
                if root / "pages" not in f.parents:
                    yield f

    def ledger_lines(self):
        for root in self.roots:
            path = root / LEDGER_NAME
            if path.exists():
                yield from path.read_text(encoding="utf-8").splitlines()

    def _append_ledger(self, entry: dict) -> None:
        line = canonical_json(entry) + "\n"
        with _file_lock(self.ledger):
            with open(self.ledger, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())

    def save(self, request: dict, response: dict, *, task_id: Optional[str] = None,
             sources: Optional[list] = None, notes: Optional[list] = None,
             analysis: Optional[dict] = None) -> Receipt:
        a = analysis if analysis is not None else analyze_response(response)
        now = datetime.now().astimezone()
        record_id = f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        record = {
            "schema_version": SCHEMA_VERSION,
            "server_version": SERVER_VERSION,
            "record_id": record_id,
            "retrieved_at": now.isoformat(timespec="seconds"),
            "task_id": task_id,
            "request": request,
            "response": response,
            "sources": sources if sources is not None else a["sources"],
            "notes": notes or [],
            "citation_link": a["citation_link"],
            "truncated": a["truncated"],
            "finish_reason": a["finish_reason"],
            "unlinked_urls": a["unlinked_urls"],
            "rejected_citations": a["rejected_citations"],
        }
        record["sha256"] = sha256_of_record(record)
        payload = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        if len(payload) > MAX_RECORD_BYTES:
            raise StoreError("Запись превышает допустимый размер.")

        day_dir = (self.web_root / f"{now:%Y-%m-%d}")
        day_dir.mkdir(parents=True, exist_ok=True)
        target = (day_dir / f"{record_id}.json").resolve()
        if self.web_root not in target.parents:
            raise StoreError("Путь вне каталога записи.")

        tmp_name = None
        try:
            fd, tmp_name = tempfile.mkstemp(dir=day_dir, prefix=".tmp-", suffix=".json")
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
            tmp_name = None
            self._append_ledger({
                "record_id": record_id,
                "path": self._rel(target),
                "sha256": record["sha256"],
                "retrieved_at": record["retrieved_at"],
                "task_id": task_id,
                "query": request.get("query"),
                "status": "ok",
            })
        except Exception as exc:
            if tmp_name and os.path.exists(tmp_name):
                os.unlink(tmp_name)
            if target.exists():
                try:
                    target.unlink()
                except OSError:
                    pass
            raise StoreError(f"Не удалось сохранить запись: {exc}") from exc

        return Receipt(True, record_id, self._rel(target), record["sha256"], record["retrieved_at"])

    def log_failure(self, request: dict, error: str, task_id: Optional[str] = None) -> None:
        try:
            self._append_ledger({
                "record_id": None,
                "path": None,
                "sha256": None,
                "retrieved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "task_id": task_id,
                "query": request.get("query"),
                "status": "failed",
                "error": error[:300],
            })
        except Exception:
            pass

    def _ledger_entries(self) -> tuple:
        """(записи 'ok' по record_id, проблемы разбора журнала)."""
        known: dict = {}
        problems: list = []
        for n, line in enumerate(self.ledger_lines(), 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                problems.append(f"ledger:{n}: строка не JSON")
                continue
            if not isinstance(entry, dict) or entry.get("status") != "ok":
                continue
            rid = entry.get("record_id")
            if not isinstance(rid, str) or not RECORD_ID_FULL_RE.fullmatch(rid):
                problems.append(f"ledger:{n}: неверный record_id")
                continue
            if rid in known:
                problems.append(f"{rid}: дубликат в журнале")
                continue
            known[rid] = entry
        return known, problems

    def _load_checked(self, rid: str, entry: dict) -> tuple:
        """(запись|None, список проблем) с проверкой пути, JSON, хэша и источников."""
        problems: list = []
        rel = entry.get("path")
        if not isinstance(rel, str):
            return None, [f"{rid}: в журнале нет пути"]
        path = (self.vault_root / rel).resolve()
        if not any(root in path.parents for root in self.roots):
            return None, [f"{rid}: путь журнала вне каталога веб-записей"]
        if not path.is_file():
            return None, [f"{rid}: файл отсутствует"]
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None, [f"{rid}: файл не JSON"]
        if not isinstance(record, dict):
            return None, [f"{rid}: запись должна быть JSON-объектом"]
        actual = sha256_of_record(record)
        if actual != entry.get("sha256") or record.get("sha256") != entry.get("sha256"):
            problems.append(f"{rid}: хэш не совпадает")
        if record.get("record_id") != rid:
            problems.append(f"{rid}: record_id в файле иной")
        schema = record.get("schema_version", 1)
        response = record.get("response")
        if type(schema) is not int or schema not in SUPPORTED_SCHEMAS:
            problems.append(f"{rid}: неподдерживаемая схема записи")
        if not isinstance(response, dict):
            problems.append(f"{rid}: response должен быть объектом")
            response = {}
        if schema == 3:
            sources = record.get("sources")
            prev = 0
            bad = not isinstance(sources, list)
            for s in (sources if isinstance(sources, list) else []):
                if (not isinstance(s, dict) or type(s.get("n")) is not int or s["n"] <= prev
                        or not isinstance(s.get("url"), str) or not s["url"] or
                        not all(isinstance(s.get(k), str) for k in
                                ("title", "date", "material_type", "material_type_origin"))):
                    bad = True
                    break
                prev = s["n"]
            if bad:
                problems.append(f"{rid}: неверная схема sources")
            else:
                a = analyze_response(response)
                if [(s["n"], s["url"]) for s in a["sources"]] != \
                        [(s["n"], s["url"]) for s in sources]:
                    problems.append(f"{rid}: список источников не совпадает с ответом API")
                if record.get("citation_link") != a["citation_link"] or \
                        record.get("truncated") is not a["truncated"]:
                    problems.append(f"{rid}: отметки привязки или обрезки не совпадают с "
                                    "ответом API")
        elif schema == 2:
            sources = record.get("sources")
            if not isinstance(sources, list) or any(
                    not isinstance(s, dict) or type(s.get("n")) is not int or
                    s["n"] != i or not isinstance(s.get("url"), str) or not s["url"] or
                    not all(isinstance(s.get(k), str) for k in
                            ("title", "date", "material_type", "material_type_origin"))
                    for i, s in enumerate(sources or [], 1)):
                problems.append(f"{rid}: неверная схема sources")
            else:
                urls = [c["url"] for c in extract_citations(response)]
                if urls != [s["url"] for s in sources]:
                    problems.append(f"{rid}: список источников не совпадает с ответом API")
        return record, problems

    def read(self, record_id: str, citation_number: Optional[int] = None) -> dict:
        if not isinstance(record_id, str) or not RECORD_ID_FULL_RE.match(record_id):
            raise LookupError("record_id: ожидалось ГГГГММДД-ЧЧММСС-xxxxxx")
        known, _ = self._ledger_entries()
        entry = known.get(record_id)
        if entry is None:
            raise LookupError(f"запись {record_id} не найдена в журнале как сохранённая")
        record, problems = self._load_checked(record_id, entry)
        if record is None:
            raise StoreError("; ".join(problems))
        sources = record.get("sources")
        if sources is None:  # схема 1: тип материала не сохранялся
            sources = [dict(c, material_type=UNDETERMINED, material_type_origin="schema_v1")
                       for c in extract_citations(record.get("response") or {})]
        out = {"record_id": record_id, "path": entry["path"], "sha256": record.get("sha256"),
               "schema_version": record.get("schema_version", 1),
               "retrieved_at": record.get("retrieved_at"), "task_id": record.get("task_id"),
               "query": (record.get("request") or {}).get("query"),
               "integrity_ok": not problems, "problems": problems}
        try:
            flags = record_flags(record)
        except Exception:  # отметки вспомогательные; чтение не прерываем
            flags = {"citation_link": None, "truncated": None,
                     "warnings": ["отметки привязки и обрезки не вычислены"]}
        out["citation_link"] = flags["citation_link"]
        out["truncated"] = flags["truncated"]
        out["link_warnings"] = flags["warnings"]
        out["usage"] = usage_summary(record.get("response") or {})
        out["filters"] = (record.get("request") or {}).get("filters") or {}
        if citation_number is None:
            out["answer"] = strip_sources_block(response_text(record.get("response") or {}))
            out["sources"] = sources
            out["notes"] = record.get("notes") or []
        else:
            hit = [s for s in sources if s.get("n") == citation_number]
            if not hit:
                raise LookupError(f"в записи {record_id} нет источника #{citation_number}; "
                                  f"доступно 1..{len(sources)}")
            out["citation"] = hit[0]
            out["reference"] = f"{record_id}#{citation_number}"
        return out

    def check(self, record_ids: Optional[list] = None) -> dict:
        """Сверка без модели: журнал, файлы, хэши, источники; без record_ids — всё хранилище."""
        known, problems = self._ledger_entries()
        rows = []
        targets = list(known) if record_ids is None else list(record_ids)
        for rid in targets:
            entry = known.get(rid)
            if entry is None:
                rows.append({"record_id": rid, "state": "not_in_ledger", "problems": []})
                continue
            rec, pr = self._load_checked(rid, entry)
            state = "missing" if rec is None and any("отсутствует" in p for p in pr) else \
                ("ok" if not pr else "problem")
            row = {"record_id": rid, "state": state, "problems": pr,
                   "sources": len((rec or {}).get("sources") or []) if rec else None}
            if rec is not None:
                try:
                    flags = record_flags(rec)
                    row.update({k: flags[k] for k in ("citation_link", "truncated",
                                                      "max_cited_number", "missing_numbers")})
                    row["warnings"] = flags["warnings"]
                except Exception:
                    row["warnings"] = ["отметки привязки и обрезки не вычислены"]
            rows.append(row)
        orphans = []
        if record_ids is None:
            for f in self._record_files():
                if not f.name.startswith(".") and f.stem not in known:
                    orphans.append(self._rel(f))
        return {"checked": len(rows), "records": rows, "ledger_problems": problems,
                "orphan_files": sorted(orphans),
                "records_with_warnings": sum(1 for r in rows if r.get("warnings")),
                "all_ok": not problems and not orphans and all(r["state"] == "ok" for r in rows)}

    def verify(self) -> dict:
        """Сверка журнала с файлами: хэши, отсутствующие файлы, осиротевшие записи."""
        problems: list = []
        known: dict = {}
        known, problems = self._ledger_entries()
        for rid, entry in known.items():
            _, issues = self._load_checked(rid, entry)
            problems.extend(issues)
        for f in self._record_files():
            if f.name.startswith("."):
                continue
            if f.stem not in known:
                problems.append(f"{f.stem}: файл есть, в журнале нет")
        return {"records_ok": len(known), "problems": problems}

    def check_citation_references(self, text: str) -> list[dict]:
        """Ссылки, схема, номера, хэши и ledger; не сверка текста исходной веб-страницы."""
        known, ledger_problems = self._ledger_entries()
        rows, cache = [], {}
        for m in WEB_CITE_RE.finditer(text):
            rid, number = m.group(1), int(m.group(2))
            if rid not in cache:
                entry = known.get(rid)
                cache[rid] = self._load_checked(rid, entry) if entry else (
                    None, [f"{rid}: запись не найдена в ledger"])
            rec, problems = cache[rid]
            problems = list(ledger_problems) + list(problems)
            if rec is not None and not problems:
                sources = rec.get("sources") if rec.get("schema_version", 1) in (2, 3) else \
                    extract_citations(rec["response"])
                if not any(s["n"] == number for s in sources):
                    problems.append(f"{rid}: источник #{number} отсутствует")
            rows.append({"reference": m.group(0), "line": text.count("\n", 0, m.start()) + 1,
                         "integrity_ok": not problems, "problems": problems})
        return rows

    def check_citations(self, text: str) -> list:
        """Несверенные ссылки (совместимый краткий список для CLI)."""
        return sorted({r["reference"] for r in self.check_citation_references(text)
                       if not r["integrity_ok"]})


def receipt_text(receipt: Receipt, response: dict, sources: Optional[list] = None,
                 analysis: Optional[dict] = None, *, compact: bool = False) -> str:
    head = [
        "SAVED: true",
        f"record_id: {receipt.record_id}",
        f"path: {receipt.path}",
        f"sha256: {receipt.sha256}",
        f"retrieved_at: {receipt.retrieved_at}",
    ]
    if analysis is not None:
        head.append(f"citation_link: {analysis['citation_link']}")
        if analysis["truncated"]:
            head.append(f"truncated: true (finish_reason={analysis['finish_reason']})")
        if analysis["unlinked_urls"]:
            head.append(f"источников ответа API без номера модели: "
                        f"{len(analysis['unlinked_urls'])}")
    citations = sources if sources is not None else extract_citations(response)
    if compact:
        head.append(f"sources: {len(citations)} (цитируй как <record_id>#<n>, n из sources)")
        return "\n".join(head)
    head += [
        "citations (cite as <record_id>#<n>; тип материала указан моделью поиска и "
        "не доказывает достоверность):",
    ]
    lines = []
    for c in citations:
        parts = [c["url"], c["title"], c["date"]]
        mt = c.get("material_type")
        lines.append(f"  {c['n']} = " + " | ".join(p for p in parts if p)
                     + (f" | тип: {mt}" if mt else ""))
    return "\n".join(head + (lines or ["  (нет)"]))


def _cli(argv: Optional[Iterable] = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка журнала веб-записей")
    parser.add_argument("--vault", required=True)
    parser.add_argument("--web-dir", default=DEFAULT_WEB_DIR)
    parser.add_argument("--artifact", help="Файл артефакта для проверки идентификаторов записей")
    args = parser.parse_args(argv)
    store = RecordStore(Path(args.vault), args.web_dir)
    result = store.verify()
    if args.artifact:
        text = Path(args.artifact).read_text(encoding="utf-8")
        for rid in store.check_citations(text):
            result["problems"].append(f"артефакт ссылается на неизвестную запись {rid}")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    sys.exit(_cli())
