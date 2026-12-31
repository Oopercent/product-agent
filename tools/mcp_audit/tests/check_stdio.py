"""Реальный stdio-процесс без секретов и без вызовов модели."""
from __future__ import annotations

import os
import asyncio
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parents[1]
from fastmcp import Client
from fastmcp.client.transports.stdio import StdioTransport

if (Path(os.environ["KNOWLEDGE_ROOT"]) / "workspace/ingest_audit").exists():
    sys.exit("Повторите setup перед проверкой аудита")
OUT = Path(os.environ["KNOWLEDGE_ROOT"]) / "workspace/audit/development-tests/stdio"
OUT.mkdir(parents=True, exist_ok=True)


async def main():
    # Не наследовать реальные ключи. Только системный путь для запуска процесса.
    transport = StdioTransport(command=sys.executable, args=["-B", str(HERE / "audit_server.py")],
                               env={**{k: v for k, v in os.environ.items() if k.startswith("AGENT_") and not any(x in k for x in ("KEY", "TOKEN", "SECRET"))}, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(HERE.parent), "CHECKER_MODEL": "stdio-test-model"},
                               keep_alive=False, log_file=OUT / "server-stderr.txt")
    async with Client(transport) as client:
        tools = await client.list_tools()
        assert [t.name for t in tools] == ["audit"]
        result = await client.call_tool("audit", {"operation": "discover"})
        value = result.data
        assert value["outcome"] == "completed", value
        summary = {"tools": [t.name for t in tools], "sources": len(value["data"]["sources"]), "api_calls": 0,
                   "transport": "stdio", "success": True}
        (OUT / "result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
