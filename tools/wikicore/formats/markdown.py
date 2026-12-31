"""Разбор страниц wiki: frontmatter, заголовки, ссылки; блоки кода исключаются."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import yaml

PAGE_RE = re.compile(r"^(DEF|CON|ENT|SUM|CMP|SYN)-([0-9]{4})-([a-z0-9]+(?:-[a-z0-9]+)*)\.md$")
PAGE_STEM_RE = re.compile(r"^(DEF|CON|ENT|SUM|CMP|SYN)-([0-9]{4})-([a-z0-9]+(?:-[a-z0-9]+)*)$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
OVERVIEW = "overview.md"
SERVICE_FILES = ("index.md", "graph.json", "SOURCES.md", "log.md")
WIKILINK_RE = re.compile(r"\[\[([^\[\]\n|#]+)(?:#([^\[\]\n|]*))?(?:\|([^\[\]\n]*))?\]\]")
MDLINK_RE = re.compile(r"(?<!!)\[([^\]\n]*)\]\(([^)\s]+\.md)(?:#([^)\s]*))?\)")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
CITE_RE = re.compile(
    r"\(\s*\[\[(SUM-[0-9]{4}-[a-z0-9]+(?:-[a-z0-9]+)*)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]"
    r"\s*,\s*(.*?)\s*,\s*«(.+?)»\s*\)")
FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")


class PageFormatError(Exception):
    pass


@dataclass
class Heading:
    position: int   # номер строки (с 1)
    level: int
    text: str
    parent: int | None   # позиция родительского заголовка


@dataclass
class Link:
    target: str          # имя страницы без .md
    section: str | None
    line: int
    heading: int | None  # позиция ближайшего заголовка выше


IMAGE_SUFFIXES = frozenset({".png", ".svg", ".jpg", ".jpeg"})


@dataclass
class Attachment:
    target: str
    line: int
    heading: int | None


@dataclass
class ParsedPage:
    name: str
    meta: dict
    title: str | None
    headings: list[Heading] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    views: list[Attachment] = field(default_factory=list)
    body_start: int = 1
    problems: list[str] = field(default_factory=list)


def page_kind(name: str) -> str | None:
    m = PAGE_RE.match(name)
    return m.group(1) if m else None


def page_number(name: str) -> int | None:
    m = PAGE_RE.match(name)
    return int(m.group(2)) if m else None


def split_frontmatter(text: str) -> tuple[str | None, int]:
    """Вернуть текст frontmatter и номер первой строки тела (с 1)."""
    lines = text.split("\n")
    if not lines or lines[0].rstrip("\r") != "---":
        return None, 1
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r") == "---":
            return "\n".join(l.rstrip("\r") for l in lines[1:i]), i + 2
    raise PageFormatError("frontmatter не закрыт строкой ---")


def parse_meta(fm: str) -> dict:
    try:
        for ev in yaml.parse(fm, Loader=yaml.SafeLoader):
            if isinstance(ev, yaml.AliasEvent) or getattr(ev, "anchor", None):
                raise PageFormatError("якоря и псевдонимы YAML во frontmatter недопустимы")
            if getattr(ev, "tag", None) is not None:
                raise PageFormatError("явные теги YAML во frontmatter недопустимы")
        data = yaml.safe_load(fm) if fm.strip() else {}
    except (yaml.YAMLError, ValueError, OverflowError) as e:
        raise PageFormatError(f"frontmatter: ошибка YAML: {str(e)[:200]}")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise PageFormatError("frontmatter должен быть словарём")
    return data


def _strip_inline_code(line: str) -> str:
    return INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line)


def parse_page(name: str, text: str) -> ParsedPage:
    fm, body_start = split_frontmatter(text)
    meta = parse_meta(fm) if fm is not None else {}
    page = ParsedPage(name=name, meta=meta, title=None, body_start=body_start)
    if fm is None:
        page.problems.append("нет frontmatter")
    lines = text.split("\n")
    in_fence: str | None = None
    stack: list[Heading] = []
    current: int | None = None
    for idx in range(body_start - 1, len(lines)):
        raw = lines[idx].rstrip("\r")
        lineno = idx + 1
        fm_ = FENCE_RE.match(raw)
        if in_fence:
            if fm_ and fm_.group(1)[0] == in_fence[0] and len(fm_.group(1)) >= len(in_fence) \
                    and raw.strip() == fm_.group(1):
                in_fence = None
            continue
        if fm_:
            in_fence = fm_.group(1)
            continue
        if raw.startswith("    ") or raw.startswith("\t"):
            continue  # блок кода с отступом
        hm = HEADING_RE.match(raw)
        if hm:
            level = len(hm.group(1))
            text_h = hm.group(2).strip()
            while stack and stack[-1].level >= level:
                stack.pop()
            h = Heading(lineno, level, text_h, stack[-1].position if stack else None)
            page.headings.append(h)
            stack.append(h)
            current = lineno
            if level == 1 and page.title is None:
                page.title = text_h
        clean = _strip_inline_code(raw)
        for m in WIKILINK_RE.finditer(clean):
            tgt = m.group(1).strip().removesuffix("\\") if m.group(3) else m.group(1).strip()
            embedded = m.start() > 0 and clean[m.start() - 1] == "!"
            if embedded and not (tgt.endswith(".md") or PAGE_STEM_RE.match(tgt) or tgt == "overview"):
                if tgt.startswith("c4/"):
                    page.views.append(Attachment(tgt, lineno, current))
                    continue
                page.attachments.append(Attachment(tgt, lineno, current))
                continue
            if tgt.endswith(".md"):
                tgt = tgt[:-3]
            sec = m.group(2).strip() if m.group(2) else None
            page.links.append(Link(tgt, sec or None, lineno, current))
        for m in MDLINK_RE.finditer(clean):
            href = m.group(2)
            if "/" in href or "\\" in href or ":" in href:
                continue  # внешние и межкаталожные ссылки не являются ссылками wiki
            page.links.append(Link(href[:-3], (m.group(3) or None), lineno, current))
    if in_fence:
        page.problems.append("незакрытый блок кода")
    if page.title is None:
        page.problems.append("нет заголовка первого уровня")
    return page


def as_list(v) -> list:
    if v is None:
        return []
    if isinstance(v, list):
        return v
    return [v]
