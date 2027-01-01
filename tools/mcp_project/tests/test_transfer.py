"""Git bundle shared by the Windows and macOS jobs. No user data."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

AGENT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(AGENT))
import launch
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_file
from wikicore.areas.wiki.wikilog import write_sources
from wikicore.areas.wiki.lintcheck import run_lint
from wikicore.base.paths import filename_key
from wikicore.areas.wiki.project_base import Ctx
from wikicore.areas.wiki.sources import source_scan


def git(root, *args):
    subprocess.run(["git", "-c", "core.autocrlf=true", *args], cwd=root, check=True)


def create(bundle):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        launch.new_base(root, AGENT, [])
        entries = {}
        for rel, data in [("raw/crlf.md", b"one\r\ntwo\r\n"),
                          ("raw/Новый отчёт.md", "текст\n".encode())]:
            (root / rel).write_bytes(data)
            entries[rel] = dict(path=rel, sha256=sha256_file(root / rel), ingest_id="")
        write_sources(root / "wiki/SOURCES.md", entries)
        hashes = {p.relative_to(root).as_posix(): sha256_file(p)
                  for p in root.rglob("*") if p.is_file()}
        bundle.with_suffix(".json").write_text(json.dumps(hashes), encoding="utf8")
        git(root, "init", "-b", "fixture")
        git(root, "add", ".")
        git(root, "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
            "-c", "commit.gpgSign=false", "commit", "-m", "fixture")
        git(root, "bundle", "create", str(bundle), "--all")


def verify(bundle):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        git(root, "clone", str(bundle), ".")
        expected = json.loads(bundle.with_suffix(".json").read_text(encoding="utf8"))
        actual = {filename_key(p.relative_to(root).as_posix()): sha256_file(p)
                  for p in root.rglob("*") if ".git" not in p.parts and p.is_file()}
        if actual != expected:
            raise AssertionError("Git changed the fixture")
        for name in (".DS_Store", "._Новый отчёт.md"):
            (root / "raw" / name).write_bytes(b"metadata")
            (root / "wiki" / name).write_bytes(b"metadata")
        ctx = Ctx(root, root / "workspace/config/lint.yaml")
        scan = run_op(source_scan, ctx)["data"]
        if not scan["complete"] or scan["summary"] != {"unchanged": 2} or scan["issues"]:
            raise AssertionError(scan)
        lint = run_lint(root, ctx.rules)
        if lint.failed:
            raise AssertionError(lint.findings)


class Transfer(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp).resolve() / "base.bundle"
            create(bundle)
            verify(bundle)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] in ("create", "verify"):
        {"create": create, "verify": verify}[sys.argv[1]](Path(sys.argv[2]).resolve())
    else:
        unittest.main()
