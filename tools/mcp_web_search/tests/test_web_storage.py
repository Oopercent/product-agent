"""Сохранение веб-оснований, конкуренция с публикацией и прежним сервером."""
from __future__ import annotations

import ast
from datetime import datetime
import multiprocessing
from multiprocessing.synchronize import Event
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import httpx

from wikicore.base import fsutil
from wikicore.areas.web import split, web_page, web_record_store, web_search as search
from wikicore.base.errors import OpError

TASK = "T-260101-001"
ANSWER = "Содержимое платного ответа"
RESPONSE = {"choices": [{"message": {"content": ANSWER}}]}
URL = "https://example.invalid/"
TOOLS = Path(__file__).resolve().parents[2]


def hold_ledger(root: Path, rid: str, ready: Event, release: Event) -> None:
    def wait() -> None:
        ready.set()
        if not release.wait(30):
            raise TimeoutError("Не получен сигнал освобождения журнала")

    if rid:
        transfer = split.transfer

        def delayed(*args: object) -> None:
            # Публикация уже прочитала личный журнал, но ещё не заменила его.
            wait()
            transfer(*args)

        with patch.object(split, "transfer", delayed):
            split.promote(root, {rid})
        return

    ledger = root / "workspace/web_search_personal/_ledger.jsonl"
    # Сеанс прежней версии не знает о fsutil и берёт блокировку напрямую.
    with open(ledger.with_name("_ledger.jsonl.product-agent.lock"), "a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        wait()
        with open(ledger, "ab") as stream:
            stream.write(b'{"status":"failed","error":"previous"}\n')


class Storage(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        card = self.root / "workspace/tasks" / TASK / "task_card.md"
        card.parent.mkdir(parents=True)
        card.touch()
        self.store = web_record_store.RecordStore(self.root)
        self.settings = search.WebSettings(URL, "model", "TEST_WEB_TOKEN", {}, 5, [])
        self.post = Mock(return_value=httpx.Response(200, json=RESPONSE))

    def search(self) -> dict:
        with patch.dict(os.environ, TEST_WEB_TOKEN="test-search-token"):
            return search.search_and_record(TASK, "поиск", store=self.store,
                                            settings=self.settings, post=self.post)

    def page(self) -> dict:
        fetched = dict(body=b"source", final_url=URL, redirects=[], http_status=200,
                       kind="html", content_type="text/html")
        extracted = dict(text="text", markdown="**text**", extractor={})
        return web_page.PageStore(self.store).save(
            task_id=TASK, source_ref="WEB-old#1", source_url=URL,
            fetched=fetched, extracted=extracted)

    def assert_no_answer(self, result: dict) -> None:
        self.post.assert_called_once()
        self.assertNotIn("data", result)
        self.assertNotIn(ANSWER, str(result))
        self.assertEqual(result["error"]["code"], "operation_incomplete")
        self.assertIn("платному API", str(result["warnings"]))
        self.assertIn("не повторять", str(result["warnings"]))

    def test_collision(self) -> None:
        now = datetime.now().astimezone()
        rid = f"{now:%Y%m%d-%H%M%S}-123abc"
        for module, name in [(web_record_store, rid), (web_page, "P-" + rid)]:
            day = self.store.web_root
            if module is web_page:
                day /= "pages"
            target = day / f"{now:%Y-%m-%d}" / f"{name}.json"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original")
            with self.subTest(name=name), patch.object(module, "datetime") as clock, \
                    patch.object(module.secrets, "token_hex", return_value="123abc"):
                clock.now.return_value = now
                if module is web_page:
                    with self.assertRaisesRegex(OpError, "уже существует"):
                        self.page()
                else:
                    self.assert_no_answer(self.search())
                self.assertEqual(target.read_bytes(), b"original")
                self.assertEqual(list(target.parent.iterdir()), [target])

    def test_ledger_failure(self) -> None:
        with patch.object(fsutil, "append_line", side_effect=OSError("сбой журнала")):
            self.assert_no_answer(self.search())
            with self.assertRaisesRegex(OpError, "сбой журнала"):
                self.page()
        self.assertFalse(any(p.is_file() and p.suffix != ".lock"
                             for p in self.store.web_root.rglob("*")))

    def test_unexpected_error(self) -> None:
        self.store.save = Mock(side_effect=RuntimeError("детали test-search-token"))
        result = self.search()
        self.assert_no_answer(result)
        self.assertEqual(result["outcome"], "unknown")
        self.assertNotIn("детали", str(result))
        self.assertNotIn("test-search-token", self.store.ledger.read_text("utf-8"))

    def test_receipt_error(self) -> None:
        with patch.object(search, "receipt_text", side_effect=RuntimeError("детали сбоя")):
            result = self.search()
        self.assert_no_answer(result)
        self.assertEqual(result["outcome"], "unknown")
        self.assertNotIn("детали сбоя", str(result))
        self.assertEqual([r["status"] for r in split.rows(self.store.ledger)], ["ok"])

    def test_read_only(self) -> None:
        root = self.root / "empty"
        root.mkdir()
        store = web_record_store.RecordStore(root, read_only=True)
        self.assertTrue(search.record_check(store)["data"]["all_ok"])
        self.assertEqual(search.record_read(store, "WEB-old")["error"]["code"], "not_found")
        self.assertEqual(list(root.iterdir()), [])

    def test_interprocess(self) -> None:
        first = self.store.save({"query": "first"}, RESPONSE)
        ctx = multiprocessing.get_context("spawn")
        for rid in ("", first.record_id):
            with self.subTest(promote=bool(rid)):
                ready, release = ctx.Event(), ctx.Event()
                holder = ctx.Process(target=hold_ledger, args=(self.root, rid, ready, release))
                holder.start()
                try:
                    self.assertTrue(ready.wait(30))
                    # Отпускаем замок только после реальной неудачной попытки захвата.
                    with patch.object(fsutil, "time", wraps=time) as clock:
                        def unlock(delay: float) -> None:
                            release.set()
                            time.sleep(delay)

                        clock.sleep.side_effect = unlock
                        saved = self.store.save({"query": "second" if rid else "new"}, RESPONSE)
                        clock.sleep.assert_called()
                finally:
                    release.set()
                    holder.join(30)
                    if holder.is_alive():
                        holder.kill()
                        holder.join()
                self.assertEqual(holder.exitcode, 0)
                self.assertTrue(self.store.read(saved.record_id)["integrity_ok"])
        personal = split.rows(self.store.ledger)
        self.assertEqual([r.get("query") for r in personal], [None, "new", "second"])
        self.assertEqual(personal[0]["error"], "previous")
        shared = web_record_store.RecordStore(self.root, read_only=True, shared_only=True)
        self.assertEqual([r["record_id"] for r in split.rows(shared.ledger)], [first.record_id])
        self.assertTrue(search.record_check(self.store)["data"]["all_ok"])

    def test_busy_deadline(self) -> None:
        with web_record_store.ledger_lock(self.store.ledger):
            with patch.object(fsutil, "time") as clock:
                clock.monotonic.side_effect = [0, 59, 60]
                result = self.search()
                clock.sleep.assert_called_once()
                self.assertEqual(clock.monotonic.call_count, 3)
        self.assert_no_answer(result)
        self.assertIn("блокировка занята", result["error"]["message"])

    def test_reflected_tokens(self) -> None:
        token = "test-search-token"
        self.post.return_value = httpx.Response(200, json={
            "choices": [{"message": {"content": "ответ " + token}}], "extra": [token]})
        result = self.search()
        self.assertEqual(result["outcome"], "completed")
        self.assertNotIn(token, str(result))
        key = "test-firecrawl-token"
        client = Mock()
        client.post.return_value = httpx.Response(200, json={
            "success": True, "data": {"markdown": key, "rawHtml": key}})
        fetched = web_page.firecrawl_scrape(URL, key, client=client,
                                            resolver=lambda *_: ["8.8.8.8"])
        self.assertNotIn(key, str(fetched))
        for path in self.store.web_root.rglob("*"):
            if path.is_file():
                self.assertNotIn(token.encode(), path.read_bytes())


class Dependencies(unittest.TestCase):
    def test_imports(self) -> None:
        servers = {p.name for p in TOOLS.glob("mcp_*") if p.is_dir()}
        for path in TOOLS.rglob("*.py"):
            rel = path.relative_to(TOOLS)
            if "tests" in rel.parts:
                continue
            tree = ast.parse(path.read_text("utf-8-sig"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Import, ast.ImportFrom)):
                    continue
                names = [name.name for name in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
                parts = {part for name in names for part in name.split(".")}
                where = f"{rel}:{node.lineno}"
                if rel.as_posix() != "wikicore/base/fsutil.py":
                    self.assertFalse(parts & {"msvcrt", "fcntl"}, where)
                if rel.parts[0] == "wikicore":
                    self.assertFalse(parts & servers, where)


if __name__ == "__main__":
    unittest.main()
