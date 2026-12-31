"""Узкая память диалога: белый список, контроль версии и снимки правил."""
from __future__ import annotations

from contextlib import contextmanager
import re
import time
from typing import Literal

from .errors import OpError, run_op
from .fsutil import atomic_create, atomic_replace, file_lock, lock_path_for, sha256_bytes
from .lines import check_new_text, decode_utf8
from .paths import split_rel

RULE_LIMIT_BYTES = 64 * 1024
EPISODE_LIMIT_BYTES = 16 * 1024
LIST_LIMIT = 1000
RULE_FILES = frozenset({"dialog-rules.md", "dialog-rules-inactive.md"})
EPISODE_RE = re.compile(r"episodes/E-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}\.md\Z")


def _area(ctx):
    return ctx.vault.workspace / "learn"


def _resolve(ctx, path):
    try:
        rel = "/".join(split_rel(path))
        if rel not in RULE_FILES and not EPISODE_RE.fullmatch(rel):
            raise OpError("invalid_path", "путь вне белого списка", path)
        target = ctx.vault.resolve_in(_area(ctx), rel)
        if target.exists() and not target.is_file():
            raise OpError("invalid_path", "цель не является обычным файлом", rel)
        return rel, target
    except OpError as e:
        if e.code in {"invalid_argument", "path_forbidden"}:
            raise OpError("invalid_path", e.message, path) from None
        raise


def _bytes(text):
    try:
        check_new_text(text, "content")
        if "﻿" in text:
            raise OpError("invalid_content", "BOM недопустим")
        return text.encode("utf-8")
    except (OpError, UnicodeError) as e:
        raise OpError("invalid_content", str(e)) from None


def _text(data):
    try:
        text = decode_utf8(data)
    except OpError as e:
        raise OpError("invalid_content", e.message) from None
    _bytes(text)
    return text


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
        _, target = _resolve(ctx, path)
        if not target.exists():
            raise OpError("not_found", "файл не найден", path)
        data = target.read_bytes()
        res.data.update(content=_text(data), sha256=sha256_bytes(data), bytes=len(data))


def learn_list(res, ctx, prefix=None):
    if prefix is not None and not isinstance(prefix, str):
        raise OpError("invalid_path", "prefix должен быть строкой")
    with _lock(ctx):
        # Проверяем область даже при отсутствии разрешённых файлов.
        _resolve(ctx, "dialog-rules.md")
        area = _area(ctx)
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
            _, target = _resolve(ctx, rel)
            if not target.exists():
                continue
            if len(items) == LIST_LIMIT:
                res.warn("список ограничен 1000 файлами")
                break
            data = target.read_bytes()
            items.append({"path": rel, "bytes": len(data), "sha256": sha256_bytes(data)})
        res.data["items"] = items


def _snapshot(ctx, rel, data, sha):
    name = rel[:-3]
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    history = f".history/{name}.{stamp}-{sha[:8]}.md"
    try:
        target = ctx.vault.resolve_in(_area(ctx), history)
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
        rel, target = _resolve(ctx, path)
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
            data = _bytes(content)
        elif action == "append":
            if old_str is not None or new_str is not None:
                raise OpError("invalid_content", "append принимает только content и expected_sha256")
            _bytes(content)
            data = _bytes(_text(previous) + content)
        else:
            if content is not None:
                raise OpError("invalid_content", "str_replace не принимает content")
            _bytes(old_str)
            _bytes(new_str)
            if not old_str or old_str == new_str:
                raise OpError("invalid_content", "old_str пуст или равен new_str")
            text = _text(previous)
            # Перекрывающиеся вхождения также считаются неоднозначными.
            count = sum(1 for _ in re.finditer(r"(?=" + re.escape(old_str) + r")", text))
            if not count:
                raise OpError("no_match", "фрагмент не найден")
            if count != 1:
                raise OpError("ambiguous_match", "несколько вхождений", {"count": count})
            data = _bytes(text.replace(old_str, new_str, 1))
        limit = RULE_LIMIT_BYTES if rel in RULE_FILES else EPISODE_LIMIT_BYTES
        if len(data) > limit:
            raise OpError("too_large", f"итоговый файл больше {limit} байт")
        if action != "create" and rel in RULE_FILES:
            _snapshot(ctx, rel, previous, previous_sha)
        # Повторная проверка пути перед записью; блокировка защищает вызовы модуля,
        # но не является защитой от подмены пути сторонним процессом.
        _resolve(ctx, rel)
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


