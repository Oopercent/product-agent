"""Статусы на изолированных карточках обеих схем."""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from testsupport.paths import vault_rules
from wikicore.areas.tasks import (
    taskarchive as A, taskstatus as S, results, taskcard, taskfiles, taskstate,
)
from wikicore.base.errors import run_op
from wikicore.areas.wiki.project_base import Ctx
from wikicore.formats.taskmodel import CARD_NAME, SEC_STATUS, Card


class StatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = Ctx(Path(tmp.name), vault_rules())

    def ok(self, fn, *args, **kwargs):
        r = run_op(fn, self.ctx, *args, **kwargs)
        self.assertEqual(r["outcome"], "completed", r)
        return r["data"]

    def old(self, n, schema=1, level="L2"):
        tid = f"T-20261229-{n:03}"
        p = self.ctx.vault.tasks / tid / CARD_NAME
        p.parent.mkdir(parents=True)
        text = f"# Тест {n}\n\n## Уровень\n{level}\n\n## {A.STATE}\nСтарт\n"
        if schema == 2:
            text = A.initialize(Card(text)).text
        else:
            text += f"\n## {A.DECISIONS}\nПервое решение\n"
        p.write_bytes(text.encode())
        self.tid, self.p = tid, p
        return tid

    def card(self):
        return Card(self.p.read_bytes().decode())

    def change(self, *args):
        return self.ok(taskcard.task_set_status, self.tid, self.card().sha256, *args)

    def reject(self, *args):
        before = self.p.read_bytes()
        r = run_op(taskcard.task_set_status, self.ctx, self.tid, self.card().sha256, *args)
        self.assertEqual(r["outcome"], "not_applied", r)
        self.assertEqual(before, self.p.read_bytes())
        return r["error"]["message"]

    def test_transfer(self):
        from wikicore.base.fsutil import sha256_file
        self.old(1, level="L1")
        self.change(S.ACTIVE, {"next_step": "Сверить"})
        spec = self.p.with_name("spec.md")
        spec.write_bytes(b"ready")
        self.ctx.wiki.mkdir()
        page = self.ctx.wiki / "DEF-0001-term.md"
        page.write_bytes(b"# Term")
        args = (S.READY, {"deliverable": "Текст"}, None,
                dict(path=spec.name, sha256=sha256_file(spec)), None,
                [dict(page=page.name, sha256=sha256_file(page))])
        page.write_bytes(b"changed")
        self.reject(*args)
        page.write_bytes(b"# Term")
        self.change(*args)
        self.reject(S.ACTIVE, {"next_step": "После передачи"})
        self.change(S.DONE, {"outcome": "Передано"})

    def test_versions(self):
        for schema in (1, 2):
            tid = self.old(schema, schema)
            self.assertIsNone(self.ok(taskstate.task_status, tid)["status"])
            self.ok(taskcard.task_update, tid, self.card().sha256,
                    [{"section": A.STATE, "content": "Шаг"}])
            if schema == 2:
                self.ok(taskcard.task_decision_add, tid, self.card().sha256, "Выбор", "Да", "Причина")
                archive = self.ok(taskcard.task_archive_read, tid, ["Р1"], 1)
            self.ok(taskcard.task_confirm, tid, "План", self.card().plan_sha256, "Да")
            result = self.p.with_name("result.md")
            result.write_bytes(b"ready")
            data = self.ok(results.result_update, tid, self.card().sha256, result.name, [], [])
            self.reject(S.DONE, {"outcome": "Готово"})
            self.ok(results.result_accept, tid, data["content_sha256"], "Всё", "Принимаю")
            before = self.card()
            result.write_bytes(b"edited")
            self.reject(S.DONE, {"outcome": "Готово"})
            result.write_bytes(b"ready")
            self.change(S.DONE, {"outcome": "Готово"})
            self.change(S.DONE, {"outcome": "Готов документ"})
            self.reject(S.ACTIVE, {"next_step": "Правка"})
            self.reject(S.CANCELLED, {"reason": "Ошибка"})
            self.change(S.ACTIVE, {"next_step": "Правка"}, "Продолжай")
            after = self.card()
            self.assertEqual(before.plan_text(), after.plan_text())
            self.assertEqual(before.working_text(), after.working_text())
            self.assertEqual(before.confirmations, after.confirmations)
            self.assertEqual(before.result, after.result)
            if schema == 2:
                current = self.ok(taskcard.task_archive_read, tid, ["Р1"], 1)
                for key in ("decisions", "journal"):
                    self.assertEqual(archive[key], current[key])
            for opts in ({}, {"mode": "resume"}, {"sections": [A.STATE]}):
                self.assertEqual(self.ok(taskstate.task_read, tid, **opts)["status"], S.ACTIVE)
            status = self.ok(taskstate.task_status, tid)
            self.assertEqual(len(status["status_history"]), 3)
            self.assertEqual(status["status_history"][-1]["owner_statement"], "Продолжай")
            self.assertTrue(all(c["current"] for c in status["confirmations"]))

    def test_validation(self):
        self.old(1, level="")
        for status, fields in [(S.ACTIVE, {}), (S.WAITING, {"waiting_for": "Я"}),
                               (S.DONE, {"outcome": "Итог"}), (S.CANCELLED, {"reason": "Нет"}),
                               (S.LATER, {"return_event": "Весна"})]:
            self.reject(status, fields)
        for fields in ({}, {"return_date": "2026-02-29"}, {"return_date": "20261229"},
                       {"return_event": "текст\n"}, {"return_event": "X", "reason": "Y"}):
            self.reject(S.LATER, fields, "Да")
        self.change(S.LATER, {"return_event": "Весна"}, "Весной")
        self.reject(S.LATER, {"return_date": "2027-03-01"})
        self.change(S.CANCELLED, {"reason": "Закрыта"}, "Закрой")
        self.change(S.CANCELLED, {"reason": "Передумали"})
        self.reject(S.DONE, {"outcome": "Итог"})
        with patch.object(S, "local_date", return_value="2027-01-01"):
            self.change(S.ACTIVE, {"next_step": "План"}, "Верни")
        with patch.object(S, "local_date", return_value="2027-01-02"):
            self.assertEqual(self.change(S.ACTIVE, {"next_step": "Текст"})["status_since"],
                             "2027-01-01")

    def test_create_protection_and_race(self):
        r = run_op(taskcard.task_create, self.ctx, "Тест", "")
        self.assertIn("next_step", r["error"]["message"])
        self.assertEqual(run_op(taskcard.task_create, self.ctx, "Тест", "## " + SEC_STATUS, "X")
                         ["outcome"], "not_applied")
        task = self.ok(taskcard.task_create, "Тест", "## Уровень\nL1", "План")
        tid, sha = task["task_id"], task["card_sha256"]
        self.assertEqual(task["status"], S.ACTIVE)
        r = run_op(taskcard.task_update, self.ctx, tid, sha, [{"section": SEC_STATUS, "content": None}])
        self.assertEqual(r["outcome"], "not_applied")
        with ThreadPoolExecutor(2) as pool:
            writes = list(pool.map(lambda x: run_op(taskcard.task_set_status, self.ctx, tid, sha,
                                                    S.DONE, {"outcome": x}), ["А", "Б"]))
        self.assertCountEqual([w.get("error", {}).get("code") for w in writes],
                              [None, "version_conflict"])

    def test_failed_replace_and_file_protection(self):
        self.old(1)
        with patch("wikicore.base.fsutil.os.replace", side_effect=OSError("test")):
            self.reject(S.ACTIVE, {"next_step": "План"})
        before = self.p.read_bytes()
        for fn, args in [(taskfiles.task_file_create, ("X",)),
                         (taskfiles.task_file_replace, (self.card().sha256, "X")),
                         (taskfiles.task_file_patch, (self.card().sha256,
                                              [{"start_line": 1, "end_line": 2, "new_text": "X"}]))]:
            r = run_op(fn, self.ctx, self.tid, CARD_NAME, *args)
            self.assertEqual(r["outcome"], "not_applied", r)
            self.assertEqual(before, self.p.read_bytes())

    def test_list(self):
        a = self.old(1)
        self.change(S.WAITING, {"waiting_for": "Автор", "waiting_on": "Текст"})
        b = self.old(2, 2)
        self.change(S.LATER, {"return_date": "2000-01-01"}, "Да")
        c = self.old(3)
        broken = self.old(4)
        self.p.write_bytes(b"\xff")
        data = self.ok(taskcard.task_list)
        self.assertEqual([r["task_id"] for r in data["tasks"]], [b, a])
        self.assertEqual(data["unreadable"][0]["task_id"], broken)
        self.assertEqual(data["without_status_count"], 1)
        self.assertEqual(sum(data["counts"].values()), 2)
        self.assertEqual(self.ok(taskcard.task_list, without_status=True)["tasks"][0]["task_id"], c)
        rows = self.ok(taskcard.task_list, [S.LATER, S.WAITING], title="2 тЕсТ", due_only=True)["tasks"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["due"])
        with patch.object(S, "READ_LIMIT_CHARS", 1):
            offset, ids = 0, []
            while offset is not None:
                page = self.ok(taskcard.task_list, all_statuses=True, offset=offset)
                ids.extend(r["task_id"] for r in page["tasks"] + page["unreadable"])
                offset = page["next_offset"]
            self.assertEqual(ids, [b, a, c, broken])


if __name__ == "__main__":
    unittest.main()
