"""Only in a disposable Actions checkout. No credentials or model calls."""
import asyncio
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen

import yaml
from fastmcp import Client
from fastmcp.client.transports.stdio import StdioTransport

agent = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(agent))
import launch


async def connections():
    servers = launch.read(agent / ".mcp.json")["mcpServers"]
    assert set(servers) == set(launch.SERVERS) - {"wiki_ro"}
    for name, spec in servers.items():
        transport = StdioTransport(command=spec["command"], args=spec["args"], keep_alive=False)
        async with Client(transport) as client:
            assert await client.list_tools(), name


def main():
    if os.getenv("GITHUB_ACTIONS") != "true" or (agent / "machine.json").exists():
        sys.exit("Requires a clean GitHub Actions checkout")
    # Windows runners may expose the same temp directory via an 8.3 alias.
    # Give fixture paths and resolved vault roots the same spelling.
    # EPUB workers append two SHA-256 directories and a chapter path.
    temp = str(Path(os.environ["RUNNER_TEMP"]).resolve())
    tempfile.tempdir = temp
    os.environ.update(TEMP=temp, TMP=temp, TMPDIR=temp)
    if sys.platform == "darwin":
        assert platform.machine() == "arm64"
    version = subprocess.check_output(["pandoc", "--version"], text=True).splitlines()[0]
    if version != "pandoc 3.13":
        sys.exit(f"Unexpected Pandoc version: {version}")
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp).resolve()
        jar = folder / "plantuml.jar"
        url = "https://github.com/plantuml/plantuml/releases/download/v1.2026.10/plantuml-1.2026.10.jar"
        with urlopen(url, timeout=120) as response:
            content = response.read()
        rules = yaml.safe_load((agent / "config/lint.yaml").read_text("utf8"))
        if hashlib.sha256(content).hexdigest() != rules["plantuml"]["jar_sha256"]:
            sys.exit("Unexpected PlantUML checksum")
        jar.write_bytes(content)
        launch.write_json(agent / "machine.json", dict(
            AGENT_ROOT=str(agent), KNOWLEDGE_ROOT=str(folder / "base"),
            AGENT_CONFIG=str(agent / "config/servers.yaml"),
            AGENT_AUDIT_CONFIG=str(agent / "config/ingest-audit.yaml"),
            AGENT_CHECKS="off", AGENT_PYTHON=sys.executable,
            AGENT_PANDOC=shutil.which("pandoc"), AGENT_JAVA=shutil.which("java"),
            AGENT_GRAPHVIZ_DOT=shutil.which("dot"), AGENT_PLANTUML_JAR=str(jar)))
        cmd = [sys.executable, "-B", "launch.py", "machine.json"]
        for action in ("new-base", "setup", "setup"):
            subprocess.run([*cmd, action], check=True, cwd=agent)
        asyncio.run(connections())
        subprocess.run([*cmd, "tests", "--samples"], check=True, cwd=agent)


if __name__ == "__main__":
    main()
