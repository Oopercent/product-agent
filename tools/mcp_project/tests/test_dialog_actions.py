"""Структурные действия и совместимость через локальный MCP."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml
from fastmcp import Client
from mcp_project.project_server import build_server
from wikicore import dialogmemory as D, dialogstructured as S
from wikicore.errors import run_op
from wikicore.paths import Vault


class Actions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = SimpleNamespace(vault=Vault(Path(tmp.name)))
        self.area = self.ctx.vault.workspace / "dialog_memory"
        self.ep = dict(session_id="test: #1", stage_range="yes: #one", verdict="mixed",
                       signals=["реплика"], diagnosis="Диагноз.", request_id="episode")
        self.rule = dict(polarity="do", status="active", text="Текст", request_id="rule")

    def write(self, action, **args):
        return run_op(D.dialog_memory_write, self.ctx, action=action, **args)

    def ok(self, action, **args):
        res = self.write(action, **args)
        self.assertEqual(res["outcome"], "completed", res)
        return res["data"]

    def setup_rule(self):
        ep = self.ok("episode_create", **self.ep)
        self.rule["evidence"] = [ep["episode_id"]]
        rule = self.ok("rule_add", **self.rule)
        return ep, rule

    def test_creation_retry_and_day(self):
        def create(n):
            return self.ok("episode_create", **{**self.ep, "request_id": str(n)})
        with patch.object(S, "local_date", return_value="2026-01-01"):
            with ThreadPoolExecutor(2) as pool:
                rows = list(pool.map(create, (1, 2)))
            self.assertEqual(sorted(r["episode_id"] for r in rows),
                             ["E-2026-01-01-01", "E-2026-01-01-02"])
            (self.area / "episodes/E-2026-01-01-99.md").touch()
            self.assertEqual(self.write("episode_create", **self.ep)["error"]["code"], "limit_exceeded")
        with patch.object(S, "local_date", return_value="2026-01-02"):
            self.assertEqual(create(1), rows[0])
            ep = self.ok("episode_create", **self.ep)
            self.assertEqual(ep["episode_id"], "E-2026-01-02-01")
        self.assertEqual(self.write("episode_create", **{**self.ep, "verdict": "positive"})
                         ["error"]["code"], "version_conflict")
        path = self.area / ep["path"]
        old = path.read_bytes()
        meta = yaml.safe_load(old.decode().split("---")[1])
        self.assertEqual(meta["stage_range"], self.ep["stage_range"])
        self.assertEqual(meta["session_id"], self.ep["session_id"])
        self.ok("episode_add_later", episode_id=ep["episode_id"], text="Новая деталь",
                expected_sha256=ep["sha256"])
        self.assertEqual(path.read_bytes(), old + "Позже: Новая деталь\n".encode())

    def test_existing_files_and_parallel_rule_add(self):
        eid = "E-2026-11-03-02"
        path = "episodes/" + eid + ".md"
        original = ("---\nsession_id: T-20261103-001\nstage_range: plan, постановка задачи\n"
                    "verdict: negative\n---\n## Сигналы владельца\n- «Сначала обсудим»\n"
                    "## Диагноз\nИзменилось направление.\n")
        old = self.ok("create", path=path, content=original)
        self.ok("episode_add_later", episode_id=eid, expected_sha256=old["sha256"], text="Уточнение")
        self.assertEqual((self.area / path).read_bytes().decode(), original + "Позже: Уточнение\n")
        inactive = "dialog-rules-inactive.md"
        existing = ("# Правила диалога: гипотезы и архив\n\n### R-024 · do · archived\n"
                    "Обсуди цель.\nОснования: [[E-2026-11-03-02]]\nАрхив: перенесено\n")
        self.ok("create", path=inactive, content=existing)
        def add(key):
            return self.ok("rule_add", **{**self.rule, "evidence": [eid], "request_id": key})
        with ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(add, ["one", "two"]))
        self.assertEqual(sorted(r["rule_id"] for r in rows), ["R-025", "R-026"])
        self.assertEqual((self.area / inactive).read_bytes().decode(), existing)
        latest = run_op(D.dialog_memory_read, self.ctx, "dialog-rules.md")["data"]["sha256"]
        created = self.ok("episode_create", **self.ep)
        edit = self.ok("rule_update", rule_id="R-025", expected_sha256=latest,
                       add_evidence=created["episode_id"])
        self.ok("rule_update", rule_id="R-025", expected_sha256=edit["sha256"], add_conflict="R-024")
        text = (self.area / "dialog-rules.md").read_bytes().decode()
        self.assertIn(f"Основания: [[{eid}]], [[{created['episode_id']}]]\nКонфликт: R-024\n", text)

    def test_rule_changes_links_and_bounds(self):
        ep, rule = self.setup_rule()
        self.assertEqual(self.ok("rule_add", **self.rule), rule)
        rid = rule["rule_id"]
        change = dict(rule_id=rid, expected_sha256=rule["sha256"])
        for text in ("я" * 301, "ok\n### R-099 · do · active"):
            self.assertIn("error", self.write("rule_update", **change, text=text))
        for args in ({"evidence": []}, {"evidence": ["E-2000-01-01-99"]}):
            self.assertIn("error", self.write("rule_add", **{**self.rule, **args, "request_id": "bad"}))
        self.assertIn("error", self.write("rule_update", **change, text="x", add_evidence=ep["episode_id"]))
        edited = self.ok("rule_update", **change, text="я" * 300)
        self.assertIn("error", self.write("rule_update", **change, text="stale"))
        other = self.ok("rule_add", **{**self.rule, "status": "hypothesis", "conflicts": [rid],
                                       "supersedes": [rid], "request_id": "other"})
        self.assertEqual(other["rule_id"], "R-002")
        ar = self.ok("rule_set_status", rule_id="R-002", expected_sha256=other["sha256"],
                     status="archived", archive_reason="Старое")
        self.assertEqual(ar["path"], other["path"])
        act = self.ok("rule_set_status", rule_id="R-002", expected_sha256=ar["sha256"], status="active")
        data = (self.area / act["path"]).read_bytes().decode()
        self.assertIn("Конфликт: R-001\nЗаменяет: R-001\n", data)
        self.assertNotIn("Архив:", data)
        self.assertIn("я" * 300, data)
        self.assertNotEqual(act["sha256"], edited["sha256"])
        (self.area / other["path"]).write_bytes(("# Правила диалога: гипотезы и архив\n\n"
            "### R-001 · do · hypothesis\nX\nОснования: [[" + ep["episode_id"] + "]]\n").encode())
        self.assertIn("неоднозначный", self.write("rule_update", rule_id=rid, expected_sha256=act["sha256"],
                                                  text="x")["error"]["message"])

    def test_create_after_lost_reply_and_size_limits(self):
        real = S.atomic_create
        def lose_after_write(path, data):
            result = real(path, data)
            if path.parent.name == "episodes":
                raise OSError("потерян ответ")
            return result
        with patch.object(S, "atomic_create", side_effect=lose_after_write):
            self.assertEqual(self.write("episode_create", **self.ep)["outcome"], "unknown")
        ep = self.ok("episode_create", **self.ep)
        self.assertEqual(len(list((self.area / "episodes").iterdir())), 1)
        self.assertIn("error", self.write("episode_add_later", episode_id=ep["episode_id"],
                      expected_sha256=ep["sha256"], text="я" * 9000))
        with patch.object(D, "RULE_LIMIT_BYTES", 30):
            self.assertEqual(self.write("rule_add", **self.rule, evidence=[ep["episode_id"]])
                             ["error"]["code"], "too_large")
        self.assertFalse((self.area / "dialog-rules.md").exists())

    def test_move_recovery(self):
        _, rule = self.setup_rule()
        args = dict(rule_id=rule["rule_id"], status="hypothesis", expected_sha256=rule["sha256"])
        with patch.object(S, "atomic_replace", side_effect=OSError("сбой второй записи")):
            self.assertEqual(self.write("rule_set_status", **args)["outcome"], "unknown")
        source = self.area / rule["path"]
        original = source.read_bytes()
        source.write_bytes(original + b"later")
        res = run_op(D.dialog_memory_list, self.ctx)
        self.assertEqual(res["error"]["code"], "version_conflict")
        self.assertEqual(source.read_bytes(), original + b"later")
        source.write_bytes(original)
        self.assertEqual(run_op(D.dialog_memory_list, self.ctx)["outcome"], "completed")
        self.assertEqual(source.read_bytes(), "# Правила диалога\n".encode())
        moved = (self.area / "dialog-rules-inactive.md").read_bytes().decode()
        self.assertEqual(moved.count("### R-001 · do · hypothesis"), 1)

    def test_mcp_old_and_new_arguments(self):
        async def run():
            async with Client(build_server(self.ctx)) as client:
                async def write(**args):
                    reply = await client.call_tool("dialog_memory_write", args)
                    return reply.structured_content["data"]
                path = "episodes/E-2001-01-01-01.md"
                a = await write(path=path, action="create", content="x")
                b = await write(path=path, action="append", content="y", expected_sha256=a["sha256"])
                c = await write(path=path, action="str_replace", old_str="xy", new_str="Z",
                                expected_sha256=b["sha256"])
                self.assertEqual(c["previous_sha256"], b["sha256"])
                self.assertEqual(set(c), {"bytes", "previous_sha256", "sha256", "path"})
                self.assertEqual((self.area / path).read_bytes(), b"Z")
                ep = await write(action="episode_create", **self.ep)
                self.assertEqual(await write(action="episode_create", **self.ep), ep)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
