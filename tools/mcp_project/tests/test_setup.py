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
        for skill in "execute handoff ingest lint-report plan query verify".split():
            (self.folder / "skills" / skill).mkdir(parents=True)
        for ext in ("ext", "other"):
            path = self.agent / ext
            path.mkdir()
            launch.write_json(path / "agent-extension.json", dict(
                name="demo", ask=["write"], allow=[], skills=[], command="python", args=["demo.py"]))
            (path / "demo.py").touch()

    def apply_setup(self, base="base", ext="ext"):
        data = dict(AGENT_ROOT=str(self.agent), KNOWLEDGE_ROOT=str(self.agent / base), AGENT_CHECKS="off")
        if ext:
            data["AGENT_EXTENSION_ROOT"] = str(self.agent / ext)
        with patch.object(launch, "ensure_junction"), patch("builtins.print"):
            launch.setup(self.agent, self.agent / base, data)
        return launch.read(self.local)["permissions"]["additionalDirectories"]

    def paths(self, *names):
        return [str(self.agent / name) for name in names]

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
