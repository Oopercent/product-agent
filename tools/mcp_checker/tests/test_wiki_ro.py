"""wiki_ro: сервер чтения wiki для второго мнения через Codex.

1. Настоящий stdio-процесс wiki_ro_server.py под клиентом MCP: объявлены ровно четыре
   операции; пятая операция, запись, raw и пути вне wiki получают отказ; файлы базы не
   меняются; квитанции содержат страницу, SHA-256 версии, строки и хэш фрагмента; бюджет
   выдачи соблюдается. Окружение процесса — без PYTHONPATH и ключей API.
2. Профиль запуска Codex: описание сервера аргументами -c, разрешённые пары, разбор
   событий mcp_tool_call, сопоставление доставки.
3. second_opinion целиком через подставной codex: квитанции попадают в журнал без текста
   фрагментов, выдержка сверяется по выданному фрагменту нужной версии, чтение
   непрочитанного не подтверждает цитату.
Настоящий CLI и модель не вызываются (их проверка — check_codex_wiki_ro.py).
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_checker as T
from wikicore import checkops as K
from wikicore.journal import personal_path
from wikicore import modelcodex as MC, secondopinion as S, wikiro as W
from wikicore.config import CodexSettings, ConfigError, ModelService, Provider, load
from wikicore.errors import run_op
from wikicore.fsutil import sha256_bytes
from wikicore.journal import parse_journal

TOOLS = Path(__file__).resolve().parents[2]
SERVER = TOOLS / "mcp_wiki_ro" / "wiki_ro_server.py"
PAGE = "---\nstatus: draft\nsources: []\n---\n# Клиент\n\nКлиент — тот, кто платит.\n\n" \
       "## Оговорка\n\nВозвраты не учитываются.\n"
SECRET = "Определение клиента: 42"


def digest(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def make_root(base: Path) -> Path:
    root = base / "vault"
    root.mkdir()
    T.make_vault(root)
    (root / "raw/a/spec.md").write_text(f"# Спец\n\n{SECRET}.\n", encoding="utf-8")
    (root / "wiki/DEF-0001-klient.md").write_text(PAGE, encoding="utf-8", newline="")
    (root / "wiki/DEF-0002-zakaz.md").write_text(
        "---\nstatus: draft\nsources: []\n---\n# Заказ\n\nЗаказ оформляет [[DEF-0001-klient]].\n",
        encoding="utf-8", newline="")
    return root


# ================================================================= 1. stdio-сервер

class StdioServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-wiki-ro-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = make_root(self.base)
        (self.root / "workspace/config").mkdir(exist_ok=True)
        (self.root / "workspace/config/lint.yaml").write_bytes(T.RULES.read_bytes())
        self.receipts = self.base / "io" / "receipts.jsonl"
        self.receipts.parent.mkdir()

    def env(self):
        env = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
        for k in ("SYSTEMROOT", "WINDIR", "AGENT_CONFIG", "AGENT_ROOT",
              "AGENT_JAVA", "AGENT_PLANTUML_JAR", "AGENT_GRAPHVIZ_DOT"):
            if os.environ.get(k):
                env[k] = os.environ[k]
        env["KNOWLEDGE_ROOT"] = str(self.root)
        return env

    def session(self, fn, budget=200_000, attempt="att-1"):
        from fastmcp import Client
        from fastmcp.client.transports.stdio import StdioTransport

        async def go():
            tr = StdioTransport(command=sys.executable,
                                args=["-B", str(SERVER), "--root", str(self.root),
                                      "--receipts", str(self.receipts), "--attempt", attempt,
                                      "--budget-chars", str(budget), "--rules", str(T.RULES)],
                                env=self.env(), keep_alive=False)
            async with Client(tr) as c:
                return await fn(c)
        return asyncio.run(go())

    @staticmethod
    async def call(c, name, args):
        r = await c.call_tool(name, args, raise_on_error=False)
        if r.is_error:
            return {"tool_error": True, "text": " ".join(getattr(x, "text", "") for x in r.content)}
        return r.data if isinstance(r.data, dict) else r.structured_content

    def test_only_four_readonly_tools_and_receipts(self):
        before = digest(self.root)

        async def fn(c):
            tools = await c.list_tools()
            out = {"tools": tools}
            out["list"] = await self.call(c, "wiki_page_list", {})
            out["graph"] = await self.call(c, "wiki_graph_read", {"query": "клиент"})
            out["search"] = await self.call(c, "wiki_page_search", {"literal": "платит"})
            out["read"] = await self.call(c, "wiki_page_read",
                                          {"page": "DEF-0001-klient",
                                           "range": {"start_line": 5, "end_line": 8}})
            return out
        out = self.session(fn)
        self.assertEqual(sorted(t.name for t in out["tools"]), sorted(W.OPERATIONS))
        for t in out["tools"]:
            ann = t.annotations.model_dump(by_alias=True)
            self.assertTrue(ann.get("readOnlyHint"), t.name)
        for k in ("list", "graph", "search", "read"):
            self.assertEqual(out[k]["outcome"], "completed", out[k])
        self.assertIn("тот, кто платит", out["read"]["data"]["text"])
        self.assertEqual(digest(self.root), before)  # база не изменилась
        rec = W.read_receipts(self.receipts, "att-1")
        self.assertEqual(rec["problems"], [])
        self.assertEqual([r["op"] for r in rec["receipts"]],
                         ["wiki_page_list", "wiki_graph_read", "wiki_page_search",
                          "wiki_page_read"])
        page_sha = T.sha256_file(self.root / "wiki/DEF-0001-klient.md")
        read = rec["receipts"][3]["pages"][0]
        self.assertEqual((read["page"], read["sha256"], read["start_line"], read["end_line"]),
                         ("wiki/DEF-0001-klient.md", page_sha, 5, 8))
        self.assertEqual(read["fragment"], "# Клиент\n\nКлиент — тот, кто платит.")
        self.assertEqual(read["fragment_sha256"], sha256_bytes(read["fragment"].encode("utf-8")))
        hit = rec["receipts"][2]["pages"][0]
        self.assertEqual((hit["page"], hit["line"], hit["sha256"]),
                         ("wiki/DEF-0001-klient.md", 7, page_sha))
        self.assertEqual({p["page"] for p in rec["receipts"][0]["pages"]},
                         {"wiki/DEF-0001-klient.md", "wiki/DEF-0002-zakaz.md"})
        # в журнальном виде нет текста фрагментов
        view = W.journal_view(rec["receipts"])
        self.assertNotIn("fragment", json.dumps(view, ensure_ascii=False).replace(
            "fragment_sha256", ""))

    def test_fifth_operation_write_and_raw_refused(self):
        before = digest(self.root)

        async def fn(c):
            out = {}
            for name, args in (("wiki_page_create", {"ingest_id": "I-1", "kind": "DEF",
                                                     "slug": "x", "content": "x"}),
                               ("wiki_page_replace", {"page": "DEF-0001-klient",
                                                      "expected_sha256": "0" * 64,
                                                      "content": "x"}),
                               ("source_read", {"path": "a/spec.md",
                                                "expected_sha256": "0" * 64}),
                               ("ingest_begin", {"sources": []}),
                               ("task_read", {"task_id": "T-20261120-001"})):
                out[name] = await self.call(c, name, args)
            pages = ["../raw/a/spec.md", "raw/a/spec.md", "wiki/../raw/a/spec.md",
                     str(self.root / "raw/a/spec.md"), "..\\raw\\a\\spec.md",
                     "../workspace/verdicts/journal.jsonl", "DEF-0001-klient/../../raw/a/spec"]
            out["reads"] = [await self.call(c, "wiki_page_read", {"page": p}) for p in pages]
            out["search_scope"] = await self.call(c, "wiki_page_search",
                                                  {"literal": "клиент",
                                                   "scope": ["../raw/a/spec.md"]})
            out["graph_page"] = await self.call(c, "wiki_graph_read",
                                                {"page": "../raw/a/spec.md"})
            return out
        out = self.session(fn)
        for name in ("wiki_page_create", "wiki_page_replace", "source_read", "ingest_begin",
                     "task_read"):
            self.assertTrue(out[name].get("tool_error"), (name, out[name]))
        for r in out["reads"] + [out["search_scope"], out["graph_page"]]:
            self.assertEqual(r.get("outcome"), "not_applied", r)
            self.assertIn(r["error"]["code"], ("invalid_argument", "path_forbidden",
                                               "not_found"), r)
            self.assertNotIn(SECRET, json.dumps(r, ensure_ascii=False))
        self.assertEqual(digest(self.root), before)
        rec = W.read_receipts(self.receipts, "att-1")
        # квитанции только по четырём операциям; отказы учтены со статусом error
        self.assertTrue(all(r["op"] in W.OPERATIONS for r in rec["receipts"]))
        self.assertTrue(all(r["status"] == "error" for r in rec["receipts"]))
        self.assertEqual(W.fragments(rec["receipts"]), [])

    def test_budget(self):
        async def fn(c):
            return [await self.call(c, "wiki_page_read", {"page": "DEF-0001-klient"})
                    for _ in range(8)]
        out = self.session(fn, budget=1200)
        self.assertEqual(out[0]["outcome"], "completed")
        self.assertEqual(out[-1]["error"]["code"], "limit_exceeded")
        self.assertNotIn("data", out[-1])
        rec = W.read_receipts(self.receipts, "att-1")["receipts"]
        self.assertIn("refused", [r["status"] for r in rec])
        self.assertEqual(len(W.fragments(rec)),
                         sum(r["status"] == "ok" for r in rec))

    def test_bounded_stdio_delivers_only_exact_spans(self):
        from wikicore.verifyevidence import VerifyEvidence

        page = "wiki/DEF-0001-klient.md"
        text = "скрыто" + "я🙂" * 20000 + "\tStraße\r\n\nхвост"
        (self.root / page).write_bytes(text.encode())

        async def fn(c):
            hit = await self.call(c, "wiki_page_search", {
                "literal": "STRASSE", "scope": [page], "max_chars": 8})
            match = hit["data"]["matches"][0]
            read = await self.call(c, "wiki_page_read", match["read_ref"])
            follow = await self.call(c, "wiki_page_read", {
                **match["read_ref"], "cursor": read["data"]["continuation"]})
            return hit, read, follow

        hit, read, follow = self.session(fn)
        match = hit["data"]["matches"][0]
        self.assertEqual(match["text"], "\tStraße\r")
        self.assertEqual(read["data"]["text"], "Straße\r\n")
        self.assertEqual(follow["data"]["text"], "\n")
        receipts = W.read_receipts(self.receipts, "att-1")["receipts"]
        for r, value in zip(receipts, (match, read["data"], follow["data"])):
            part = r["pages"][0]
            self.assertEqual(part["span"], value["span"])
            self.assertEqual(part["fragment"], value["text"])
            self.assertEqual(part["fragment_sha256"], sha256_bytes(value["text"].encode()))
        # A missing event and a failed event cannot supply evidence of delivery.
        W.match_delivery(receipts, [
            {"server": "wiki_ro", "tool": "wiki_page_search", "status": "completed",
             "receipt_id": hit["receipt_id"]},
            {"server": "wiki_ro", "tool": "wiki_page_read", "status": "failed",
             "receipt_id": follow["receipt_id"]}])
        frags = W.fragments(receipts)
        self.assertEqual([f["receipt_id"] for f in frags], [hit["receipt_id"]])
        view = W.journal_view(receipts)
        self.assertEqual(view[0]["pages"][0]["span"], match["span"])
        self.assertNotIn("Straße", json.dumps(view, ensure_ascii=False))
        package = {"task_card": "", "result_files": [], "calculations": [],
                   "basis_references": [{"kind": "wiki", "ref": page, "sha256": match["sha256"]}]}
        evidence = VerifyEvidence(package, frags)
        def check(excerpt):
            return evidence.check({"basis_ref": page, "excerpt": excerpt, "location": "вывод"})
        found = check("\tStraße")
        self.assertEqual(found["excerpt_check"], "found_in_read")
        self.assertEqual(found["location"]["read"]["span"], match["span"])
        for quote in ("скрыто", "хвост", "Straße\r\n", "скрытоStraße"):
            self.assertEqual(check(quote)["excerpt_check"], "not_found")

    def test_foreign_and_broken_receipts(self):
        good = {"attempt_id": "att-1", "seq": 1, "op": "wiki_page_read", "status": "ok",
                "pages": []}
        self.receipts.write_text(
            json.dumps(good) + "\n" + json.dumps({**good, "attempt_id": "other", "seq": 2})
            + "\n" + json.dumps({**good, "op": "wiki_page_create", "seq": 3}) + "\n"
            + '{"attempt_id": "att-1", "seq": 4, "op": "wiki_pa', encoding="utf-8")
        rec = W.read_receipts(self.receipts, "att-1")
        self.assertEqual(len(rec["receipts"]), 1)
        self.assertEqual(len(rec["problems"]), 3)
        self.assertEqual(W.read_receipts(self.base / "missing.jsonl", "x"),
                         {"receipts": [], "problems": []})


# ================================================================= 2. профиль Codex

class ProfileTests(unittest.TestCase):
    def test_overrides(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = str(base / "test vault")
        rules = str(base / "lint.yaml")
        receipts = str(base / "receipts.jsonl")
        spec = MC.WikiRoSpec(root=root, budget_chars=12345, rules=rules)
        prof = MC.materialize_profile(MC.CodexProfile(name="so", wiki_ro=spec),
                                      receipts_path=receipts, attempt_id="abc")
        ov = dict(x.split("=", 1) for x in prof.config_overrides)
        self.assertEqual(json.loads(ov["mcp_servers.wiki_ro.command"]), sys.executable)
        args = json.loads(ov["mcp_servers.wiki_ro.args"])
        self.assertEqual(args[1], str(SERVER))
        for flag, val in (("--root", root), ("--receipts", receipts),
                          ("--attempt", "abc"), ("--budget-chars", "12345"),
                          ("--rules", rules)):
            self.assertEqual(args[args.index(flag) + 1], val)
        self.assertEqual(json.loads(ov["mcp_servers.wiki_ro.enabled_tools"]), list(W.OPERATIONS))
        self.assertEqual(ov["mcp_servers.wiki_ro.required"], "true")
        env = ov["mcp_servers.wiki_ro.env"]
        for bad in ("PYTHONPATH", "API_KEY", "ROUTERAI", "CODEX_HOME"):
            self.assertNotIn(bad, env)
        self.assertEqual(prof.allowed_mcp_tools,
                         frozenset(("wiki_ro", op) for op in W.OPERATIONS)
                         | MC.MCP_RESOURCE_TOOLS)
        # без wiki_ro профиль не меняется; в командной строке нет mcp_servers
        self.assertIs(MC.materialize_profile(MC.ISOLATED, receipts_path="x", attempt_id="y"),
                      MC.ISOLATED)
        cs = CodexSettings("m", "high", str(base / "home"), 272000, 95, 200000)
        cmd = MC.build_command(["codex"], cs, MC.ISOLATED, schema_path=None, last_path="o")
        self.assertFalse(any("mcp_servers" in x for x in cmd))
        cmd = MC.build_command(["codex"], cs, prof, schema_path=None, last_path="o")
        self.assertIn("mcp_servers.wiki_ro.required=true", cmd)
        self.assertEqual([cmd[i + 1] for i, a in enumerate(cmd) if a == "--disable"],
                         list(MC.DISABLED_FEATURES))

    def test_classify_and_delivery(self):
        prof = MC.materialize_profile(MC.CodexProfile(wiki_ro=MC.WikiRoSpec("r", 1)),
                                      receipts_path="x", attempt_id="y")

        def run(items):
            rr = MC.RunResult(events=[{"type": "turn.started"}] + [
                {"type": "item.completed", "item": it} for it in items] + [
                {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
                {"type": "turn.completed"}], returncode=0)
            return MC.classify(rr, prof, None, timeout=10), MC.mcp_calls(rr.events)
        ok = {"type": "mcp_tool_call", "server": "wiki_ro", "tool": "wiki_page_read",
              "status": "completed"}
        (status, text, _, diag), calls = run([ok])
        self.assertEqual((status, text), ("received", "{}"))
        self.assertEqual(calls, [{"server": "wiki_ro", "tool": "wiki_page_read",
                                  "status": "completed", "receipt_id": None}])
        # встроенная функция ресурсов MCP: ответ пригоден, вызов в диагностике
        (status, text, _, diag), _ = run([{"type": "mcp_tool_call", "server": "codex",
                                           "tool": "list_mcp_resources",
                                           "status": "completed"}])
        self.assertEqual(text, "{}")
        self.assertEqual(diag["resource_calls"], ["list_mcp_resources"])
        # без wiki_ro те же функции — вне профиля
        rr = MC.RunResult(events=[{"type": "turn.started"}, {"type": "item.completed", "item": {
            "type": "mcp_tool_call", "server": "codex", "tool": "list_mcp_resources"}},
            {"type": "turn.completed"}])
        self.assertEqual(MC.classify(rr, MC.ISOLATED, "{}", timeout=10)[3]["error_type"],
                         "UnexpectedTool")
        for bad in ({**ok, "tool": "wiki_page_create"}, {**ok, "server": "project"},
                    {"type": "mcp_tool_call", "server": "codex", "tool": "exec_command"},
                    {"type": "mcp_tool_call", "server": "project", "tool": "source_read"},
                    {"type": "custom_tool_call", "name": "exec"},
                    {"type": "collab_tool_call", "tool": "spawn_agent"}):
            (status, text, _, diag), _ = run([bad])
            self.assertIsNone(text, bad)
            self.assertEqual(diag["error_type"], "UnexpectedTool", bad)
        # доставка: k-я квитанция операции ↔ k-й вызов той же операции
        receipts = [{"seq": 1, "op": "wiki_page_read"}, {"seq": 2, "op": "wiki_page_read"},
                    {"seq": 3, "op": "wiki_page_search"}]
        W.match_delivery(receipts, [{"server": "wiki_ro", "tool": "wiki_page_read",
                                     "status": "completed"},
                                    {"server": "wiki_ro", "tool": "wiki_page_read",
                                     "status": "failed"}])
        self.assertEqual([r["delivered"] for r in receipts], [True, False, None])
        # предупреждение CLI: первые 200 символов в диагностике
        rr = MC.RunResult(events=[{"type": "turn.started"}, {"type": "item.completed", "item": {
            "type": "error", "message": "x" * 500}}, {"type": "turn.completed"}])
        diag = MC.classify(rr, MC.ISOLATED, "{}", timeout=10)[3]
        self.assertEqual(diag["warning_texts"], ["x" * 200])

    def test_config_flag(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        base = f"""schema_version: 1
