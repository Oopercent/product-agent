"""Правила lint.yaml и проверка формы страницы (общие для project и checker)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from .markdown import (OVERVIEW, PAGE_RE, PageFormatError, as_list, page_kind, parse_page)


DIAGRAM_FIELDS = {"java": "AGENT_JAVA", "jar": "AGENT_PLANTUML_JAR", "dot": "AGENT_GRAPHVIZ_DOT"}


class RulesError(Exception):
    pass


@dataclass
class Rules:
    page_name_re: re.Pattern
    kind_statuses: dict[str, list[str]]
    approvable: set[str]
    overview_name: str
    overview_statuses: list[str]
    service_files: list[str]
    required: list[str]
    optional: list[str]
    required_if_superseded: list[str]
    script_runs: int
    formats: list[str]
    raw: dict


def load_rules(path: Path) -> Rules:
    try:
        d = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RulesError(f"lint.yaml не найден: {path}") from None
    except yaml.YAMLError as e:
        raise RulesError(f"lint.yaml: ошибка YAML: {e}") from None
    try:
        if "plantuml" in d:
            for name, key in DIAGRAM_FIELDS.items():
                d["plantuml"][name] = os.environ.get(key, "")
        kinds = {k: list(v["statuses"]) for k, v in d["page_kinds"].items()}
        md = d["page_metadata"]
        return Rules(
            page_name_re=re.compile(d["page_name_pattern"]),
            kind_statuses=kinds,
            approvable=set(d.get("approvable_kinds") or []),
            overview_name=d["overview"]["filename"],
            overview_statuses=list(d["overview"]["statuses"]),
            service_files=list(d["service_files"]),
            required=list(md["required"]),
            optional=list(md.get("optional") or []),
            required_if_superseded=list(md.get("required_if_superseded") or []),
            script_runs=int(d["ingest"]["script_runs"]),
            formats=[str(f).lower() for f in d["raw"]["formats"]],
            raw=d,
        )
    except (KeyError, TypeError, ValueError) as e:
        raise RulesError(f"lint.yaml: неполная структура ({type(e).__name__}: {e})") from None


def form_problems(name: str, text: str, rules: Rules, *, existing: set[str] | None = None
                  ) -> tuple[list[str], object]:
    """Проблемы формы одной страницы. existing — имена страниц (без .md) для superseded_by."""
    probs: list[str] = []
    is_overview = name == rules.overview_name
    if not is_overview and not rules.page_name_re.match(name):
        probs.append("имя не соответствует шаблону ПРЕФИКС-NNNN-слаг.md")
        return probs, None
    try:
        page = parse_page(name, text)
    except PageFormatError as e:
        return [str(e)], None
    probs.extend(page.problems)
    meta = page.meta
    allowed = set(rules.required) | set(rules.optional) | set(rules.required_if_superseded)
    unknown = sorted(set(meta) - allowed)
    if unknown:
        probs.append(f"недопустимые поля метаданных: {unknown}")
    for f in rules.required:
        if f not in meta:
            probs.append(f"нет обязательного поля {f}")
    status = meta.get("status")
    statuses = rules.overview_statuses if is_overview else \
        rules.kind_statuses.get(page_kind(name) or "", [])
    if status is not None and status not in statuses:
        probs.append(f"статус {status!r} недопустим для вида; допустимо {statuses}")
    if status == "superseded":
        for f in rules.required_if_superseded:
            if not meta.get(f):
                probs.append(f"superseded без поля {f}")
    elif "superseded_by" in meta:
        probs.append("superseded_by допустим только при status: superseded")
    sb = meta.get("superseded_by")
    if sb is not None:
        if not isinstance(sb, str):
            probs.append("superseded_by должен быть строкой с именем страницы")
        else:
            t = sb[:-3] if sb.endswith(".md") else sb
            if t == name[:-3]:
                probs.append("superseded_by указывает на саму страницу")
            elif existing is not None and t not in existing:
                probs.append(f"superseded_by: страница {t} не найдена")
    if "sources" in meta and not isinstance(meta["sources"], list):
        probs.append("sources должен быть списком")
    elif isinstance(meta.get("sources"), list):
        for s in meta["sources"]:
            if not isinstance(s, str) or not s.strip():
                probs.append("sources: элементы должны быть непустыми строками")
                break
    if "aliases" in meta and not isinstance(meta["aliases"], list):
        probs.append("aliases должен быть списком")
    return probs, page


def is_wiki_page_name(name: str, rules: Rules) -> bool:
    return name == rules.overview_name or bool(rules.page_name_re.match(name))


def page_sources(page) -> list[str]:
    return [s for s in as_list(page.meta.get("sources")) if isinstance(s, str)]
