"""Версия семантики lint; менять при несовместимых изменениях проверки.

Старые записи сохраняются, но не разрешают переиспользование нового lint.
Счётчики попыток и unknown не зависят от этой версии.
"""
LINT_REVISION = "c4-plantuml-v2"


def current_lint(record: dict) -> bool:
    return record.get("lint_revision") == LINT_REVISION
