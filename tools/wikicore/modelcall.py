"""Вызов модели: протокол провайдера из servers.yaml выбирает поставщика.

openai_chat_completions — HTTP (RouterAI и совместимые шлюзы), этот модуль;
codex_cli — одноразовый `codex exec` под подпиской ChatGPT, модуль modelcodex.

Исходы отправки (журнал проверок), общие для обоих поставщиков:
  not_sent  — запрос не ушёл (нет ключа, нет соединения): попытка не расходуется;
  error     — ответ получен, но это ошибка шлюза или неразбираемое тело;
  unknown   — запрос мог быть исполнен (timeout, обрыв после отправки);
  received  — получен ответ модели.
Значение ключа не попадает в сообщения, исключения и возвращаемые данные.
Полный текст запроса и ответа вызывающий не сохраняет.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .config import ModelService
from .modelhttp import chat_endpoint, not_sent_errors, post_chat


@dataclass
class ModelReply:
    status: str
    text: str | None = None
    detail: str | None = None
    usage: dict = field(default_factory=dict)
    http_status: int | None = None
    diagnostics: dict = field(default_factory=dict)
    # Для обоих поставщиков с wiki_ro: квитанции выдачи (с текстом фрагментов) для
    # сверки цитат в пределах попытки; в журнал текст фрагментов не переносится.
    tool_receipts: dict | None = None


def _safe_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", value) else None


def endpoint(svc: ModelService) -> str:
    return chat_endpoint(svc.provider.url)


def is_codex(svc: ModelService) -> bool:
    return getattr(svc.provider, "codex", None) is not None


def chat(svc: ModelService, messages: list[dict], *, post=None, output_schema: dict | None = None,
         profile=None) -> ModelReply:
    """Передаём профиль и схему выбранному поставщику. post подменяет HTTP в тестах."""
    if is_codex(svc):
        from .modelcodex import chat as codex_chat
        return codex_chat(svc, messages, output_schema=output_schema, profile=profile)
    if profile is not None and (svc.extra or {}).get("api_max_requests"):
        from .apitools import conversation
        return conversation(svc, messages, profile.wiki_ro, post, output_schema)
    return _http_chat(svc, messages, post=post)


def _http_chat(svc: ModelService, messages: list[dict], *, post=None, tools=None) -> ModelReply:
    import httpx
    key = svc.provider.api_key()
    if not key:
        return ModelReply("not_sent", detail=f"не задана переменная окружения "
                                             f"{svc.provider.api_key_env}")
    body = request_body(svc, messages)
    if tools:
        body["tools"] = tools
    try:
        r = post_chat(endpoint(svc), key, body=body, timeout=svc.timeout_seconds, post=post)
    except not_sent_errors() as e:
        return ModelReply("not_sent", detail=f"соединение не установлено ({type(e).__name__})")
    except (httpx.HTTPError, TimeoutError, OSError) as e:
        return ModelReply("unknown", detail=f"ответ не получен ({type(e).__name__}); "
                                            "запрос мог быть исполнен")
    finally:
        key = None  # noqa: F841
    code = getattr(r, "status_code", None)
    diag = {"stage": "api_json", "http_status": code}
    request_id = _safe_id(getattr(r, "headers", {}).get("x-request-id"))
    if request_id:
        diag["request_id"] = request_id
    try:
        data = r.json()
    except (ValueError, RecursionError) as e:
        diag["error_type"] = type(e).__name__
        return ModelReply("error", detail=f"HTTP {code}: тело ответа не JSON",
                          http_status=code, diagnostics=diag)
    usage = {k: v for k, v in (data.get("usage") or {}).items()
             if k in ("prompt_tokens", "completion_tokens", "total_tokens") and type(v) is int
             } if isinstance(data, dict) and isinstance(data.get("usage"), dict) else {}
    if code != 200:
        # Текст шлюза может отражать секреты запроса: не переносим его в журнал/ответ.
        err = data.get("error") if isinstance(data, dict) else None
        message = str(err.get("message") or "") if isinstance(err, dict) else ""
        context_error = any(x in message.casefold() for x in ("context", "token limit", "контекст"))
        detail = "отказ по контексту; пакет не обрезался, автоматического повтора нет" \
            if context_error else "ошибка шлюза; автоматического повтора нет"
        diag.update(stage="provider_http", error_type="HTTPError")
        if tools and isinstance(err, dict) and code in (400, 404, 422, 501) and not context_error and (
                err.get("code") in ("unsupported_tools", "tools_not_supported") or
                (re.search(r"\b(tools?|tool[ _-]?calling|function[ _-]?calling)\b", message, re.I)
                 and re.search(r"unsupported|not supported|does not support|no endpoints|unavailable|not allowed", message, re.I))):
            diag["tools_refused"] = True
        return ModelReply("error", detail=f"HTTP {code}: {detail}", usage=usage, http_status=code,
                          diagnostics=diag)
    diag["stage"] = "text_extraction"
    if isinstance(data, dict):
        response_id = _safe_id(data.get("id"))
        if response_id:
            diag["response_id"] = response_id
    headers = getattr(r, "headers", {})
    request_id = _safe_id(headers.get("x-request-id"))
    if request_id:
        diag["request_id"] = request_id
    try:
        choice = data["choices"][0]
        finish = choice.get("finish_reason")
        if finish is not None:
            diag["finish_reason"] = finish if finish in (
                "stop", "length", "content_filter", "tool_calls", "function_call") else "other"
        message = choice["message"]
        diag["refusal_present"] = bool(message.get("refusal"))
        if tools and message.get("tool_calls") and not message.get("refusal") and finish in (None, "tool_calls"):
            reply = ModelReply("received", usage=usage, diagnostics=diag, http_status=code)
            reply.calls = message["tool_calls"]
            return reply
        text = message.get("content")
        if not isinstance(text, str):
            raise TypeError
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        diag["error_type"] = "Refusal" if diag.get("refusal_present") else type(e).__name__
        if diag.get("refusal_present"):
            diag["stage"] = "provider_completion"
        return ModelReply("received", detail="не удалось извлечь строковый content ответа", usage=usage,
                          http_status=code, diagnostics=diag)
    diag["content_chars"] = len(text)
    if finish in ("length", "content_filter") or diag["refusal_present"]:
        diag.update(stage="provider_completion", error_type=(
            "Refusal" if diag["refusal_present"] else "IncompleteCompletion"))
        return ModelReply("received", detail="ответ непригоден: отказ или незавершённая генерация",
                          usage=usage, http_status=code, diagnostics=diag)
    diag["stage"] = "text_extracted"
    return ModelReply("received", text=text, usage=usage, http_status=code, diagnostics=diag)


def parse_json_diagnostic(text: str) -> tuple[dict | None, dict]:
    t = text.strip()
    if not t:
        return None, {"stage": "json_parse", "error_type": "EmptyContent"}
    m = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", t, re.S)
    if m:
        t = m.group(1)
    if not t.startswith(("{", "[", '"', "null", "true", "false")) and not re.match(r"-?\d", t):
        return None, {"stage": "json_parse", "error_type": "MissingObject"}
    try:
        v = json.loads(t)
    except json.JSONDecodeError as e:
        # Не сохраняем str(e), doc или фрагмент ответа.
        return None, {"stage": "json_parse", "error_type": "JSONDecodeError",
                      "line": e.lineno, "column": e.colno, "position": e.pos}
    if not isinstance(v, dict):
        from .reviewschema import review_schema_error
        return None, {"stage": "schema_validation", "error_type": "ExpectedObject",
                      "schema_error": review_schema_error(v, {"type": "object"})}
    return v, {"stage": "json_parsed"}


def parse_json_reply(text: str) -> dict | None:
    return parse_json_diagnostic(text)[0]


def request_body(svc: ModelService, messages: list[dict]) -> dict:
    return {"model": svc.model, "messages": messages, **svc.generation}


def estimate_tokens(text: str) -> int:
    """Приближение по символам, не токенизатор модели и не верхняя граница."""
    return len(text) // 2 + 1


def estimate_request_tokens(svc: ModelService, messages: list[dict]) -> dict:
    """Грубая оценка; over_limit — причина отказа до отправки по правилам поставщика
    (для codex_cli — потолок материалов и эффективное окно модели), иначе None."""
    if is_codex(svc):
        from .modelcodex import estimate
        return estimate(svc, messages)
    size = estimate_tokens(json.dumps(request_body(svc, messages), ensure_ascii=False))
    return {"method": "approx_chars_div_2_not_tokenizer", "guaranteed": False,
            "estimated_request_tokens": size, "response_reserve_tokens": svc.response_reserve_tokens,
            "estimated_total_tokens": size + svc.response_reserve_tokens, "over_limit": None}
