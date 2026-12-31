"""Discover a Streamable HTTP MCP without persisting its credential."""
import asyncio
import os
import re
from urllib.parse import urlsplit


async def discover(url, key):
    import httpx2 as httpx
    from mcp.types import PaginatedRequestParams
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with asyncio.timeout(20), httpx.AsyncClient(
            headers={"Authorization": "Bearer " + key}, follow_redirects=False) as client:
        async with streamable_http_client(url, http_client=client) as (read, write, *_):
            async with ClientSession(read, write) as session:
                await session.initialize()
                cursor = None
                operations = {}
                while True:
                    page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
                    for tool in page.tools:
                        if not re.fullmatch(r"[a-zA-Z0-9_-]+", tool.name) or tool.name in operations:
                            raise ValueError()
                        operations[tool.name] = getattr(tool.annotations, "read_only_hint", None) is True
                    cursor = page.next_cursor
                    if not cursor:
                        return operations


def connection(data, perms, active, connections):
    url, var = data["AGENT_EXTENSION_URL"], data["AGENT_EXTENSION_KEY_ENV"]
    parts = urlsplit(url)
    if (not parts.hostname or parts.username is not None or parts.query or parts.fragment
            or (parts.scheme != "https" and not (parts.scheme == "http" and
                parts.hostname in ("localhost", "127.0.0.1", "::1")))):
        raise SystemExit("Нужен адрес HTTPS без ключа и параметров")
    if not re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", var) or not os.getenv(var):
        raise SystemExit("Задайте переменную окружения с ключом внешней системы")
    try:
        operations = asyncio.run(discover(url, os.environ[var]))
    except Exception:
        raise SystemExit("Не удалось получить операции MCP. Проверьте адрес, доступ и ключ. "
                         "Прежние настройки сохранены.") from None
    prefix = "mcp__extension__"
    for kind in ("allow", "ask"):
        active[kind] = [prefix + op for op, read in operations.items() if read == (kind == "allow")]
    from fnmatch import fnmatchcase
    if any(rule == "mcp__extension" or any(fnmatchcase(op, rule) for op in active["ask"])
           for rule in perms["allow"]):
        raise SystemExit("Разрешение без подтверждения конфликтует с записью")
    for kind in ("allow", "ask"):
        perms[kind].extend(active[kind])
    connections["extension"] = dict(type="http", url=url,
                                    headers={"Authorization": "Bearer $" + "{" + var + "}"})
