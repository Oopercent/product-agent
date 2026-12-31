"""Запрос чата и разбор ответа HTTP API."""
from __future__ import annotations

import re

from wikicore.base.config import ModelService
from .modelhttp import chat_endpoint, not_sent_errors, post_chat
from .modelreply import ModelReply


def _safe_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", value) else None


def endpoint(svc: ModelService) -> str:
    return chat_endpoint(svc.provider.url)


def http_chat(svc: ModelService, messages: list[dict], *, post=None, tools=None) -> ModelReply:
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


def request_body(svc: ModelService, messages: list[dict]) -> dict:
    return {"model": svc.model, "messages": messages, **svc.generation}
