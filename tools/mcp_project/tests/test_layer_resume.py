"""Снимок получен на 6283068. В нём первая пачка PDF и намерения без ответов.

Вызовы графики и аудита оборваны в подставном транспорте. Снимок хранит точные
байты (PDF в base64), поэтому тест работает и в неглубокой копии Git.
"""
import base64
from contextlib import chdir
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from wikicore.areas.audit.auditops import Audit
from wikicore.areas.audit.common import Settings, Store
from wikicore.areas.checks.checkerlink import LocalChecker
from wikicore.areas.checks.checkops import CheckerCtx
from wikicore.areas.conversion import conversion, convertops, graphicsrequest
from wikicore.areas.wiki import wikiops
from wikicore.areas.wiki.project_base import Ctx
from wikicore.base.config import ModelService, Provider
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_file

AGENT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(AGENT))
import launch

SOURCE = "raw/note.md"
PDF = "raw/sample.pdf"


class Resume(unittest.TestCase):
    def setUp(self) -> None:
        self.cwd = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="pa-"))).resolve()
        self.root = self.cwd / "base"
        launch.new_base(self.root, AGENT, [])
        snapshot = Path(__file__).with_name("fixtures") / "6283068.json"
        files = json.loads(snapshot.read_text(encoding="utf-8"))
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(content) if name == PDF else content.encode())
        self.rules = self.root / "workspace/config/lint.yaml"
        self.enterContext(chdir(self.cwd))
        # У дочерних программ свой набор библиотек. Путь к ядру добавляет worker_env.
        (self.cwd / "sitecustomize.py").write_text(
            "import sys\nsys.modules['fastmcp'] = None\n", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, PYTHONPATH=str(self.cwd), AGENT_CHECKS="off"))

    def test_ingest(self) -> None:
        ctx = Ctx(self.root, self.rules, checker=LocalChecker(CheckerCtx(self.root, self.rules)))
        log = ctx.log_path.read_bytes()
        source = {"path": SOURCE, "expected_sha256": sha256_file(self.root / SOURCE)}
        resumed = run_op(wikiops.ingest_begin, ctx, [source])
        self.assertEqual(resumed["outcome"], "completed", resumed)
        self.assertTrue(resumed["data"]["resumed"])
        self.assertEqual(resumed["data"]["pages"][0]["page"], "wiki/SUM-0001-note.md")
        self.assertEqual(ctx.log_path.read_bytes(), log)
        done = run_op(wikiops.ingest_finish, ctx, resumed["data"]["ingest_id"])
        self.assertEqual(done["outcome"], "completed", done)
        self.assertTrue(done["data"]["finished"])
        self.assertTrue(ctx.log_state().ok)
        self.assertTrue(ctx.log_path.read_bytes().startswith(log))

    def test_audit_intent(self) -> None:
        provider = Provider("test", "openai_chat_completions", "https://invalid.example",
                            "AUDIT_TEST_KEY")
        service = ModelService(provider, "test-model", {"max_tokens": 1000}, 100000, 1000, 5)
        settings = Settings(self.root, service, short_min=1)
        store = Store(settings, "sample")
        post = Mock(side_effect=AssertionError("повторная отправка"))
        audit = Audit(settings, post=post)
        batch = store.read("batches.json")["batches"][0]
        self.assertEqual(audit.call("next_batch", "sample")["batch"], batch)
        calls = store.records("calls")
        self.assertEqual([x["status"] for x in calls], ["intent"])
        answers = store.records("answers")[0]["answers"]
        with patch.dict(os.environ, AUDIT_TEST_KEY="fixture"):
            reply = audit.result("check_answers", "sample", {"source": SOURCE, "answers": answers})
        self.assertEqual(reply["outcome"], "unknown", reply)
        self.assertEqual(reply["error"]["code"], "outcome_unknown")
        self.assertEqual(store.records("calls"), calls)
        post.assert_not_called()

    def test_graphics_intent(self) -> None:
        post = Mock(side_effect=AssertionError("повторная отправка"))
        attempt = self.root / "attempt"
        intent = (attempt / "intent.json").read_bytes()
        images = [{"id": "x", "text": "Образец", "data": b"png"}]
        reply = graphicsrequest.request_batch(
            attempt, images, "test", options={"base_url": "https://invalid.example"}, post=post)
        self.assertEqual(reply["status"], "unknown")
        self.assertEqual((attempt / "intent.json").read_bytes(), intent)
        self.assertFalse((attempt / "result.json").exists())
        post.assert_not_called()

    @unittest.skipIf(sys.platform == "darwin" and platform.machine() == "x86_64",
                     "На Mac с Intel нет библиотеки чтения PDF")
    def test_pdf_worker(self) -> None:
        digest = sha256_file(self.root / PDF)
        ctx = Ctx(self.root, self.rules, conversion={"python": sys.executable, "batch_size": 1})
        work = conversion.state_dir(self.root, PDF) / digest
        first = {p: p.read_bytes() for p in work.glob("batch-00000.*")}
        self.assertEqual(len(first), 3)
        self.assertEqual(conversion.load_state(self.root, PDF)["status"], "pending")
        result = run_op(convertops.convert, ctx, PDF, digest, mode="off")
        self.assertEqual(result["outcome"], "completed", result)
        self.assertEqual(result["data"]["status"], "completed")
        self.assertEqual(result["data"]["newly_completed_batches"], [1])
        self.assertEqual(first, {p: p.read_bytes() for p in first})
        self.assertTrue((self.root / (PDF + ".md")).is_file())

    def worker(self, script: str, **request: object) -> dict:
        src, dst = self.cwd / "in.json", self.cwd / "out.json"
        src.write_text(json.dumps({"work_dir": str(self.cwd), **request}), encoding="utf-8")
        path = AGENT / "tools/wikicore/areas/conversion" / script
        result = subprocess.run([sys.executable, "-B", path, src, dst], cwd=self.cwd,
                                env=conversion.worker_env(), capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, (result.stderr, result.stdout))
        return json.loads(dst.read_text(encoding="utf-8"))

    def test_epub_worker(self) -> None:
        # Контейнер с отметкой защиты распознаётся даже без Pandoc.
        book = self.cwd / "sample.epub"
        with ZipFile(book, "w") as archive:
            archive.writestr("META-INF/rights.xml", "<rights/>")
        result = self.worker("epub_conversion_worker.py", source=str(book),
                             expected_sha256=sha256_file(book))
        self.assertEqual(result["status"], "unreadable")
        self.assertIn("rights.xml", result["reason"])

    def test_graphics_worker(self) -> None:
        page = self.cwd / "published.md"
        page.write_text("## Страница 1\n\nПервая\n", encoding="utf-8")
        result = self.worker("graphics_assets_worker.py", source=str(self.root / PDF),
                             published=[str(page)], mode="all", page_range=[1, 1])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["selected_images"], 1)
        self.assertTrue(Path(result["assets"][0]["image"]).is_file())


if __name__ == "__main__":
    unittest.main()
