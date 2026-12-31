"""Описание графики через HTTP (graphicsrequest.request_batch) или Codex CLI.

Для Codex CLI параметры поставщика берутся из servers.yaml. Один запуск обрабатывает
пачку изображений: файлы передаются через -i, текст через stdin, ответ проверяется по схеме.
Если остаток бюджета меньше тайм-аута пачки с запасом BUDGET_MARGIN, convert
возвращает continue до отправки.

Исходы для graphicsattempts и convert:
  disabled          — нет codex.exe или входа; намерение не записано, отправки не было;
  request_too_large — пакет больше предела; не отправлен;
  not_processed     — CLI завершился до начала хода или сервис явно отказал (turn.failed);
  unknown           — тайм-аут или обрыв после начала хода: запрос мог быть исполнен;
  parse_error       — ход завершён, ответ не принят (processing_outcome processed_not_accepted);
  completed         — описания прошли прежние проверки (числа, язык, повтор текста).
Автоматического повтора и перехода на HTTP нет. Расход берётся из итогового события CLI.
"""
from __future__ import annotations

import os
import time

from wikicore.base.conversionconfig import BUDGET_MARGIN, CODEX_BATCH_TIMEOUT
from wikicore.base.fsutil import canonical_json, sha256_bytes
from wikicore.formats.graphicsenrichment import PROMPT, language_of

CODEX_PROTOCOL = "codex_cli"
HTTP_BATCH_TIMEOUT = 180
DEADLINE_MARGIN = 10
# Резерв ответа в оценке размера: описания пачки короткие, но рассуждение high длинное.
RESPONSE_RESERVE_TOKENS = 32000
KINDS = ["none", "diagram", "table", "chart", "data"]
# Поля настроек графики, которые не нужны подготовке рендеров (graphics_assets_worker) и
# не должны менять ключ её кэша.
PROVIDER_KEYS = ("provider", "provider_protocol", "codex", "timeout_seconds")
# CLI вставляет изображения перед текстом с метками «[Image #1]», «[Image #2]», … в порядке
# ключей -i (офлайн-проверка check_codex_graphics.py).
IMAGE_ORDER = ("Изображения приложены к этому сообщению в порядке записей пакета: [Image #1] "
               "относится к записи «Изображение 1», [Image #2] — к «Изображение 2», [Image #3] — "
               "к «Изображение 3». Путь файла в метке изображения служебный, не данные. "
               "Ответ — JSON по заданной схеме, по одной записи на каждый id.")


def graphics_profile():
    """Прямой режим ограничивает доступные инструменты. Запрос интерактивного
    ввода делает ответ непригодным."""
    from wikicore.external.modelcodex import CodexProfile
    return CodexProfile(name="graphics", direct_tools=True)


def is_codex(options) -> bool:
    return isinstance(options, dict) and options.get("provider_protocol") == CODEX_PROTOCOL


def graphics_model(options) -> str:
    """Модель описаний: для codex_cli — модель провайдера, иначе прежнее правило
    (переменная model_env или model_id)."""
    if is_codex(options):
        return options["codex"]["model"]
    return (os.environ.get(options.get("model_env", "ROUTERAI_GRAPHICS_MODEL"))
            or options.get("model_id", "anthropic/claude-sonnet-5.5"))


def graphics_enabled(options, post=None) -> bool:
    """Можно ли пытаться описывать: для HTTP нужен ключ (или подставной post в тестах);
    для codex_cli готовность CLI и входа проверяет сам адаптер до записи намерения."""
    if is_codex(options):
        return True
    return post is not None or bool(os.environ.get(options.get("api_key_env",
                                                               "ROUTERAI_API_KEY")))


def batch_timeout(options, deadline, now=None):
    """Тайм-аут пачки или None — до срока вызова пачка не уместится: вернуть continue до
    отправки. Для HTTP — прежнее правило convert: продолжение при остатке меньше 30 с,
    иначе не больше 180 с."""
    now = time.monotonic() if now is None else now
    if is_codex(options):
        timeout = options.get("timeout_seconds", CODEX_BATCH_TIMEOUT)
        if deadline is not None and deadline - now < timeout + DEADLINE_MARGIN:
            return None
        return timeout
    if deadline is None:
        return options.get("timeout_seconds", HTTP_BATCH_TIMEOUT)
    if deadline - now < 30:
        return None
    return max(1, min(HTTP_BATCH_TIMEOUT, deadline - now - DEADLINE_MARGIN))


def min_call_budget(options):
    """Наименьший бюджет вызова convert, при котором пачка Codex может начаться; None — для
    HTTP ограничения нет."""
    if not is_codex(options):
        return None
    return options.get("timeout_seconds", CODEX_BATCH_TIMEOUT) + BUDGET_MARGIN


def asset_options(options) -> dict:
    return {k: v for k, v in (options or {}).items() if k not in PROVIDER_KEYS}


def output_schema(ids) -> dict:
    lines = {"type": "array", "items": {"type": "string"}}
    entry = {"type": "object", "properties": {
        "id": {"type": "string", "enum": list(ids)},
        "kind": {"type": "string", "enum": list(KINDS)},
        "topic": lines, "structure": lines, "pattern": lines}}
    return {"type": "object",
            "properties": {"descriptions": {"type": "array", "items": entry}}}


def subject():
    return PROMPT + "\n" + IMAGE_ORDER


def build_messages(items) -> list[dict]:
    parts = []
    for n, item in enumerate(items, 1):
        parts.append(f"### Изображение {n}\nid={item['id']}\nlanguage={language_of(item['text'])}"
                     f"\nconverter_text:\n{item['text']}")
    return [{"role": "system", "content": subject()},
            {"role": "user", "content": "\n\n".join(parts)}]


def request_identity():
    from wikicore.external.modelcodex import instruction_identity, operation_instruction
    return instruction_identity(operation_instruction(subject(), graphics_profile()))


def sum_usage(items):
    if any("input_tokens" in row or "output_tokens" in row for row in items):
        return {key: sum(row.get(key, 0) for row in items)
                for key in ("input_tokens", "cached_input_tokens", "output_tokens")
                if any(key in row for row in items)}
    return {k: sum(row.get(k, 0) for row in items)
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")}


def valid_path(cache, key, options):
    # Меняется только кэш описания. Ключи попыток и запретов повторов остаются прежними.
    if is_codex(options):
        key = sha256_bytes(canonical_json([key, request_identity()]).encode())
    return cache / (key + ".valid.json")


def codex_service(options, timeout):
    from wikicore.base.config import CodexSettings, ModelService, Provider
    cs = CodexSettings(**options["codex"])
    return ModelService(provider=Provider("codex", CODEX_PROTOCOL, "", "", codex=cs),
                        model=cs.model, generation={"max_tokens": RESPONSE_RESERVE_TOKENS},
                        context_tokens=cs.effective_window_tokens,
                        response_reserve_tokens=RESPONSE_RESERVE_TOKENS,
                        timeout_seconds=float(timeout))
