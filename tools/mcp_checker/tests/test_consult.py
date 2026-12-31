"""Тесты консультации с Codex (codex_consult).

Подставной codex (процесс Python) читает wiki настоящим WikiReader и пишет поток --json;
настоящий CLI и модель не вызываются. Проверяются: аргументы и отказы, материалы кода
(файл, папка целиком, белый список), сверка выдержек, журнал, продолжение разговора,
номер квитанции, замок папки настроек Codex, список проверок задачи.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_checker as T
from test_wiki_ro import PAGE, TOOLS, make_root
from wikicore.areas.checks import checkops as K, consult as C, secondopinion as S
from wikicore.external import modelcodex as MC
from wikicore.external import wikiro as W
from wikicore.base.config import CodexSettings, ModelService, Provider
from wikicore.base.errors import run_op
from wikicore.formats.journal import parse_journal

FAKE = r'''
import json, sys
sys.path.insert(0, %(tools)r)
from wikicore.areas.wiki.wikireader import WikiReader
SCEN = json.loads(%(scen)r)
args = sys.argv[1:]
stdin = sys.stdin.buffer.read().decode("utf-8")
with open(%(rec)r, "w", encoding="utf-8") as f:
    json.dump({"argv": args, "stdin": stdin}, f, ensure_ascii=False)
ov = {}
for i, a in enumerate(args):
    if a == "-c" and "=" in args[i + 1]:
        k, v = args[i + 1].split("=", 1)
        ov[k] = v
out = sys.stdout.buffer
def emit(e):
    out.write((json.dumps(e, ensure_ascii=False) + "\n").encode("utf-8")); out.flush()
emit({"type": "thread.started", "thread_id": "t-consult"})
emit({"type": "turn.started"})
events = []
if "mcp_servers.wiki_ro.args" in ov:
    import os, tomllib
    os.environ.update(tomllib.loads("env=" + ov["mcp_servers.wiki_ro.env"])["env"])
    a = json.loads(ov["mcp_servers.wiki_ro.args"])
    opt = {a[i]: a[i + 1] for i in range(len(a) - 1) if a[i].startswith("--")}
    reader = WikiReader(opt["--root"], receipts_path=opt["--receipts"],
                        attempt_id=opt["--attempt"], budget_chars=int(opt["--budget-chars"]),
                        rules_path=opt.get("--rules"))
    for op, kw in SCEN.get("calls", []):
        res = reader.call(op, **kw)
        item = {"type": "mcp_tool_call", "server": "wiki_ro", "tool": op,
                "status": "completed"}
        if SCEN.get("with_id", True):
            item["result"] = {"content": [{"type": "text",
                                           "text": json.dumps(res, ensure_ascii=False)}]}
        events.append({"type": "item.completed", "item": item})
if SCEN.get("reverse"):
    events.reverse()
for e in events:
    emit(e)
emit({"type": "item.completed", "item": {"type": "agent_message", "text": SCEN["answer"]}})
emit({"type": "turn.completed"})
'''


def answer(text="Ответ.", claims=(), open_questions=(), limitations=()):
    return json.dumps({"answer": text, "claims": [
        {"statement": s, "basis": b, "material": m, "excerpt": e} for s, b, m, e in claims],
        "open_questions": list(open_questions), "limitations": list(limitations)},
        ensure_ascii=False)


class ConsultTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(MC, "verified_cli", return_value=True))
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-consult-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = make_root(self.base)
        self.home = self.base / "codex_home"
        self.home.mkdir()
        (self.home / "auth.json").write_text("{}", encoding="utf-8")
        self.rec = self.base / "argv.json"
        self.tid = "T-20261120-001"
        self.td = self.root / "workspace/tasks" / self.tid
        self.td.mkdir()
        (self.td / "task_card.md").write_text("# Задача\n\n## Цель\nПроба\n\n## Уровень\nL1\n",
                                              encoding="utf-8", newline="")
        (self.td / "note.md").write_text("Клиентом считаем любого посетителя.\n",
                                         encoding="utf-8", newline="")
        self.agent = self.base / "agent"
        self.enterContext(patch.dict(os.environ, AGENT_ROOT=str(self.agent)))
        code = self.agent / "tools/pkg"
        (code / "sub").mkdir(parents=True)
        (code / "a.py").write_text("def check():\n    return 'сверка выдержки'\n",
                                   encoding="utf-8", newline="")
        (code / "b.md").write_text("# Описание\n\nСоседний файл папки.\n", encoding="utf-8",
                                   newline="")
        (code / "sub" / "c.yaml").write_text("key: value\n", encoding="utf-8", newline="")
        (code / "secret.bin").write_bytes(b"\x00\x01")
        (code / "__pycache__").mkdir()
        (code / "__pycache__" / "a.cpython.pyc").write_bytes(b"x")
        venv = self.agent / "tools/.venv-test"
        venv.mkdir()
        (venv / "cfg.txt").write_text("venv", encoding="utf-8")
        (self.agent / "AGENTS.md").write_text("# Инструкции\n", encoding="utf-8")
        (self.root / ".mcp.json").write_text("{}", encoding="utf-8")

    def ctx(self, enabled=True, provider="codex"):
        cs = CodexSettings(model="gpt-test", reasoning_effort="high", codex_home=str(self.home),
                           context_window_tokens=272000, effective_context_window_percent=95,
                           materials_limit_tokens=200000)
        svc = ModelService(provider=Provider(provider, "codex_cli", "", "", codex=cs),
                           model=cs.model, generation={"max_tokens": 32000},
                           context_tokens=cs.effective_window_tokens,
                           response_reserve_tokens=32000, timeout_seconds=60,
                           extra={"consult_enabled": True} if enabled else {})
        return K.CheckerCtx(self.root, T.RULES, model=svc)

    def run_c(self, scen, materials=None, follow_up_of=None, statement="Спроси у Codex",
              ctx=None, question="Как устроена сверка выдержек?"):
        script = self.base / "fake_codex.py"
        script.write_text(FAKE % {"tools": str(TOOLS),
                                  "scen": json.dumps(scen, ensure_ascii=False),
                                  "rec": str(self.rec)}, encoding="utf-8")
        ctx = ctx or self.ctx()
        with patch.object(MC, "find_codex", return_value=[sys.executable, "-B", str(script)]), \
                patch.object(MC, "bundled_model_record",
                             return_value={"slug": "gpt-test", "tool_mode": "code_mode_only"}):
            r = run_op(C.codex_consult, ctx, self.tid, question, materials, statement,
                       follow_up_of)
        return r, ctx

    def journal(self, ctx):
        return parse_journal(ctx.journal_path)

    # ------------------------------------------------------------ аргументы и отказы
    def test_fallback_final_estimate(self):
        with patch.object(S, "wiki_budget_chars", return_value=0), \
                patch.object(MC, "chat", wraps=MC.chat) as call:
            result, ctx = self.run_c({"answer": answer()})
        self.assertEqual(result["data"]["status"], "received")
        profile = call.call_args.kwargs["profile"]
        self.assertTrue(profile.direct_tools)
        self.assertIsNone(profile.wiki_ro)
        messages = call.call_args.args[1]
        self.assertEqual(messages[0]["content"], C.SYSTEM)
        rec = next(x for x in self.journal(ctx).records if x.get("event") == "model_send")
        self.assertEqual(rec["context_estimate"], MC.estimate(ctx.model, messages, profile))

    def test_owner_statement_required(self):
        r, _ = self.run_c({"answer": answer()}, statement=" ")
        self.assertEqual(r["error"]["code"], "confirmation_required")
        self.assertFalse(self.rec.exists())

    def test_disabled_and_non_codex(self):
        r, _ = self.run_c({"answer": answer()}, ctx=self.ctx(enabled=False))
        self.assertEqual(r["error"]["code"], "dependency_unavailable")
        self.assertFalse(self.rec.exists())

    def test_version_conflict_no_call(self):
        r, ctx = self.run_c({"answer": answer()}, materials=[
            {"kind": "task_file", "ref": "note.md", "expected_sha256": "0" * 64}])
        self.assertEqual(r["error"]["code"], "version_conflict")
        self.assertFalse(self.rec.exists())
        self.assertEqual(self.journal(ctx).records, [])

    def test_code_and_skill(self):
        skill = self.agent / ".claude/skills/query/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("test-skill-content", encoding="utf-8")
        r, _ = self.run_c({"answer": answer()}, materials=[
            {"kind": "code", "ref": "tools/pkg/a.py"},
            {"kind": "code", "ref": ".claude/skills/query/SKILL.md"}])
        self.assertEqual(r["outcome"], "completed", r)
        sent = json.loads(self.rec.read_text(encoding="utf-8"))["stdin"]
        self.assertIn("test-skill-content", sent)
        self.assertIn("def check()", sent)

    def test_code_whitelist(self):
        for ref in ("raw/a/spec.md", ".mcp.json", "tools/.venv-test/cfg.txt",
                    "tools/.venv-test", "workspace/tasks", "wiki",
                    "tools/pkg/secret.bin", "../outside", "workspace/verdicts"):
            with self.subTest(ref=ref):
                r, _ = self.run_c({"answer": answer()},
                                  materials=[{"kind": "code", "ref": ref}])
                self.assertIn(r["error"]["code"], ("path_forbidden", "invalid_argument",
                                                   "not_found"), r)
        self.assertFalse(self.rec.exists())

    def test_code_kind_only_for_consult(self):
        r = run_op(S.second_opinion, self.ctx(), self.tid, "Вопрос",
                   [{"kind": "code", "ref": "AGENTS.md", "expected_sha256": "0" * 64}],
                   "Слово владельца")
        self.assertEqual(r["error"]["code"], "invalid_argument")

    # ------------------------------------------------------------ пакет и ответ
    def test_folder_package_claims_and_journal(self):
        excerpt_code = "return 'сверка выдержки'"
        scen = {"calls": [["wiki_page_read", {"page": "DEF-0001-klient"}],
                          ["wiki_page_read", {"page": "DEF-0001-klient"}]],
                "reverse": True,
                "answer": answer("## Ответ\n\nСверка в функции check.", claims=[
                    ("код возвращает строку", "материал", "K1", excerpt_code),
                    ("определение клиента", "wiki", "wiki/DEF-0001-klient.md",
                     "Клиент — тот, кто платит."),
                    ("выдуманная цитата", "материал", "K1", "такого текста нет"),
                    ("общее знание", "знания модели", "", ""),
                    ("записка", "материал", "C1", "")],
                    open_questions=["Нужен файл checkops.py"])}
        r, ctx = self.run_c(scen, materials=[
            {"kind": "code", "ref": "tools/pkg"},
            {"kind": "task_file", "ref": "note.md",
             "expected_sha256": T.sha256_file(self.td / "note.md")}])
        self.assertEqual(r["outcome"], "completed", r)
        d = r["data"]
        self.assertEqual(d["status"], "received")
        self.assertTrue(d["answer"].startswith("## Ответ"))
        checks = [c["excerpt_check"] for c in d["claims"]]
        self.assertEqual(checks, ["found", "found_in_read", "not_found", "not_given",
                                  "not_given"])
        self.assertEqual(d["claims"][4]["note"], "основание названо, выдержки нет")
        self.assertEqual(d["open_questions"], ["Нужен файл checkops.py"])
        # Папка ушла целиком: соседние файлы и подпапка, без .pyc и двоичного файла.
        sent = json.loads(self.rec.read_text(encoding="utf-8"))
        self.assertIn("=== tools/pkg/b.md ===", sent["stdin"])
        self.assertIn("=== tools/pkg/sub/c.yaml ===", sent["stdin"])
        self.assertNotIn("secret.bin", sent["stdin"])
        self.assertNotIn("cpython", sent["stdin"])
        self.assertIn("mcp_servers.wiki_ro.supports_parallel_tool_calls=false", sent["argv"])
        code_mat = next(m for m in d["materials"] if m["kind"] == "code")
        self.assertEqual(sorted(f["path"] for f in code_mat["files"]),
                         ["tools/pkg/a.py", "tools/pkg/b.md",
                          "tools/pkg/sub/c.yaml"])
        # Номер квитанции: события в обратном порядке сопоставлены по receipt_id.
        st = self.journal(ctx)
        reads = next(x for x in st.records if x.get("event") == "wiki_reads")
        self.assertEqual([x["matched_by"] for x in reads["receipts"]],
                         ["receipt_id", "receipt_id"])
        self.assertTrue(all(x["delivered"] for x in reads["receipts"]))
        self.assertNotIn('"fragment"', json.dumps(reads, ensure_ascii=False))
        self.assertNotIn("Возвраты не учитываются", json.dumps(reads, ensure_ascii=False))
        rec = next(x for x in st.records if x.get("type") == "consult")
        self.assertEqual(rec["answer"], d["answer"])
        self.assertEqual(rec["claims_count"]["claims"], 5)
        send = next(x for x in st.records if x.get("event") == "model_send")
        self.assertEqual(send["scope"], "consult")
        self.assertEqual(send["owner_statement"], "Спроси у Codex")
        # review_read и список проверок задачи
        rr = run_op(K.review_read, ctx, d["review_id"])
        self.assertEqual(rr["data"]["answer"], d["answer"])
        self.assertTrue(rr["data"]["materials_current"])
        from fastmcp import Client

        async def read_consult():
            async with Client(T.CS.build_server(ctx)) as client:
                args = {"review_id": d["review_id"], "diagnostics": ["wiki_reads"]}
                response = (await client.call_tool("review_read", args)).structured_content["data"]
                self.assertEqual(response["answer"], d["answer"])
                self.assertEqual(response["claims"], d["claims"])
                self.assertEqual(response["open_questions"], d["open_questions"])
                self.assertEqual(response["wiki_reads"], rr["data"]["wiki_reads"])
                self.assertNotIn("model_diagnostics", response)
                bad = await client.call_tool("review_read", {**args, "finding_id": "O1"})
                self.assertEqual(T.code(bad.structured_content), "invalid_argument")

        with patch.object(MC, "find_codex", side_effect=AssertionError("unexpected provider")) as cli:
            asyncio.run(read_consult())
            cli.assert_not_called()
        items = K.task_reviews(self.root, st, self.tid)
        self.assertEqual(items[0]["kind"], "consult")
        self.assertEqual(items[0]["status"], "received")
        self.assertTrue(items[0]["materials_current"])
        rs = run_op(K.review_status, ctx, d["review_id"])
        self.assertEqual(rs["data"]["status"], "received")

    def test_code_change_marks_material_not_current(self):
        r, ctx = self.run_c({"answer": answer()},
                            materials=[{"kind": "code", "ref": "tools/pkg/a.py"}])
        self.assertEqual(r["data"]["status"], "received")
        (self.agent / "tools/pkg/a.py").write_text("x = 1\n", encoding="utf-8")
        items = K.task_reviews(self.root, self.journal(ctx), self.tid)
        self.assertFalse(items[0]["materials_current"])

    def test_schema_failure_incomplete(self):
        r, ctx = self.run_c({"answer": json.dumps({"answer": "", "claims": [],
                                                   "open_questions": [], "limitations": []})})
        self.assertEqual(r["data"]["status"], "incomplete")
        self.assertIsNone(r["data"]["answer"])

    def test_follow_up_history(self):
        r1, ctx = self.run_c({"answer": answer("Первый ответ про сверку.")})
        rid1 = r1["data"]["review_id"]
        r2, _ = self.run_c({"answer": answer("Второй ответ.", claims=[
            ("ранее сказано", "материал", "H1", "Первый ответ про сверку.")])},
            follow_up_of=rid1, ctx=ctx, question="А если страница изменилась?")
        self.assertEqual(r2["data"]["status"], "received", r2)
        self.assertEqual(r2["data"]["claims"][0]["excerpt_check"], "found")
        sent = json.loads(self.rec.read_text(encoding="utf-8"))
        self.assertIn("Первый ответ про сверку.", sent["stdin"])
        r3, _ = self.run_c({"answer": answer("Третий.")}, follow_up_of=r2["data"]["review_id"],
                           ctx=ctx)
        st = self.journal(ctx)
        send3 = [x for x in st.records if x.get("event") == "model_send"][-1]
        self.assertEqual([h["review_id"] for h in send3["history"]],
                         [rid1, r2["data"]["review_id"]])
        bad, _ = self.run_c({"answer": answer()}, follow_up_of="RV-20991231-001", ctx=ctx)
        self.assertEqual(bad["error"]["code"], "not_found")

    def test_order_fallback_without_receipt_id(self):
        r, ctx = self.run_c({"calls": [["wiki_page_read", {"page": "DEF-0001-klient"}]],
                             "with_id": False, "answer": answer()})
        reads = next(x for x in self.journal(ctx).records if x.get("event") == "wiki_reads")
        self.assertEqual(reads["receipts"][0]["matched_by"], "order")

    # ------------------------------------------------------------ замок папки Codex
    def test_home_lock_busy_not_sent(self):
        held = MC.acquire_home_lock(self.home)
        self.assertIsNotNone(held)
        try:
            self.assertIsNone(MC.acquire_home_lock(self.home))
            r, ctx = self.run_c({"answer": answer()})
        finally:
            held.close()
        self.assertEqual(r["data"]["status"], "not_sent")
        self.assertIn("занят", " ".join(r["data"]["limitations"]))
        self.assertFalse(self.rec.exists())
        again = MC.acquire_home_lock(self.home)
        self.assertIsNotNone(again)
        again.close()


class ReceiptMatchTests(unittest.TestCase):
    def test_duplicate_ids_not_trusted(self):
        rs = [{"seq": 1, "receipt_id": "R1-a", "op": "wiki_page_read"}]
        calls = [{"server": "wiki_ro", "tool": "wiki_page_read", "status": "completed",
                  "receipt_id": "R1-a"},
                 {"server": "wiki_ro", "tool": "wiki_page_read", "status": "failed",
                  "receipt_id": "R1-a"}]
        W.match_delivery(rs, calls)
        self.assertIsNone(rs[0]["delivered"])

    def test_result_receipt_id_sources(self):
        self.assertEqual(MC.result_receipt_id({"result": {"structured_content":
                                                           {"receipt_id": "R1-x"}}}), "R1-x")
        self.assertEqual(MC.result_receipt_id({"result": {"content": [
            {"type": "text", "text": "{\"receipt_id\": \"R2-y\"}"}]}}), "R2-y")
        self.assertIsNone(MC.result_receipt_id({"result": {"content": [
            {"type": "text", "text": "receipt_id: R3"}]}}))


if __name__ == "__main__":
    unittest.main()
