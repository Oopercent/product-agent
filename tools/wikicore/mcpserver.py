"""Общий вход MCP. Свойства проверяются до регистрации инструмента."""
from collections.abc import Callable
from functools import wraps
from inspect import iscoroutinefunction, signature
from typing import Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import team
from .errors import run_op
from .mcpheartbeat import run_with_heartbeat
from .operations import Properties, Queue, Sync


class OperationServer(FastMCP):
    def __init__(self, name: str, *, instructions: str | None = None,
                 ctx: object | None = None) -> None:
        super().__init__(name, instructions=instructions)
        self.properties: dict[str, Properties] = {}
        self.ctx = ctx

    def add_tool(self, tool: Any) -> None:
        name = getattr(tool, "name", getattr(tool, "__name__", tool))
        raise ValueError(f"{name}: укажите свойства операции через @tool")

    def tool(self, name: str, description: str = "", properties: Properties | None = None,
             *, heartbeat: bool = False, custom_response: bool = False) -> Callable:
        if not isinstance(properties, Properties):
            raise ValueError(f"{name}: укажите свойства операции")
        properties.validate(name)
        exchange = properties.queue != Queue.NONE or properties.sync != Sync.NONE
        if self.ctx is None and exchange:
            raise ValueError(f"{name}: для обмена нужен контекст базы")
        if custom_response and exchange:
            raise ValueError(f"{name}: запись с обменом должна вернуть полный ответ")
        annotations = ToolAnnotations(
            readOnlyHint=properties.read_only, idempotentHint=properties.read_only,
            destructiveHint=properties.destructive, openWorldHint=properties.external)
        register = super().tool(name=name, description=description, annotations=annotations)

        def declare(fn: Callable) -> Any:
            if self.ctx is not None:
                fn = self._entry(name, properties, fn, heartbeat, custom_response)
            self.properties[name] = properties
            return register(fn)

        return declare

    def _entry(self, name: str, props: Properties, fn: Callable,
               heartbeat: bool, custom_response: bool) -> Callable:
        if iscoroutinefunction(fn):
            raise ValueError(f"{name}: для обмена нужен синхронный обработчик")
        schema = signature(fn, eval_str=True)
        if custom_response:
            # Вложения и краткая выдача строятся из полного ответа, включая предупреждения.
            schema = schema.replace(parameters=list(schema.parameters.values())[1:])

        @wraps(fn)
        def call(*args: Any, **kwargs: Any) -> Any:
            params = schema.bind(*args, **kwargs)
            params.apply_defaults()

            def execute(invoke: Callable[[], dict]) -> dict:
                return team.execute(name, props, self.ctx, params.arguments, invoke)

            if custom_response:
                def run(handler: Callable, *a: Any, **kw: Any) -> dict:
                    return execute(lambda: run_op(handler, *a, **kw))

                return fn(run, *args, **kwargs)
            return execute(lambda: fn(*args, **kwargs))

        @wraps(fn)
        async def long_call(*args: Any, **kwargs: Any) -> dict:
            return await run_with_heartbeat(call, *args, **kwargs)

        entry = long_call if heartbeat else call
        entry.__signature__ = schema
        return entry
