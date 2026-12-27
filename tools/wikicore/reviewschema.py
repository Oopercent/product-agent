"""Единый контракт отчёта checker и диагностика без значений из ответа."""
from __future__ import annotations

import json

CATEGORIES = ("grounding", "method", "criteria", "script")
REVIEW_SCHEMA = {
    "type": "object",
    "required": ["findings"],
    "properties": {
        "findings": {"type": "array", "items": {
            "type": "object",
            "required": ["category", "location", "claim_or_fragment", "basis", "reason",
                         "consequence", "basis_ref", "excerpt"],
            "properties": {
                "category": {"type": "string", "enum": list(CATEGORIES)},
                "location": {"type": "string"},
                "claim_or_fragment": {"type": "string"},
                "basis": {"type": "string"},
                "basis_ref": {"type": "string"},
                "excerpt": {"type": "string"},
                "reason": {"type": "string"},
                "consequence": {"type": "string"}}}},
        "limitations": {"type": "array", "items": {"type": "string"}},
        "unverified_parts": {"type": "array", "items": {"type": "string"}}}}


def json_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return "other"


# Схема второго мнения — wikicore/secondopinion.py (SECOND_OPINION_SCHEMA); схема
# прежнего plan_review удалена вместе с операцией, его записи журнала читаются как есть.


def review_schema_error(obj, schema=None):
    """Первое нарушение: путь только из схемы/индексов, без значений и чужих ключей.

    Дополнительные поля запрещены только при явном additionalProperties=false.
    """
    def walk(value, schema, path):
        actual = json_type(value)
        types = schema["type"]
        types = types if isinstance(types, list) else [types]
        if actual not in types:
            return {"path": path, "constraint": "type", "expected": "|".join(types),
                    "actual_type": actual}
        if schema.get("additionalProperties") is False and value.keys() - schema["properties"].keys():
            return {"path": path, "constraint": "additionalProperties", "expected": False,
                    "actual_type": actual}
        if "minLength" in schema and len(value.strip()) < schema["minLength"]:
            return {"path": path, "constraint": "minLength", "expected": schema["minLength"],
                    "actual_type": actual}
        if "enum" in schema and value not in schema["enum"]:
            return {"path": path, "constraint": "enum", "expected": schema["enum"],
                    "actual_type": actual}
        for key in schema.get("required", []):
            if key not in value:
                return {"path": path + "." + key, "constraint": "required",
                        "expected": schema["properties"][key]["type"],
                        "actual_type": "missing"}
        for key, child in schema.get("properties", {}).items():
            if key in value:
                error = walk(value[key], child, path + "." + key)
                if error:
                    return error
        if "items" in schema:
            for index, item in enumerate(value):
                error = walk(item, schema["items"], f"{path}[{index}]")
                if error:
                    return error
        return None
    return walk(obj, REVIEW_SCHEMA if schema is None else schema, "$")


REVIEW_FORMAT = (
    " Ответ — ровно один JSON-объект без пояснений и Markdown, по JSON Schema: "
    + json.dumps(REVIEW_SCHEMA, ensure_ascii=False, separators=(",", ":"))
    + ". Все текстовые поля замечания — строки, даже если основание отсутствует. "
    "category — одно значение enum, не строка с перечислением вариантов. "
    "location — строка с местом в результате. basis_ref — ссылка на материал, excerpt — дословная выдержка; при отсутствии укажи пустую строку. "
    "limitations и unverified_parts — массивы строк, не объектов; если пусто — []. "
    "Без замечаний верни {\"findings\":[],\"limitations\":[],\"unverified_parts\":[]}."
)