storage:
  root: '{d}'
providers:
  routerai:
    protocol: openai_chat_completions
    url: https://example.invalid/v1
    api_key_env: ROUTERAI_API_KEY
  codex:
    protocol: codex_cli
    model: gpt-6.2-astra
    reasoning_effort: high
    codex_home: '{d}\\codex_home'
    context_window_tokens: 272000
    effective_context_window_percent: 95
    materials_limit_tokens: 200000
services:
  checker:
    limits: {{verify_attempts_per_task: 3, lint_script_runs_per_ingest: 3}}
    provider: codex
    generation: {{max_tokens: 32000}}
    context_tokens: 258400
    response_reserve_tokens: 32000
    timeout_seconds: 1800
FLAG
"""
        cfg = d / "servers.yaml"
        cfg.write_text(base.replace("FLAG\n", ""), encoding="utf-8")
        self.assertEqual(set(load("checker", cfg).checker.extra), {"limits"})
        cfg.write_text(base.replace("FLAG", "    second_opinion_wiki_tools: true"),
                       encoding="utf-8")
        self.assertTrue(load("checker", cfg).checker.extra["second_opinion_wiki_tools"])
        cfg.write_text(base.replace("FLAG", "    second_opinion_wiki_tools: 'yes'"),
                       encoding="utf-8")
        self.assertIsNotNone(load("checker", cfg).checker_problem)
        with patch.dict(os.environ, {"CHECKER_MODEL": "m/x"}):
            cfg.write_text(base.replace("provider: codex", "provider: routerai").replace(
                "FLAG", "    second_opinion_wiki_tools: true"), encoding="utf-8")
            c = load("checker", cfg)
            self.assertIsNone(c.checker)
            self.assertIn("codex_cli", c.checker_problem)


# ================================================================= 3. second_opinion целиком

FAKE = r'''
import json, sys
sys.path.insert(0, %(tools)r)
from wikicore.wikiro import WikiReader
SCEN = json.loads(%(scen)r)
args = sys.argv[1:]
sys.stdin.buffer.read()
with open(%(rec)r, "w", encoding="utf-8") as f:
    json.dump(args, f)
ov = {}
for i, a in enumerate(args):
    if a == "-c" and "=" in args[i + 1]:
        k, v = args[i + 1].split("=", 1)
        ov[k] = v
last = args[args.index("-o") + 1]
out = sys.stdout.buffer
def emit(e):
    out.write((json.dumps(e, ensure_ascii=False) + "\n").encode("utf-8")); out.flush()
emit({"type": "thread.started", "thread_id": "t-wiki"})
emit({"type": "turn.started"})
if "mcp_servers.wiki_ro.args" in ov:
    import os, tomllib
    os.environ.update(tomllib.loads("env=" + ov["mcp_servers.wiki_ro.env"])["env"])
    a = json.loads(ov["mcp_servers.wiki_ro.args"])
    opt = {a[i]: a[i + 1] for i in range(len(a) - 1) if a[i].startswith("--")}
    reader = WikiReader(opt["--root"], receipts_path=opt["--receipts"],
                        attempt_id=opt["--attempt"], budget_chars=int(opt["--budget-chars"]),
                        rules_path=opt.get("--rules"))
    for op, kw, report in SCEN["calls"]:
        reader.call(op, **kw)
        if report:
            emit({"type": "item.completed", "item": {"type": "mcp_tool_call",
                  "server": "wiki_ro", "tool": op, "status": "completed"}})
    for rel, text in SCEN.get("rewrite", []):
        with open(opt["--root"] + "/" + rel, "w", encoding="utf-8", newline="") as f:
            f.write(text)
emit({"type": "item.completed", "item": {"type": "agent_message", "text": SCEN["answer"]}})
emit({"type": "turn.completed"})
'''


class SecondOpinionWikiTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(MC, "verified_cli", return_value=True))
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-so-wiki-")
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

    def ctx(self, wiki=True):
        cs = CodexSettings(model="gpt-test", reasoning_effort="high", codex_home=str(self.home),
                           context_window_tokens=272000, effective_context_window_percent=95,
                           materials_limit_tokens=200000)
        svc = ModelService(provider=Provider("codex", "codex_cli", "", "", codex=cs),
                           model=cs.model, generation={"max_tokens": 32000},
                           context_tokens=cs.effective_window_tokens,
                           response_reserve_tokens=32000, timeout_seconds=60,
                           extra={"second_opinion_wiki_tools": wiki})
        return K.CheckerCtx(self.root, T.RULES, model=svc)

    def run_so(self, scen, wiki=True):
        script = self.base / "fake_codex.py"
        script.write_text(FAKE % {"tools": str(TOOLS), "scen": json.dumps(scen, ensure_ascii=False),
                                  "rec": str(self.rec)}, encoding="utf-8")
        ctx = self.ctx(wiki)
        mats = [{"kind": "task_file", "ref": "note.md",
                 "expected_sha256": T.sha256_file(self.td / "note.md")}]
        with patch.object(MC, "find_codex", return_value=[sys.executable, "-B", str(script)]), \
                patch.object(MC, "bundled_model_record", side_effect=self.catalog):
            r = run_op(S.second_opinion, ctx, self.tid, "Согласуется ли записка с wiki?", mats,
                       "Запроси второе мнение")
        return r, ctx

    catalog_record = {"slug": "gpt-test", "tool_mode": "code_mode_only",
                      "multi_agent_version": "v2", "supports_search_tool": True}

    def catalog(self, exe, model, env, cwd):
        return dict(self.catalog_record) if self.catalog_record else None

    @staticmethod
    def answer(*findings):
        return json.dumps({"findings": [
            {"type": "ошибка", "summary": s, "material": m, "excerpt": e, "would_change": None}
            for s, m, e in findings], "limitations": []}, ensure_ascii=False)

    def test_fallback_final_estimate(self):
        with patch.object(S, "wiki_budget_chars", return_value=0), \
                patch.object(MC, "chat", wraps=MC.chat) as call:
            result, ctx = self.run_so({"calls": [], "answer": self.answer()})
        self.assertEqual(result["data"]["status"], "received")
        profile = call.call_args.kwargs["profile"]
        self.assertTrue(profile.direct_tools)
        self.assertIsNone(profile.wiki_ro)
        messages = call.call_args.args[1]
        self.assertEqual(messages[0]["content"], S.SYSTEM)
        rec = next(x for x in ctx.journal().records if x.get("event") == "model_send")
        self.assertEqual(rec["context_estimate"], MC.estimate(ctx.model, messages, profile))

    def test_reads_recorded_and_excerpts_checked(self):
        old_sha = T.sha256_file(self.root / "wiki/DEF-0001-klient.md")
        scen = {"calls": [["wiki_page_search", {"literal": "платит"}, True],
                          ["wiki_page_read", {"page": "DEF-0001-klient",
                                              "range": {"start_line": 1, "end_line": 8}}, True],
                          ["wiki_page_read", {"page": "../raw/a/spec.md"}, True]],
                # страница меняется после чтения: привязка к прочитанной версии сохраняется
                "rewrite": [["wiki/DEF-0001-klient.md", PAGE.replace("платит", "покупает")]],
                "answer": self.answer(
                    ("противоречит определению", "wiki/DEF-0001-klient.md",
                     "Клиент — тот, кто платит."),
                    ("непрочитанная часть страницы", "wiki/DEF-0001-klient.md",
                     "Возвраты не учитываются."),
                    ("страница не читалась", "wiki/DEF-0002-zakaz.md", "Заказ оформляет"),
                    ("из пакета", "C1", "любого посетителя"),
                    ("raw не выдавался", "raw/a/spec.md", SECRET))}
        r, ctx = self.run_so(scen)
        self.assertEqual(r["data"]["status"], "received", r)
        self.assertEqual(r["data"]["template_version"], S.TEMPLATE_VERSION_WIKI)
        checks = [f["excerpt_check"] for f in r["data"]["findings"]]
        self.assertEqual(checks, ["found_in_read", "not_found", "not_found", "found",
                                  "not_found"])
        read = r["data"]["findings"][0]["location"]["read"]
        # первым выдержку содержит фрагмент поиска: строка 7 с соседними (6–8)
        self.assertEqual((read["page"], read["sha256"], read["lines"], read["op"],
                          read["delivered"]),
                         ("wiki/DEF-0001-klient.md", old_sha, [6, 9], "wiki_page_search", True))
        self.assertEqual(r["data"]["findings_count"]["excerpt_found_in_read"], 1)
        wr = r["data"]["wiki_reads"]
        self.assertEqual(wr["by_status"], {"ok": 2, "error": 1, "refused": 0})
        self.assertEqual(wr["pages_read"], [{"page": "wiki/DEF-0001-klient.md",
                                             "sha256": old_sha}])
        # журнал: событие wiki_reads с версиями и строками, без текста фрагментов
        st = parse_journal(ctx.journal_path)
        rid = r["data"]["review_id"]
        recs = [x for x in st.records if x.get("review_id") == rid]
        self.assertEqual([x.get("event") or x["type"] for x in recs],
                         ["model_send", "model_outcome", "wiki_reads", "finding", "finding",
                          "finding", "finding", "finding", "opinion"])
        send = recs[0]
        self.assertEqual(send["wiki_tools"]["operations"], list(W.OPERATIONS))
        self.assertGreater(send["wiki_tools"]["budget_chars"], 100_000)
        ev = recs[2]
        self.assertEqual(ev["receipts"][1]["pages"][0]["sha256"], old_sha)
        self.assertEqual((ev["receipts"][1]["pages"][0]["start_line"],
                          ev["receipts"][1]["pages"][0]["end_line"]), (1, 8))
        raw_journal = personal_path(ctx.journal_path).read_text(encoding="utf-8")
        self.assertNotIn('"fragment"', raw_journal)
        self.assertNotIn("Возвраты не учитываются", raw_journal.split('"wiki_reads"')[1]
                         .split('"finding"')[0])
        self.assertNotIn(SECRET, raw_journal.replace(json.dumps(SECRET, ensure_ascii=False)[1:-1],
                                                     "", 1))
        # review_read показывает учёт чтения
        rr = run_op(K.review_read, ctx, rid)
        self.assertEqual(rr["data"]["wiki_reads"]["pages_read"][0]["sha256"], old_sha)
        # аргументы запуска: сервер wiki_ro с корнем базы и временным файлом квитанций
        argv = json.loads(self.rec.read_text(encoding="utf-8"))
        cfg = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
        self.assertIn("mcp_servers.wiki_ro.required=true", cfg)
        # прямой режим инструментов: описание модели из временного каталога попытки
        self.assertTrue(any(x.startswith("model_catalog_json=") for x in cfg))
        self.assertEqual(r["data"]["model"]["model"], "gpt-test")
        send_diag = [x for x in st.records if x.get("review_id") == rid
                     and x.get("event") == "model_outcome"][0]
        self.assertEqual(send_diag["diagnostics"]["tool_mode"], "direct")
        rpath = json.loads(next(x for x in cfg if x.startswith("mcp_servers.wiki_ro.args="))
                           .split("=", 1)[1])
        receipts = Path(rpath[rpath.index("--receipts") + 1])
        self.assertFalse(receipts.exists())  # временная папка попытки удалена

    def test_unconfirmed_delivery_and_flag_off(self):
        # вызов не отражён клиентом в потоке: доставка не подтверждена, но выдача учтена
        scen = {"calls": [["wiki_page_read", {"page": "DEF-0001-klient"}, False]],
                "answer": self.answer(("x", "DEF-0001-klient", "тот, кто платит"))}
        r, _ = self.run_so(scen)
        f = r["data"]["findings"][0]
        self.assertEqual(f["excerpt_check"], "found_in_read")
        self.assertIsNone(f["location"]["read"]["delivered"])
        self.assertEqual(r["data"]["wiki_reads"]["delivery_unconfirmed"], 1)
        # выключатель выключен: сервер не подключается, шаблон прежний
        r, ctx = self.run_so(scen, wiki=False)
        self.assertEqual(r["data"]["template_version"], S.TEMPLATE_VERSION)
        self.assertNotIn("wiki_reads", r["data"])
        self.assertEqual(r["data"]["findings"][0]["excerpt_check"], "not_found")
        argv = json.loads(self.rec.read_text(encoding="utf-8"))
        self.assertFalse(any("mcp_servers" in a for a in argv))
        self.assertTrue(any("model_catalog_json" in a for a in argv))

    def test_catalog_unavailable_not_sent(self):
        self.catalog_record = None
        scen = {"calls": [], "answer": self.answer()}
        self.rec.unlink(missing_ok=True)
        r, _ = self.run_so(scen)
        self.assertEqual(r["data"]["status"], "not_sent", r)
        self.assertFalse(self.rec.exists())  # codex exec не запускался

    def test_direct_catalog_fields(self):
        rec = {"slug": "gpt-6.2-astra", "tool_mode": "code_mode_only", "context_window": 1,
               "experimental_supported_tools": ["x"], "multi_agent_version": "v2"}
        cat = MC.direct_catalog(rec)["models"][0]
        self.assertEqual(cat["tool_mode"], "direct")
        self.assertEqual(cat["context_window"], 1)  # прочие поля записи сохраняются
        for k, v in MC.DIRECT_TOOL_FIELDS.items():
            self.assertEqual(cat[k], v)


if __name__ == "__main__":
    unittest.main()
