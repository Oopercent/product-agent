"""second_opinion: временная база, подставной API, внешняя сеть запрещена."""
import asyncio
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

import test_checker as T
from wikicore.areas.checks import materials
from wikicore.areas.checks import checkops as K
from wikicore.formats.journal import personal_path
from wikicore.areas.checks import secondopinion as S
from wikicore.areas.tasks import taskstate
from wikicore.base.errors import run_op
from wikicore.formats.journal import parse_journal
from wikicore.formats.taskmodel import Card, SEC_RESULT, content_sha256

STATEMENT = "Запроси второе мнение по плану"


def reply(findings, limitations=None):
    content = json.dumps({"findings": findings, "limitations": limitations or []},
                         ensure_ascii=False)
    return lambda *a, **kw: T.Resp(200, {"choices": [{"finish_reason": "stop",
                                                      "message": {"content": content}}]})


class SecondOpinionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-so-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {T.KEY_ENV: T.KEY})
        env.start()
        self.addCleanup(env.stop)
        original = socket.socket.connect
        def local_only(sock, address):
            if not isinstance(address, tuple) or address[0] not in ("127.0.0.1", "::1"):
                raise AssertionError("external network forbidden")
            return original(sock, address)
        for guard in (patch.object(socket.socket, "connect", local_only),
                      patch("httpx.post", side_effect=AssertionError("HTTP forbidden"))):
            guard.start()
            self.addCleanup(guard.stop)
        T.make_vault(self.root)
        (self.root / "wiki/DEF-0001-klient.md").write_text(
            "---\nstatus: draft\nsources: []\n---\n# Клиент\n\nКлиент — тот, кто платит.\n",
            encoding="utf-8", newline="")
        self.tid = "T-20261120-001"
        self.td = self.root / "workspace/tasks" / self.tid
        self.td.mkdir()
        self.card = self.td / "task_card.md"
        self.card.write_text("# Задача\n\n## Цель\nВыбрать метрику PLAN_FRAGMENT\n\n"
                             "## Уровень\nL1\n\n## Оставшаяся работа, блокеры и следующий шаг\n"
                             "PROGRESS_MARKER\n", encoding="utf-8", newline="")
        (self.td / "draft.md").write_text("Черновой вывод: метрика A лучше B.\n",
                                          encoding="utf-8", newline="")
        self.fake = T.FakeModel()
        self.ctx = K.CheckerCtx(self.root, T.RULES, model=T.model_service(), post=self.fake)

    # ------------------------------------------------------------ помощники
    def plan_sha(self):
        return Card(self.card.read_text(encoding="utf-8")).plan_sha256

    def materials(self):
        return [{"kind": "plan", "ref": self.tid, "expected_sha256": self.plan_sha()},
                {"kind": "task_file", "ref": "draft.md",
                 "expected_sha256": T.sha256_file(self.td / "draft.md")},
                {"kind": "wiki_page", "ref": "DEF-0001-klient",
                 "expected_sha256": T.sha256_file(self.root / "wiki/DEF-0001-klient.md")},
                {"kind": "raw_source", "ref": "raw/a/spec.md",
                 "expected_sha256": T.sha256_file(self.root / "raw/a/spec.md")}]

    def call(self, materials=None, question="Какие варианты и допущения пропущены?",
             statement=STATEMENT, **retry):
        return run_op(S.second_opinion, self.ctx, self.tid, question,
                      self.materials() if materials is None else materials, statement, **retry)

    def add_result(self):
        p = self.td / "result.md"
        p.write_text("# Итог\nМетрика A.\n", encoding="utf-8", newline="")
        files = [{"role": "primary", "relative_name": p.name, "sha256": T.sha256_file(p)}]
        sha = content_sha256(files)
        card = Card(self.card.read_text(encoding="utf-8"))
        self.card.write_text(card.with_server(SEC_RESULT, {
            "files": files, "content_sha256": sha, "basis_references": []}),
            encoding="utf-8", newline="")
        return sha

    # ------------------------------------------------------------ тесты
    def test_skills_folder(self):
        agent = self.root / "agent"
        skill = agent / ".claude/skills/query/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("query-example", encoding="utf-8")
        with patch.dict(os.environ, AGENT_ROOT=str(agent)):
            ref = ".claude/skills"
            item = {"kind": "code", "ref": ref, "expected_sha256": "0" * 64}
            self.assertEqual(self.call([dict(item, ref="tools")])["error"]["code"],
                             "invalid_argument")
            self.assertEqual(self.call([item])["error"]["code"], "version_conflict")
            self.assertFalse(self.fake.calls)
            item["expected_sha256"] = S.resolve(self.root, self.tid, "code", ref)["sha256"]
            self.fake.mode = "empty"
            self.assertEqual(self.call([item])["data"]["status"], "received")
            self.assertIn("query-example", self.fake.calls[-1]["json"]["messages"][-1]["content"])

    def test_package_roles_and_journal(self):
        before = self.card.read_bytes()
        self.ctx.post = None
        self.fake.mode = "empty"
        self.ctx.post = self.fake
        r = self.call()
        self.assertEqual(r["outcome"], "completed", r)
        self.assertEqual(r["data"]["status"], "received")
        self.assertIsNone(r["data"].get("verdict"))
        msgs = self.fake.calls[-1]["json"]["messages"]
        pkg = json.loads(msgs[1]["content"])
        self.assertEqual(pkg["question"], "Какие варианты и допущения пропущены?")
        self.assertEqual([m["kind"] for m in pkg["checked_materials"]], ["plan", "task_file"])
        self.assertEqual([m["kind"] for m in pkg["source_materials"]], ["wiki_page", "raw_source"])
        self.assertEqual([m["id"] for m in pkg["checked_materials"]], ["C1", "C2"])
        plan_text = pkg["checked_materials"][0]["text"]
        self.assertIn("PLAN_FRAGMENT", plan_text)
        self.assertNotIn("PROGRESS_MARKER", plan_text)
        self.assertIn("проверяемый материал", msgs[0]["content"])
        self.assertIn("недостаточно данных", msgs[0]["content"])
        self.assertNotIn("найди хотя бы", msgs[0]["content"].lower())
        self.assertEqual(self.card.read_bytes(), before)
        st = parse_journal(self.ctx.journal_path)
        recs = [x for x in st.records if x.get("review_id") == r["data"]["review_id"]]
        self.assertEqual([x.get("event") or x["type"] for x in recs],
                         ["model_send", "model_outcome", "opinion"])
        send = recs[0]
        self.assertEqual(send["scope"], "second_opinion")
        self.assertEqual(send["owner_statement"], STATEMENT)
        self.assertEqual(send["template_version"], S.TEMPLATE_VERSION)
        self.assertEqual(send["model"], {"model": "test/checker", "provider": "routerai"})
        self.assertEqual({m["kind"]: m["role"] for m in send["materials"]},
                         {"plan": "checked", "task_file": "checked", "wiki_page": "source",
                          "raw_source": "source"})
        raw = personal_path(self.ctx.journal_path).read_text(encoding="utf-8")
        self.assertNotIn("Черновой вывод", raw)  # текст материалов не хранится
        self.assertNotIn(T.KEY, raw)
        # без лимита: повторные вызовы проходят
        for _ in range(4):
            self.assertEqual(self.call()["outcome"], "completed")

    def test_findings_excerpt_check_and_marks(self):
        self.ctx.post = reply([
            {"type": "пробел", "summary": "Не рассмотрена метрика C", "material": "C2",
             "excerpt": "Черновой  вывод: метрика A лучше B.", "would_change": "выбор C"},
            {"type": "ошибка", "summary": "Выдумана цитата", "material": "S1",
             "excerpt": "клиент никогда не платит", "would_change": None},
            {"type": "недостаточно данных", "summary": "Нет данных о периоде",
             "material": "C1", "excerpt": ""}])
        r = self.call()
        self.assertEqual(r["outcome"], "completed", r)
        f = r["data"]["findings"]
        self.assertEqual([x["finding_id"] for x in f], ["O1", "O2", "O3"])
        self.assertEqual([x["excerpt_check"] for x in f], ["found", "not_found", "not_given"])
        self.assertEqual(f[1]["excerpt_note"], "выдержка не найдена")
        self.assertEqual(f[0]["location"]["kind"], "task_file")
        self.assertEqual(r["data"]["findings_count"]["excerpt_not_found"], 1)
        self.assertTrue(any("выдержка не найдена" in w for w in r["warnings"]))
        rid = r["data"]["review_id"]
        self.assertEqual(T.code(run_op(K.review_mark, self.ctx, rid, "O1", "верно", "")),
                         "confirmation_required")
        m = run_op(K.review_mark, self.ctx, rid, "O1", "верно", "Да, замечание верно")
        self.assertEqual(m["outcome"], "completed", m)
        run_op(K.review_mark, self.ctx, rid, "O2", "ложно", "Ложное")
        rr = run_op(K.review_read, self.ctx, rid)
        self.assertEqual(rr["data"]["kind"], "second_opinion")
        self.assertEqual(rr["data"]["question"], "Какие варианты и допущения пропущены?")
        self.assertEqual(rr["data"]["owner_statement"], STATEMENT)
        self.assertEqual(rr["data"]["findings"][0]["owner_mark"]["mark"], "correct")
        self.assertTrue(rr["data"]["materials_current"])
        from fastmcp import Client

        async def read_finding():
            async with Client(T.CS.build_server(self.ctx)) as client:
                selected = await client.call_tool("review_read", {
                    "review_id": rid, "finding_id": "O2", "diagnostics": [],
                })
                d = selected.structured_content["data"]
                self.assertEqual(d["findings"], [rr["data"]["findings"][1]])
                self.assertEqual(d["findings"][0]["owner_mark"]["mark"], "false")
                self.assertEqual(d["findings"][0]["excerpt_check"], "not_found")
                self.assertEqual(d["findings_count"]["total"], 3)
                self.assertEqual(d["status"], "received")
                self.assertIsNone(d["verdict"])
                self.assertNotIn("model_diagnostics", d)
                self.assertNotIn("wiki_reads", d)

        asyncio.run(read_finding())
        # изменение материала видно при чтении, запись в журнале не меняется
        (self.td / "draft.md").write_text("Новый вывод\n", encoding="utf-8", newline="")
        rr = run_op(K.review_read, self.ctx, rid)
        cur = {m["kind"]: m["current"] for m in rr["data"]["materials"]}
        self.assertFalse(cur["task_file"])
        self.assertTrue(cur["plan"])
        self.assertFalse(rr["data"]["materials_current"])
        rs = run_op(K.review_status, self.ctx, rid)
        self.assertEqual(rs["data"]["status"], "received")
        self.assertEqual({m["kind"]: m["current"] for m in rs["data"]["materials"]}, cur)

    def test_version_conflict_no_model_call(self):
        mats = self.materials()
        mats[2]["expected_sha256"] = "0" * 64
        r = self.call(mats)
        self.assertEqual(T.code(r), "version_conflict", r)
        self.assertEqual(r["error"]["object"]["materials"][0]["kind"], "wiki_page")
        self.assertFalse(self.fake.calls)
        self.assertFalse(personal_path(self.ctx.journal_path).exists() and
                         parse_journal(self.ctx.journal_path).records)
        # план изменился — тоже конфликт
        old = self.materials()
        self.card.write_text(self.card.read_text(encoding="utf-8").replace("PLAN_FRAGMENT", "X"),
                             encoding="utf-8", newline="")
        self.assertEqual(T.code(self.call(old)), "version_conflict")
        self.assertFalse(self.fake.calls)

    def test_result_material(self):
        sha = self.add_result()
        r = self.call([{"kind": "result", "ref": self.tid, "expected_sha256": sha}])
        self.assertEqual(r["outcome"], "completed", r)
        pkg = json.loads(self.fake.calls[-1]["json"]["messages"][1]["content"])
        self.assertIn("Метрика A.", pkg["checked_materials"][0]["text"])
        (self.td / "result.md").write_text("изменено\n", encoding="utf-8", newline="")
        n = len(self.fake.calls)
        self.assertEqual(T.code(self.call([{"kind": "result", "ref": self.tid,
                                             "expected_sha256": sha}])), "version_conflict")
        self.assertEqual(len(self.fake.calls), n)

    def test_argument_guards(self):
        good = self.materials()
        cases = [
            (dict(statement=""), "confirmation_required"),
            (dict(question=" "), "invalid_argument"),
            (dict(materials=[]), "invalid_argument"),
            (dict(materials=[{"kind": "plan", "ref": self.tid}]), "invalid_argument"),
            (dict(materials=[{"kind": "text", "ref": "x", "expected_sha256": "0" * 64}]),
             "invalid_argument"),
            (dict(materials=[good[0], good[0]]), "invalid_argument"),
            (dict(materials=[{"kind": "task_file", "ref": "../../config/x.md",
                              "expected_sha256": "0" * 64}]), "path_forbidden"),
            (dict(materials=[{"kind": "raw_source", "ref": "raw/../wiki/DEF-0001-klient.md",
                              "expected_sha256": "0" * 64}]), "path_forbidden"),
        ]
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(T.code(self.call(**kwargs)), expected)
        r = run_op(S.second_opinion, self.ctx, "T-20990101-001", "Вопрос", good, STATEMENT)
        self.assertEqual(T.code(r), "not_found")
        self.assertFalse(self.fake.calls)

    def test_unconfirmed_web_record_blocks(self):
        mats = self.materials() + [{"kind": "web_record", "ref": "20261120-092553-9938c5#1",
                                    "expected_sha256": "0" * 64}]
        r = self.call(mats)
        self.assertEqual(T.code(r), "operation_incomplete", r)
        self.assertIn("веб-запись не подтверждена", r["error"]["message"])
        self.assertFalse(self.fake.calls)

    def test_oversize_refused_with_size(self):
        self.ctx.model = T.model_service(2100)
        r = self.call()
        self.assertEqual(T.code(r), "limit_exceeded", r)
        size = r["error"]["object"]
        self.assertIn("package_chars", size)
        self.assertIn("estimated_total_tokens", size)
        self.assertFalse(self.fake.calls)
        self.ctx.model = T.model_service()
        with patch.object(materials, "TEXT_LIMIT", 1):
            self.assertEqual(T.code(self.call()), "limit_exceeded")
        self.assertFalse(self.fake.calls)

    def test_no_model_configured(self):
        self.ctx.model = None
        self.assertEqual(T.code(self.call()), "dependency_unavailable")

    def test_unknown_incomplete_not_sent(self):
        self.fake.mode = "timeout"
        r = self.call()
        self.assertEqual(T.code(r), "outcome_unknown", r)
        rid = r["data"]["review_id"]
        rs = run_op(K.review_status, self.ctx, rid)
        self.assertEqual(rs["data"]["status"], "unknown")
        self.assertTrue(any("двойная оплата" in w for w in rs["warnings"]))
        self.fake.mode = "empty"
        before = len(self.fake.calls)
        token = rs["data"]["retry_receipt"]
        self.assertEqual(T.code(self.call(question="другой вопрос")), "outcome_unknown")
        self.assertEqual(T.code(self.call(retry_receipt=token)), "outcome_unknown")
        self.assertEqual(len(self.fake.calls), before)
        retry = dict(retry_receipt=token, retry_owner_statement="Разрешаю повтор этой попытки")
        r2 = self.call(**retry)
        self.assertEqual(r2["outcome"], "completed", r2)
        self.assertEqual(T.code(self.call(**retry)), "version_conflict")
        self.assertEqual(len(self.fake.calls), before + 1)
        self.assertEqual(run_op(K.review_status, self.ctx, rid)["data"]["status"], "unknown")
        # непригодный ответ — incomplete без содержимого в журнале
        self.ctx.post = reply([{"type": "SECRET", "summary": "SECRET", "material": "C1",
                                "excerpt": "SECRET"}])
        r3 = self.call()
        self.assertEqual(r3["data"]["status"], "incomplete", r3)
        self.assertEqual(r3["data"]["findings_count"]["total"], 0)
        self.assertNotIn("SECRET", personal_path(self.ctx.journal_path).read_text(encoding="utf-8"))
        rr = run_op(K.review_read, self.ctx, r3["data"]["review_id"])
        self.assertEqual(rr["data"]["model_diagnostics"][0]["error_type"], "InvalidReviewSchema")
        self.ctx.post = self.fake
        self.fake.mode = "refused"
        r4 = self.call()
        self.assertEqual(r4["data"]["status"], "not_sent", r4)
        # review_extend не применяется ко второму мнению
        self.assertEqual(T.code(run_op(K.review_extend, self.ctx, "second_opinion", self.tid,
                                       "Разрешаю")), "invalid_argument")

    def test_legacy_plan_review_readable(self):
        from wikicore.areas.checks.reviewlog import append
        st = parse_journal(self.ctx.journal_path)
        rid = "RV-20000101-001"
        append(self.ctx.journal_path, st, [
            {"type": "attempt", "event": "script_run", "scope": "verify", "target_id": self.tid,
             "review_id": rid, "versions": {"plan_sha256": self.plan_sha(), "plan_hash_schema": 2},
             "mode": "plan", "result": "passed"},
            {"type": "finding", "review_id": rid, "finding_id": "M1", "origin": "model",
             "category": "missing_option", "claim_or_fragment": "PLAN_FRAGMENT",
             "reason": "старое", "consequence": "следствие"},
            {"type": "verdict", "review_id": rid, "scope": "verify", "target_id": self.tid,
             "versions": {"plan_sha256": self.plan_sha(), "plan_hash_schema": 2},
             "verdict": "passed_with_notes", "mode": "plan"}])
        rr = run_op(K.review_read, self.ctx, rid)
        self.assertEqual(rr["data"]["verdict"], "passed_with_notes")
        self.assertTrue(rr["data"]["plan_current"])
        self.assertEqual(rr["data"]["findings"][0]["category"], "missing_option")

    def test_task_read_lists_reviews(self):
        self.ctx.post = reply([{"type": "риск", "summary": "Риск", "material": "C1",
                                "excerpt": "PLAN_FRAGMENT"},
                               {"type": "предложение", "summary": "Идея", "material": "C1",
                                "excerpt": ""}])
        r = self.call()
        rid = r["data"]["review_id"]
        run_op(K.review_mark, self.ctx, rid, "O1", "ложно", "Ложно")
        pc = T.Ctx(self.root, T.RULES)
        before = self.card.read_bytes()
        tr = run_op(taskstate.task_read, pc, self.tid)
        self.assertEqual(tr["outcome"], "completed", tr)
        self.assertEqual(self.card.read_bytes(), before)
        self.assertEqual(tr["data"]["card_sha256"], Card(before.decode("utf-8")).sha256)
        item = tr["data"]["reviews"][0]
        self.assertEqual((item["review_id"], item["kind"], item["status"]),
                         (rid, "second_opinion", "received"))
        self.assertEqual((item["findings"], item["marked_correct"], item["marked_false"],
                          item["unmarked"]), (2, 0, 1, 1))
        self.assertTrue(item["materials_current"])
        self.assertTrue(any("без отметки владельца" in w for w in tr["warnings"]))


