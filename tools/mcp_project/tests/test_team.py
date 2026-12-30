"""Integration checks with a local bare remote. No external service."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
import launch
from wikicore import team, wikiops, checkops
from wikicore.errors import run_op, OpError
from wikicore.project_base import Ctx
from wikicore.checkerlink import LocalChecker
from wikicore.fsutil import sha256_file
from wikicore.lintcheck import run_lint

SUM = "---\nstatus: draft\nsources: [raw/doc.md]\n---\n# Study\n\nDocument.\n"


def git(root, *args):
    cmd = ["git"]
    if str(root).endswith(".git"):
        cmd.append("--git-dir=" + str(root))
    try:
        return subprocess.check_output(cmd + list(args), cwd=root, stderr=subprocess.PIPE,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}).decode().strip()
    except subprocess.CalledProcessError as e:
        raise AssertionError(e.stderr.decode(errors="replace")) from e


def cleanup(fn, path, exc):
    os.chmod(path, stat.S_IWRITE)
    for _ in range(50):
        try:
            return fn(path)
        except PermissionError:
            time.sleep(.1)
    fn(path)


class Team(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="pa-team-", dir=ROOT)).resolve()
        self.addCleanup(shutil.rmtree, tmp, onexc=cleanup)
        self.url = str(tmp / "shared.git")
        git(tmp, "init", "--bare", "-b", "main", self.url)
        a, b = tmp / "first", tmp / "second"
        launch.new_base(a, ROOT, [])
        git(a, "init", "-b", "main")
        git(a, "add", ".")
        git(a, "-c", "user.name=First", "-c", "user.email=test@localhost", "commit", "-m", "Seed")
        git(a, "push", self.url, "main")
        git(tmp, "clone", self.url, "second")
        self.roots = {"First": a, "Second": b}
        self.clients = {}
        for name, root in self.roots.items():
            team.configure(root, self.env(name))
            rules = root / "workspace/config/lint.yaml"
            self.clients[name] = Ctx(root, rules, checker=LocalChecker(checkops.CheckerCtx(root, rules)))

    def env(self, name):
        return dict(KNOWLEDGE_GIT_NAME=name, KNOWLEDGE_GIT_URL=self.url)

    def call(self, name, fn=team.raw_sync, *args, error=False, **kwargs):
        with patch.dict(os.environ, self.env(name)):
            reply = run_op(fn, self.clients[name], *args, **kwargs)
        if error:
            self.assertIn("error", reply)
            return reply
        self.assertEqual(reply["outcome"], "completed", reply)
        return reply.get("data", {})

    def doc(self, name, text):
        p = self.roots[name] / "raw/doc.md"
        p.parent.mkdir(exist_ok=True)
        p.write_text(text, encoding="utf8")
        return p

    def begin(self, name):
        path = self.doc(name, "Document.")
        iid = self.call(name, wikiops.ingest_begin, [{"path": "raw/doc.md",
                        "expected_sha256": sha256_file(path)}])["ingest_id"]
        self.call(name, wikiops.wiki_page_create, iid, "SUM", name.lower(), SUM)
        return iid

    def test_raw(self):
        a = self.doc("First", "initial")
        for area in ("tasks", "dialog_memory", "verdicts_personal", "web_search_personal"):
            (a.parents[1] / "workspace" / area / "private").touch()
        (a.parents[1] / "AGENTS.md").touch()
        self.call("First")
        self.call("Second")
        b = self.doc("Second", "second")
        a.write_text("first")
        self.call("First")
        conflict = self.call("Second")["pending"][0]
        self.assertEqual(conflict["author"], "First")
        for k, expected in (("local", "second"), ("remote", "first")):
            self.assertEqual((self.roots["Second"] / conflict[k]).read_text(), expected)
        self.call("Second", choices={"raw/doc.md": dict(version=conflict["version"], use="local")})
        self.call("First")
        self.assertEqual(a.read_text(), "second")
        a.unlink()
        self.assertEqual(self.call("First")["pending"][0]["change"], "удаление")
        self.assertTrue(b.exists())
        with patch.object(team.Repo, "fetch", side_effect=OpError("dependency_unavailable", "offline")):
            offline = self.call("First", error=True)
            self.assertIn("Последнее обновление", offline["warnings"][0])
            with patch.dict(os.environ, self.env("First")):
                self.assertIn("warnings", run_op(wikiops.source_scan, self.clients["First"]))
        self.assertFalse(a.exists())
        files = git(self.url, "ls-tree", "-r", "--name-only", "main")
        self.assertNotIn("private", files)
        self.assertNotIn("AGENTS", files)

    def test_queue(self):
        def claim(name):
            r = team.Repo(self.roots[name], self.env(name))
            r.fetch()
            try:
                r.acquire(name, "test")
                return True
            except OpError:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(claim, self.roots)), 1)

    def test_stale(self):
        old = self.begin("First")
        self.call("Second", wikiops.wiki_catalog_rebuild, error=True)
        with patch.object(team.time, "time", return_value=team.time.time() + 4000):
            new = self.begin("Second")
            self.call("Second", wikiops.ingest_finish, new)
        result = self.call("First", wikiops.ingest_finish, old, error=True)
        self.assertIn("wiki/SUM-0001-first.md", result["error"]["object"])
        self.assertTrue((self.roots["First"] / "wiki/SUM-0001-second.md").exists())
        self.assertTrue((self.roots["First"] / "raw/doc.md").exists())
        self.assertTrue(self.clients["First"].journal().ok)

    def test_before_push(self):
        iid = self.begin("First")
        with patch.object(team.Repo, "push", side_effect=OpError("dependency_unavailable", "offline")):
            reply = self.call("First", wikiops.ingest_finish, iid, error=True)
            self.assertIn("error", reply)
        self.assertEqual(git(self.url, "rev-list", "--count", "main"), "1")
        self.call("First")
        self.call("First")
        self.assertEqual(git(self.url, "rev-list", "--count", "main"), "2")
        self.assertTrue(self.clients["First"].journal().ok)

    def test_delivery(self):
        iid = self.begin("First")
        self.assertNotIn("doc.md", git(self.url, "ls-tree", "-r", "--name-only", "main"))
        original = team.Repo.push

        def lost(repo, commit=None, release=False):
            original(repo, commit, release)
            if release:
                raise OpError("dependency_unavailable", "lost reply")

        with patch.object(team.Repo, "push", lost):
            self.call("First", wikiops.ingest_finish, iid, error=True)
        self.call("First")
        self.call("Second")
        for ctx in self.clients.values():
            self.assertTrue(ctx.journal().ok)
            self.assertEqual(sum(r.get("stage") == "finished" for r in ctx.log_state().records), 1)
        self.assertEqual(git(self.url, "rev-list", "--count", "main"), "2")
        (self.roots["First"] / "raw/doc.md").unlink()
        self.call("First", wikiops.source_remove, "raw/doc.md", owner_statement="Remove")
        self.call("Second")
        self.assertFalse((self.roots["Second"] / "raw/doc.md").exists())
        ctx = self.clients["Second"]
        self.assertFalse(run_lint(ctx.vault.root, ctx.rules).failed)

    def test_web(self):
        for name, root in self.roots.items():
            p = root / team.WEB
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes((json.dumps(dict(record_id=name)) + "\n").encode())
        def send(name):
            return team.Repo(self.roots[name], self.env(name)).sync()
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(send, self.roots))
        self.assertEqual(len(git(self.url, "show", "main:" + team.WEB).splitlines()), 2)


class LocalRemoval(unittest.TestCase):
    def test_mixed_and_approved(self):
        from wikicore import approval, ledger
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        launch.new_base(root, ROOT, [])
        ctx = Ctx(root, root / "workspace/config/lint.yaml")
        single = ctx.wiki / "SUM-0001-single.md"
        single.write_bytes(SUM.encode())
        mixed = ctx.wiki / "SUM-0002-mixed.md"
        mixed.write_bytes(SUM.replace("raw/doc.md", "raw/doc.md, raw/other.md").encode())
        other = root / "raw/other.md"
        other.write_bytes(b"other")
        approved = ctx.wiki / "DEF-0003-term.md"
        text = "---\nstatus: draft\nsources: [SUM-0001-single]\n---\n# Term\n\n[[SUM-0001-single]]\n"
        approved.write_bytes(text.encode())
        ledger.write_sources(ctx.sources_path, {
            p: dict(path=p, sha256=d) for p, d in [("raw/doc.md", "a" * 64), ("raw/other.md", sha256_file(other))]})
        reply = run_op(approval.wiki_page_approve, ctx, approved.name, sha256_file(approved), text, "Approve")
        self.assertEqual(reply["outcome"], "completed", reply)
        digest = sha256_file(approved)
        preview = run_op(wikiops.source_remove, ctx, "raw/doc.md")
        self.assertTrue(preview["data"]["preview"])
        self.assertTrue(single.exists())
        update, = preview["data"]["required"]
        update["content"] = SUM.replace("doc.md", "other.md")
        reply = run_op(wikiops.source_remove, ctx, "raw/doc.md", [update], "Remove")
        self.assertEqual(reply["outcome"], "completed", reply)
        self.assertFalse(single.exists())
        self.assertEqual(digest, sha256_file(approved))
        lint = run_lint(root, ctx.rules)
        self.assertFalse(lint.failed, lint.findings)


if __name__ == "__main__":
    unittest.main()
