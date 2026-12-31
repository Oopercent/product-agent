"""Узкая память диалога: белый список, контроль версии и снимки правил."""
from __future__ import annotations

from contextlib import contextmanager
import re

from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_create, atomic_replace, file_lock, lock_path_for, sha256_bytes
from .learn_store import (EPISODE_LIMIT_BYTES, EPISODE_RE, LIST_LIMIT, RULE_FILES,
                          RULE_LIMIT_BYTES, decode, encode, learn_dir, resolve, snapshot)


@contextmanager
def _lock(ctx):
    from .learn_actions import recover
    if (ctx.vault.workspace / "dialog_memory").exists():
        raise OpError("operation_incomplete", "Найдена workspace/dialog_memory. Повторите setup.")
    with file_lock(lock_path_for(ctx.vault.root, "learn")):
        try:
            recover(ctx)
        except OpError as err:
            if err.code == "path_forbidden":
                raise OpError("invalid_path", err.message) from None
            raise
        yield


def learn_read(res, ctx, path):
    with _lock(ctx):
        _, target = resolve(ctx, path)
        if not target.exists():
            raise OpError("not_found", "файл не найден", path)
        data = target.read_bytes()
        res.data.update(content=decode(data), sha256=sha256_bytes(data), bytes=len(data))


def learn_list(res, ctx, prefix=None):
    if prefix is not None and not isinstance(prefix, str):
        raise OpError("invalid_path", "prefix должен быть строкой")
    with _lock(ctx):
        # Проверяем область даже при отсутствии разрешённых файлов.
        resolve(ctx, "dialog-rules.md")
        area = learn_dir(ctx)
        names = list(RULE_FILES)
        try:
            episodes = ctx.vault.resolve_in(area, "episodes")
        except OpError as e:
            raise OpError("invalid_path", e.message) from None
        if episodes.exists():
            if not episodes.is_dir():
                raise OpError("invalid_path", "episodes не является каталогом")
            names.extend("episodes/" + p.name for p in episodes.iterdir()
                         if EPISODE_RE.fullmatch("episodes/" + p.name))
        items = []
        for rel in sorted(names):
            if prefix is not None and not rel.startswith(prefix):
                continue
            _, target = resolve(ctx, rel)
            if not target.exists():
                continue
            if len(items) == LIST_LIMIT:
                res.warn("список ограничен 1000 файлами")
                break
            data = target.read_bytes()
            items.append({"path": rel, "bytes": len(data), "sha256": sha256_bytes(data)})
        res.data["items"] = items


def learn_write(res, ctx, path=None, action=None, content=None, expected_sha256=None,
                old_str=None, new_str=None, **fields):
    from .learn_actions import FIELDS, write_locked
    with _lock(ctx):
        fields = {k: v for k, v in fields.items() if v is not None}
        if action in FIELDS:
            if any(v is not None for v in (path, content, old_str, new_str)):
                raise OpError("invalid_content", "для структурного действия путь определяет сервер")
            if expected_sha256 is not None:
                fields["expected_sha256"] = expected_sha256
            return write_locked(res, ctx, action, fields)
        if fields:
            raise OpError("invalid_content", "лишние аргументы для текстовой операции")
        rel, target = resolve(ctx, path)
        if action not in {"create", "append", "str_replace"}:
            raise OpError("invalid_content", "неизвестное действие")
        exists = target.exists()
        if action == "create" and exists:
            raise OpError("already_exists", "файл уже существует", rel)
        if action != "create" and not exists:
            raise OpError("not_found", "файл не найден", rel)
        previous = target.read_bytes() if exists else None
        previous_sha = sha256_bytes(previous) if exists else None
        if action != "create" and expected_sha256 != previous_sha:
            raise OpError("version_conflict", "файл изменился",
                          {"sha256": previous_sha})
        if action == "create":
            if expected_sha256 is not None or old_str is not None or new_str is not None:
                raise OpError("invalid_content", "create принимает только content")
            data = encode(content)
        elif action == "append":
            if old_str is not None or new_str is not None:
                raise OpError("invalid_content", "append принимает только content и expected_sha256")
            encode(content)
            data = encode(decode(previous) + content)
        else:
            if content is not None:
                raise OpError("invalid_content", "str_replace не принимает content")
            encode(old_str)
            encode(new_str)
            if not old_str or old_str == new_str:
                raise OpError("invalid_content", "old_str пуст или равен new_str")
            text = decode(previous)
            # Перекрывающиеся вхождения также считаются неоднозначными.
            count = sum(1 for _ in re.finditer(r"(?=" + re.escape(old_str) + r")", text))
            if not count:
                raise OpError("no_match", "фрагмент не найден")
            if count != 1:
                raise OpError("ambiguous_match", "несколько вхождений", {"count": count})
            data = encode(text.replace(old_str, new_str, 1))
        limit = RULE_LIMIT_BYTES if rel in RULE_FILES else EPISODE_LIMIT_BYTES
        if len(data) > limit:
            raise OpError("too_large", f"итоговый файл больше {limit} байт")
        if action != "create" and rel in RULE_FILES:
            snapshot(ctx, rel, previous, previous_sha)
        # Повторная проверка пути перед записью; блокировка защищает вызовы модуля,
        # но не является защитой от подмены пути сторонним процессом.
        resolve(ctx, rel)
        try:
            sha = atomic_create(target, data) if action == "create" else atomic_replace(target, data)
        except OpError:
            raise
        except Exception as e:
            # Атомарная утилита может упасть после rename (например, на fsync).
            return res.fail(OpError("operation_incomplete",
                                   f"сбой атомарной записи: {type(e).__name__}"),
                            outcome="unknown")
        res.done("запись памяти диалога")
        res.data.update(path=rel, sha256=sha, previous_sha256=previous_sha, bytes=len(data))
