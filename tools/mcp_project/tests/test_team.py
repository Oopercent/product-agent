"""Integration checks with a local bare remote. No external service."""
import asyncio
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
from mcp_checker import checker_server
from mcp_project import project_server
from wikicore.areas.wiki import wikilog
from wikicore.areas.checks import reviewlog
from wikicore.areas.wiki import approval, wikiops
from wikicore.areas.checks import checkops
from wikicore.formats import journal
from wikicore.areas.tasks import taskops
from wikicore.entry import team
from wikicore.entry.mcpserver import OperationServer
from wikicore.entry.operations import READ, WIKI
from wikicore.base.errors import run_op, OpError, Result
from wikicore.areas.wiki.project_base import Ctx
from wikicore.areas.checks.checkerlink import LocalChecker
from wikicore.base.fsutil import sha256_file
from wikicore.areas.wiki.lintcheck import run_lint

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
        self.tools = {}
        for name, root in self.roots.items():
            team.configure(root, self.env(name))
            rules = root / "workspace/config/lint.yaml"
            self.clients[name] = Ctx(root, rules, checker=LocalChecker(checkops.CheckerCtx(root, rules)))

            server = project_server.build_server(self.clients[name])
            self.tools[name] = {t.name: t.fn for t in asyncio.run(server.list_tools())}

    def env(self, name):
        return dict(KNOWLEDGE_GIT_NAME=name, KNOWLEDGE_GIT_URL=self.url)

    def call(self, name, operation="raw_sync", *args, error=False, **kwargs):
        with patch.dict(os.environ, self.env(name)):
            reply = self.tools[name][operation](*args, **kwargs)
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
        iid = self.call(name, "ingest_begin", [{"path": "raw/doc.md",
                        "expected_sha256": sha256_file(path)}])["ingest_id"]
        self.call(name, "wiki_page_create", iid, "SUM", name.lower(), SUM)
        return iid

    def test_raw(self):
        a = self.doc("First", "initial")
        for area in ("tasks", "learn", "dialog_memory", "audit", "ingest_audit",
                     "verdicts_personal", "web_search_personal"):
            (a.parents[1] / "workspace" / area).mkdir(exist_ok=True)
            self.assertTrue(team.personal(f"workspace/{area}/private"))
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
                self.assertIn("warnings", self.tools["First"]["source_scan"]())
        self.assertFalse(a.exists())
        files = git(self.url, "ls-tree", "-r", "--name-only", "main")
        self.assertNotIn("private", files)
        self.assertNotIn("AGENTS", files)

    def test_amend(self):
        root = self.roots["First"]
        iid = self.begin("First")
        draft = ("---\nstatus: draft\naliases: [Study]\nsources: [raw/doc.md]\n---\n"
                 "# Study\n\nText ([[SUM-0001-first]], section, «Document»).\n")
        page = self.call("First", "wiki_page_create", iid, "DEF", "study", draft)["page"]
        self.call("First", "ingest_finish", iid)
        self.call("First", "wiki_page_approve", page, sha256_file(root / page), draft, "Approve")
        base = git(self.url, "rev-parse", "main")
        doc = self.doc("First", "Revised.")
        sources = [dict(path="raw/doc.md", expected_sha256=sha256_file(doc))]
        iid = self.call("First", "ingest_begin", sources)["ingest_id"]
        self.assertTrue(self.call("First", "ingest_begin", sources)["resumed"])
        self.assertIn("Очередь занята", self.call("First", "wiki_catalog_rebuild",
                                                  error=True)["error"]["message"])
        summary = "wiki/SUM-0001-first.md"
        self.call("First", "wiki_page_replace", summary, sha256_file(root / summary),
                  SUM.replace("Document", "Revised"), dict(ingest_id=iid))
        self.call("First", "ingest_finish", iid, error=True)
        sha = sha256_file(root / page)
        text = (root / page).read_text(encoding="utf8").replace("Document", "Revised")
        result = self.call("First", "wiki_page_amend", page, sha, sha, text, "Revision")
        self.call("First")
        self.assertEqual(git(self.url, "rev-parse", "main"), base)
        self.call("First", "ingest_finish", iid)
        self.assertEqual(git(self.url, "rev-parse", "main^"), base)
        self.call("Second")
        ctx = self.clients["Second"]
        for path in (page, summary, "raw/doc.md", "workspace/approved_copies/" + Path(page).name,
                     "workspace/decisions/" + result["decision_id"] + ".md"):
            self.assertEqual((root / path).read_bytes(), (ctx.vault.root / path).read_bytes())
        self.assertTrue(self.call("Second", "wiki_page_read", page)["approval_check"]["success"])
        lint = run_lint(ctx.vault.root, ctx.rules)
        self.assertFalse(lint.failed, lint.findings)

    def test_transport(self):
        from wikicore.external import gitprocess
        root = self.roots["First"]
        repo = team.Repo(root, self.env("First"))
        hook = root / ".git/hooks/pre-push"
        # Simulate the pre-push file transfer used by LFS against our bare remote.
        payload = os.urandom(22 * 65536)
        (root / "raw/slow.bin").write_bytes(payload)
        hook.write_bytes(b'#!/bin/sh\nset -e\ni=0\nwhile test $i -lt 22; do\n'
                         b'dd if=raw/slow.bin bs=65536 count=1 skip=$i >> ../shared.git/upload 2>/dev/null\n'
                         b'echo "upload $i" >&2\nsleep 1\ni=$((i+1))\ndone\n')
        hook.chmod(0o755)
        start = time.monotonic()
        with patch.object(gitprocess, "IDLE_SECONDS", 6):
            self.call("First")
        self.assertGreater(time.monotonic() - start, 20)
        self.assertEqual((Path(self.url) / "upload").read_bytes(), payload)
        self.assertEqual(git(self.url, "rev-parse", "main:raw/slow.bin"),
                         git(root, "hash-object", "raw/slow.bin"))
        hook.unlink()
        child = ("import pathlib,time; time.sleep(5); pathlib.Path('escaped').touch()")
        parent = ("import subprocess,sys,time,pathlib; pathlib.Path('.git/FETCH_HEAD.lock').touch(); "
                  f"subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(60)")
        with patch.object(gitprocess, "IDLE_SECONDS", 2), self.assertRaises(subprocess.TimeoutExpired):
            gitprocess.run([sys.executable, "-c", parent], root, os.environ.copy(), b"", ["fetch"])
        self.assertFalse((root / ".git/FETCH_HEAD.lock").exists())
        repo.fetch()
        time.sleep(5)
        self.assertFalse((root / "escaped").exists())

    def test_pdf_removal(self):
        from wikicore.areas.conversion.conversion import provenance_header
        root = self.roots["First"]
        for stem in ("mine", "other"):
            path = "raw/" + stem + ".pdf"
            (root / path).write_bytes(b"pdf")
            md = root / (path + ".md")
            md.write_bytes((provenance_header(path, sha256_file(root / path)) + stem).encode())
            iid = self.call("First", "ingest_begin", [dict(path=path+".md",
                            expected_sha256=sha256_file(md))])["ingest_id"]
            self.call("First", "wiki_page_create", iid, "SUM", stem,
                      SUM.replace("raw/doc.md", path+".md").replace("Document", stem))
            self.call("First", "ingest_finish", iid)
        self.call("First")
        self.call("Second")
        for who, stem in (("First", "mine"), ("Second", "other")):
            path = "raw/" + stem + ".pdf"
            base = self.roots[who]
            (base / path).unlink()
            if who == "Second":
                (base / (path + ".md")).unlink()
            with patch.dict(os.environ, self.env(who)):
                reply = self.tools[who]["raw_sync"]()
            self.assertIn(path, reply["data"]["missing"])
            self.assertIn("source_remove", " ".join(reply["warnings"]))
            self.assertTrue(self.call(who, "source_remove", path, changes=[])["preview"])
            if who == "Second":
                err = self.call(who, "source_remove", path, error=True)
                self.assertEqual(err["error"]["code"], "confirmation_required")
                self.call(who, "source_remove", path, owner_statement="Remove")
            else:
                self.call(who, "source_remove", path)
            self.call("First")
            self.call("Second")
            for copy in self.roots.values():
                self.assertFalse((copy / path).exists())
                self.assertFalse((copy / (path+".md")).exists())
                self.assertFalse(list((copy / "wiki").glob("SUM-*-" + stem + ".md")))

    def test_partial(self):
        def interrupted(res: Result, ctx: Ctx, *args: object) -> None:
            (ctx.wiki / "partial.md").write_bytes(b"draft")
            res.plan("decision", "baseline")
            res.done("decision")
            raise OpError("operation_incomplete", "write failed")
        with patch.object(approval, "wiki_page_approve", interrupted):
            reply = self.call("First", "wiki_page_approve", "page", "sha", "text", "reason",
                              error=True)
        self.assertEqual(reply["error"]["message"], "write failed")
        self.assertEqual(reply["outcome"], "partial")
        self.assertIn("baseline", reply["pending_steps"])
        self.assertIn("decision", reply["completed_steps"])
        copy = reply["data"]["saved"]["wiki/partial.md"]
        self.assertEqual((self.roots["First"] / copy).read_bytes(), b"draft")
        self.assertFalse((self.clients["First"].wiki / "partial.md").exists())

    def test_extra(self):
        a, b = self.roots.values()

        def publish(*paths):
            git(a, "add", "-f", *paths)
            git(a, "-c", "user.email=test@localhost", "commit", "-m", "Shared")
            git(a, "push", self.url, "main")

        for name in ("CLAUDE.md", "custom.txt", "old.txt"):
            (a / name).write_bytes(b"base")
        publish("CLAUDE.md", "custom.txt", "old.txt")
        self.call("Second")
        self.assertEqual((b / "old.txt").read_bytes(), b"base")
        (b / "AGENTS.md").write_bytes(b"mine")
        (b / "custom.txt").write_bytes(b"edited")
        (a / "old.txt").unlink()
        (a / ".gitlab-ci.yml").write_bytes(b"new")
        private = [folder + "/note" for folder in team.PRIVATE]
        for path in private:
            (b / path).parent.mkdir(parents=True, exist_ok=True)
            (b / path).write_bytes(b"private")
            (a / path).parent.mkdir(parents=True, exist_ok=True)
            (a / path).write_bytes(b"shared")
        clean = (".gitignore", ".gitattributes", "CLAUDE.md")
        for path in (*clean, "AGENTS.md", "custom.txt"):
            with (a / path).open("ab") as f:
                f.write(b"\n# shared\n")
        publish(*clean, "AGENTS.md", "custom.txt", "old.txt", ".gitlab-ci.yml", *private)
        with patch.dict(os.environ, self.env("Second")):
            reply = self.tools["Second"]["raw_sync"]()
        self.assertEqual(reply["data"]["retained"], ["AGENTS.md", "custom.txt"])
        for path in private:
            self.assertIn(path, " ".join(reply["warnings"]))
            self.assertEqual((b / path).read_bytes(), b"private")
        self.assertFalse((b / "old.txt").exists())
        self.assertEqual((b / ".gitlab-ci.yml").read_bytes(), b"new")
        self.assertEqual((b / "custom.txt").read_bytes(), b"edited")
        self.assertEqual((b / "AGENTS.md").read_bytes(), b"mine")
        for path in clean:
            self.assertIn(b"# shared", (b / path).read_bytes())

        (a / private[0]).unlink()
        publish(private[0])
        self.doc("Second", "trigger automatic push")
        sync = self.call("Second")
        self.assertIn(private[0], sync["skipped_personal"])
        self.assertEqual((b / private[0]).read_bytes(), b"private")
        self.assertEqual(git(self.url, "show", "main:custom.txt"), "base\n# shared")
        self.assertEqual(git(self.url, "show", "main:" + private[1]), "shared")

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

    def test_sync_after_write(self) -> None:
        root = self.roots["First"]
        handlers = self.tools["First"]
        cases = [
            (approval, "decision_create", ("text",)),
            (approval, "decision_supersede", ("id", "sha", "text")),
            (taskops, "result_publish", ("id", "sha", [])),
        ]
        for module, name, args in cases:
            path = root / "raw" / (name + ".md")

            def save(res: Result, ctx: Ctx, *args: object) -> None:
                path.write_bytes(b"saved")
                res.done("saved")

            offline = OpError("dependency_unavailable", "offline")
            with self.subTest(operation=name), patch.dict(os.environ, self.env("First")), \
                    patch.object(module, name, save), \
                    patch.object(team.Repo, "fetch", side_effect=offline):
                reply = handlers[name](*args)
                self.assertEqual(reply["outcome"], "completed", reply)
                self.assertEqual(reply["completed_steps"], ["saved"])
                self.assertIn("raw_sync", " ".join(reply["warnings"]))
                self.assertEqual(path.read_bytes(), b"saved")
        self.call("First")
        for _, name, _ in cases:
            self.assertEqual(git(self.url, "show", "main:raw/" + name + ".md"), "saved")

    def test_check_before_transfer(self) -> None:
        offline = OpError("dependency_unavailable", "offline")
        with patch.object(team.Repo, "fetch", side_effect=offline), \
                patch.object(taskops, "task_set_status", return_value={"outcome": "completed"}):
            self.call("First", "task_set_status", "id", "sha", "В работе", {})
            reply = self.call("First", "task_set_status", "id", "sha", "Готова к передаче",
                              {}, error=True)
            self.assertEqual(reply["error"]["message"], "offline")

    def test_personal_mark(self) -> None:
        root = self.roots["First"]
        ctx = checkops.CheckerCtx(root, root / "workspace/config/lint.yaml")
        rid = "RV-270101-001-abcd"
        reviewlog.append(ctx.journal_path, ctx.journal(), [
            dict(type="verdict", scope="verify", target_id="test", review_id=rid, verdict="passed"),
            dict(type="finding", review_id=rid, finding_id="F1"),
        ])
        server = checker_server.build_server(ctx)
        params = dict(review_id=rid, finding_id="F1", mark="верно", owner_statement="Да")
        with patch.dict(os.environ, self.env("First")), \
                patch.object(team, "Repo", side_effect=AssertionError):
            reply = asyncio.run(server.call_tool("review_mark", params)).structured_content
        self.assertEqual(reply["outcome"], "completed", reply)
        self.assertEqual(ctx.journal().records[-1]["type"], "mark")

    def test_arbitrary_operation(self) -> None:
        ctx = self.clients["First"]
        server = OperationServer("test", ctx=ctx)

        @server.tool("inner", "Вложенная операция", WIKI)
        def nested() -> dict:
            (ctx.wiki / "queued.md").write_bytes(b"queued")
            return {"outcome": "completed"}

        @server.tool("arbitrary", "Новая операция", WIKI)
        def renamed() -> dict:
            lease = json.loads(git(self.url, "show", "product-agent-queue:lease"))
            return {**nested(), "data": lease}

        with patch.dict(os.environ, self.env("First")):
            reply = asyncio.run(server.mcp.call_tool("arbitrary", {})).structured_content
        self.assertEqual(reply["outcome"], "completed", reply)
        self.assertEqual(reply["data"]["work"], "arbitrary")
        self.assertTrue(reply["data"]["token"])
        self.assertEqual(git(self.url, "show", "main:wiki/queued.md"), "queued")
        self.assertIsNone(json.loads(git(self.url, "show", "product-agent-queue:lease"))["token"])

    def test_old_ingest_and_checker(self) -> None:
        root = self.roots["First"]
        iid = self.begin("First")
        repo = team.Repo(root, self.env("First"))
        work = repo.state["work"]
        # Сбой между записью начала в журнал и сохранением номера ingest.
        repo.state["work"] = {k: work[k] for k in
                              ("name", "token", "sources", "private", "choices", "pid")}
        repo.save()
        self.call("First")
        repo.reload()
        self.assertEqual(repo.state["work"]["iid"], iid)
        script = """
import asyncio
import sys
from pathlib import Path
from mcp_checker import checker_server
from wikicore.areas.checks.checkops import CheckerCtx
root = Path(sys.argv[1])
server = checker_server.build_server(CheckerCtx(root, root / "workspace/config/lint.yaml"))
params = dict(scope="ingest", target_id=sys.argv[2], owner_statement="Extend")
reply = asyncio.run(server.call_tool("review_extend", params)).structured_content
assert reply["outcome"] == "completed", reply
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(root), iid], check=True,
                       env={**os.environ, **self.env("First")})
        repo.fetch()
        self.assertEqual(repo.lease["token"], work["token"])
        self.assertEqual(repo.lease["work"], iid)
        self.call("First", "ingest_finish", iid)
        journal = git(self.url, "show", "main:workspace/verdicts/journal.jsonl")
        self.assertIn("extension", journal)

    def test_old_short_operation(self) -> None:
        root = self.roots["First"]
        repo = team.Repo(root, self.env("First"))
        repo.fetch()
        repo.acquire("interrupted", "wiki_catalog_rebuild")
        repo.state["work"] = dict(name="wiki_catalog_rebuild", token="interrupted",
                                  choices={}, private=[], sources={}, pid=os.getpid())
        repo.save()
        page = "wiki/partial.md"
        (root / page).write_bytes(b"partial")
        reply = self.call("First", error=True)
        self.assertIn("wiki_catalog_rebuild", reply["error"]["message"])
        details = reply["error"]["object"]
        self.assertEqual(details["restored"], [page])
        self.assertEqual((root / details["saved"][page]).read_bytes(), b"partial")
        self.assertFalse((root / page).exists())
        self.call("Second", "wiki_catalog_rebuild")

    def test_stale(self):
        old = self.begin("First")
        self.call("Second", "wiki_catalog_rebuild", error=True)
        with patch.object(team.time, "time", return_value=team.time.time() + 4000):
            new = self.begin("Second")
            self.call("Second", "ingest_finish", new)
        result = self.call("First", "ingest_finish", old, error=True)
        self.assertIn("wiki/SUM-0001-first.md", result["error"]["object"])
        self.assertTrue((self.roots["First"] / "wiki/SUM-0001-second.md").exists())
        self.assertTrue((self.roots["First"] / "raw/doc.md").exists())
        self.assertTrue(self.clients["First"].journal().ok)

    def test_before_push(self):
        iid = self.begin("First")
        with patch.object(team.Repo, "push", side_effect=OpError("dependency_unavailable", "offline")):
            reply = self.call("First", "ingest_finish", iid, error=True)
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
            self.call("First", "ingest_finish", iid, error=True)
        self.call("First")
        self.call("Second")
        for ctx in self.clients.values():
            self.assertTrue(ctx.journal().ok)
            self.assertEqual(sum(r.get("stage") == "finished" for r in ctx.log_state().records), 1)
        self.assertEqual(git(self.url, "rev-list", "--count", "main"), "2")
        (self.roots["First"] / "raw/doc.md").unlink()
        self.call("First", "source_remove", "raw/doc.md", owner_statement="Remove")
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
    def test_startup(self):
        import threading
        from types import SimpleNamespace
        ctx = SimpleNamespace(vault=SimpleNamespace(root=ROOT))
        gate = threading.Event()
        def delayed(res, ctx, choices=None):
            gate.wait(10)
            res.warn("source_remove")
        def read(res, ctx):
            res.data["ready"] = True
        server = OperationServer("test", ctx=ctx)

        @server.tool("sample", "Чтение", READ)
        def sample() -> dict:
            return run_op(read, ctx)

        with patch.object(team, "raw_sync", delayed):
            team.startup(ctx)
            try:
                reply = sample()
                self.assertIn("Обмен продолжается", reply["error"]["message"])
                self.assertNotIn("data", reply)
            finally:
                gate.set()
                ctx.initial_thread.join(5)
            self.assertIn("source_remove", sample()["warnings"])

    def test_epub(self):
        from wikicore.areas.conversion import conversion
        from wikicore.formats import ledger
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            root = Path(folder)
            launch.new_base(root, ROOT, [])
            ctx = Ctx(root, root / "workspace/config/lint.yaml")
            book = root / "raw/book"
            (book / "media").mkdir(parents=True)
            image = book / "media/image.png"
            image.write_bytes(b"png")
            (book / "notes.md").write_bytes(b"mine")
            entries = {}
            for name in ("book.md", "chapter.md"):
                rel = "raw/book/" + name
                (root / rel).write_bytes((conversion.provenance_header("raw/book.epub", "a" * 64)
                                          + "![image](media/image.png)").encode())
                entries[rel] = dict(path=rel, sha256=sha256_file(root / rel))
            wikilog.write_sources(ctx.sources_path, entries)
            page = ctx.wiki / "SUM-0001-book.md"
            page.write_bytes(SUM.replace("raw/doc.md", ", ".join(entries)).encode())
            with patch.object(team, "Repo", side_effect=AssertionError):
                self.assertIn("raw/book.epub", run_op(team.raw_sync, ctx)["data"]["missing"])
                result = run_op(wikiops.source_remove, ctx, "raw/book.epub")
            self.assertEqual(result["outcome"], "completed", result)
            self.assertFalse(page.exists() or image.exists() or any((root / p).exists() for p in entries))
            self.assertEqual((book / "notes.md").read_bytes(), b"mine")

    def test_transfer(self):
        from types import SimpleNamespace
        from wikicore.areas.tasks import taskops
        ing = SimpleNamespace(ingest_id="I", begin={"task_id": "T"}, finished=None, cancelled=True)
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            page = Path(folder) / "SUM-0001-study.md"
            page.write_bytes(SUM.encode())
            spec = Path(folder) / "spec.md"
            spec.write_bytes(b"study")
            ctx = SimpleNamespace(log_state=lambda: None, page_name=lambda name: name,
                                  page_path=lambda name, **kwargs: page)
            args = (ctx, "T", SimpleNamespace(level="L1"), dict(path=spec.name, sha256=sha256_file(spec)),
                    None, [dict(page=page.name, sha256=sha256_file(page))])
            with patch("wikicore.formats.ledger.ingest_states", return_value={"I": ing}), \
                    patch.object(taskops, "_result_file", return_value=(spec.name, sha256_file(spec))), \
                    patch.object(taskops, "_task_path", return_value=spec):
                taskops._check_transfer(*args)
                ing.cancelled = None
                with self.assertRaises(OpError) as err:
                    taskops._check_transfer(*args)
                self.assertEqual(err.exception.code, "operation_incomplete")

    def test_collision(self):
        from wikicore.formats import journal
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            path = Path(folder) / "verdicts/journal.jsonl"
            rid = "RV-270101-001-abcd"
            for scope in ("verify", "wiki"):
                reviewlog.append(path, journal.JournalState(), [dict(type="verdict", scope=scope,
                               target_id=scope, review_id=rid, verdict="passed")])
            st = journal.parse_journal(path)
            from types import SimpleNamespace
            ctx = SimpleNamespace(journal=lambda: journal.parse_journal(path))
            shared = run_op(checkops.review_read, ctx, rid)
            self.assertEqual(shared["data"]["scope"], "wiki")
            alias = shared["data"]["personal_review_id"]
            self.assertEqual(run_op(checkops.review_read, ctx, alias)["data"]["scope"], "verify")
            self.assertTrue(st.ok)
            self.assertEqual(journal.review_summary(st, alias)["scope"], "verify")
            self.assertEqual(journal.review_summary(st, rid)["scope"], "wiki")
            reviewlog.append(path, st, [dict(type="mark", review_id=alias)])
            self.assertEqual(len(journal.review_summary(journal.parse_journal(path), alias)["marks"]), 1)
            self.assertEqual(len(journal.parse_single(path).records), 1)
            retry = dict(type="attempt", scope="verify", review_id="RV-270101-002-abcd",
                         retry_of=[alias], retry_receipt={"review_id": alias})
            reviewlog.append(path, st, [retry])
            self.assertEqual(journal.parse_single(journal.personal_path(path)).records[-1]["retry_of"], [rid])
            self.assertEqual(journal.parse_journal(path).records[-1]["retry_receipt"]["review_id"], alias)

    def test_mixed_and_approved(self):
        from wikicore.areas.wiki import approval
        from wikicore.formats import ledger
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
        wikilog.write_sources(ctx.sources_path, {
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
