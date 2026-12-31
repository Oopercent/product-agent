"""Вызов платного поиска, сохранение ответа и чтение веб-оснований.

Непредвиденные ошибки не должны раскрывать текст ответа или ключ провайдера.
"""
from __future__ import annotations

import os
import re
from typing import Literal
from urllib.parse import urlparse

from wikicore.base.errors import OpError, Result
from wikicore.base.fsutil import sha256_bytes
from .web_record_store import (
    UNDETERMINED, Receipt, RecordStore, analyze_response, check_query,
    clean_params, link_warnings, mask_keys, receipt_text, strip_sources_block, usage_summary,
)
from . import web_page as WP
from wikicore.external.modelhttp import chat_endpoint, not_sent_errors, post_chat

TASK_ID_RE = re.compile(r"^T-(?:\d{8}-\d{3}|\d{6}-\d{3}(?:-[a-z0-9]{4})?)$")

SYSTEM = (
    "Отвечай подробно и по существу. Каждое фактическое утверждение сопровождай "
    "номером источника в квадратных скобках. Не выдумывай данные: если надёжного "
    "источника нет, прямо напиши об этом.\n"
    "Начни ответ со служебного блока источников, затем дай текст ответа. В блоке перечисли "
    "каждый номер, который используешь в тексте, и для каждого укажи точный URL этого "
    "источника (без изменений, как в результатах поиска) и тип материала по его "
    "содержанию и издателю (например: блог, профильное издание, корпоративный материал, "
    "документация, официальная статистика, нормативный акт, научная публикация, "
    "новостное издание, форум). Если данных для определения типа недостаточно, укажи \""
    + UNDETERMINED + "\". Оценку надёжности и баллы не давай. В тексте используй только "
    "номера из блока.\n"
    "Формат блока строго:\n"
    "```product-agent-sources\n"
    "[{\"n\": 1, \"url\": \"https://...\", \"material_type\": \"...\"}]\n"
    "```"
)
SYSTEM_SHA256 = sha256_bytes(SYSTEM.encode("utf-8"))


class SearchError(OpError):
    """Ошибка с безопасным для показа текстом (без ключей и внутренних данных)."""

    def __init__(self, msg: str, code: str = "dependency_unavailable", sent: bool = False):
        super().__init__(code, msg)
        self.sent = sent  # запрос мог быть исполнен (оплачен)


class WebSettings:
    """Параметры вызова из servers.yaml (без значения ключа)."""

    def __init__(self, url: str, model: str, api_key_env: str, generation: dict,
                 timeout: float, verified_filters: list):
        self.url = chat_endpoint(url)
        self.model = model
        self.api_key_env = api_key_env
        self.generation = dict(generation)
        self.timeout = float(timeout)
        self.verified_filters = list(verified_filters)

    @classmethod
    def from_config(cls, cfg) -> "WebSettings":
        s = cfg.web_search
        return cls(s.provider.url, s.model, s.provider.api_key_env, s.generation,
                   s.timeout_seconds, s.extra.get("verified_filters", []))


def call_api(query: str, *, settings: WebSettings, filters: dict, post=None) -> dict:
    import httpx
    key = os.environ.get(settings.api_key_env) or None
    if not key:
        raise SearchError(f"не задана переменная окружения {settings.api_key_env}")
    body = {"model": settings.model,
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": query}],
            **settings.generation, **filters}
    try:
        r = post_chat(settings.url, key, body=body, timeout=settings.timeout, post=post)
    except not_sent_errors() as e:
        raise SearchError(f"соединение с поиском не установлено ({type(e).__name__})") from None
    except httpx.HTTPError as e:
        raise SearchError(f"ответ поиска не получен ({type(e).__name__}); запрос мог быть "
                          "исполнен", code="outcome_unknown", sent=True) from None
    code = getattr(r, "status_code", None)
    if code != 200:
        raise SearchError(f"поиск вернул HTTP {code}", sent=True)
    try:
        data = r.json()
    except ValueError:
        raise SearchError("тело ответа поиска не JSON", sent=True) from None
    if not isinstance(data, dict):
        raise SearchError("неожиданная структура ответа поиска", sent=True)
    return mask_keys(data, key, WP.firecrawl_key())


