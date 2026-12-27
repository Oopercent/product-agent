"""Поставщик codex_cli: офлайн-проверки на подставном процессе вместо codex.exe.

Подставной процесс — короткий Python-скрипт с заранее заданными событиями JSONL, кодом
выхода, обрывом и задержкой. Настоящий CLI и модель не вызываются, сеть не нужна.
Проверяются исходы, разбор событий, тайм-аут и профиль запуска.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_checker as T
from wikicore import checkops as K
from wikicore.journal import personal_path
from wikicore import modelcodex as MC
from wikicore.config import CodexSettings, ConfigError, ModelService, Provider, load
from wikicore.errors import run_op
from wikicore.modelcall import chat, estimate_request_tokens, parse_json_diagnostic
from wikicore.reviewschema import REVIEW_SCHEMA, review_schema_error
from wikicore.secondopinion import SECOND_OPINION_SCHEMA
from wikicore.taskmodel import Card, SEC_RESULT, content_sha256

FAKE = r'''
import json, os, subprocess, sys, time
SCEN = json.loads(%(scen)r)
REC = %(rec)r
args = sys.argv[1:]
if args == ["debug", "models", "--bundled"]:
    print(json.dumps({"models": [{"slug": "gpt-test-astra", "tool_mode": "code_mode_only"}]}))
    sys.exit(0)
data = sys.stdin.buffer.read()
rec = {"argv": args, "cwd": os.getcwd(), "cwd_entries": os.listdir("."),
       "env": sorted(os.environ), "codex_home": os.environ.get("CODEX_HOME"),
       "stdin": data.decode("utf-8")}
for arg in args:
    if arg.startswith("model_instructions_file="):
        with open(json.loads(arg.split("=", 1)[1]), encoding="utf-8") as f:
            rec["instruction"] = f.read()
    if arg.startswith("model_catalog_json="):
        with open(json.loads(arg.split("=", 1)[1]), encoding="utf-8") as f:
            rec["catalog"] = json.load(f)
if "--output-schema" in args:
    with open(args[args.index("--output-schema") + 1], encoding="utf-8") as f:
        rec["schema"] = json.load(f)
last = args[args.index("-o") + 1]
with open(REC, "w", encoding="utf-8") as f:
    json.dump(rec, f, ensure_ascii=False)
out = sys.stdout.buffer
for kind, value in SCEN["steps"]:
    if kind == "emit":
        out.write((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")); out.flush()
    elif kind == "raw":
        out.write(value.encode("utf-8")); out.flush()
    elif kind == "last":
        with open(last, "w", encoding="utf-8") as f:
            f.write(value)
    elif kind == "stderr":
        sys.stderr.buffer.write(value.encode("utf-8")); sys.stderr.flush()
    elif kind == "child":
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        with open(value, "w") as f:
            f.write(str(p.pid))
    elif kind == "sleep":
        time.sleep(value)
sys.exit(SCEN.get("exit", 0))
'''

GOOD = {"findings": [], "limitations": [], "unverified_parts": []}


def ev(kind, **kw):
    return ["emit", {"type": kind, **kw}]


def agent(text):
    return ev("item.completed", item={"id": "item_1", "type": "agent_message", "text": text})


START = [ev("thread.started", thread_id="0199-test-thread"), ev("turn.started")]
DONE = ev("turn.completed", usage={"input_tokens": 1, "output_tokens": 1})


def alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)
    if not h:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return code.value == 259


class CliGate(unittest.TestCase):
    def test_unverified_file_or_model(self):
        import hashlib
        exe = [sys.executable]
        with open(exe[0], "rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        with patch.object(MC, "VERIFIED_CLI", {("v1", digest, "m")}), \
                patch.object(MC.subprocess, "check_output", return_value=b"v2") as version:
            self.assertFalse(MC.verified_cli(exe, "other", {}, "."))
            self.assertFalse(MC.verified_cli([__file__], "m", {}, "."))
            version.assert_not_called()
            self.assertFalse(MC.verified_cli(exe, "m", {}, "."))
            version.return_value = b"v1"
            self.assertTrue(MC.verified_cli(exe, "m", {}, "."))


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(MC, "verified_cli", return_value=True))
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-codex-test-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.home = self.dir / "codex_home"
        self.home.mkdir()
        (self.home / "auth.json").write_text("{}", encoding="utf-8")
        self.rec = self.dir / "record.json"
        # Секреты в окружении сервера не должны попасть в дочерний процесс.
        env = patch.dict(os.environ, {"ROUTERAI_API_KEY": "sk-SECRET-router",
                                      "OPENAI_API_KEY": "sk-SECRET-openai",
                                      "CODEX_API_KEY": "sk-SECRET-codex"})
        env.start()
        self.addCleanup(env.stop)

    def svc(self, timeout=60.0, materials=200000, window=272000, ctx=None):
        cs = CodexSettings(model="gpt-test-astra", reasoning_effort="high",
                           codex_home=str(self.home), context_window_tokens=window,
                           effective_context_window_percent=95,
                           materials_limit_tokens=materials)
        prov = Provider("codex", "codex_cli", "", "", codex=cs)
        return ModelService(provider=prov, model=cs.model, generation={"max_tokens": 32000},
                            context_tokens=ctx or cs.effective_window_tokens,
                            response_reserve_tokens=32000, timeout_seconds=timeout, extra={})

    def fake(self, steps, exit_code=0):
        script = self.dir / "fake_codex.py"
        script.write_text(FAKE % {"scen": json.dumps({"steps": steps, "exit": exit_code}),
                                  "rec": str(self.rec)}, encoding="utf-8")
        return [sys.executable, "-B", str(script)]

    def run_chat(self, steps, exit_code=0, svc=None, messages=None, schema=REVIEW_SCHEMA,
                 profile=None):
        cmd = self.fake(steps, exit_code)
        messages = messages or [{"role": "system", "content": "ИНСТРУКЦИЯ"},
                                {"role": "user", "content": "ПАКЕТ"}]
        with patch.object(MC, "find_codex", return_value=cmd):
            return chat(svc or self.svc(), messages, output_schema=schema, profile=profile)

    def record(self):
        return json.loads(self.rec.read_text(encoding="utf-8"))

    # ------------------------------------------------------------ исходы

    def test_success_and_launch_profile(self):
        r = self.run_chat(START + [ev("item.completed", item={"type": "reasoning", "text": "…"}),
                                   agent(json.dumps(GOOD)), ["last", json.dumps(GOOD)], DONE])
        self.assertEqual(r.status, "received", r)
        self.assertEqual(json.loads(r.text), GOOD)
        self.assertEqual(r.diagnostics["thread_id"], "0199-test-thread")
        self.assertEqual(r.diagnostics["last_message_file"], "match")
        self.assertEqual((r.diagnostics["model"], r.diagnostics["reasoning_effort"]),
                         ("gpt-test-astra", "high"))
        self.assertEqual(r.usage, {"input_tokens": 1, "output_tokens": 1})
        rec = self.record()
        argv = rec["argv"]
        self.assertEqual(argv[0], "exec")
        for flag in ("--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
                     "--ignore-rules", "--json"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-test-astra")
        configs = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
        self.assertIn('web_search="disabled"', configs)
        self.assertIn('model_reasoning_effort="high"', configs)
        disabled = [argv[i + 1] for i, a in enumerate(argv) if a == "--disable"]
        self.assertEqual(disabled, list(MC.DISABLED_FEATURES))
        self.assertEqual(argv[-1], "-")
        self.assertNotIn("ИНСТРУКЦИЯ", rec["stdin"])
        self.assertNotIn("ИНСТРУКЦИЯ", str(argv))
        self.assertIn("ИНСТРУКЦИЯ", rec["instruction"])
        self.assertIn("ПАКЕТ", rec["stdin"])
        self.assertEqual(rec["cwd_entries"], [])
        self.assertEqual(rec["codex_home"], str(self.home))
        for secret in ("ROUTERAI_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "PYTHONPATH"):
            self.assertNotIn(secret, rec["env"])
        # схема ответа в строгой форме
        schema = rec["schema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["required"]), {"findings", "limitations", "unverified_parts"})
        # временная папка попытки удалена
        self.assertFalse(Path(rec["cwd"]).exists())

    def test_consult_prefers_bundled_model(self):
        profile = MC.CodexProfile(name="consult", direct_tools=True)
        with patch.object(MC, "desktop_model_record") as desktop:
            r = self.run_chat(START + [agent(json.dumps(GOOD)), DONE], profile=profile)
        desktop.assert_not_called()
        self.assertEqual(r.status, "received")
        self.assertEqual(r.diagnostics["catalog_source"], "bundled")

    def test_consult_uses_only_exact_desktop_record_in_checker_home(self):
        cache = self.dir / ".codex" / "models_cache.json"
        cache.parent.mkdir()
        model = {"slug": "gpt-test-astra", "supported_reasoning_levels": [{"effort": "high"}],
                 "tool_mode": "code_mode_only", "shell_type": "local"}
        cache.write_text(json.dumps({"identity": "private", "models": [
            {**model, "slug": "gpt-test-astra-other"}, model]}), encoding="utf-8")
        profile = MC.CodexProfile(name="consult_wiki_ro", direct_tools=True)
        with patch.object(MC, "bundled_model_record", return_value=None), \
                patch.object(Path, "home", return_value=self.dir):
            r = self.run_chat(START + [agent(json.dumps(GOOD)), DONE], profile=profile)
        self.assertEqual(r.status, "received")
        self.assertEqual(r.diagnostics["catalog_source"], "desktop_cache")
        rec = self.record()
        self.assertEqual(rec["codex_home"], str(self.home))
        self.assertEqual(rec["catalog"], {"models": [{**model, **MC.DIRECT_TOOL_FIELDS}]})
        self.assertEqual(rec["argv"][rec["argv"].index("-m") + 1], model["slug"])

    def test_consult_missing_invalid_or_incompatible_cache_not_sent(self):
        cache = self.dir / ".codex" / "models_cache.json"
        cache.parent.mkdir()
        profile = MC.CodexProfile(name="consult", direct_tools=True)
        wrong_name = {"slug": "GPT-test-astra", "supported_reasoning_levels": [{"effort": "high"}]}
        wrong_effort = {"slug": "gpt-test-astra", "supported_reasoning_levels": [{"effort": "low"}]}
        with patch.object(MC, "bundled_model_record", return_value=None), \
                patch.object(Path, "home", return_value=self.dir):
            for content in (None, "{", '{"models": null}',
                            json.dumps({"models": [None, wrong_name, wrong_effort]})):
                with self.subTest(content=content):
                    if content is not None:
                        cache.write_text(content, encoding="utf-8")
                    r = self.run_chat([], profile=profile)
                    self.assertEqual(r.status, "not_sent")
                    self.assertEqual(r.diagnostics["error_type"], "CatalogUnavailable")
                    self.assertFalse(self.rec.exists())

    def test_other_profiles_do_not_read_desktop_cache(self):
        with patch.object(MC, "bundled_model_record", return_value=None), \
                patch.object(MC, "desktop_model_record") as desktop:
            r = self.run_chat([], profile=MC.CodexProfile(name="graphics", direct_tools=True))
        desktop.assert_not_called()
        self.assertEqual(r.status, "not_sent")

    def test_invalid_json(self):
        r = self.run_chat(START + [agent("не JSON {"), DONE])
        self.assertEqual(r.status, "received")
        obj, diag = parse_json_diagnostic(r.text)
        self.assertIsNone(obj)
        self.assertEqual(diag["error_type"], "MissingObject")

    def test_incomplete_answer(self):
        # завершённый ход без финального сообщения и без файла -o
        r = self.run_chat(START + [DONE])
        self.assertEqual((r.status, r.text), ("received", None))
        self.assertEqual(r.diagnostics["error_type"], "EmptyContent")
        self.assertTrue(r.detail.startswith("ответ непригоден"))
        # JSON без обязательного поля — непригоден по схеме вызывающего
        r = self.run_chat(START + [agent('{"limitations": []}'), DONE])
        obj, _ = parse_json_diagnostic(r.text)
        self.assertEqual(review_schema_error(obj)["path"], "$.findings")
        # текст только в файле -o: берётся оттуда
        r = self.run_chat(START + [["last", json.dumps(GOOD)], DONE])
        self.assertEqual((r.status, r.diagnostics.get("text_source")),
                         ("received", "last_message_file"))

    def test_missing_cli(self):
        with patch.object(MC, "find_codex", return_value=None):
            r = chat(self.svc(), [{"role": "system", "content": "s"}, {"role": "user", "content": "x"}], output_schema=REVIEW_SCHEMA)
        self.assertEqual((r.status, r.diagnostics["error_type"]), ("not_sent", "CliNotFound"))
        # явный путь к несуществующему файлу
        cs = CodexSettings("m", "high", str(self.home), 272000, 95, 200000,
                           executable=str(self.dir / "nope.exe"))
        self.assertIsNone(MC.find_codex(cs))
        # поиск самой свежей сборки в %LOCALAPPDATA%/OpenAI/Codex/bin/<hash>/
        name = "codex.exe" if os.name == "nt" else "codex"
        bins = self.dir / "lad" / "OpenAI" / "Codex" / "bin"
        old, new = bins / "aaaa" / name, bins / "bbbb" / name
        for i, p in enumerate((old, new)):
            p.parent.mkdir(parents=True)
            p.write_bytes(b"")
            os.utime(p, (1_000_000 + i * 1000, 1_000_000 + i * 1000))
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.dir / "lad")}):
            self.assertEqual(MC.find_codex(CodexSettings("m", "high", str(self.home), 272000,
                                                         95, 200000)), [str(new)])
        # процесс не запустился
        with patch.object(MC, "find_codex", return_value=[str(self.dir / "missing.exe")]):
            r = chat(self.svc(), [{"role": "system", "content": "s"}, {"role": "user", "content": "x"}])
        self.assertEqual((r.status, r.diagnostics["stage"]), ("not_sent", "process_start"))

    def test_not_logged_in(self):
        (self.home / "auth.json").unlink()
        r = self.run_chat(START + [agent(json.dumps(GOOD)), DONE])
        self.assertEqual((r.status, r.diagnostics["error_type"]), ("not_sent", "NotLoggedIn"))
        self.assertFalse(self.rec.exists())  # процесс не запускался

    def test_exit_before_turn(self):
        r = self.run_chat([ev("thread.started", thread_id="t1"),
                           ["stderr", "Error: Not logged in. Run codex login"]], exit_code=1)
        self.assertEqual((r.status, r.diagnostics["error_type"]), ("not_sent", "Auth"))

    def test_cut_after_send(self):
        r = self.run_chat(START + [["raw", '{"type":"item.started","item":{"type":"agent_me']],
                          exit_code=1)
        self.assertEqual((r.status, r.diagnostics["error_type"]), ("unknown", "NoTerminalEvent"))
        self.assertEqual(r.diagnostics["bad_lines"], 1)
        # одиночное событие error (переподключение) без turn.failed — не окончательный отказ
        r = self.run_chat(START + [ev("error", message="Reconnecting... 1/5")], exit_code=1)
        self.assertEqual(r.status, "unknown")
        r = self.run_chat(START + [ev("error", message="Reconnecting... 1/5"),
                                   agent(json.dumps(GOOD)), DONE])
        self.assertEqual(r.status, "received")

    def test_service_failure(self):
        r = self.run_chat(START + [ev("error", message="usage limit reached"),
                                   ev("turn.failed", error={"message": "You've hit your usage limit"})],
                          exit_code=1)
        self.assertEqual((r.status, r.diagnostics["error_type"]), ("error", "UsageLimit"))
        self.assertNotIn("usage limit", r.detail)  # текст сервиса не переносится
        r = self.run_chat(START + [ev("turn.failed", error={"message": "maximum context length"})],
                          exit_code=1)
        self.assertEqual((r.status, r.diagnostics["error_type"]), ("error", "ContextLength"))

    def test_timeout_kills_tree(self):
        pid_file = self.dir / "child.pid"
        start = time.monotonic()
        r = self.run_chat(START + [["child", str(pid_file)], ["sleep", 120]],
                          svc=self.svc(timeout=3))
        self.assertLess(time.monotonic() - start, 60)
        self.assertEqual((r.status, r.diagnostics["error_type"]), ("unknown", "Timeout"))
        self.assertTrue(r.diagnostics["process_tree_killed"])
        child = int(pid_file.read_text())
        deadline = time.monotonic() + 10
        while alive(child) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(alive(child), "потомок подставного процесса не остановлен")

    def test_request_user_input(self):
        for item in ({"type": "request_user_input", "id": "i2"},
                     {"type": "tool_call", "name": "request_user_input", "id": "i2"}):
            with self.subTest(item=item["type"]):
                r = self.run_chat(START + [ev("item.completed", item=item),
                                           agent(json.dumps(GOOD)), DONE])
                self.assertEqual((r.status, r.text), ("received", None))
                self.assertEqual(r.diagnostics["error_type"], "RequestUserInput")
        # прочие инструменты вне профиля тоже делают ответ непригодным
        r = self.run_chat(START + [ev("item.completed", item={"type": "command_execution"}),
                                   agent(json.dumps(GOOD)), DONE])
        self.assertEqual((r.text, r.diagnostics["error_type"]), (None, "UnexpectedTool"))
        # MCP-операция, разрешённая профилем, ответ не портит
        prof = MC.CodexProfile(name="wiki_ro", config_overrides=('mcp_servers.wiki_ro.required=true',),
                               allowed_mcp_tools=frozenset({("wiki_ro", "wiki_page_read")}))
        r = self.run_chat(START + [ev("item.completed", item={"type": "mcp_tool_call",
                                   "server": "wiki_ro", "tool": "wiki_page_read"}),
                                   agent(json.dumps(GOOD)), DONE], profile=prof)
        self.assertEqual(r.status, "received")
        self.assertIsNotNone(r.text)
        self.assertIn("mcp_servers.wiki_ro.required=true", self.record()["argv"])
        r = self.run_chat(START + [ev("item.completed", item={"type": "mcp_tool_call",
                                   "server": "wiki_ro", "tool": "wiki_page_write"}),
                                   agent(json.dumps(GOOD)), DONE], profile=prof)
        self.assertIsNone(r.text)

    # ------------------------------------------------------------ размер

    def test_size_limits(self):
        svc = self.svc()
        small = [{"role": "system", "content": "s"}, {"role": "user", "content": "x" * 1000}]
        self.assertIsNone(estimate_request_tokens(svc, small)["over_limit"])
        # материалы ≈ 200 001 токенов по оценке «символы/2» — больше потолка
        big = [{"role": "system", "content": "s"}, {"role": "user", "content": "x" * 400_002}]
        est = estimate_request_tokens(svc, big)
        self.assertIn("потолка", est["over_limit"])
        r = self.run_chat([], messages=big)
        self.assertEqual((r.status, r.diagnostics["error_type"]), ("not_sent", "LimitExceeded"))
        self.assertFalse(self.rec.exists())
        # материалы в пределах потолка, но весь запрос с резервом не помещается в окно
        tight = self.svc(window=240000)
        msgs = [{"role": "system", "content": "y" * 40000},
                {"role": "user", "content": "x" * 380000}]
        est = estimate_request_tokens(tight, msgs)
        self.assertIn("эффективного окна", est["over_limit"])
        self.assertEqual(est["effective_window_tokens"], 228000)

    def test_instruction_file_and_failures(self):
        text = 'Путь "C\x3a\\папка с пробелами\\тест" — 📝' * 1800
        messages = [{"role": "developer", "content": text}, {"role": "user", "content": "данные"}]
        with patch.object(tempfile, "tempdir", str(self.dir / "тест CLI")):
            Path(tempfile.tempdir).mkdir()
            reply = self.run_chat(START + [agent("{}"), DONE], messages=messages)
        self.assertEqual(reply.status, "received")
        rec = self.record()
        self.assertEqual(rec["instruction"], MC.prepare(messages).instruction)
        self.assertEqual(rec["stdin"], "данные")
        self.assertFalse(Path(rec["cwd"]).parent.exists())
        self.rec.unlink()
        for bad in (messages[:1], messages[1:], messages[::-1],
                    [dict(messages[0], content=" "), messages[1]],
                    [messages[0], dict(messages[1], content="")]):
            reply = self.run_chat([], messages=bad)
            self.assertEqual((reply.status, reply.diagnostics["error_type"]),
                             ("not_sent", "InstructionInvalid"))
        with patch.object(Path, "write_bytes", side_effect=OSError):
            reply = self.run_chat([])
        self.assertEqual((reply.status, reply.diagnostics["error_type"]),
                         ("not_sent", "InstructionFileError"))
        self.assertFalse(self.rec.exists())

    def test_usage_last_snapshot(self):
        usage = {"input_tokens": 420, "cached_input_tokens": 160, "output_tokens": 17}
        reply = self.run_chat(START + [agent("{}"), DONE, ev("turn.completed", usage=usage)])
        self.assertEqual(reply.usage, usage)

    def test_strict_schema(self):
        from mcp_ingest_audit.checker import GRADES_SCHEMA

        def check(s, path="$"):
            types = s["type"] if isinstance(s["type"], list) else [s["type"]]
            if "object" in types:
                self.assertIs(s["additionalProperties"], False, path)
                self.assertEqual(set(s["required"]), set(s["properties"]), path)
                for k, v in s["properties"].items():
                    check(v, path + "." + k)
            if "items" in s:
                check(s["items"], path + "[]")
            self.assertNotIn("minLength", s)
        for schema in (REVIEW_SCHEMA, SECOND_OPINION_SCHEMA, GRADES_SCHEMA):
            check(MC.strict_output_schema(schema))
        loc = MC.strict_output_schema(REVIEW_SCHEMA)["properties"]["findings"]["items"]
        self.assertEqual(loc["properties"]["location"]["type"], "string")
        # ответ по строгой схеме проходит проверку вызывающего
        ok = {"findings": [{"category": "grounding", "location": "файл, строка 3",
                            "basis_ref": "result:result.md", "excerpt": "цитата",
                            "claim_or_fragment": "c", "basis": "b", "reason": "r",
                            "consequence": "c"}], "limitations": [], "unverified_parts": []}
        self.assertIsNone(review_schema_error(ok))

    # ------------------------------------------------------------ конфигурация

    def test_config(self):
        cfg = self.dir / "servers.yaml"
        base = f"""schema_version: 1
