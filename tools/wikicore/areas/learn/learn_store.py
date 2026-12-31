"""Пути, текст и снимки файлов памяти диалога."""
import re
import time
from pathlib import Path
from typing import Any

from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_create
from wikicore.formats.lines import check_new_text, decode_utf8
from wikicore.base.paths import split_rel

RULE_LIMIT_BYTES = 64 * 1024
EPISODE_LIMIT_BYTES = 16 * 1024
LIST_LIMIT = 1000
RULE_FILES = frozenset({"dialog-rules.md", "dialog-rules-inactive.md"})
EPISODE_RE = re.compile(r"episodes/E-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}\.md\Z")


def learn_dir(ctx: Any) -> Path:
    return ctx.vault.workspace / "learn"


def resolve(ctx: Any, path: str) -> tuple[str, Path]:
    try:
        rel = "/".join(split_rel(path))
        if rel not in RULE_FILES and not EPISODE_RE.fullmatch(rel):
            raise OpError("invalid_path", "путь вне белого списка", path)
        target = ctx.vault.resolve_in(learn_dir(ctx), rel)
        if target.exists() and not target.is_file():
            raise OpError("invalid_path", "цель не является обычным файлом", rel)
        return rel, target
    except OpError as e:
        if e.code in {"invalid_argument", "path_forbidden"}:
            raise OpError("invalid_path", e.message, path) from None
        raise


def encode(text: str) -> bytes:
    try:
        check_new_text(text, "content")
        if "﻿" in text:
            raise OpError("invalid_content", "BOM недопустим")
        return text.encode("utf-8")
    except (OpError, UnicodeError) as e:
        raise OpError("invalid_content", str(e)) from None


def decode(data: bytes) -> str:
    try:
        text = decode_utf8(data)
    except OpError as e:
        raise OpError("invalid_content", e.message) from None
    encode(text)
    return text


def snapshot(ctx: Any, rel: str, data: bytes, sha: str) -> None:
    name = rel[:-3]
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    history = f".history/{name}.{stamp}-{sha[:8]}.md"
    try:
        target = ctx.vault.resolve_in(learn_dir(ctx), history)
        if target.exists():
            if not target.is_file():
                raise OpError("invalid_path", "цель снимка не является файлом")
            return
        atomic_create(target, data)
    except OpError as e:
        if e.code == "already_exists":
            return
        if e.code == "path_forbidden":
            raise OpError("invalid_path", e.message) from None
        raise
