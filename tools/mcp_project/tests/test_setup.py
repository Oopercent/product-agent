import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(SOURCE))
import launch


class SetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.agent = Path(tmp.name).resolve()
        self.folder = self.agent / ".claude"
        self.folder.mkdir()
        self.local = self.folder / "settings.local.json"
        (self.agent / "config").mkdir()
        shutil.copy(SOURCE / "config/connections.json", self.agent / "config")
        (self.folder / "skills").mkdir()
        for ext in ("ext", "other"):
            path = self.agent / ext
            path.mkdir()
            launch.write_json(path / "agent-extension.json", dict(
                name="demo", ask=["write"], allow=[], skills=[], command=sys.executable, args=["demo.py"]))
            (path / "demo.py").touch()

    def apply_setup(self, base="base", ext="ext"):
        data = dict(AGENT_PYTHON=sys.executable, AGENT_ROOT=str(self.agent), KNOWLEDGE_ROOT=str(self.agent / base), AGENT_CHECKS="off")
        if ext:
            data["AGENT_EXTENSION_ROOT"] = str(self.agent / ext)
        with patch.object(launch, "ensure_junction"), patch("builtins.print"):
            launch.setup(self.agent, self.agent / base, data)
        return launch.read(self.local)["permissions"]["additionalDirectories"]

    def paths(self, *names):
        return [str(self.agent / name) for name in names]

    def test_workspace_resume(self):
        ws = self.agent / "base/workspace"
        memory, audit = ws / "dialog_memory", ws / "ingest_audit"
        memory.mkdir(parents=True)
        audit.mkdir()
        (memory / "dialog-rules.md").write_bytes(b"rules")
        (audit / "settings.json").write_bytes(b"snapshot")
        (ws / "audit").mkdir()
        with self.assertRaisesRegex(SystemExit, "ingest_audit.*audit"):
            self.apply_setup()
        self.assertTrue(memory.exists())
        (ws / "audit").rmdir()
        rename = Path.rename

        def busy(path, target):
            if path == audit:
                raise PermissionError("busy")
            return rename(path, target)

        with patch.object(Path, "rename", busy), self.assertRaisesRegex(SystemExit, "Claude Code.*setup"):
            self.apply_setup()
        self.assertTrue((ws / "learn").is_dir())
        self.assertTrue(audit.is_dir())
        self.assertFalse((ws / "audit").exists())
        self.apply_setup()
        self.apply_setup()
        self.assertEqual((ws / "learn/dialog-rules.md").read_bytes(), b"rules")
        self.assertEqual((ws / "audit/settings.json").read_bytes(), b"snapshot")

    def test_preserve_local_servers(self):
        mcp = self.agent / ".mcp.json"
        launch.write_json(mcp, {"mcpServers": {"ingest_audit": {}, "user": {"command": "custom"}}})
        launch.write_json(self.local, dict(enabledMcpjsonServers=["user", "ingest_audit"],
            permissions=dict(ask=["mcp__ingest_audit__ingest_audit", "custom"],
                             allow=["mcp__project__dialog_memory_read"])))
        self.apply_setup(ext=None)
        servers = launch.read(mcp)["mcpServers"]
        self.assertNotIn("ingest_audit", servers)
        self.assertEqual(servers["user"]["command"], "custom")
        local = launch.read(self.local)
        self.assertCountEqual(local["enabledMcpjsonServers"], servers)
        self.assertEqual(local["permissions"]["ask"], ["mcp__audit__audit", "custom"])
        self.assertEqual(local["permissions"]["allow"], ["mcp__project__learn_read"])

    def test_machine_audit_path(self):
        root = self.agent / "base"
        launch.new_base(root, SOURCE, [])
        self.assertTrue((root / "workspace/learn").is_dir())
        self.assertTrue((root / "workspace/audit").is_dir())
        (self.agent / "tools/wikicore").mkdir(parents=True)
        default = self.agent / "config/audit.yaml"
        custom = self.agent / "ingest-audit.yaml"
        for path in (default, custom):
            path.touch()
        machine = self.agent / "separate.json"
        for path, expected in ((self.agent / "config/ingest-audit.yaml", default), (custom, custom)):
            data = dict(AGENT_ROOT=str(self.agent), KNOWLEDGE_ROOT=str(root),
                        AGENT_PYTHON=sys.executable, AGENT_CHECKS="off",
                        AGENT_CONFIG=str(SOURCE / "config/servers.yaml"), AGENT_AUDIT_CONFIG=str(path))
            launch.write_json(machine, data)
            with patch.object(sys, "argv", ["launch.py", str(machine), "setup"]), patch("builtins.print"):
                launch.main()
            self.assertEqual(launch.read(machine), dict(data, AGENT_AUDIT_CONFIG=str(expected)))

    def test_real_links(self):
        for name in ("ext", "other"):
            ext = self.agent / name
            spec = launch.read(ext / "agent-extension.json")
            spec["skills"] = ["demo"]
            launch.write_json(ext / "agent-extension.json", spec)
            target = ext / ".claude/skills/demo"
            target.mkdir(parents=True)
            (target / "SKILL.md").touch()
        link = self.folder / "skills/demo"
        data = dict(AGENT_PYTHON=sys.executable, AGENT_ROOT=str(self.agent),
                    KNOWLEDGE_ROOT=str(self.agent / "base"), AGENT_CHECKS="off")

        def setup(ext):
            args = dict(data)
            if ext:
                args["AGENT_EXTENSION_ROOT"] = str(self.agent / ext)
            launch.setup(self.agent, self.agent / "base", args)

        with patch("builtins.print"):
            for name in ("ext", "ext", "other"):
                setup(name)
                self.assertEqual(link.resolve(), self.agent / name / ".claude/skills/demo")
            setup(None)
            self.assertFalse(launch.os.path.lexists(link))
            link.mkdir()
            with self.assertRaises(SystemExit):
                setup("ext")
            self.assertTrue(link.is_dir())
            link.rmdir()
            launch.ensure_junction(link, self.agent / "other")
            with self.assertRaises(SystemExit):
                setup("ext")
            self.assertEqual(link.resolve(), self.agent / "other")

    def test_mac_servers(self):
        import asyncio
        from fastmcp import Client
        from fastmcp.client.transports.stdio import StdioTransport

        root = self.agent / "base"
        launch.new_base(root, SOURCE, [])
        machine = self.agent / "machine.json"
        data = dict(AGENT_ROOT=str(SOURCE), KNOWLEDGE_ROOT=str(root),
                    AGENT_PYTHON=sys.executable, AGENT_CHECKS="off",
                    AGENT_CONFIG=str(SOURCE / "config/servers.yaml"),
                    AGENT_AUDIT_CONFIG=str(SOURCE / "config/audit.yaml"))
        launch.write_json(machine, data)
        with patch.object(sys, "platform", "darwin"), patch.object(launch, "ensure_junction"):
            launch.setup(self.agent, root, data)

        async def check():
            for server in launch.read(self.agent / ".mcp.json")["mcpServers"].values():
                transport = StdioTransport(command=server["command"], args=server["args"], keep_alive=False)
                async with Client(transport) as client:
                    self.assertTrue(await client.list_tools())

        asyncio.run(check())

    def test_missing_command(self):
        spec = self.agent / "ext/agent-extension.json"
        launch.write_json(spec, dict(launch.read(spec), command="missing-extension-program"))
        with self.assertRaisesRegex(SystemExit, "missing-extension-program"):
            self.apply_setup()

    def test_mac(self):
        with patch.object(sys, "platform", "darwin"), patch.object(launch.platform, "machine", return_value="x86_64"), \
                patch("builtins.print") as output, patch.object(launch, "ensure_junction"):
            launch.setup(self.agent, self.agent / "base", dict(
                AGENT_ROOT=str(self.agent), KNOWLEDGE_ROOT=str(self.agent / "base"),
                AGENT_CHECKS="codex", AGENT_PYTHON=sys.executable))
        servers = launch.read(self.agent / ".mcp.json")["mcpServers"]
        self.assertEqual(len(servers), 4)
        for name, spec in servers.items():
            self.assertEqual(spec["command"], sys.executable)
            self.assertEqual(spec["args"], ["-B", str(self.agent / "launch.py"),
                                            str(self.agent / "machine.json"), name])
        self.assertIn("не проверена", str(output.call_args_list))
        self.assertIn("Intel", str(output.call_args_list))
        with patch.object(launch, "WINDOWS", False), patch.object(Path, "symlink_to") as create:
            launch.ensure_junction(self.agent / "link", self.folder)
            create.assert_called_once_with(self.folder, target_is_directory=True)

    def test_mac_apple_silicon_codex(self):
        data = dict(AGENT_ROOT=str(self.agent), KNOWLEDGE_ROOT=str(self.agent / "base"),
                    AGENT_CHECKS="codex", AGENT_PYTHON=sys.executable,
                    AGENT_CODEX=sys.executable, AGENT_CODEX_HOME=str(self.agent))
        with patch.object(sys, "platform", "darwin"), patch.object(launch.platform, "machine", return_value="arm64"), \
                patch("builtins.print") as output, patch.object(launch, "ensure_junction"):
            launch.setup(self.agent, self.agent / "base", data)
            self.assertNotIn("не проверена", str(output.call_args_list))
            self.assertNotIn("Intel", str(output.call_args_list))
            output.assert_any_call("Проверки, консультации, аудит и описание картинок (codex)", "включено")
            output.reset_mock()
            del data["AGENT_CODEX"]
            launch.setup(self.agent, self.agent / "base", data)
            output.assert_any_call("Проверки, консультации, аудит и описание картинок (codex)",
                                   "отключено, проверьте AGENT_CODEX")

    def test_cleanup_links(self):
        old = self.agent / ".agents/skills"
        old.mkdir(parents=True)
        target = self.folder / "skills/plan"
        target.mkdir()
        (target / "SKILL.md").touch()
        launch.ensure_junction(old / "plan", target)
        (old / "query").touch()
        self.apply_setup(ext=None)
        self.assertFalse((old / "plan").exists())
        self.assertTrue((old / "query").is_file())
        self.assertTrue((target / "SKILL.md").is_file())

    def test_http(self):
        data = dict(AGENT_ROOT=str(self.agent), KNOWLEDGE_ROOT=str(self.agent / "base"),
                    AGENT_PYTHON=sys.executable, AGENT_CHECKS="off",
                    AGENT_EXTENSION_URL="https://example.invalid/mcp", AGENT_EXTENSION_KEY_ENV="DEMO_KEY")
        with patch.dict(os.environ, DEMO_KEY="temporary-secret"), patch("builtins.print"):
            with patch("wikicore.external.extension.discover", return_value={"read": True, "update": False}):
                launch.setup(self.agent, self.agent / "base", data)
            perms = launch.read(self.local)["permissions"]
            headers = launch.read(self.agent / ".mcp.json")["mcpServers"]["extension"]["headers"]
            self.assertEqual(headers["Authorization"], "Bearer $" + "{DEMO_KEY}")
            self.assertIn("mcp__extension__read", perms["allow"])
            self.assertIn("mcp__extension__update", perms["ask"])
            files = {f: f.read_bytes() for f in self.agent.rglob("*.json")}
            self.assertFalse(any(b"temporary-secret" in data for data in files.values()))
            with patch("wikicore.external.extension.discover", side_effect=TimeoutError), self.assertRaises(SystemExit):
                launch.setup(self.agent, self.agent / "base", data)
            for path, content in files.items():
                self.assertEqual(content, path.read_bytes())

    def test_manual(self):
        self.apply_setup()
        local = launch.read(self.local)
        local["permissions"]["additionalDirectories"].extend(self.paths("mine"))
        launch.write_json(self.local, local)
        for _ in range(3):
            self.assertCountEqual(self.apply_setup(), self.paths("base", "ext", "mine"))

    def test_unique(self):
        self.assertCountEqual(self.apply_setup(), self.paths("base", "ext"))
        self.assertEqual(self.apply_setup("ext"), self.paths("ext"))

    def test_change_base(self):
        self.apply_setup()
        self.assertCountEqual(self.apply_setup("new"), self.paths("new", "ext"))

    def test_change_extension(self):
        self.apply_setup()
        self.assertCountEqual(self.apply_setup(ext="other"), self.paths("base", "other"))

    def test_remove_extension(self):
        self.apply_setup()
        self.assertEqual(self.apply_setup(ext=None), self.paths("base"))

    def test_legacy(self):
        launch.write_json(self.local, dict(env=dict(KNOWLEDGE_ROOT=str(self.agent / "old")),
            permissions=dict(additionalDirectories=self.paths("old", "other", "mine", "base", "base", "ext"))))
        launch.write_json(self.folder / "extensions.json", dict(
            links=dict(demo=str(self.agent / "other/.claude/skills/demo"))))
        self.assertCountEqual(self.apply_setup(), self.paths("base", "ext", "mine"))


if __name__ == "__main__":
    unittest.main()