class McpContractTests(unittest.TestCase):
    def test_mcp_contract(self):
        from fastmcp import Client
        with tempfile.TemporaryDirectory(prefix="product-agent-so-mcp-") as tmp:
            root = Path(tmp)
            T.make_vault(root)
            ctx = K.CheckerCtx(root, T.RULES, model=T.model_service(), post=T.FakeModel())
            async def inspect():
                async with Client(T.CS.build_server(ctx)) as client:
                    tools = {t.name: t for t in await client.list_tools()}
                    self.assertNotIn("plan_review", tools)
                    self.assertNotIn("ingest_model_retry", tools)
                    tool = tools["second_opinion"]
                    self.assertEqual(set(tool.input_schema["required"]),
                                     {"task_id", "question", "materials", "owner_statement"})
                    self.assertTrue(tool.annotations.open_world_hint)
                    res = await client.call_tool("second_opinion", {
                        "task_id": "T-20261120-001", "question": "Вопрос",
                        "materials": [{"kind": "plan", "ref": "T-20261120-001",
                                       "expected_sha256": "0" * 64}],
                        "owner_statement": ""}, raise_on_error=False)
                    self.assertEqual(T.code(res.structured_content), "confirmation_required")
            asyncio.run(inspect())


if __name__ == "__main__":
    unittest.main()
