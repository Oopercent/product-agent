"""Уведомления о ходе долгих операций MCP.

Claude Code обрывает stdio-вызов, если сервер дольше порога тишины
(CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT, по умолчанию 30 минут) не прислал ни ответа, ни
уведомления. Ожидание codex_cli может длиться до timeout_seconds сервиса, поэтому платные
операции выполняются в отдельном потоке, а цикл сервера раз в HEARTBEAT_SECONDS
отправляет клиенту:
- notifications/progress — если клиент передал progressToken в запросе;
- notifications/message уровня info — всегда, как запасной сигнал.

Текст уведомлений не содержит данных запроса: только прошедшее время. Ошибка отправки
уведомления не влияет на операцию. Результат и исключения операции возвращаются как есть.
"""
from __future__ import annotations

import functools
import time

HEARTBEAT_SECONDS = 60.0


def _current_context():
    try:
        from fastmcp.server.dependencies import get_context
        return get_context()
    except Exception:  # вне запроса MCP (тесты, прямой вызов)
        return None


async def _beat(ctx, done, interval: float, started: float) -> None:
    import anyio
    n = 0
    while not done.is_set():
        with anyio.move_on_after(interval):
            await done.wait()
        if done.is_set():
            return
        n += 1
        elapsed = int(time.monotonic() - started)
        text = f"операция выполняется: прошло {elapsed} с"
        try:
            await ctx.report_progress(n, None, text)
        except Exception:
            pass
        try:
            await ctx.info(text, logger_name="product-agent.heartbeat")
        except Exception:
            pass


async def run_with_heartbeat(fn, *args, interval: float | None = None, **kwargs):
    """Выполнить синхронную fn(*args, **kwargs) в потоке, отправляя уведомления клиенту."""
    import anyio
    call = functools.partial(fn, *args, **kwargs)
    ctx = _current_context()
    if ctx is None:
        return await anyio.to_thread.run_sync(call)
    done = anyio.Event()
    result = None
    async with anyio.create_task_group() as tg:
        tg.start_soon(_beat, ctx, done, HEARTBEAT_SECONDS if interval is None else interval,
                      time.monotonic())
        try:
            result = await anyio.to_thread.run_sync(call)
        finally:
            done.set()
    return result
