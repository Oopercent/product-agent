"""Коды ошибок и общий формат ответа."""
from __future__ import annotations

from typing import Any
from contextvars import ContextVar

_nested = ContextVar("team_operation", default=False)

ERROR_CODES = frozenset({
    "invalid_argument", "path_forbidden", "not_found", "already_exists",
    "version_conflict", "protected_object", "confirmation_required",
    "unsupported_format", "extraction_incomplete", "limit_exceeded",
    "dependency_unavailable", "operation_incomplete", "outcome_unknown",
    "invalid_path", "no_match", "ambiguous_match", "too_large", "invalid_content",
})

OUTCOMES = frozenset({"completed", "partial", "not_applied", "unknown"})


class OpError(Exception):
    """Ошибка операции с кодом из принятого перечня."""

    def __init__(self, code: str, message: str, obj: Any = None):
        if code not in ERROR_CODES:
            raise ValueError(f"неизвестный код ошибки {code}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.obj = obj

    def as_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.obj is not None:
            d["object"] = self.obj
        return d


class Result:
    """Накопитель ответа изменяющего вызова: шаги, предупреждения, данные."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.include_empty_steps = False
        self.completed_steps: list[str] = []
        self.pending_steps: list[str] = []
        self.warnings: list[str] = []
        self.error: dict | None = None
        self.outcome: str | None = None

    def done(self, step: str) -> None:
        self.completed_steps.append(step)
        if step in self.pending_steps:
            self.pending_steps.remove(step)

    def plan(self, *steps: str) -> None:
        for s in steps:
            if s not in self.pending_steps and s not in self.completed_steps:
                self.pending_steps.append(s)

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    def fail(self, err: OpError, outcome: str | None = None) -> dict:
        self.error = err.as_dict()
        if outcome:
            self.outcome = outcome
        elif err.code == "outcome_unknown":
            self.outcome = "unknown"
        else:
            self.outcome = "partial" if self.completed_steps else "not_applied"
        return self.as_dict()

    def finish(self, outcome: str | None = None) -> dict:
        if outcome:
            self.outcome = outcome
        elif self.outcome is None:
            self.outcome = "partial" if self.pending_steps else "completed"
        return self.as_dict()

    def as_dict(self) -> dict:
        assert self.outcome in OUTCOMES, self.outcome
        out: dict[str, Any] = {"outcome": self.outcome}
        if self.data:
            out["data"] = self.data
        if self.completed_steps or self.include_empty_steps:
            out["completed_steps"] = list(self.completed_steps)
        if self.pending_steps or self.include_empty_steps:
            out["pending_steps"] = list(self.pending_steps)
        if self.warnings:
            out["warnings"] = list(self.warnings)
        if self.error:
            out["error"] = self.error
        return out


def run_op(fn, *args, **kwargs) -> dict:
    if not args or _nested.get():
        return _invoke(fn, *args, **kwargs)
    ctx = args[0]
    if "initial_sync" in getattr(ctx, "__dict__", {}):
        from .team import wait_initial
        try:
            wait_initial(ctx)
        except OpError as exc:
            return Result().fail(exc)
    reply = _dispatch(fn, *args, **kwargs)
    name = getattr(fn, "__name__", None)
    if name == "source_remove" and reply.get("data", {}).get("preview") is False:
        ctx.team_notice = None
    if isinstance(getattr(ctx, "team_notice", None), str) and ctx.team_notice and name != "raw_sync":
        reply.setdefault("warnings", []).append(ctx.team_notice)
    return reply


def _dispatch(fn, *args, **kwargs) -> dict:
    import os
    if not os.getenv("KNOWLEDGE_GIT_URL"):
        return _invoke(fn, *args, **kwargs)
    from .team import dispatch
    token = _nested.set(True)
    try:
        return dispatch(fn, args, kwargs, lambda: _invoke(fn, *args, **kwargs))
    except OpError as exc:
        return Result().fail(exc)
    except Exception as exc:
        return Result().fail(OpError("operation_incomplete",
            f"Обмен прерван ({type(exc).__name__}). Проверьте локальную копию и повторите raw_sync."))
    finally:
        _nested.reset(token)


def _invoke(fn, *args, **kwargs) -> dict:
    """Выполнить операцию, вернуть общий формат. fn(res, *args) заполняет Result."""
    res = Result()
    try:
        ret = fn(res, *args, **kwargs)
        if isinstance(ret, dict) and "outcome" in ret:
            return ret
        return res.finish()
    except OpError as e:
        return res.fail(e)
    except Exception as e:  # непредвиденная ошибка: известные шаги не скрываются
        err = OpError("operation_incomplete",
                      f"внутренняя ошибка сервера: {type(e).__name__}: {str(e)[:300]}")
        return res.fail(err, outcome="unknown" if res.completed_steps else "not_applied")
