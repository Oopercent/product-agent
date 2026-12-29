"""Загрузка и проверка config/servers.yaml (задание, раздел 5).

Один файл на три сервера. Каждый сервер проверяет общую структуру и только
нужные ему разделы. Неизвестные поля — ошибка (не игнорируются молча).
Якоря, псевдонимы, merge-ключи, теги и include не допускаются. Горячей
перезагрузки нет: профиль загружается при старте процесса.
Значения секретов в файле не хранятся: только имена переменных окружения.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = 1
HTTP_PROTOCOL = "openai_chat_completions"
CODEX_PROTOCOL = "codex_cli"
PROTOCOLS = {HTTP_PROTOCOL, CODEX_PROTOCOL}
CODEX_EFFORTS = {"low", "medium", "high", "xhigh", "max", "ultra"}
CONFIG_ENV = "AGENT_CONFIG"
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


class ConfigError(Exception):
    pass


# чтение YAML

def _reject_yaml_features(text: str) -> None:
    try:
        events = list(yaml.parse(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError as e:
        raise ConfigError(f"синтаксическая ошибка YAML: {e}") from None
    for ev in events:
        if isinstance(ev, yaml.AliasEvent):
            raise ConfigError("YAML-псевдонимы (*alias) не допускаются")
        if getattr(ev, "anchor", None):
            raise ConfigError("YAML-якоря (&anchor) не допускаются")
        tag = getattr(ev, "tag", None)
        if tag is not None:
            raise ConfigError(f"явные YAML-теги не допускаются: {tag}")
        if isinstance(ev, yaml.ScalarEvent) and ev.value == "<<" and ev.style is None:
            raise ConfigError("merge-ключ '<<' не допускается")


def load_yaml(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"файл конфигурации не найден: {path}") from None
    _reject_yaml_features(text)
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ConfigError("корень servers.yaml должен быть словарём")
    return data


# проверки

def _keys(d: Any, where: str, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(d, dict):
        raise ConfigError(f"{where}: ожидался словарь")
    unknown = set(d) - required - set(optional)
    if unknown:
        raise ConfigError(f"{where}: неподдерживаемые поля {sorted(unknown)}")
    missing = required - set(d)
    if missing:
        raise ConfigError(f"{where}: отсутствуют поля {sorted(missing)}")
    return d


def _num(v: Any, where: str, *, lo=None, hi=None, integer=False, allow_none=False):
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (integer and not isinstance(v, int)):
        raise ConfigError(f"{where}: ожидалось {'целое ' if integer else ''}число")
    if lo is not None and v < lo:
        raise ConfigError(f"{where}: значение меньше {lo}")
    if hi is not None and v > hi:
        raise ConfigError(f"{where}: значение больше {hi}")
    return v


def _str(v: Any, where: str, *, allow_none=False) -> str | None:
    if v is None and allow_none:
        return None
    if not isinstance(v, str) or not v.strip():
        raise ConfigError(f"{where}: ожидалась непустая строка")
    return v


GEN_KEYS = {"temperature", "max_tokens", "top_p"}


def _generation(d: Any, where: str) -> dict:
    _keys(d, where, {"max_tokens"}, GEN_KEYS)
    out = {"max_tokens": _num(d["max_tokens"], f"{where}.max_tokens", lo=1, integer=True)}
    if "temperature" in d and d["temperature"] is not None:
        out["temperature"] = _num(d["temperature"], f"{where}.temperature", lo=0, hi=2)
    if "top_p" in d and d["top_p"] is not None:
        out["top_p"] = _num(d["top_p"], f"{where}.top_p", lo=0, hi=1)
    return out


@dataclass(frozen=True)
class CodexSettings:
    """Поставщик codex_cli: одноразовый `codex exec` под подпиской ChatGPT.

    Модель и уровень усилий задаются здесь, а не CHECKER_MODEL: идентификаторы Codex
    отличаются от идентификаторов шлюза. codex_home — отдельная папка настроек и входа
    вне базы; executable — явный путь к codex.exe, иначе адаптер ищет его сам.
    """
    model: str
    reasoning_effort: str
    codex_home: str
    context_window_tokens: int
    effective_context_window_percent: int
    materials_limit_tokens: int
    executable: str | None = None

    @property
    def effective_window_tokens(self) -> int:
        return self.context_window_tokens * self.effective_context_window_percent // 100


@dataclass(frozen=True)
class Provider:
    name: str
    protocol: str
    url: str
    api_key_env: str
    codex: CodexSettings | None = None

    def api_key(self) -> str | None:
        if not self.api_key_env:
            return None
        v = os.environ.get(self.api_key_env)
        return v if v else None


@dataclass(frozen=True)
class ModelService:
    provider: Provider
    model: str | None
    generation: dict
    context_tokens: int | None
    response_reserve_tokens: int
    timeout_seconds: float
    extra: dict = field(default_factory=dict)



@dataclass
class Config:
    path: Path
    root: Path
    raw: dict
    providers: dict[str, Provider]
    web_search: ModelService | None = None
    checker: ModelService | None = None
    checker_problem: str | None = None
    project: dict | None = None


def _providers(d: Any) -> dict:
    if not isinstance(d, dict) or not d:
        raise ConfigError("providers: ожидался непустой словарь")
    return d


CODEX_KEYS = {"protocol", "model", "reasoning_effort", "codex_home", "context_window_tokens",
              "effective_context_window_percent", "materials_limit_tokens"}


def _abs_path(v: Any, where: str) -> str:
    """Абсолютный путь; допускаются переменные окружения вида %LOCALAPPDATA%."""
    raw = _str(v, where)
    if os.name != "nt":
        raw = re.sub(r"%([A-Za-z_][A-Za-z_0-9]*)%",
                     lambda m: os.environ.get(m[1], m[0]), raw)
    expanded = os.path.expandvars(raw)
    if "%" in expanded or "$" in expanded or not Path(expanded).is_absolute():
        raise ConfigError(f"{where}: ожидался абсолютный путь (переменные окружения "
                          "должны раскрываться)")
    return expanded


def _codex_provider(p: Any, name: str) -> Provider:
    where = f"providers.{name}"
    p = _keys(p, where, CODEX_KEYS, {"executable"})
    effort = _str(p["reasoning_effort"], f"{where}.reasoning_effort")
    if effort not in CODEX_EFFORTS:
        raise ConfigError(f"{where}.reasoning_effort: одно из {sorted(CODEX_EFFORTS)}")
    window = _num(p["context_window_tokens"], f"{where}.context_window_tokens", lo=8000,
                  integer=True)
    pct = _num(p["effective_context_window_percent"],
               f"{where}.effective_context_window_percent", lo=1, hi=100, integer=True)
    materials = _num(p["materials_limit_tokens"], f"{where}.materials_limit_tokens", lo=1000,
                     integer=True)
    settings = CodexSettings(
        model=_str(p["model"], f"{where}.model"), reasoning_effort=effort,
        codex_home=_abs_path(p["codex_home"], f"{where}.codex_home"),
        context_window_tokens=window, effective_context_window_percent=pct,
        materials_limit_tokens=materials,
        executable=(_abs_path(p["executable"], f"{where}.executable")
                    if p.get("executable") is not None else None))
    if materials >= settings.effective_window_tokens:
        raise ConfigError(f"{where}.materials_limit_tokens: не меньше эффективного окна")
    return Provider(name, CODEX_PROTOCOL, "", "", codex=settings)


def provider_protocol(cfg_raw: dict, name: Any) -> str | None:
    """Протокол провайдера без проверки остальных полей (None, если не определить)."""
    provs = cfg_raw.get("providers") if isinstance(cfg_raw, dict) else None
    p = provs.get(name) if isinstance(provs, dict) and isinstance(name, str) else None
    return p.get("protocol") if isinstance(p, dict) else None


def model_url(raw: dict, name: str | None = None) -> str:
    """Resolve the shared HTTP endpoint before optional service fallback."""
    from urllib.parse import urlsplit

    field = "AGENT_MODEL_API_URL"
    if field in os.environ:
        url = os.environ[field]
    else:
        if name is None:
            services = raw.get("services")
            web = services.get("web_search") if isinstance(services, dict) else None
            name = web.get("provider") if isinstance(web, dict) else None
            if not isinstance(name, str) or provider_protocol(raw, name) != HTTP_PROTOCOL:
                name = "routerai"
        field = f"providers.{name}.url"
        provider = _providers(raw.get("providers")).get(name)
        url = provider.get("url") if isinstance(provider, dict) else None
    try:
        if isinstance(url, str) and url.startswith("https://"):
            parts = urlsplit(url)
            host = (parts.hostname or "").encode("idna").decode()
            if (host and (":" in host or all(re.fullmatch(
                    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                    for label in host.split(".")))
                    and parts.username is None and parts.port != 0
                    and not parts.netloc.endswith(":")
                    and not re.search(r"[\s\x00-\x1f\x7f\\?#]", url)):
                return url
    except ValueError:
        pass
    raise ConfigError(f"{field}: требуется корректный адрес https://")


def _provider(cfg_raw: dict, name: Any, where: str) -> Provider:
    name = _str(name, where)
    provs = _providers(cfg_raw.get("providers"))
    if name not in provs:
        raise ConfigError(f"{where}: провайдер '{name}' не определён в providers")
    if isinstance(provs[name], dict) and provs[name].get("protocol") == CODEX_PROTOCOL:
        return _codex_provider(provs[name], name)
    p = _keys(provs[name], f"providers.{name}", {"protocol", "url", "api_key_env"})
    if p["protocol"] not in PROTOCOLS:
        raise ConfigError(f"providers.{name}.protocol: не реализован '{p['protocol']}'; "
                          f"доступно {sorted(PROTOCOLS)}")
    url = model_url(cfg_raw, name)
    env = _str(p["api_key_env"], f"providers.{name}.api_key_env")
    if not _ENV_NAME.match(env):
        raise ConfigError(f"providers.{name}.api_key_env: ожидалось имя переменной окружения, "
                          "не значение ключа")
    return Provider(name, p["protocol"], url, env)


WEB_KEYS = {"provider", "model", "generation", "context_tokens",
            "response_reserve_tokens", "timeout_seconds", "verified_filters"}
CHECKER_KEYS = {"api_model", "api_max_requests", "provider", "generation", "context_tokens",
                "response_reserve_tokens", "timeout_seconds", "limits",
                "second_opinion_wiki_tools", "consult_enabled"}
CHECKER_LIMITS = {"lint_script_runs_per_ingest"}
PROJECT_KEYS = {"calculation"}
CALC_KEYS = {"timeout_seconds", "output_limit_bytes"}
KNOWN_FILTERS = {"search_recency_filter", "search_domain_filter", "web_search_options"}


def _checker_limits(d: Any) -> dict:
    lim = _keys(d, "services.checker.limits", CHECKER_LIMITS)
    return {k: _num(lim[k], f"services.checker.limits.{k}", lo=1, hi=20, integer=True)
            for k in CHECKER_LIMITS}


def _model_common(d: dict, where: str, cfg_raw: dict) -> dict:
    prov = _provider(cfg_raw, d["provider"], f"{where}.provider")
    model = d.get("model")
    if model is not None:
        model = _str(model, f"{where}.model")
    gen = _generation(d["generation"], f"{where}.generation")
    ctx = _num(d.get("context_tokens"), f"{where}.context_tokens", lo=1000, integer=True,
               allow_none=True)
    if prov.codex is not None:
        # Окно Codex — эффективное окно каталога модели (доля применяется один раз);
        # заданный в сервисе context_tokens может только уменьшить его.
        eff = prov.codex.effective_window_tokens
        ctx = eff if ctx is None else min(ctx, eff)
        model = prov.codex.model
    reserve = _num(d["response_reserve_tokens"], f"{where}.response_reserve_tokens", lo=1,
                   integer=True)
    if ctx is not None and reserve >= ctx:
        raise ConfigError(f"{where}: резерв ответа не меньше контекста")
    if reserve < gen["max_tokens"]:
        raise ConfigError(f"{where}: response_reserve_tokens меньше generation.max_tokens")
    tmo = _num(d["timeout_seconds"], f"{where}.timeout_seconds", lo=1, hi=1800)
    return dict(provider=prov, model=model, generation=gen, context_tokens=ctx,
                response_reserve_tokens=reserve, timeout_seconds=float(tmo))


def _graphics_provider(conversion: dict, cfg_raw: dict) -> None:
    """Для графики через Codex CLI проверяем тайм-аут пачки вместе с бюджетом convert."""
    g = conversion.get("graphics") if isinstance(conversion, dict) else None
    if not isinstance(g, dict) or g.get("provider") is None:
        return
    where = "services.project.conversion.graphics.provider"
    prov = _provider(cfg_raw, g["provider"], where)
    if prov.codex is None:
        raise ConfigError(f"{where}: поддерживается только провайдер {CODEX_PROTOCOL}; "
                          "HTTP-вариант задаётся общим адресом и api_key_env без provider")
    from dataclasses import asdict

    from .graphicsprovider import BUDGET_MARGIN, CODEX_BATCH_TIMEOUT
    g["provider_protocol"] = CODEX_PROTOCOL
    g["codex"] = asdict(prov.codex)
    g["timeout_seconds"] = g.get("timeout_seconds", CODEX_BATCH_TIMEOUT)
    budget = conversion.get("call_budget_seconds", 240)
    if budget < g["timeout_seconds"] + BUDGET_MARGIN:
        raise ConfigError("services.project.conversion.call_budget_seconds: для описания графики "
                          f"через {CODEX_PROTOCOL} нужно не меньше timeout_seconds графики + "
                          f"{BUDGET_MARGIN} ({g['timeout_seconds'] + BUDGET_MARGIN} с)")


def required_path(name: str, *, directory=False) -> Path:
    value = os.environ.get(name)
    if not value or not Path(value).is_absolute():
        raise ConfigError(f"{name}: требуется абсолютный путь")
    path = Path(value)
    if not (path.is_dir() if directory else path.is_file()):
        raise ConfigError(f"{name}: путь не найден: {path}")
    return path.resolve()


def config_path() -> Path:
    return required_path(CONFIG_ENV)


def runtime():
    root = required_path("KNOWLEDGE_ROOT", directory=True)
    agent = required_path("AGENT_ROOT", directory=True)
    config = config_path()
    if not (agent / "tools/wikicore").is_dir():
        raise ConfigError("AGENT_ROOT: нет tools/wikicore")
    if not (root / "workspace/config/lint.yaml").is_file():
        raise ConfigError("KNOWLEDGE_ROOT: нет workspace/config/lint.yaml")
    storage = load_yaml(config).get("storage", {})
    if Path(_abs_path(storage.get("root"), "storage.root")).resolve() != root:
        raise ConfigError("KNOWLEDGE_ROOT не совпадает с storage.root")
    return root


def checks_problem():
    mode = os.getenv("AGENT_CHECKS")
    if mode == "off":
        return "Проверки отключены (AGENT_CHECKS=off)"
    if mode == "codex":
        missing = [k for k, test in (("AGENT_CODEX", Path.is_file), ("AGENT_CODEX_HOME", Path.is_dir))
                   if not os.getenv(k) or not test(Path(os.environ[k]))]
        if missing:
            return "Codex: проверьте " + ", ".join(missing)
    if mode == "api" and not os.getenv("ROUTERAI_API_KEY", "").strip():
        return "Для внешнего API нужен ROUTERAI_API_KEY"
    return None


def select_checks(raw):
    mode = os.getenv("AGENT_CHECKS")
    if not mode:
        return
    checker = raw["services"]["checker"]
    checker["provider"] = "codex" if mode == "codex" else "routerai"
    g = raw["services"].get("project", {}).get("conversion", {}).get("graphics")
    if g is not None:
        if mode == "codex" and not checks_problem():
            g["provider"] = "codex"
        else:
            g.pop("provider", None)
            g.pop("timeout_seconds", None)
            g["model_id"] = os.getenv("AGENT_CHECK_MODEL") or checker.get("api_model", g.get("model_id"))
            g["model_env"] = "AGENT_CHECK_MODEL"


def load(service: str, path: Path | None = None) -> Config:
    """Загрузить конфигурацию для сервиса web_search | checker | project."""
    path = Path(path) if path else config_path()
    raw = load_yaml(path)
    _keys(raw, "servers.yaml", {"schema_version", "storage", "providers", "services"})
    if raw["schema_version"] != SCHEMA_VERSION:
        raise ConfigError(f"schema_version: ожидалось {SCHEMA_VERSION}")
    st = _keys(raw["storage"], "storage", {"root"})
    root = Path(_abs_path(st["root"], "storage.root"))
    endpoint = model_url(raw)
    services = raw["services"]
    if not isinstance(services, dict):
        raise ConfigError("services: ожидался словарь")
    checker = services.get("checker")
    if isinstance(checker, dict):
        limits = checker.get("limits")
        obsolete = []
        if "result_verify_wiki_tools" in checker:
            obsolete.append("services.checker.result_verify_wiki_tools")
        if isinstance(limits, dict) and "verify_attempts_per_task" in limits:
            obsolete.append("services.checker.limits.verify_attempts_per_task")
        if obsolete:
            raise ConfigError("Удалите из конфигурации строки с параметрами: " + ", ".join(obsolete))
    unknown = set(services) - {"web_search", "checker", "project"}
    if unknown:
        raise ConfigError(f"services: неподдерживаемые разделы {sorted(unknown)}")
    select_checks(raw)
    cfg = Config(path=path, root=root, raw=raw, providers={})

    if service == "web_search":
        d = _keys(services.get("web_search"), "services.web_search",
                  {"provider", "model", "generation", "response_reserve_tokens",
                   "timeout_seconds", "verified_filters"}, WEB_KEYS)
        common = _model_common(d, "services.web_search", raw)
        if common["provider"].protocol != HTTP_PROTOCOL:
            raise ConfigError("services.web_search.provider: веб-поиск работает только через "
                              f"{HTTP_PROTOCOL}")
        if common["model"] is None:
            raise ConfigError("services.web_search.model: API-id модели поиска не задан")
        vf = d["verified_filters"]
        if not isinstance(vf, list) or any(f not in KNOWN_FILTERS for f in vf):
            raise ConfigError("services.web_search.verified_filters: список из "
                              f"{sorted(KNOWN_FILTERS)}; включать только проверенные на шлюзе")
        if os.getenv("AGENT_CHECKS"):
            from dataclasses import replace
            common["provider"] = replace(common["provider"], api_key_env="ROUTERAI_API_KEY_WEB")
        cfg.web_search = ModelService(**common, extra={"verified_filters": list(vf)})
    elif service == "checker":
        d = services.get("checker")
        _keys(d, "services.checker", {"limits"}, CHECKER_KEYS)
        limits = _checker_limits(d["limits"])
        codex = provider_protocol(raw, d.get("provider")) == CODEX_PROTOCOL
        problem = checks_problem()
        if problem:
            cfg.checker_problem = problem
            cfg.project = {"limits": limits}
            return cfg
        model = (os.getenv("AGENT_CHECK_MODEL") or d.get("api_model")) if os.getenv("AGENT_CHECKS") else os.getenv("CHECKER_MODEL")
        # Для codex_cli модель задаёт провайдер в servers.yaml, CHECKER_MODEL не нужна.
        if not codex and (not isinstance(model, str) or not model.strip()):
            raise ConfigError("CHECKER_MODEL: модель не настроена")
        # Остальные ошибки модельного профиля сохраняют скриптовую часть.
        try:
            missing = {"provider", "generation", "context_tokens",
                       "response_reserve_tokens", "timeout_seconds"} - set(d)
            if missing:
                raise ConfigError(f"services.checker: для модельного вызова нет полей {sorted(missing)}")
            common = _model_common(d, "services.checker", raw)
            if common["provider"].codex is None:
                common["model"] = model
            if common["context_tokens"] is None:
                raise ConfigError("services.checker.context_tokens: лимит контекста не задан")
            enabled_wiki_tools = {}
            name = "second_opinion_wiki_tools"
            value = d.get(name, False)
            if not isinstance(value, bool):
                raise ConfigError(f"services.checker.{name}: true или false")
            if value and common["provider"].codex is None and not os.getenv("AGENT_CHECKS"):
                raise ConfigError(f"services.checker.{name}: только для провайдера codex_cli")
            if value:
                enabled_wiki_tools[name] = True
            consult = d.get("consult_enabled", False)
            if not isinstance(consult, bool):
                raise ConfigError("services.checker.consult_enabled: true или false")
            if consult and common["provider"].codex is None and not os.getenv("AGENT_CHECKS"):
                raise ConfigError("services.checker.consult_enabled: только для "
                                  "провайдера codex_cli")
            extra = {"limits": limits, **enabled_wiki_tools}
            if os.getenv("AGENT_CHECKS") == "api":
                extra["api_max_requests"] = _num(d.get("api_max_requests", 8),
                    "services.checker.api_max_requests", lo=2, hi=64, integer=True)
            if consult:
                extra["consult_enabled"] = True
            cfg.checker = ModelService(**common, extra=extra)
        except ConfigError as e:
            cfg.checker = None
            cfg.checker_problem = str(e)
        cfg.project = {"limits": limits}
    elif service == "project":
        d = _keys(services.get("project"), "services.project", PROJECT_KEYS,
                  PROJECT_KEYS | {"conversion"})
        c = _keys(d["calculation"], "services.project.calculation", CALC_KEYS)
        calc = {
            "python": sys.executable,
            "timeout_seconds": _num(c["timeout_seconds"], "calculation.timeout_seconds",
                                    lo=1, hi=3600),
            "output_limit_bytes": _num(c["output_limit_bytes"], "calculation.output_limit_bytes",
                                       lo=1024, hi=10 * 1024 * 1024, integer=True),
        }
        ck = services.get("checker")
        if not isinstance(ck, dict):
            raise ConfigError("services.checker: не задан (лимиты проверок общие для project и checker)")
        cfg.project = {"calculation": calc, "limits": _checker_limits(ck.get("limits"))}
        from .conversionconfig import parse_conversion
        conversion = parse_conversion(d.get("conversion"))
        if "graphics" in conversion:
            conversion["graphics"]["base_url"] = endpoint
        _graphics_provider(conversion, raw)
        cfg.project["conversion"] = conversion
    else:
        raise ConfigError(f"неизвестный сервис {service}")
    return cfg


def secret_env_names(raw: dict) -> list[str]:
    """Имена всех переменных окружения с секретами (для очистки окружения расчёта)."""
    names = set()
    for p in (raw.get("providers") or {}).values():
        if isinstance(p, dict) and isinstance(p.get("api_key_env"), str):
            names.add(p["api_key_env"])

    return sorted(names)
