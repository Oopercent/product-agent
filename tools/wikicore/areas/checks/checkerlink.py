"""Связь project → checker.

Project вызывает две операции checker: lint при ingest_finish и скриптовый lint после
review_correction. Обе выполняются внутри процесса project тем же кодом checkops, что и
сервер checker; журнал workspace/verdicts защищён межпроцессной блокировкой.

Интерфейс один: call(operation, payload) -> dict в общем формате ответа
(outcome, data, error). Подставной checker тестов — testsupport/checker_stub.py.
"""
from __future__ import annotations

from wikicore.base.errors import OpError, run_op


class LocalChecker:
    """Вызов checkops в процессе project (рабочая конфигурация)."""

    def __init__(self, cctx):
        self.cctx = cctx

    def call(self, operation: str, payload: dict) -> dict:
        from . import checkops
        if operation == "/ingest_lint_run":
            return run_op(checkops.ingest_lint_run, self.cctx, payload.get("ingest_id"),
                          payload.get("expected_pages_sha256"))
        if operation == "/wiki_lint_run":
            return run_op(checkops.wiki_lint_run, self.cctx, payload.get("scope", "all"))
        raise OpError("invalid_argument", f"неизвестная операция checker: {operation}")