def extract_answer(data) -> str:
    try:
        text = data["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        raise SearchError("неожиданная структура ответа поиска", sent=True) from None
    if not isinstance(text, str) or not text.strip():
        raise SearchError("пустой ответ поиска", sent=True)
    return text


def _check_task(store: RecordStore, task_id) -> str:
    if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
        raise SearchError("task_id: ожидалось T-ГГММДД-NNN[-код] или прежний номер",
                          code="invalid_argument")
    card = store.vault_root / "workspace" / "tasks" / task_id / "task_card.md"
    if not card.is_file():
        raise SearchError(f"задача {task_id} не найдена", code="not_found")
    return task_id


def search_and_record(task_id: str, query: str, filters: dict | None = None, *,
                      store: RecordStore, settings: WebSettings, post=None,
                      receipt_mode: Literal["full", "compact"] = "full") -> dict:
    """Результат в общем формате {outcome, data?, warnings?, error?}."""
    keys = os.environ.get(settings.api_key_env), WP.firecrawl_key()
    try:
        tid = _check_task(store, task_id)
        q = check_query(mask_keys(query, *keys))
        if filters is not None and not isinstance(filters, dict):
            raise ValueError("filters: ожидался объект")
        if receipt_mode not in ("full", "compact"):
            raise ValueError('receipt_mode: ожидалось "full" или "compact"')
        flt = clean_params(settings.verified_filters, **mask_keys(filters or {}, *keys))
    except SearchError as e:
        return _fail(e.code, str(e))
    except (ValueError, TypeError) as e:
        # Отклонённый запрос не отправляется и не попадает в журнал.
        return _fail("invalid_argument", str(e))

    request = {
        "tool": "web_search_run",
        "query": q,
        "filters": flt,
        "model": settings.model,
        "api_host": urlparse(settings.url).netloc,
        "system_prompt_sha256": SYSTEM_SHA256,
    }
    sent = False
    try:
        data = call_api(q, settings=settings, filters=flt, post=post)
        sent = True
        answer = extract_answer(data)
        analysis = analyze_response(data)
        sources = analysis["sources"]
        problem = "; ".join(analysis["type_problems"])
        notes = ([f"тип материала: {problem}"] if problem else []) + analysis["problems"]
        receipt = store.save(request, data, task_id=tid, sources=sources, notes=notes,
                             analysis=analysis)
    except SearchError as e:
        message = mask_keys(str(e), *keys)
        store.log_failure(request, message, tid)
        return _fail(e.code, message,
                     outcome="unknown" if e.code == "outcome_unknown" else "not_applied",
                     paid=e.sent or sent)
    except OpError as e:
        message = mask_keys(str(e), *keys)
        # После тайм-аута не ждём ещё минуту для регистрации самого отказа.
        if e.code != "dependency_unavailable":
            store.log_failure(request, message, tid)
        return _fail("operation_incomplete", "ответ получен, но не сохранён; текст не "
                     "выдаётся: " + message, paid=True)
    except Exception as e:
        store.log_failure(request, type(e).__name__, tid)
        return _fail("operation_incomplete", "внутренняя ошибка сервера поиска",
                     outcome="unknown" if sent else "not_applied", paid=sent)
    try:
        return _search_result(store, receipt, tid, data, answer, analysis, problem,
                              compact=receipt_mode == "compact")
    except Exception:
        # Запись уже есть. Отказ при выдаче не должен добавить в журнал вторую строку.
        return _fail("operation_incomplete", "внутренняя ошибка сервера поиска",
                     outcome="unknown", paid=True)


def _search_result(store: RecordStore, receipt: Receipt, tid: str, data: dict,
                   answer: str, analysis: dict, problem: str, *, compact: bool) -> dict:
    sources = analysis["sources"]
    warnings = ["тип материала указан моделью поиска и не доказывает достоверность"]
    if problem:
        warnings.append(f"тип материала: {problem}")
    warnings += link_warnings(analysis["citation_link"], len(sources),
                              analysis["missing_numbers"], analysis["truncated"],
                              analysis["finish_reason"], analysis["rejected_citations"])
    if any(s["material_type"] == UNDETERMINED for s in sources):
        warnings.append("для части источников тип материала не определён")
    result = {"record_id": receipt.record_id, "path": receipt.path,
              "sha256": receipt.sha256, "retrieved_at": receipt.retrieved_at,
              "task_id": tid, "sources": sources,
              "citation_link": analysis["citation_link"],
              "truncated": analysis["truncated"], "unlinked_urls": analysis["unlinked_urls"],
              "usage": usage_summary(data),
              "receipt": receipt_text(receipt, data, sources, analysis, compact=compact),
              "answer": strip_sources_block(answer),
              "answer_trust": "недоверенный внешний материал"}
    if compact:
        try:
            stored = store.read(receipt.record_id)
            integrity_ok, problems = stored["integrity_ok"], stored["problems"]
        except (LookupError, OpError, OSError, UnicodeError):
            integrity_ok = None
            problems = ["целостность свежей записи не установлена; проверьте через web_record_read"]
        result.update(saved=receipt.saved, integrity_ok=integrity_ok, problems=problems)
        warnings.extend(problems)
    return {"outcome": "completed", "data": result,
            "completed_steps": ["вызов поиска", "запись и журнал"],
            "warnings": warnings}


def _fail(code: str, msg: str, outcome: str = "not_applied", paid: bool = False) -> dict:
    res = Result()
    if paid:
        res.warn("запрос к платному API мог быть исполнен; автоматически не повторять")
    return res.fail(OpError(code, msg), outcome)


def page_fetch(store: RecordStore, task_id, record_id, citation_number, *, client=None,
               resolver=None) -> dict:
    try:
        tid = _check_task(store, task_id)
    except SearchError as e:
        return _fail(e.code, str(e))
    if isinstance(citation_number, bool) or not isinstance(citation_number, int) or \
            citation_number < 1:
        return _fail("invalid_argument", "citation_number: ожидалось целое ≥ 1")
    if not isinstance(record_id, str):
        return _fail("invalid_argument", "record_id: ожидалась строка")
    return WP.page_fetch(store, WP.PageStore(store), tid, record_id, citation_number,
                         client=client, resolver=resolver or WP.default_resolver)


def record_read(store: RecordStore, record_id: str, citation_number=None) -> dict:
    if citation_number is not None and (isinstance(citation_number, bool)
                                        or not isinstance(citation_number, int)
                                        or citation_number < 1):
        return _fail("invalid_argument", "citation_number: ожидалось целое ≥ 1")
    try:
        data = store.read(record_id, citation_number)
    except OpError as e:
        return _fail(e.code, str(e))
    try:
        data["pages"] = WP.PageStore(store).for_record(record_id)
    except OSError:
        data["pages"] = None
    out = {"outcome": "completed", "data": data}
    warnings = []
    if data["pages"] is None:
        warnings.append("сохранённые страницы не прочитаны")
    elif any(not p["integrity_ok"] for p in data["pages"]):
        warnings.append("целостность части сохранённых страниц не подтверждена")
    if not data["integrity_ok"]:
        warnings.append("целостность записи не подтверждена: " + "; ".join(data["problems"]))
    warnings += data.get("link_warnings") or []
    if warnings:
        out["warnings"] = warnings
    return out


def record_check(store: RecordStore, record_ids=None) -> dict:
    if record_ids is not None and (not isinstance(record_ids, list)
                                   or not all(isinstance(x, str) for x in record_ids)
                                   or len(record_ids) > 500):
        return _fail("invalid_argument", "record_ids: список строк не длиннее 500")
    data = store.check(record_ids)
    data["records_all_ok"] = data["all_ok"]
    data["pages"] = WP.PageStore(store).check(record_ids)
    data["all_ok"] = data["all_ok"] and data["pages"]["all_ok"]
    return {"outcome": "completed", "data": data}
