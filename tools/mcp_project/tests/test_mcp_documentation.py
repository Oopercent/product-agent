"""Сверка таблиц README с локальной регистрацией MCP без запуска операций."""
from pathlib import Path
import re
import unittest

from mcp_checker import checker_server
from mcp_audit import audit_server
from mcp_project import project_server
from mcp_web_search import web_search_server
from wikicore.entry import wikiroserver as wikiro


TOOLS = Path(__file__).resolve().parents[2]


class ServerDocumentation(unittest.IsolatedAsyncioTestCase):
    async def test_registered_tools(self):
        # Обработчики получают контекст только при вызове. Здесь нужна лишь регистрация.
        stub = object()
        servers = {
            "project": project_server.build_server(stub),
            "checker": checker_server.build_server(stub),
            "web_search": web_search_server.build_server(store=stub, settings=stub),
            "audit": audit_server.build_server(stub),
            "wiki_ro": wikiro.build_server(stub),
        }
        for name, server in servers.items():
            with self.subTest(server=name):
                folder = "checker" if name == "wiki_ro" else name
                doc = (TOOLS / f"mcp_{folder}" / "README.md").read_text(encoding="utf-8")
                heading = "## Таблица инструментов"
                if name == "wiki_ro":
                    heading = "### Временный сервер wiki_ro"
                self.assertIn(heading + "\n", doc)
                section = doc.split(heading + "\n", 1)[1]
                level = heading.index(" ")
                section = re.split(rf"^#{{1,{level}}} ", section, maxsplit=1, flags=re.M)[0]
                documented = re.findall(r"^\|\s*`(\w+)`\s*\|", section, re.M)
                registered = [tool.name for tool in await server.list_tools()]
                self.assertCountEqual(documented, registered)


if __name__ == "__main__":
    unittest.main()
