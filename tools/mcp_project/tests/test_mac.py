import os
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from testsupport.paths import vault_rules
from wikicore.areas.tasks import calculations, taskbase, taskfiles
from wikicore.formats import catalog
from wikicore.formats.attachments import AttachmentResolver
from wikicore.base.config import abs_path as _abs_path
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_file
from wikicore.areas.wiki.wikilog import write_sources
from wikicore.areas.wiki.project_base import Ctx
from wikicore.areas.wiki.sources import source_scan


class MacTests(unittest.TestCase):
    def test_names(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for folder in ("wiki", "raw"):
            (root / folder).mkdir()
        ctx = Ctx(root, vault_rules())
        name = "Новый отчёт"
        disk = unicodedata.normalize("NFD", name)
        self.assertNotEqual(disk, name)
        source = root / "raw" / (disk + ".md")
        source.write_bytes(b"hello")
        rel = "raw/" + name + ".md"
        write_sources(ctx.sources_path, {rel: dict(path=rel, sha256=sha256_file(source))})
        before = ctx.sources_path.read_bytes()
        (root / "raw" / (disk + ".png")).touch()
        (root / "wiki" / (disk + ".md")).touch()
        with patch.object(sys, "platform", "darwin"):
            scan = run_op(source_scan, ctx)["data"]
            self.assertEqual(scan["summary"].get("unchanged"), 1)
            self.assertNotIn("missing", scan["summary"])
            self.assertIn(name + ".md", catalog.list_wiki_files(ctx.wiki))
            self.assertEqual(AttachmentResolver(root).resolve(name + ".png", []),
                             ("raw/" + name + ".png", None))
        self.assertEqual(before, ctx.sources_path.read_bytes())

    def test_protection(self):
        with patch.object(sys, "platform", "darwin"):
            for name in ("TaSk_CaRd.md", "HANDOFF.MD", "CALC_Records/file"):
                self.assertTrue(taskbase.protected_rel(name))
            card = SimpleNamespace(result={"files": [{"relative_name": "Документ.md"}]})
            self.assertTrue(taskfiles._result_file_warning(card, "ДОКУМЕНТ.MD"))

    def test_posix(self):
        with patch.object(os, "name", "posix"), patch.object(os, "killpg", create=True) as kill, \
                patch.object(signal, "SIGKILL", 9, create=True):
            calculations._kill_tree(Mock(pid=1234))
            kill.assert_called_once_with(1234, 9)
        with patch.dict(os.environ, AGENT_ROOT=str(Path.cwd())):
            self.assertEqual(_abs_path("%AGENT_ROOT%", "root"), str(Path.cwd()))

    @unittest.skipIf(os.name == "nt", "POSIX process groups require macOS or Unix")
    def test_tree_timeout(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        child = "import time,pathlib; time.sleep(1); pathlib.Path('alive').touch()"
        parent = ("import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',"
                  + repr(child) + "]); print('started',flush=True); time.sleep(30)")
        with subprocess.Popen([sys.executable, "-c", parent], cwd=root, stdout=subprocess.PIPE,
                              start_new_session=True) as proc:
            self.assertEqual(proc.stdout.readline(), b"started\n")
            self.assertEqual(calculations._wait_calc(proc, 0.1)[0], "timeout")
            time.sleep(1.2)
            self.assertFalse((root / "alive").exists())


if __name__ == "__main__":
    unittest.main()
