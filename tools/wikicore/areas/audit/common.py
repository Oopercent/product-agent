"""Общие проверки нового аудита. Действующие серверы используются как библиотеки."""
from __future__ import annotations

import json
import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.dont_write_bytecode = True

from wikicore.base.config import (CODEX_PROTOCOL, ModelService, abs_path, load_yaml, model_common,
                             model_url, provider_protocol)
from wikicore.base.fsutil import atomic_create, atomic_replace, canonical_json, sha256_bytes
from wikicore.base.paths import Vault, split_rel

TYPES = ["числа и таблицы", "условия и оговорки", "определения", "связи между понятиями",
         "содержание схем и графики", "примеры и контекст", "другое"]
REASONS = ["нет на страницах", "искажено", "есть, но не найдено"]
GRADES = ["верно", "частично", "неверно"]


class AuditError(Exception):
    def __init__(self, code, message, diagnostics=None, outcome=None):
        self.code = code
        self.diagnostics = diagnostics or {}
        self.outcome = outcome
        super().__init__(message)


def require(condition, message, code="invalid_argument"):
    if not condition:
        raise AuditError(code, message)


def text(value, name):
    require(isinstance(value, str) and bool(value.strip()), f"{name}: нужна непустая строка")
    require("\x00" not in value and "\r" not in value, f"{name}: нужны LF без нулевых символов")
    return value


def number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def digest(value):
    return sha256_bytes(canonical_json(value).encode("utf-8"))


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise AuditError("state_incomplete", f"Не удалось прочитать состояние: {path.name}") from None


def usage_record(value):
    if value is None:
        return {"available": False}
    require(isinstance(value, dict), "usage: нужен объект метрик окружения")
    text(value.get("event_id"), "usage.event_id")
    require(value.get("role") in ("main", "answer", "analyze"), "usage.role: main/answer/analyze")
    text(value.get("origin"), "usage.origin")
    require(value.get("actual") is True, "Принимаются только сообщённые окружением токены")
    vals = {k: v for k, v in value.items() if k.endswith("tokens") and number(v)}
    require(bool(vals), "Метрики должны содержать реальные токены")
    return {"available": True, **{k: value[k] for k in ("event_id", "role", "origin")}, **vals}


def audit_output(value):
    parts = split_rel(value)
    if parts[:2] == ["workspace", "ingest_audit"]:
        parts[1] = "audit"
    require(parts[:2] == ["workspace", "audit"], "Вывод разрешён только в workspace/audit")
    return "/".join(parts)


@dataclass
class Settings:
    root: Path
    service: ModelService | None
    output: str = "workspace/audit"
    batch_size: int = 5
    min_questions: int = 1
    max_questions: int = 20
    short_min: int = 5
    short_max: int = 8
    requests_per_source_batch: int = 1
    read_chars: int = 24000
    iteration: str | None = None
    tariff: dict | None = None
    profile_sha256: str | None = None
    vault: Vault = field(init=False)

    def __post_init__(self):
        self.vault = Vault(self.root)
        self.output = audit_output(self.output)
        for key in ("batch_size", "min_questions", "max_questions", "short_min", "short_max",
                    "requests_per_source_batch", "read_chars"):
            v = getattr(self, key)
            require(isinstance(v, int) and not isinstance(v, bool) and v > 0, f"{key}: нужно положительное целое")
        require(self.min_questions <= self.short_min <= self.short_max <= self.max_questions,
                "Некорректные границы числа вопросов")
        if self.tariff is not None:
            require(set(self.tariff) == {"currency", "input_per_million", "output_per_million"}, "Неверная форма тарифа")
            text(self.tariff["currency"], "tariff.currency")
            require(number(self.tariff["input_per_million"]) and number(self.tariff["output_per_million"]), "Неверный тариф")

    @property
    def model(self):
        return self.service.model if self.service else None

    @property
    def out(self):
        return self.vault.resolve_vault_rel(self.output + "/placeholder", [self.vault.workspace]).parent

    def snapshot(self):
        return {k: getattr(self, k) for k in ("output", "batch_size", "min_questions", "max_questions",
                "short_min", "short_max", "requests_per_source_batch", "read_chars", "tariff")} | {
                "model": self.model, "profile_sha256": self.profile_sha256}


def load_settings(path=None):
    from wikicore.base.config import required_path
    path = Path(path) if path else required_path("AGENT_AUDIT_CONFIG")
    raw = load_yaml(path)
    allowed = {"schema_version", "provider_profile", "output", "batch_size", "min_questions", "max_questions",
               "short_min", "short_max", "requests_per_source_batch", "read_chars", "iteration", "tariff"}
    require(not set(raw) - allowed and raw.get("schema_version") == 1, "Неверная конфигурация аудита")
    profile = Path(abs_path(raw["provider_profile"], "provider_profile"))
    existing = load_yaml(profile)
    model_url(existing)
    from wikicore.base.config import select_checks, checks_problem
    select_checks(existing)
    service = None
    model = os.environ.get("CHECKER_MODEL", "").strip()
    checker = existing["services"]["checker"]
    if os.getenv("AGENT_CHECKS"):
        model = os.getenv("AGENT_CHECK_MODEL") or checker.get("api_model")
    if checks_problem():
        pass
    elif provider_protocol(existing, checker.get("provider")) == CODEX_PROTOCOL:
        # codex_cli: модель и усилие задаёт провайдер в servers.yaml, не CHECKER_MODEL.
        service = ModelService(**model_common(checker, "services.checker", existing))
    elif model:
        common = model_common(checker, "services.checker", existing)
        common["model"] = model
        service = ModelService(**common)
    return Settings(root=Path(abs_path(existing["storage"]["root"], "storage.root")), service=service,
                    profile_sha256=digest(existing), **{k: v for k, v in raw.items()
                    if k not in ("schema_version", "provider_profile")})


class Store:
    def __init__(self, settings, iteration):
        parts = split_rel(text(iteration, "iteration"))
        require(len(parts) == 1, "Название итерации: один компонент пути")
        self.settings = settings
        self.name = iteration
        self.relative = settings.output + "/" + iteration
        self.directory = settings.vault.resolve_vault_rel(self.relative + "/placeholder", [settings.vault.workspace]).parent

    def path(self, name):
        return self.settings.vault.resolve_vault_rel(self.relative + "/" + name, [self.settings.vault.workspace])

    def read(self, name):
        return read_json(self.path(name))

    def records(self, folder):
        return [self.read(folder + "/" + p.name) for p in sorted(self.path(folder).glob("*.json"))]

    def write(self, name, value, create=False):
        fn = atomic_create if create else atomic_replace
        return fn(self.path(name), (canonical_json(value) + "\n").encode("utf-8"))

    def write_text(self, name, value):
        return atomic_replace(self.path(name), value.encode("utf-8"))

    def exists(self, name):
        return self.path(name).is_file()

    def key(self, source):
        return digest(source)

    def remember_usage(self, value):
        record = usage_record(value)
        if not record["available"]:
            return record
        name = "usage/" + digest(record["event_id"]) + ".json"
        if self.exists(name):
            require(self.read(name) == record, "Метрика с этим event_id уже сохранена иначе", "version_conflict")
        else:
            self.write(name, record, create=True)
        return record
