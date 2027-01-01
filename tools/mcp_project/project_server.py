"""MCP-сервер проекта product-agent.

Запуск: python project_server.py  (stdio). Конфигурация — servers.yaml по пути
из переменной AGENT_CONFIG: <agent>/config/servers.yaml.
Правила формы — <root>/workspace/config/lint.yaml. Lint при ingest_finish и после
review_correction — только скрипты; модель проверки серверу проекта не нужна.
"""
from __future__ import annotations

import logging
from pathlib import Path

from wikicore.areas.checks import checkops
from wikicore.base import config as wconfig
from wikicore.areas.checks.checkerlink import LocalChecker
from wikicore.areas.wiki.project_base import Ctx

INSTRUCTIONS = (
    "Сервер проекта product-agent: источники raw, ingest, страницы wiki, каталог, утверждение, "
    "решения, задачи, расчёты, результаты и handoff. Каждый ответ содержит outcome "
    "(completed | partial | not_applied | unknown), completed_steps, pending_steps, warnings "
    "и error{code, message, object}. При unknown сначала прочитайте статус, не повторяйте "
    "запись вслепую. Запись страниц требует expected_sha256 текущей версии."
)


def make_ctx(cfg_path: Path | None = None, *, post=None) -> Ctx:
    """Создать контекст проекта с локальным обработчиком lint."""
    cfg = wconfig.load("project", cfg_path)
    root = Path(cfg.root)
    rules = root / "workspace" / "config" / "lint.yaml"
    # Lint работает внутри project без модели и использует общие с checker лимиты.
    checker, problem = None, None
    try:
        checker = LocalChecker(checkops.CheckerCtx(
            root, rules, model=None, model_problem="lint ingest — только скрипты",
            limits=cfg.project["limits"], post=post))
    except (wconfig.ConfigError, OSError, ValueError) as e:
        problem = str(e)
    return Ctx(root, rules, checker=checker, checker_problem=problem,
               calc=cfg.project["calculation"], secret_envs=wconfig.secret_env_names(cfg.raw),
               checker_limits=cfg.project["limits"],
               conversion=cfg.project.get("conversion"))


def build_server(ctx: Ctx):
    from wikicore.entry.mcpserver import OperationServer

    try:
        from wikicore.areas.wiki import approval  # noqa: F401
        from wikicore.areas.tasks import taskcard  # noqa: F401
    except ImportError:
        logging.getLogger(__name__).exception(
            "Не удалось загрузить обязательные модули approval/taskops; запуск сервера отменён")
        raise SystemExit(1) from None
    from mcp_project import approval_tools, learn_tools, task_tools, wiki_tools

    server = OperationServer("product-agent-project", instructions=INSTRUCTIONS, ctx=ctx)
    wiki_tools.register(server.tool, ctx)
    approval_tools.register(server.tool, ctx)
    task_tools.register(server.tool, ctx)
    learn_tools.register(server.tool, ctx)
    return server.mcp


def main() -> None:
    ctx = make_ctx()
    from wikicore.entry import team
    server = build_server(ctx)
    team.startup(ctx)
    server.run()


if __name__ == "__main__":
    from wikicore.base.config import runtime
    runtime()
    main()
