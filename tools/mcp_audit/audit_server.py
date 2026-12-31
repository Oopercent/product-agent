"""Самостоятельный MCP: один инструмент и три действия навыка. Только папка аудита."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Literal

sys.dont_write_bytecode = True
from wikicore.areas.audit.auditops import Audit
from wikicore.areas.audit.common import load_settings
from wikicore.entry.mcpheartbeat import run_with_heartbeat

OPERATIONS = Literal["discover", "create_plan", "edit_plan", "read_state", "approve_plan", "status", "next_batch", "read",
                     "prepare_questions", "check_answers", "save_result", "close_batch", "collect_patterns",
                     "recalculate", "record_usage", "resume_batch"]


def build_server(service):
    from wikicore.entry.mcpserver import OperationServer
    from wikicore.entry.operations import EXTERNAL

    server = OperationServer("product-agent-audit", instructions=(
                    "Аудит raw→wiki. Запись только workspace/audit. "
                    "Один инструмент обслуживает три действия навыка. Платная check_answers только по разрешённой порции. "
                    "После неизвестного исхода сначала status с data.mode=compact; автоматического повтора нет. "
                    "Действующие лимиты checker не затрагиваются."))

    @server.tool("audit", "Аудит содержательных потерь. operation — внутренний шаг навыка; "
                  "iteration — название; data — пакет. Запись в workspace/audit. Если требуется перенос, повторите setup. check_answers отправляет платный пакет "
                   "одного источника с независимым лимитом, намерением и кэшем. status: data.mode=compact или полный по умолчанию. "
                   "read_state: kind, source, cursor; для calls/failures/other_cases также id, для calls/other_cases batch_id. "
                   "status/read/read_state/discover без внешней сети. "
                  "create_plan принимает 1–15 источников; next_batch требует утверждённый список. "
                  "Детальный контракт в README.md инструмента.",
                 EXTERNAL)
    async def audit(operation: OPERATIONS, iteration: str | None = None, data: dict[str, Any] | None = None) -> dict:
        # check_answers ждёт модель дольше порога тишины клиента: уведомления о ходе работы.
        return await run_with_heartbeat(service.result, operation, iteration, data)
    return server.mcp


if __name__ == "__main__":
    from wikicore.base.config import runtime
    root = runtime()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    settings = load_settings(args.config)
    if settings.root.resolve() != root:
        sys.exit("KNOWLEDGE_ROOT: неверный корень в профиле аудита")
    build_server(Audit(settings)).run(transport="stdio")