storage:
  root: '{self.dir}'
providers:
  routerai:
    protocol: openai_chat_completions
    url: https://example.invalid/v1
    api_key_env: ROUTERAI_API_KEY
  codex:
    protocol: codex_cli
    model: gpt-6.2-astra
    reasoning_effort: high
    codex_home: '%LOCALAPPDATA%\\product-agent\\codex_home'
    context_window_tokens: 272000
    effective_context_window_percent: 95
    materials_limit_tokens: 200000
services:
  web_search:
    provider: routerai
    model: test/model
    generation: {{max_tokens: 1000}}
    response_reserve_tokens: 2000
    timeout_seconds: 180
    verified_filters: []
  checker:
    limits: {{verify_attempts_per_task: 3, lint_script_runs_per_ingest: 3}}
    provider: codex
    generation: {{max_tokens: 32000}}
    context_tokens: 300000
    response_reserve_tokens: 32000
    timeout_seconds: 1800
  project:
    calculation: {{timeout_seconds: 300, output_limit_bytes: 65536}}
"""
        cfg.write_text(base, encoding="utf-8")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.dir)}):
            os.environ.pop("CHECKER_MODEL", None)
            c = load("checker", cfg)
            self.assertIsNone(c.checker_problem)
            s = c.checker
            self.assertEqual((s.model, s.provider.protocol, s.timeout_seconds),
                             ("gpt-6.2-astra", "codex_cli", 1800.0))
            self.assertEqual(s.context_tokens, 258400)  # min(300000, 272000 × 95 %)
            self.assertEqual(s.provider.codex.codex_home,
                             str(self.dir) + "\\product-agent\\codex_home")
            self.assertEqual(s.provider.codex.reasoning_effort, "high")
            # web_search через codex_cli не допускается
            cfg.write_text(base.replace("  web_search:\n    provider: routerai",
                                        "  web_search:\n    provider: codex"), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load("web_search", cfg)
            for old, new in (("reasoning_effort: high", "reasoning_effort: extreme"),
                             ("materials_limit_tokens: 200000", "materials_limit_tokens: 260000"),
                             ("    model: gpt-6.2-astra\n", ""),
                             ("codex_home: '%LOCALAPPDATA%", "codex_home: 'relative")):
                cfg.write_text(base.replace(old, new), encoding="utf-8")
                c = load("checker", cfg)
                self.assertIsNone(c.checker, old)
                self.assertIsNotNone(c.checker_problem, old)
            # аудит: модель из провайдера, CHECKER_MODEL не нужна
            cfg.write_text(base, encoding="utf-8")
            audit = self.dir / "ingest-audit.yaml"
            audit.write_text(f"schema_version: 1\nprovider_profile: '{cfg}'\n", encoding="utf-8")
            from mcp_ingest_audit.common import load_settings
            st = load_settings(audit)
            self.assertEqual((st.model, st.service.provider.protocol),
                             ("gpt-6.2-astra", "codex_cli"))


class VerifyIntegration(unittest.TestCase):
    """result_verify целиком: намерение → подставной codex → исход и вердикт в журнале."""

    def setUp(self):
        self.enterContext(patch.object(MC, "verified_cli", return_value=True))
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-codex-verify-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        T.make_vault(self.root)
        self.helper = CodexTests("test_config")
        self.helper.tmp = self.tmp
        self.helper.dir = self.root
        self.helper.home = self.root / "codex_home"
        self.helper.home.mkdir()
        (self.helper.home / "auth.json").write_text("{}", encoding="utf-8")
        self.helper.rec = self.root / "record.json"
        self.ctx = K.CheckerCtx(self.root, T.RULES, model=self.helper.svc(timeout=3))
        self.tid = "T-20261107-001"
        td = self.root / "workspace/tasks" / self.tid
        td.mkdir(parents=True)
        p = td / "result.md"
        p.write_text("# Итог\n\nКраткий результат без чисел.\n", encoding="utf-8", newline="")
        files = [{"role": "primary", "relative_name": p.name, "sha256": T.sha256_file(p)}]
        self.sha = content_sha256(files)
        card = Card("# T\n\n## Цель\nЦель\n\n## Уровень\nL1\n")
        (td / "task_card.md").write_text(card.with_server(SEC_RESULT, {
            "files": files, "content_sha256": self.sha, "basis_references": []}),
            encoding="utf-8", newline="")

    def verify(self, steps, exit_code=0):
        cmd = self.helper.fake(steps, exit_code)
        run_op(K.review_extend, self.ctx, "verify", self.tid, "Тестовое разрешение")
        with patch.object(MC, "find_codex", return_value=cmd):
            return run_op(K.result_verify, self.ctx, self.tid, self.sha)

    def test_unverified_cli_runs_only_scripts(self):
        with patch.object(MC, "verified_cli", return_value=False):
            result = self.verify([])
        coverage = result["data"]["coverage"]
        self.assertEqual(coverage["script_checks"]["status"], "passed")
        self.assertEqual(coverage["model_check"]["request"], "not_sent")
        self.assertIn("UnverifiedCli", personal_path(self.ctx.journal_path).read_text(encoding="utf-8"))
        self.assertFalse(self.helper.rec.exists())

    def test_verify_paths(self):
        r = self.verify(START + [agent(json.dumps(GOOD)), DONE])
        self.assertEqual(r["data"]["verdict"], "passed", r)
        self.assertEqual(r["data"]["coverage"]["model_check"]["status"], "completed")
        journal = personal_path(self.ctx.journal_path).read_text(encoding="utf-8")
        self.assertIn('"protocol":"codex_cli"', journal.replace(" ", ""))
        self.assertNotIn("ПАКЕТ", journal)
        r = self.verify(START + [agent("не JSON"), DONE])
        check = r["data"]["coverage"]["model_check"]
        self.assertEqual((check["status"], check["request"]), ("incomplete", "received"))
        self.assertEqual(r["data"]["verdict"], "passed_with_notes")
        r = self.verify(START + [ev("item.completed", item={"type": "request_user_input"}),
                                 agent(json.dumps(GOOD)), DONE])
        self.assertEqual(r["data"]["coverage"]["model_check"]["diagnostics"]["error_type"],
                         "RequestUserInput")
        self.assertEqual(r["data"]["verdict"], "passed_with_notes")
        r = self.verify(START + [["sleep", 120]])
        self.assertEqual(T.code(r), "outcome_unknown", r)


if __name__ == "__main__":
    unittest.main()
