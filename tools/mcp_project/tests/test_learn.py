"""Память диалога: только временная база, без сети и работающего MCP."""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from wikicore.areas.learn import learn as D, learn_store
from wikicore.base.errors import run_op
from wikicore.base.paths import Vault

RULE = "dialog-rules.md"
EP = "episodes/E-2026-11-10-01.md"


def digest(data):
    return hashlib.sha256(data).hexdigest()


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-learn-")
        self.root = Path(self.tmp.name) / "vault"
        self.root.mkdir()
        self.ctx = SimpleNamespace(vault=Vault(self.root))
        for rel in ("raw", "wiki", "workspace/tasks", "workspace/approved_copies",
                    "workspace/verdicts", "workspace/decisions", "workspace/web_search"):
            folder = self.root / rel
            folder.mkdir(parents=True)
            (folder / "sentinel.bin").write_bytes(b"unchanged\x00")
        # Штатный межпроцессный замок существует независимо от данных памяти.
        with D._lock(self.ctx):
            pass
        self.before = self.protected()
        self.area = self.root / "workspace/learn"
        self.addCleanup(self.tmp.cleanup)

    def protected(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes() if p.is_file() else None
                for p in self.root.rglob("*")
                if "learn" not in p.relative_to(self.root).parts}

    def tearDown(self):
        self.assertEqual(self.before, self.protected(), "изменена посторонняя область")

    def write(self, path=RULE, action="create", **kwargs):
        return run_op(D.learn_write, self.ctx, path, action, **kwargs)

    def read(self, path=RULE):
        return run_op(D.learn_read, self.ctx, path)

    def listing(self, prefix=None):
        return run_op(D.learn_list, self.ctx, prefix)

    def ok(self, result):
        self.assertEqual(result["outcome"], "completed", result)
        return result["data"]

    def error(self, result, code):
        self.assertEqual(result["outcome"], "not_applied", result)
        self.assertEqual(result["error"]["code"], code, result)
        return result["error"].get("object")

    def test_setup_required(self):
        old = self.area.with_name("dialog_memory")
        old.mkdir()
        try:
            for result in (self.listing(), self.read(), self.write(content="test")):
                self.error(result, "operation_incomplete")
                self.assertIn("setup", result["error"]["message"])
            self.assertFalse(self.area.exists())
        finally:
            old.rmdir()

    def test_absent_create_read_list(self):
        self.assertEqual(self.ok(self.listing())["items"], [])
        self.error(self.read(), "not_found")
        self.assertFalse(self.area.exists())
        for rel, text in ((RULE, "Правило\n"), (EP, "Эпизод"),
                          ("dialog-rules-inactive.md", "")):
            data = self.ok(self.write(rel, content=text))
            self.assertEqual(data, {"path": rel, "bytes": len(text.encode()),
                                   "sha256": digest(text.encode()), "previous_sha256": None})
            self.assertEqual(self.ok(self.read(rel)), {"content": text,
                             "bytes": len(text.encode()), "sha256": digest(text.encode())})
            self.error(self.write(rel, content="не перезаписывать"), "already_exists")
            self.assertEqual((self.area / rel).read_bytes(), text.encode())
        self.assertFalse((self.area / ".history").exists())
        (self.area / "alien.txt").write_bytes(b"alien")
        (self.area / "episodes/not-an-episode.md").write_bytes(b"alien")
        items = self.ok(self.listing())["items"]
        self.assertEqual([x["path"] for x in items], sorted([RULE, EP, "dialog-rules-inactive.md"]))
        for item in items:
            data = (self.area / item["path"]).read_bytes()
            self.assertEqual(item["sha256"], digest(data))
            self.assertEqual(item["bytes"], len(data))
        self.assertEqual(self.ok(self.listing("episodes/E-"))["items"], [items[-1]])
        self.assertEqual(self.ok(self.listing(".history"))["items"], [])

    def test_append_replace_versions_and_matches(self):
        sha = self.ok(self.write(EP, content="начало"))["sha256"]
        r = self.ok(self.write(EP, "append", content=" конец\n", expected_sha256=sha))
        self.assertEqual(r["previous_sha256"], sha)
        original = (self.area / EP).read_bytes()
        for action, args in (("append", {"content": "X"}),
                             ("str_replace", {"old_str": "начало", "new_str": "X"})):
            obj = self.error(self.write(EP, action, expected_sha256=sha, **args), "version_conflict")
            self.assertEqual(obj["sha256"], r["sha256"])
            self.assertEqual((self.area / EP).read_bytes(), original)
        self.error(self.write(EP, "str_replace", old_str="нет", new_str="",
                              expected_sha256=r["sha256"]), "no_match")
        r = self.ok(self.write(EP, "str_replace", old_str="начало", new_str="",
                               expected_sha256=r["sha256"]))
        self.assertEqual(self.ok(self.read(EP))["content"], " конец\n")
        r = self.ok(self.write(EP, "append", content="aaa", expected_sha256=r["sha256"]))
        obj = self.error(self.write(EP, "str_replace", old_str="a", new_str="b",
                                   expected_sha256=r["sha256"]), "ambiguous_match")
        self.assertEqual(obj["count"], 3)
        obj = self.error(self.write(EP, "str_replace", old_str="aa", new_str="b",
                                   expected_sha256=r["sha256"]), "ambiguous_match")
        self.assertEqual(obj["count"], 2)
        self.assertFalse((self.area / ".history").exists())

    def test_invalid_content_and_arguments(self):
        for value in (None, 3, "a\rb", "a\x00b", "\ufeffx", "x\ufeff", "\ud800"):
            with self.subTest(value=repr(value)):
                self.error(self.write(content=value), "invalid_content")
                self.assertFalse(self.area.exists())
        sha = self.ok(self.write(content="abc"))["sha256"]
        for old, new in (("", "x"), ("a", "a"), (None, "x"), ("a", None),
                         ("a", "\r"), ("a", "\x00"), ("a", "\ufeff")):
            self.error(self.write(action="str_replace", old_str=old, new_str=new,
                                  expected_sha256=sha), "invalid_content")
        self.error(self.write(action="append", content="\r", expected_sha256=sha), "invalid_content")
        self.error(self.write(action="other"), "invalid_content")
        self.error(self.write(action="append", content="x", old_str="a", expected_sha256=sha),
                   "invalid_content")
        self.assertEqual((self.area / RULE).read_bytes(), b"abc")
        self.assertFalse((self.area / ".history").exists())
        for data in (b"\xff", b"\xef\xbb\xbfabc", b"a\r\nb", b"a\x00b"):
            (self.area / RULE).write_bytes(data)
            self.error(self.read(), "invalid_content")
        self.error(self.write(EP, "append", content="x", expected_sha256="0" * 64), "not_found")

    def test_byte_limits(self):
        for rel, limit in ((RULE, D.RULE_LIMIT_BYTES),
                           ("dialog-rules-inactive.md", D.RULE_LIMIT_BYTES),
                           (EP, D.EPISODE_LIMIT_BYTES)):
            with self.subTest(rel=rel):
                self.error(self.write(rel, content="я" * (limit // 2) + "x"), "too_large")
                sha = self.ok(self.write(rel, content="я" * (limit // 2)))["sha256"]
                self.error(self.write(rel, "append", content="x", expected_sha256=sha), "too_large")
                self.assertEqual((self.area / rel).stat().st_size, limit)
                # Уникальный фрагмент и превышение после замены, а не по размеру аргумента.
                text = "A" + "я" * ((limit - 2) // 2) + "Z"
                (self.area / rel).write_bytes(text.encode())
                sha = digest(text.encode())
                self.error(self.write(rel, "str_replace", old_str="A", new_str="яя",
                                      expected_sha256=sha), "too_large")
                self.assertEqual((self.area / rel).read_bytes(), text.encode())
                r = self.ok(self.write(rel, "str_replace", old_str="A", new_str="B",
                                       expected_sha256=sha))
                self.assertEqual(r["bytes"], limit)

    def test_invalid_paths(self):
        bad = ["", "DIALOG-RULES.md", "Dialog-rules.md", "dialog-rules.txt", "other.md",
               "episodes/E-2026-11-10-1.md", "episodes/E-2026-11-10-001.md",
               "Episodes/E-2026-11-10-01.md", "episodes/E-２０２６-11-10-01.md",
               "episodes/sub/E-2026-11-10-01.md", "../dialog-rules.md",
               "episodes/../dialog-rules.md", "/dialog-rules.md", "\\dialog-rules.md",
               "C:dialog-rules.md", "C\x3a/dialog-rules.md", "//host/share/dialog-rules.md",
               "\\\\host\\share\\dialog-rules.md", "dialog-rules.md:stream", "CON.md",
               "episodes/NUL.md", ".history", ".history/dialog-rules.md", "dialog-rules.md.",
               "dialog-rules.md ", "./dialog-rules.md", "episodes//E-2026-11-10-01.md"]
        for path in bad:
            with self.subTest(path=path):
                self.error(self.write(path, content="x"), "invalid_path")
                self.error(self.read(path), "invalid_path")
                self.assertFalse(self.area.exists())

    def test_snapshots_and_failure(self):
        for rel in (RULE, "dialog-rules-inactive.md"):
            sha = self.ok(self.write(rel, content="old"))["sha256"]
            if rel == RULE:
                self.assertFalse((self.area / ".history").exists())
            with patch.object(learn_store.time, "strftime", return_value="20261110T010203"):
                r = self.ok(self.write(rel, "append", content="X", expected_sha256=sha))
                snap = self.area / f".history/{rel[:-3]}.20261110T010203-{sha[:8]}.md"
                self.assertEqual(snap.read_bytes(), b"old")
                r = self.ok(self.write(rel, "str_replace", old_str="X", new_str="",
                                       expected_sha256=r["sha256"]))
                before = set((self.area / ".history").iterdir())
                self.ok(self.write(rel, "append", content="Y", expected_sha256=r["sha256"]))
                self.assertEqual(before, set((self.area / ".history").iterdir()))
                self.assertEqual(snap.read_bytes(), b"old")
            current = (self.area / rel).read_bytes()
            with patch.object(learn_store, "atomic_create", side_effect=OSError("snapshot failure")):
                self.error(self.write(rel, "append", content="Z", expected_sha256=digest(current)),
                           "operation_incomplete")
            self.assertEqual((self.area / rel).read_bytes(), current)

    def test_concurrent_replacements(self):
        sha = self.ok(self.write(content="old"))["sha256"]
        barrier = threading.Barrier(2)
        results = []
        def worker(text):
            barrier.wait(timeout=10)
            results.append(self.write(action="str_replace", old_str="old", new_str=text,
                                      expected_sha256=sha))
        threads = [threading.Thread(target=worker, args=(x,)) for x in ("one", "two")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            self.assertFalse(t.is_alive())
        self.assertEqual(sorted(r["outcome"] for r in results), ["completed", "not_applied"])
        failed = next(r for r in results if r["outcome"] == "not_applied")
        self.error(failed, "version_conflict")
        self.assertIn((self.area / RULE).read_bytes(), (b"one", b"two"))
        self.assertEqual(len(list((self.area / ".history").iterdir())), 1)

    def test_postrename_failure_is_unknown(self):
        sha = self.ok(self.write(EP, content="old"))["sha256"]
        def replaced_then_failed(target, data):
            target.write_bytes(data)
            raise OSError("after rename")
        with patch.object(D, "atomic_replace", side_effect=replaced_then_failed):
            result = self.write(EP, "append", content="x", expected_sha256=sha)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["error"]["code"], "operation_incomplete")
        self.assertEqual((self.area / EP).read_bytes(), b"oldx")

    def test_list_limit(self):
        (self.area / "episodes").mkdir(parents=True)
        for i in range(1001):
            (self.area / f"episodes/E-2026-11-{i // 100:02d}-{i % 100:02d}.md").write_bytes(b"x")
        result = self.listing()
        items = self.ok(result)["items"]
        self.assertEqual(len(items), 1000)
        self.assertEqual([x["path"] for x in items], sorted(x["path"] for x in items))
        self.assertTrue(result["warnings"])

    def make_link(self, target, link, junction=False):
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            if junction:
                if os.name != "nt":
                    self.skipTest("junction доступен только на Windows")
                r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                   capture_output=True, timeout=10)
                if r.returncode:
                    self.skipTest("junction создать нельзя: " + r.stderr.decode(errors="replace"))
            else:
                os.symlink(target, link, target_is_directory=target.is_dir())
        except OSError as e:
            self.skipTest("ссылку создать нельзя: " + str(e))
        self.addCleanup(lambda: link.rmdir() if junction else link.unlink())

    def link_case(self, location, junction=False):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "sentinel").write_bytes(b"outside")
        if location == "root":
            link, target, path = self.area, outside, RULE
        elif location == "episodes":
            link, target, path = self.area / "episodes", outside, EP
        elif location == "target-directory":
            link, target, path = self.area / RULE, outside, RULE
        elif location == "history":
            sha = self.ok(self.write(content="old"))["sha256"]
            link, target, path = self.area / ".history", outside, RULE
        elif location == "history-target":
            sha = self.ok(self.write(content="old"))["sha256"]
            target = outside / "file"
            target.write_bytes(b"outside")
            link = self.area / f".history/dialog-rules.20261110T010203-{sha[:8]}.md"
            path = RULE
        else:
            target = outside / "file"
            target.write_bytes(b"outside")
            link, path = self.area / RULE, RULE
        self.make_link(target, link, junction)
        if location.startswith("history"):
            with patch.object(learn_store.time, "strftime", return_value="20261110T010203"):
                self.error(self.write(action="append", content="x", expected_sha256=sha), "invalid_path")
            self.assertEqual((self.area / RULE).read_bytes(), b"old")
        else:
            self.error(self.read(path), "invalid_path")
            self.error(self.write(path, content="x"), "invalid_path")
            self.error(self.listing(), "invalid_path")
        self.assertEqual((outside / "sentinel").read_bytes(), b"outside")
        if target.is_file():
            self.assertEqual(target.read_bytes(), b"outside")

    def test_symlink_root(self): self.link_case("root")
    def test_symlink_subfolder(self): self.link_case("episodes")
    def test_symlink_target(self): self.link_case("target")
    def test_symlink_history(self): self.link_case("history")
    def test_symlink_history_target(self): self.link_case("history-target")
    def test_junction_root(self): self.link_case("root", True)
    def test_junction_subfolder(self): self.link_case("episodes", True)
    def test_junction_history(self): self.link_case("history", True)
    def test_junction_target(self): self.link_case("target-directory", True)

    def test_full_read_and_snapshot_write_failure(self):
        self.ok(self.write(content="x"))
        # Read не усекает даже вручную созданный владельцем большой файл.
        data = ("я" * 70000).encode()
        (self.area / RULE).write_bytes(data)
        result = self.ok(self.read())
        self.assertEqual(result["content"].encode(), data)
        self.assertEqual(result["sha256"], digest(data))
        (self.area / RULE).write_bytes(b"old")
        real_create = learn_store.atomic_create
        def fail_snapshot(target, data):
            if target.parent.name == ".history":
                raise OSError("snapshot write failed")
            return real_create(target, data)
        with patch.object(learn_store, "atomic_create", side_effect=fail_snapshot), \
                patch.object(D, "atomic_replace") as replace:
            self.error(self.write(action="str_replace", old_str="old", new_str="new",
                                  expected_sha256=digest(b"old")), "operation_incomplete")
            replace.assert_not_called()
        self.assertEqual((self.area / RULE).read_bytes(), b"old")

    def test_registration_without_mcp_calls(self):
        from mcp_project import project_server as PS
        server = PS.build_server(self.ctx)
        async def inspect():
            # Только локальная таблица регистрации, без Client, транспорта и call_tool.
            return await server.list_tools()
        tools = {t.name: t for t in asyncio.run(inspect())}
        for name in ("learn_read", "learn_list", "learn_write"):
            self.assertIn(name, tools)
            ann = tools[name].annotations
            self.assertEqual(ann.read_only_hint, name != "learn_write")
            self.assertFalse(ann.open_world_hint)
            self.assertFalse(ann.destructive_hint)
            self.assertIn(".history", tools[name].description)
        self.assertIn("65536", tools["learn_write"].description)
        self.assertIn("16384", tools["learn_write"].description)
        self.assertFalse(self.area.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
