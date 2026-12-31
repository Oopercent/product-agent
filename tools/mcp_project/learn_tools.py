"""Память диалога."""
from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from wikicore.areas.learn import learn
from wikicore.base.errors import run_op
from wikicore.entry.operations import READ, WRITE
from wikicore.areas.wiki.project_base import Ctx


def register(tool: Callable, ctx: Ctx) -> None:
    scope = ("Только dialog-rules.md, dialog-rules-inactive.md и "
             "episodes/E-ГГГГ-ММ-ДД-NN.md (NN — две цифры), регистр значим. "
             "Пути от <storage.root>/workspace/learn; .history недоступна. Перед доступом "
             "сервер завершает прерванную структурную запись или сообщает конфликт версий. ")

    @tool("learn_read", scope + "Читает файл целиком без усечения: content, "
          "sha256 исходных байтов, bytes.", READ)
    def read(path: str) -> dict:
        return run_op(learn.learn_read, ctx, path)

    @tool("learn_list", scope + "Возвращает data.items: path, bytes, "
          "sha256 существующих разрешённых файлов, сортировка по пути, максимум 1000 "
          "(предупреждение при усечении). prefix — префикс относительного пути. "
          "Если требуется перенос, повторите setup. Иначе при отсутствии папки список пуст.",
          READ)
    def listing(prefix: str | None = None) -> dict:
        return run_op(learn.learn_list, ctx, prefix)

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
          "(episode_id, text, expected_sha256), rule_add (polarity, status, text, "
          "evidence, request_id; "
          "conflicts, supersedes, archive_reason), rule_update (rule_id, expected_sha256 и одно из "
          "text, add_conflict, add_evidence), rule_set_status (rule_id, status, expected_sha256; "
          "archive_reason для archived). Повтор создания с тем же request_id возвращает квитанцию. "
          "evidence и add_evidence принимают ID эпизодов E-ГГГГ-ММ-ДД-NN, остальные связи — "
          "ID правил R-NNN. Структурная запись возвращает также episode_id или rule_id.", WRITE)
    def write(action: Literal["create", "append", "str_replace", "episode_create",
                              "episode_add_later", "rule_add", "rule_update", "rule_set_status"],
              path: str | None = None, content: str | None = None,
              expected_sha256: str | None = None,
              old_str: str | None = None, new_str: str | None = None, session_id: str | None = None,
              stage_range: str | None = None,
              verdict: Literal["positive", "negative", "mixed"] | None = None,
              signals: list[str] | None = None,
              diagnosis: str | None = None, request_id: str | None = None,
              episode_id: str | None = None,
              rule_id: str | None = None, text: str | None = None,
              polarity: Literal["do", "avoid"] | None = None,
              status: Literal["active", "hypothesis", "archived"] | None = None,
              evidence: list[str] | None = None,
              conflicts: list[str] | None = None, supersedes: list[str] | None = None,
              archive_reason: str | None = None, add_evidence: str | None = None,
              add_conflict: str | None = None) -> dict:
        return run_op(learn.learn_write, ctx, path, action, content, expected_sha256,
                      old_str, new_str, session_id=session_id, stage_range=stage_range,
                      verdict=verdict, signals=signals, diagnosis=diagnosis, request_id=request_id,
                      episode_id=episode_id, rule_id=rule_id, text=text, polarity=polarity,
                      status=status, evidence=evidence, conflicts=conflicts, supersedes=supersedes,
                      archive_reason=archive_reason, add_evidence=add_evidence,
                      add_conflict=add_conflict)
