"""Запуск всех входов MCP из посторонней папки без библиотек загрузки страниц."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

from fastmcp import Client
from fastmcp.client.transports.stdio import StdioTransport

AGENT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(AGENT))
import launch


class ServerStartup(unittest.IsolatedAsyncioTestCase):
    async def test_stdio(self) -> None:
        cwd = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        vault = cwd / "vault"
        launch.new_base(vault, AGENT, [])
        (cwd / "sitecustomize.py").write_text(
            "import sys\nsys.modules.update(lxml=None, pypdf=None)\n", encoding="utf-8")
        env = {
            "PYTHONPATH": os.pathsep.join((str(cwd), str(AGENT / "tools"))),
            "PYTHONIOENCODING": "utf-8",
            "AGENT_ROOT": str(AGENT),
            "AGENT_PYTHON": sys.executable,
            "AGENT_CONFIG": str(AGENT / "config/servers.yaml"),
            "AGENT_AUDIT_CONFIG": str(AGENT / "config/audit.yaml"),
            "KNOWLEDGE_ROOT": str(vault),
            "AGENT_CHECKS": "off",
        }
        flags = {"wiki_ro": ["--persistent"], "audit": ["--config", env["AGENT_AUDIT_CONFIG"]]}
        expected = {"project", "checker", "web_search", "audit", "wiki_ro"}
        self.assertEqual(set(launch.SERVERS), expected)
        for name, script in launch.SERVERS.items():
            with self.subTest(server=name):
                args = ["-B", str(AGENT / "tools" / script), *flags.get(name, [])]
                transport = StdioTransport(command=sys.executable, args=args, cwd=str(cwd),
                                           env=env, keep_alive=False)
                async with Client(transport) as client:
                    self.assertTrue(await client.list_tools())


if __name__ == "__main__":
    unittest.main()
