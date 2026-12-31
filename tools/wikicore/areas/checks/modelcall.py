"""Вызов модели: протокол провайдера из servers.yaml выбирает поставщика.

openai_chat_completions — HTTP (RouterAI и совместимые шлюзы), модуль modelapi;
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

from wikicore.base.config import ModelService
from wikicore.external.modelapi import http_chat, request_body
from wikicore.external.modelreply import ModelReply, estimate_tokens


def is_codex(svc: ModelService) -> bool:
    return getattr(svc.provider, "codex", None) is not None


def chat(svc: ModelService, messages: list[dict], *, post=None, output_schema: dict | None = None,
         profile=None) -> ModelReply:
    """Передаём профиль и схему выбранному поставщику. post подменяет HTTP в тестах."""
    if is_codex(svc):
        from wikicore.external.modelcodex import chat as codex_chat
        return codex_chat(svc, messages, output_schema=output_schema, profile=profile)
    if profile is not None and (svc.extra or {}).get("api_max_requests"):
        from .apitools import conversation
        return conversation(svc, messages, profile.wiki_ro, post, output_schema)
    return http_chat(svc, messages, post=post)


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
        from wikicore.formats.reviewschema import review_schema_error
        return None, {"stage": "schema_validation", "error_type": "ExpectedObject",
                      "schema_error": review_schema_error(v, {"type": "object"})}
    return v, {"stage": "json_parsed"}


def parse_json_reply(text: str) -> dict | None:
    return parse_json_diagnostic(text)[0]


def estimate_request_tokens(svc: ModelService, messages: list[dict]) -> dict:
    """Грубая оценка; over_limit — причина отказа до отправки по правилам поставщика
    (для codex_cli — потолок материалов и эффективное окно модели), иначе None."""
    if is_codex(svc):
        from wikicore.external.modelcodex import estimate
        return estimate(svc, messages)
    size = estimate_tokens(json.dumps(request_body(svc, messages), ensure_ascii=False))
    return {"method": "approx_chars_div_2_not_tokenizer", "guaranteed": False,
            "estimated_request_tokens": size, "response_reserve_tokens": svc.response_reserve_tokens,
            "estimated_total_tokens": size + svc.response_reserve_tokens, "over_limit": None}