def register(m, ctx, tool, RO, WR):  # noqa: N803
    scope = ("Только dialog-rules.md, dialog-rules-inactive.md и "
             "episodes/E-ГГГГ-ММ-ДД-NN.md (NN — две цифры), регистр значим. "
             "Пути от <storage.root>/workspace/learn; .history недоступна. Перед доступом "
             "сервер завершает прерванную структурную запись или сообщает конфликт версий. ")

    @tool("learn_read", scope + "Читает файл целиком без усечения: content, "
          "sha256 исходных байтов, bytes.", RO)
    def read(path: str) -> dict:
        return run_op(learn_read, ctx, path)

    @tool("learn_list", scope + "Возвращает data.items: path, bytes, "
          "sha256 существующих разрешённых файлов, сортировка по пути, максимум 1000 "
          "(предупреждение при усечении). prefix — префикс относительного пути. "
          "Если требуется перенос, повторите setup. Иначе при отсутствии папки список пуст.", RO)
    def listing(prefix: str | None = None) -> dict:
        return run_op(learn_list, ctx, prefix)

    @tool("learn_write", scope + "create(content) — только новый файл, создаёт "
          "родителей; append(content, expected_sha256) — добавляет точно в конец без LF "
          "от себя; str_replace(old_str, new_str, expected_sha256) — ровно одно вхождение "
          "(включая перекрывающиеся), old_str непустой и не равен new_str, пустой new_str "
          "удаляет фрагмент. UTF-8/LF, без CR, NUL и BOM. Итоговый размер: правила до "
          "65536 байт, эпизод до 16384 байт. Общая блокировка, проверка версии и атомарная "
          "запись. Перед append/str_replace правил сохраняет прежние байты в "
          ".history/<имя-без-расширения>.<UTC-ГГГГММДДTЧЧММСС>-<8-символов-sha256>.md; "
          "существующий снимок пропускает, сбой снимка отменяет запись файла. Для create "
          "и эпизодов снимков нет. Ответ data: path, sha256, previous_sha256 (null для "
          "create), bytes. Ошибки: invalid_path, already_exists, not_found, version_conflict "
          "(error.object.sha256), no_match, ambiguous_match (error.object.count), too_large, "
          "invalid_content; ошибки ввода-вывода — operation_incomplete. Не меняет журналы "
          "и остальные области базы. Структурные действия определяют путь сами: episode_create "
          "(session_id, stage_range, verdict, signals, diagnosis, request_id), episode_add_later "
          "(episode_id, text, expected_sha256), rule_add (polarity, status, text, evidence, request_id; "
          "conflicts, supersedes, archive_reason), rule_update (rule_id, expected_sha256 и одно из "
          "text, add_conflict, add_evidence), rule_set_status (rule_id, status, expected_sha256; "
          "archive_reason для archived). Повтор создания с тем же request_id возвращает квитанцию. "
          "evidence и add_evidence принимают ID эпизодов E-ГГГГ-ММ-ДД-NN, остальные связи — "
          "ID правил R-NNN. Структурная запись возвращает также episode_id или rule_id.", WR)
    def write(action: Literal["create", "append", "str_replace", "episode_create",
                              "episode_add_later", "rule_add", "rule_update", "rule_set_status"],
              path: str | None = None, content: str | None = None, expected_sha256: str | None = None,
              old_str: str | None = None, new_str: str | None = None, session_id: str | None = None,
              stage_range: str | None = None, verdict: Literal["positive", "negative", "mixed"] | None = None,
              signals: list[str] | None = None,
              diagnosis: str | None = None, request_id: str | None = None, episode_id: str | None = None,
              rule_id: str | None = None, text: str | None = None, polarity: Literal["do", "avoid"] | None = None,
              status: Literal["active", "hypothesis", "archived"] | None = None,
              evidence: list[str] | None = None,
              conflicts: list[str] | None = None, supersedes: list[str] | None = None,
              archive_reason: str | None = None, add_evidence: str | None = None,
              add_conflict: str | None = None) -> dict:
        return run_op(learn_write, ctx, path, action, content, expected_sha256,
                      old_str, new_str, session_id=session_id, stage_range=stage_range,
                      verdict=verdict, signals=signals, diagnosis=diagnosis, request_id=request_id,
                      episode_id=episode_id, rule_id=rule_id, text=text, polarity=polarity,
                      status=status, evidence=evidence, conflicts=conflicts, supersedes=supersedes,
                      archive_reason=archive_reason, add_evidence=add_evidence, add_conflict=add_conflict)
