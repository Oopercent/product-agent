"""Проверки сервера проверок: скриптовый lint, связка ingest → checker, модельная часть
с подставным шлюзом, лимиты и неизвестный исход, review_*, HTTP и MCP.

Временный корень; внешние вызовы не выполняются (подставной post).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

# Адресный режим: запрет сети действует ещё до импорта кода серверов.
FOCUSED = any(arg in sys.argv for arg in ("--web-basis-regression", "--budget-link-regression"))
FOCUSED_TMP = None
if FOCUSED:
    import socket
    from testsupport.paths import clean_guarded_fixture

    def no_network(*args, **kwargs):
        raise AssertionError("сеть заблокирована адресной проверкой")

    socket.create_connection = no_network
    socket.getaddrinfo = no_network
    for method in ("connect", "connect_ex", "bind", "sendto", "sendmsg"):
        if hasattr(socket.socket, method):
            setattr(socket.socket, method, no_network)
    FOCUSED_TMP = Path(tempfile.mkdtemp(prefix="product-agent-test-")).resolve()
    tools_dir = Path(__file__).resolve().parents[2]
    vault_dir = Path(os.environ["KNOWLEDGE_ROOT"])

    def below(path, parent):
        return path == parent or parent in path.parents

    def guarded_path(value, writing=False):
        if not isinstance(value, (str, bytes, os.PathLike)):
            return
        path = Path(os.fsdecode(value)).resolve()
        if writing and not below(path, FOCUSED_TMP):
            raise AssertionError("запись вне временного каталога заблокирована")
        if below(path, vault_dir) and not below(path, tools_dir):
            raise AssertionError("доступ к рабочим данным vault заблокирован")

    def isolated_io(event, args):
        if event.startswith("socket.") and event in (
                "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto"):
            no_network()
        if event == "open":
            mode, flags = args[1], args[2]
            writing = bool(mode and any(c in mode for c in "wax+")) or bool(
                flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            guarded_path(args[0], writing)
        elif event in ("os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime"):
            guarded_path(args[0], True)
        elif event in ("os.rename", "os.link", "os.symlink"):
            guarded_path(args[0], True)
            guarded_path(args[1], True)
        elif event in ("os.listdir", "os.scandir"):
            guarded_path(args[0])
        elif event in ("subprocess.Popen", "os.system", "os.startfile"):
            raise AssertionError("дочерние процессы заблокированы")

    sys.addaudithook(isolated_io)
    tempfile.tempdir = str(FOCUSED_TMP)

HERE = Path(__file__).resolve().parent
SRV = HERE.parent

import httpx  # noqa: E402

from mcp_checker import checker_server as CS  # noqa: E402
from wikicore.areas.checks import checkops as K
from wikicore.areas.wiki import ingest, pageread, pagewrite  # noqa: E402
from wikicore.base.config import ModelService, Provider  # noqa: E402
from wikicore.base.errors import run_op  # noqa: E402
from wikicore.base.fsutil import sha256_file  # noqa: E402
from wikicore.formats.journal import parse_journal  # noqa: E402
from testsupport.checker_stub import CheckerClient  # noqa: E402
from wikicore.areas.wiki.project_base import Ctx  # noqa: E402

RULES = Path(os.environ["KNOWLEDGE_ROOT"]) / "workspace/config/lint.yaml"
KEY_ENV = "AGENT_TEST_MODEL_KEY"
KEY = "sk-test-not-a-real-key-123"
FAILS: list[str] = []
COUNT = 0


def check(name, cond, detail=""):
    global COUNT
    COUNT += 1
    if not cond:
        FAILS.append(name)
        print(f"FAIL {name} {detail}"[:2500])


def code(r):
    return (r.get("error") or {}).get("code")


class Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._b = body

    def json(self):
        if self._b is None:
            raise ValueError
        return self._b


class FakeModel:
    """Подставной шлюз модели: режимы empty | timeout | refused."""

    def __init__(self):
        self.mode = "empty"
        self.calls = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        if self.mode == "timeout":
            raise httpx.ReadTimeout("timeout")
        if self.mode == "refused":
            raise httpx.ConnectError("refused")
        content = '```json\n{"findings": []}\n```'
        return Resp(200, {"choices": [{"message": {"content": content}}],
                          "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                    "total_tokens": 15}})


SUM = """---
status: draft
sources: [raw/a/spec.md]
---
# Спецификация

## Раздел

Текст.
"""

DEF = """---
status: draft
aliases: [Клиент]
sources: [SUM-0001-spec]
---
# Клиент

Клиент — тот, кто платит 42 ([[SUM-0001-spec#Раздел]], раздел Спец, «{exc}»).
"""


def model_service(ctx_tokens=100000):
    prov = Provider("routerai", "openai_chat_completions", "https://example.invalid/v1", KEY_ENV)
    return ModelService(provider=prov, model="test/checker", generation={"max_tokens": 1000},
                        context_tokens=ctx_tokens, response_reserve_tokens=2000,
                        timeout_seconds=30.0, extra={"limits": {}})


def focused_main():
    import re
    from unittest.mock import patch
    from wikicore.formats.lintrules import Rules

    rules = Rules(
        page_name_re=re.compile(r"^(DEF|CON|ENT|SUM|CMP|SYN)-[0-9]{4}-[a-z0-9]+(-[a-z0-9]+)*\.md$"),
        kind_statuses={k: ["draft", "superseded"] + (["approved"] if k == "DEF" else [])
                       for k in ("DEF", "CON", "ENT", "SUM", "CMP", "SYN")},
        approvable={"DEF"}, overview_name="overview.md", overview_statuses=["draft", "superseded"],
        service_files=["index.md", "graph.json", "SOURCES.md", "log.md"],
        required=["status", "sources"], optional=["aliases"],
        required_if_superseded=["superseded_by"], script_runs=3,
        formats=["md", "txt", "csv", "xlsx", "pdf", "docx"], raw={})
    try:
        with patch.object(K, "load_rules", return_value=rules), \
                patch("wikicore.areas.wiki.project_base.load_rules", return_value=rules), \
                patch("httpx.post", side_effect=no_network), \
                patch("httpx.Client.send", side_effect=no_network), \
                patch("httpx.AsyncClient.send", side_effect=no_network):
            os.environ[KEY_ENV] = KEY
            for action in (lambda: socket.create_connection(("example.invalid", 443)),
                           lambda: httpx.post("https://example.invalid")):
                try:
                    action()
                except AssertionError:
                    check("focused network guard", True)
                else:
                    check("focused network guard", False)
            try:
                (tools_dir.parent / "config/lint.yaml").read_bytes()
            except AssertionError:
                check("focused vault read guard", True)
            else:
                check("focused vault read guard", False)
            if "--budget-link-regression" in sys.argv:
                budget_link_checks(FOCUSED_TMP / "budget-links")
                cancellation_checker_checks(FOCUSED_TMP / "cancel-regression")
            else:
                web_citation_checks(FOCUSED_TMP / "web-citations")
                web_page_checks(FOCUSED_TMP / "web-pages")
    finally:
        clean_guarded_fixture(FOCUSED_TMP)
    print(f"checks: {COUNT}, failed: {len(FAILS)}")
    sys.exit(1 if FAILS else 0)


def main():
    if FOCUSED:
        focused_main()
        return
    tmp = Path(tempfile.mkdtemp(prefix="product-agent-test-"))
    try:
        run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"checks: {COUNT}, failed: {len(FAILS)}")
    sys.exit(1 if FAILS else 0)


def bridge(cctx):
    """post для CheckerClient: направляет запрос в обработчик checker без сети."""
    def post(url, json=None, headers=None, timeout=None):
        if url.endswith("/ingest_lint_run"):
            out = run_op(K.ingest_lint_run, cctx, json.get("ingest_id"),
                         json.get("expected_pages_sha256"))
        else:
            out = run_op(K.wiki_lint_run, cctx, json.get("scope", "all"))
        return Resp(200, out)
    return post


def make_vault(root: Path):
    (root / "workspace/config").mkdir(parents=True, exist_ok=True)
    (root / "workspace/config/lint.yaml").write_bytes(RULES.read_bytes())
    for d in ("raw/a", "wiki", "workspace/verdicts", "workspace/decisions",
              "workspace/tasks", "workspace/approved_copies"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "raw/a/spec.md").write_text("# Спец\n\nОпределение клиента: 42.\n",
                                        encoding="utf-8")


def do_ingest(pctx, root, exc):
    sha = sha256_file(root / "raw/a/spec.md")
    r = run_op(ingest.ingest_begin, pctx, [{"path": "raw/a/spec.md", "expected_sha256": sha}])
    iid = r["data"]["ingest_id"]
    r1 = run_op(pagewrite.wiki_page_create, pctx, iid, "SUM", "spec", SUM)
    r2 = run_op(pagewrite.wiki_page_create, pctx, iid, "DEF", "klient", DEF.format(exc=exc))
    return iid, r, r1, r2


def run(tmp: Path):
    os.environ[KEY_ENV] = KEY
    fake = FakeModel()

    # ======================================================= 1. без модели
    root = tmp / "v1"
    make_vault(root)
    cctx = K.CheckerCtx(root, RULES, model=None, model_problem="профиль не задан",
                        limits={"lint_script_runs_per_ingest": 3})
    pctx = Ctx(root, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=bridge(cctx)))
    iid, r0, r1, r2 = do_ingest(pctx, root, "Определение клиента: 42.")
    check("v1 setup", r0["outcome"] == r1["outcome"] == r2["outcome"] == "completed",
          json.dumps([r0, r1, r2], ensure_ascii=False))
    r = run_op(ingest.ingest_finish, pctx, iid)
    check("v1 finish completed", r["outcome"] == "completed", json.dumps(r, ensure_ascii=False))
    js = parse_journal(cctx.journal_path)
    vs = [x for x in js.records if x["type"] == "verdict"]
    check("v1 verdict recorded", len(vs) == 1 and vs[0]["scope"] == "ingest"
          and vs[0]["target_id"] == iid, json.dumps(js.records, ensure_ascii=False)[:2000])
    if vs:
        v = vs[0]
        check("v1 script-only lint → passed", v["verdict"] == "passed"
              and v["coverage"]["model_check"]["status"] == "not_requested"
              and v["coverage"]["calculation_reexecuted"] is False, json.dumps(v, ensure_ascii=False))
        check("v1 citation verified", v["coverage"]["script_checks"]["excerpts_verified"] == 1,
              json.dumps(v["coverage"], ensure_ascii=False))
        check("v1 no model send", not any(x.get("event") == "model_send" for x in js.records))
        rid = v["review_id"]
        rr = run_op(K.review_read, cctx, rid)
        check("v1 review_read", rr["outcome"] == "completed" and rr["data"]["verdict"] ==
              "passed", json.dumps(rr, ensure_ascii=False))
        rs = run_op(K.review_status, cctx, rid)
        check("v1 review_status", rs["data"]["status"] == "verdict_recorded"
              and rs["data"]["attempts"]["used"] == 1, json.dumps(rs, ensure_ascii=False))
    # ручной lint всей wiki
    r = run_op(K.wiki_lint_run, cctx)
    check("wiki_lint passed", r["outcome"] == "completed" and r["data"]["verdict"] in
          ("passed", "passed_with_notes") and
          r["data"]["coverage"]["model_check"]["status"] == "not_requested",
          json.dumps(r, ensure_ascii=False)[:2000])
    # искажённая выдержка в wiki → failed при ручном lint
    p = root / "wiki" / "DEF-0002-klient.md"
    good = p.read_bytes()
    p.write_bytes(good.replace("клиента: 42".encode(), "клиента: 43".encode()))
    r = run_op(K.wiki_lint_run, cctx)
    check("wiki_lint excerpt mismatch failed", r["data"]["verdict"] == "failed" and any(
        f.get("category") == "grounding" for f in r["data"]["findings"]),
        json.dumps(r, ensure_ascii=False)[:2000])
    p.write_bytes(good)
    r = run_op(K.wiki_lint_run, cctx, "pages")
    check("wiki_lint scope", code(r) == "invalid_argument")

    # ======================================================= 2. модель настроена — ingest без неё
    root = tmp / "v2"
    make_vault(root)
    cctx = K.CheckerCtx(root, RULES, model=model_service(), post=fake,
                        limits={"lint_script_runs_per_ingest": 2})
    pctx = Ctx(root, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=bridge(cctx)))
    iid, *_ = do_ingest(pctx, root, "Определение клиента: 42.")
    n_calls = len(fake.calls)
    r = run_op(ingest.ingest_finish, pctx, iid)
    check("v2 finish script-only", r["outcome"] == "completed", json.dumps(r, ensure_ascii=False))
    check("v2 no model call", len(fake.calls) == n_calls)
    js = parse_journal(cctx.journal_path)
    ev = [x.get("event") or x["type"] for x in js.records]
    check("v2 journal order", ev == ["script_run", "verdict"], str(ev))
    v = [x for x in js.records if x["type"] == "verdict"][-1]
    check("v2 verdict passed", v["verdict"] == "passed" and
          v["findings_count"]["model"] == 0 and v["model"] is None, json.dumps(v, ensure_ascii=False))
    check("v2 no passed_with_notes", r["data"]["lint"]["verdict"] in ("passed", "failed"))
    # Прежняя запись ingest с модельной частью читается как есть, отметки работают.
    from wikicore.areas.checks.reviewlog import append as jappend
    rid = "RV-20000101-001"
    jappend(cctx.journal_path, js, [
        {"type": "attempt", "event": "script_run", "scope": "ingest", "target_id": iid,
         "review_id": rid, "versions": v["versions"], "result": "passed"},
        {"type": "attempt", "event": "model_send", "scope": "ingest", "target_id": iid,
         "review_id": rid, "versions": v["versions"], "model": {"model": "old/model"}},
        {"type": "attempt", "event": "model_outcome", "scope": "ingest", "target_id": iid,
         "review_id": rid, "status": "received"},
        {"type": "finding", "review_id": rid, "finding_id": "M1", "origin": "model",
         "category": "grounding", "claim_or_fragment": "42", "reason": "старое замечание"},
        {"type": "verdict", "review_id": rid, "scope": "ingest", "target_id": iid,
         "versions": v["versions"], "verdict": "passed_with_notes",
         "coverage": {"model_check": {"status": "completed", "request": "received"}},
         "findings_count": {"model": 1}}])
    rr = run_op(K.review_read, cctx, rid)
    check("v2 legacy read as is", rr["data"]["verdict"] == "passed_with_notes" and
          rr["data"]["model_request"] == "received" and
          rr["data"]["findings"][0]["finding_id"] == "M1", json.dumps(rr, ensure_ascii=False))
    raw_journal = cctx.journal_path.read_text(encoding="utf-8")
    check("v2 key not in journal", KEY not in raw_journal)
    r = run_op(K.review_mark, cctx, rid, "M1", "ложно", "")
    check("mark needs statement", code(r) == "confirmation_required")
    r = run_op(K.review_mark, cctx, rid, "M9", "верно", "Владелец: верно")
    check("mark unknown finding", code(r) == "not_found")
    r = run_op(K.review_mark, cctx, rid, "M1", "ложно", "Владелец: замечание ложное")
    check("mark ok", r["outcome"] == "completed" and r["data"]["mark"] == "false", str(r))
    rr = run_op(K.review_read, cctx, rid)
    m1 = [f for f in rr["data"]["findings"] if f["finding_id"] == "M1"][0]
    check("mark visible", (m1.get("owner_mark") or {}).get("mark") == "false", str(m1))
    rr = run_op(K.review_read, cctx, rid)
    check("v2 legacy verdict unchanged after mark", rr["data"]["verdict"] == "passed_with_notes")
    # повтор той же версии: вердикт берётся из журнала, модель не вызывается
    n = len(fake.calls)
    r = run_op(K.ingest_lint_run, cctx, iid, v["versions"]["pages_sha256"])
    check("lint reuse same version", r["data"].get("reused") and len(fake.calls) == n, str(r))

    # ======================================================= 3. прежний неизвестный исход и лимиты
    root = tmp / "v3"
    make_vault(root)
    cctx = K.CheckerCtx(root, RULES, model=model_service(), post=fake,
                        limits={"lint_script_runs_per_ingest": 2})
    pctx = Ctx(root, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=bridge(cctx)))
    iid, *_ = do_ingest(pctx, root, "Определение клиента: 42.")
    # Неизвестный модельный исход ingest из прежней версии сервера.
    js = parse_journal(cctx.journal_path)
    rid = "RV-20000101-001"
    jappend(cctx.journal_path, js, [
        {"type": "attempt", "event": "script_run", "scope": "ingest", "target_id": iid,
         "review_id": rid, "versions": {"pages_sha256": "1" * 64}, "result": "passed"},
        {"type": "attempt", "event": "model_send", "scope": "ingest", "target_id": iid,
         "review_id": rid, "versions": {"pages_sha256": "1" * 64}}])
    rs = run_op(K.review_status, cctx, rid)
    check("v3 legacy status unknown", rs["data"]["status"] == "unknown", str(rs))
    n = len(fake.calls)
    r = run_op(K.review_extend, cctx, "ingest", iid, "")
    check("extend needs statement", code(r) == "confirmation_required")
    r = run_op(K.review_extend, cctx, "ingest", iid, "Владелец: разрешаю ещё один запуск")
    check("extend ok", r["outcome"] == "completed" and r["data"]["attempts"]["allowed"] == 3, str(r))
    r = run_op(ingest.ingest_finish, pctx, iid)
    check("v3 legacy unknown does not block script lint",
          r["outcome"] == "completed" and len(fake.calls) == n, json.dumps(r, ensure_ascii=False))
    rs = run_op(K.review_status, cctx, rid)
    check("v3 legacy unknown kept", rs["data"]["status"] == "unknown", str(rs))
    js = parse_journal(cctx.journal_path)
    check("v3 script runs counted", sum(1 for x in js.records if x.get("event") ==
                                        "script_run") == 2)
    # прямой вызов ingest_lint_run с другой версией набора
    r = run_op(K.ingest_lint_run, cctx, iid, "0" * 64)
    check("lint version conflict", code(r) == "version_conflict", str(r))
    # прямые вызовы для лимита
    root4 = tmp / "v4"
    make_vault(root4)
    c4 = K.CheckerCtx(root4, RULES, model=model_service(), post=fake,
                      limits={"lint_script_runs_per_ingest": 1})
    p4 = Ctx(root4, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=bridge(c4)))
    iid4, *_ = do_ingest(p4, root4, "Определение клиента: 99.")  # выдержки нет в источнике
    r = run_op(ingest.ingest_finish, p4, iid4)
    check("v4 failed lint not closed", r["outcome"] != "completed", json.dumps(r, ensure_ascii=False))
    js = parse_journal(c4.journal_path)
    v = [x for x in js.records if x["type"] == "verdict"]
    check("v4 failed without model", v and v[-1]["verdict"] == "failed" and not any(
        x.get("event") == "model_send" for x in js.records), json.dumps(js.records, ensure_ascii=False)[:1500])
    cur = run_op(pageread.wiki_page_read, p4, "DEF-0002-klient")
    t = (root4 / "wiki/DEF-0002-klient.md").read_text(encoding="utf-8").replace("99", "42")
    run_op(pagewrite.wiki_page_replace, p4, "DEF-0002-klient", cur["data"]["sha256"], t,
           {"ingest_id": iid4})
    r = run_op(ingest.ingest_finish, p4, iid4)
    check("v4 limit exceeded", code(r) == "limit_exceeded", json.dumps(r, ensure_ascii=False))

    r = run_op(K.review_read, cctx, "RV-bad")
    check("review id form", code(r) == "invalid_argument")

    web_citation_checks(tmp / "web-regression")
    web_page_checks(tmp / "web-page-regression")
    cancellation_checker_checks(tmp / "cancel-checker")
    budget_link_checks(tmp / "budget-link-checker")

    # ======================================================= 6. Связь project → checker в процессе
    from wikicore.areas.checks.checkerlink import LocalChecker
    local = LocalChecker(cctx)
    r = local.call("/wiki_lint_run", {"scope": "all"})
    check("local wiki_lint", r["outcome"] == "completed", str(r)[:500])
    r = local.call("/ingest_lint_run", {"ingest_id": "ING-x", "expected_pages_sha256": "0" * 64})
    check("local ingest not found", r["error"]["code"] == "not_found", str(r)[:500])
    try:
        local.call("/unknown", {})
        check("local unknown operation", False)
    except Exception as e:
        check("local unknown operation", getattr(e, "code", None) == "invalid_argument")

    # ======================================================= 7. MCP
    asyncio.run(mcp_checks(cctx))


def budget_link_checks(root):
    from unittest.mock import patch
    from wikicore.areas.checks.reviewlog import append
    from wikicore.formats.journal import (ingest_attempts_info, ingest_unknown_outcomes,
                                 ingest_budget_links)
    from wikicore.areas.wiki.wikilog import append_records
    from wikicore.formats.ledger import parse_log, ingest_states, ingest_page_set
    make_vault(root)
    cc = K.CheckerCtx(root, RULES, model=None)
    old_sha, new_sha, other_sha = "1" * 64, sha256_file(root / "raw/a/spec.md"), "3" * 64
    log_path = root / "wiki/log.md"
    old, new, unrelated = "ING-old", "ING-new", "ING-unrelated"
    source = {"path": "raw/a/spec.md", "sha256": old_sha, "identity": "stable-spec"}
    current = {**source, "sha256": new_sha}
    other = {"path": "raw/a/other.md", "sha256": other_sha, "identity": "stable-other"}
    append_records(log_path, parse_log(log_path), [
        {"type": "ingest_begin", "ingest_id": old, "sources": [source, other]},
        {"type": "ingest_stage", "ingest_id": old, "stage": "finished"},
        {"type": "ingest_begin", "ingest_id": new, "sources": [current]},
        {"type": "ingest_begin", "ingest_id": unrelated, "sources": [other]}])
    cc.journal_path.parent.mkdir(parents=True, exist_ok=True)
    records = [{"type": "attempt", "scope": "ingest", "target_id": old,
                "event": "script_run"} for _ in range(4)]
    records += [{"type": "attempt", "scope": "ingest", "target_id": old,
                 "event": "model_send", "review_id": "RV-unknown"},
                {"type": "attempt", "scope": "ingest", "target_id": old,
                 "event": "extension", "unknown_outcomes_acknowledged": ["RV-unknown"]}]
    append(cc.journal_path, cc.journal(), records)
    log = parse_log(log_path)
    before = cc.journal_path.read_bytes()
    check("unlinked version separate budget", ingest_attempts_info(cc.journal(), log, new)["used"] == 0)
    links = [{"path": source["path"], "expected_sha256": new_sha,
              "previous_ingest_id": old, "previous_path": source["path"], "previous_sha256": old_sha}]
    bad = [{**links[0], "previous_sha256": "f" * 64}]
    check("link rejects unknown version", code(run_op(K.ingest_budget_link, cc, new, bad, "Связать")) == "version_conflict")
    check("failed link no write", cc.journal_path.read_bytes() == before)
    # Два источника: одна запись связывает обе пары; расход общего ingest
    # не умножается на число источников.
    pair_root = root / "pair"
    make_vault(pair_root)
    pair_cc = K.CheckerCtx(pair_root, RULES, model=None)
    (pair_root / "raw/a/other.md").write_text("other current", encoding="utf-8")
    pair_other_sha = sha256_file(pair_root / "raw/a/other.md")
    pair_log = pair_root / "wiki/log.md"
    append_records(pair_log, parse_log(pair_log), [
        {"type": "ingest_begin", "ingest_id": old, "sources": [source, other]},
        {"type": "ingest_stage", "ingest_id": old, "stage": "finished"},
        {"type": "ingest_begin", "ingest_id": new,
         "sources": [current, {**other, "sha256": pair_other_sha}]}])
    pair_cc.journal_path.write_bytes(before)
    pair_links = links + [{"path": other["path"], "expected_sha256": pair_other_sha,
                  "previous_ingest_id": old, "previous_path": other["path"], "previous_sha256": other_sha}]
    invalid_pair = [pair_links[0], {**pair_links[1], "previous_sha256": "f" * 64}]
    rejected = run_op(K.ingest_budget_link, pair_cc, new, invalid_pair, "Связать две версии")
    check("pair rejects atomically", code(rejected) == "version_conflict" and
          pair_cc.journal_path.read_bytes() == before)
    paired = run_op(K.ingest_budget_link, pair_cc, new, pair_links, "Связать две версии")
    check("two-source link same budget", paired["outcome"] == "completed" and all(
        [s[k] for k in ("used", "extensions", "allowed", "available")] == [4, 1, 4, 0]
        for s in paired["data"]["attempts"]["sources"]), str(paired))
    check("two-source unknown deduplicated", len(paired["data"]["unknown_model_outcomes"]) == 1)
    check("two-source link single journal record", len(pair_cc.journal().records) == len(records) + 1)
    r = run_op(K.ingest_budget_link, cc, new, links, "Связать оформительские версии")
    check("budget link completed", r["outcome"] == "completed", str(r))
    info = r["data"]["attempts"]
    check("linked budget 4 1 4 0", [info[k] for k in ("used", "extensions", "allowed", "available")] == [4, 1, 4, 0])
    check("unknown acknowledgment retained", r["data"]["unknown_model_outcomes"][0]["acknowledged"])
    check("linked unknown shown from old", r["data"]["unknown_model_outcomes"][0]["ingest_id"] == old)
    after = cc.journal_path.read_bytes()
    repeat = run_op(K.ingest_budget_link, cc, new, links, "Повтор")
    check("link repeat idempotent", repeat["data"]["reused"] and cc.journal_path.read_bytes() == after)
    check("journal prefix retained", after.startswith(before))
    check("unrelated source budget unchanged", ingest_attempts_info(cc.journal(), log, unrelated)["used"] == 4)
    pages_sha = ingest_page_set(root / "wiki", ingest_states(log)[new])[1]
    with patch.object(K, "run_lint", side_effect=AssertionError("lint must not run")):
        denied = run_op(K.ingest_lint_run, cc, new, pages_sha)
    check("exhausted linked limit blocks before lint", code(denied) == "limit_exceeded", str(denied))
    ext = run_op(K.review_extend, cc, "ingest", new, "Разрешаю одну попытку в тесте")
    check("explicit extension adds one", ext["data"]["attempts"]["available"] == 1)
    check("extension seen from previous version", ingest_attempts_info(cc.journal(), log, old)["sources"][0]["extensions"] == 2)
    check("extension not assigned to other source", ingest_attempts_info(cc.journal(), log, unrelated)["extensions"] == 1)
    append(cc.journal_path, cc.journal(), [{"type": "attempt", "scope": "ingest", "target_id": new,
           "event": "script_run"}, {"type": "attempt", "scope": "ingest", "target_id": new,
           "event": "model_send", "review_id": "RV-next"}])
    check("new run seen from old version", ingest_attempts_info(cc.journal(), log, old)["sources"][0]["used"] == 5)
    check("new run not assigned to other source", ingest_attempts_info(cc.journal(), log, unrelated)["used"] == 4)
    check("unacknowledged unknown blocks both versions", all(
        [u["review_id"] for u in ingest_unknown_outcomes(cc.journal(), log, iid)] == ["RV-next"]
        for iid in (old, new)))
    check("budget links visible from both versions", all(ingest_budget_links(cc.journal(), log, iid) for iid in (old, new)))
    check("no paid calls configured", cc.model is None)
    with patch("wikicore.areas.wiki.project_base.load_rules", return_value=cc.rules):
        pc = Ctx(root, RULES, checker_limits=cc.limits)
    status = run_op(ingest.ingest_status, pc, new)
    check("project status exposes budget link", status["data"]["budget_links"] and
          status["data"]["attempts"]["used"] == 5, str(status))
    check("project status retains both unknowns", len(status["data"]["unknown_model_outcomes"]) == 2)
    check("no verdict transferred", status["data"].get("lint") is None, str(status))
    # Проверяем регистрацию и делегирование без event loop/socketpair Windows.
    registered = {}
    class RegistrationServer:
        def __init__(self, *args, **kwargs):
            pass
        def tool(self, **kwargs):
            def decorate(fn):
                registered[kwargs["name"]] = (fn, kwargs)
                return fn
            return decorate
    with patch("fastmcp.FastMCP", RegistrationServer):
        CS.build_server(cc)
    fn, metadata = registered["ingest_budget_link"]
    check("MCP link tool registered nonpaid", metadata["annotations"].open_world_hint is False)
    check("MCP link wrapper delegates", fn(new, links, "Повтор")["data"]["reused"])

    # Независимые отказы: каждый сценарий начинает с чистого временного журнала.
    baseline_log = log_path.read_bytes()
    for scenario, expected in (("identity", "version_conflict"), ("finished", "operation_incomplete"),
                               ("pages", "operation_incomplete"), ("attempt", "operation_incomplete"),
                               ("changed", "version_conflict"), ("cycle", "already_exists"),
                               ("corrupt", "operation_incomplete"), ("duplicate", "invalid_argument"),
                               ("no_owner", "confirmation_required"), ("conflict", "already_exists")):
        case_root = root / scenario
        make_vault(case_root)
        (case_root / "wiki/log.md").write_bytes(baseline_log)
        case = K.CheckerCtx(case_root, RULES, model=None)
        case.journal_path.write_bytes(before)
        case_links = links
        statement = "Связать"
        if scenario == "identity":
            case_links = [{**links[0], "previous_path": "raw/a/other.md", "previous_sha256": other_sha}]
        elif scenario == "duplicate":
            case_links = links + links
        elif scenario == "no_owner":
            statement = ""
        elif scenario == "changed":
            (case_root / "raw/a/spec.md").write_text("changed", encoding="utf-8")
        elif scenario == "finished":
            append_records(case_root / "wiki/log.md", parse_log(case_root / "wiki/log.md"),
                           [{"type": "ingest_stage", "ingest_id": new, "stage": "finished"}])
        elif scenario == "pages":
            append_records(case_root / "wiki/log.md", parse_log(case_root / "wiki/log.md"),
                           [{"type": "page_reviewed", "ingest_id": new, "page": "SUM-0001-a.md"}])
        elif scenario == "attempt":
            append(case.journal_path, case.journal(), [{"type": "attempt", "event": "script_run",
                   "scope": "ingest", "target_id": new}])
        elif scenario in ("cycle", "conflict"):
            result = run_op(K.ingest_budget_link, case, new, links, statement)
            check("prepare conflict link", result["outcome"] == "completed", str(result))
            if scenario == "cycle":
                # Другой активный ingest той же версии: замкнуть уже существующий бюджет нельзя.
                append_records(case_root / "wiki/log.md", parse_log(case_root / "wiki/log.md"),
                               [{"type": "ingest_begin", "ingest_id": "ING-copy", "sources": [current]}])
            else:
                third = {**source, "sha256": "a" * 64}
                append_records(case_root / "wiki/log.md", parse_log(case_root / "wiki/log.md"), [
                    {"type": "ingest_begin", "ingest_id": "ING-third", "sources": [third]},
                    {"type": "ingest_stage", "ingest_id": "ING-third", "stage": "finished"}])
                case_links = [{**links[0], "previous_ingest_id": "ING-third", "previous_sha256": "a" * 64}]
        elif scenario == "corrupt":
            case.journal_path.write_bytes(before + b"not-json\n")
        frozen = case.journal_path.read_bytes()
        result = run_op(K.ingest_budget_link, case, "ING-copy" if scenario == "cycle" else new,
                        case_links, statement)
        check("link rejects " + scenario, code(result) == expected, str(result))
        check("rejection leaves journal " + scenario, case.journal_path.read_bytes() == frozen)

    # Привязка и запуск используют один порядок journal -> wiki. Поток проверки
    # останавливается перед получением journal-lock; привязка успевает первой.
    import threading
    from contextlib import contextmanager
    race_root = root / "race"
    make_vault(race_root)
    (race_root / "wiki/log.md").write_bytes(baseline_log)
    race = K.CheckerCtx(race_root, RULES, model=None)
    race.journal_path.write_bytes(before)
    entered, release = threading.Event(), threading.Event()
    original_lock = race.lock
    @contextmanager
    def controlled_lock():
        if threading.current_thread().name == "budget-race":
            entered.set()
            if not release.wait(5):
                raise AssertionError("race wait timed out")
        with original_lock():
            yield
    outputs = []
    with patch.object(race, "lock", controlled_lock), patch.object(
            K, "run_lint", side_effect=AssertionError("lint must not run")):
        worker = threading.Thread(name="budget-race", target=lambda: outputs.append(
            run_op(K.ingest_lint_run, race, new, pages_sha)))
        worker.start()
        try:
            check("concurrent check reached lock", entered.wait(5))
            result = run_op(K.ingest_budget_link, race, new, links, "Связать")
            check("link before concurrent check", result["outcome"] == "completed", str(result))
        finally:
            release.set()
            worker.join(10)
    check("concurrent check blocked by linked budget", not worker.is_alive() and
          len(outputs) == 1 and code(outputs[0]) == "limit_exceeded", str(outputs))


def cancellation_checker_checks(root):
    from wikicore.formats.ledger import ingest_states, ingest_page_set, source_versions
    from wikicore.formats.journal import ingest_attempts_info, model_sent
    make_vault(root)
    fake = FakeModel()
    cctx = K.CheckerCtx(root, RULES, model=model_service(), post=fake,
                       limits={"lint_script_runs_per_ingest": 1})
    pctx = Ctx(root, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=bridge(cctx)),
               checker_limits=cctx.limits)
    iid, *_ = do_ingest(pctx, root, "Определение клиента: 99.")
    r = run_op(ingest.ingest_finish, pctx, iid)
    check("cancel test first failed", code(r) == "operation_incomplete", str(r))
    run_op(ingest.ingest_cancel, pctx, iid, "Отменяю после ошибки")
    src = {"path": "raw/a/spec.md", "expected_sha256": sha256_file(root / "raw/a/spec.md")}
    r = run_op(ingest.ingest_begin, pctx, [src], continues=iid)
    same = r["data"]["ingest_id"]
    info = ingest_attempts_info(parse_journal(cctx.journal_path), pctx.log_state(), same, 1)
    check("same source keeps limit", info["used"] == 1 and info["available"] == 0, str(info))
    r = run_op(ingest.ingest_finish, pctx, same)
    check("same source cannot bypass exhausted limit", code(r) == "limit_exceeded", str(r))
    run_op(ingest.ingest_cancel, pctx, same, "Отменяю")
    moved_path = root / "raw/a/moved.md"
    (root / "raw/a/spec.md").rename(moved_path)
    moved = run_op(ingest.ingest_begin, pctx, [{"path": "raw/a/moved.md", "expected_sha256":
                   sha256_file(moved_path)}], continues=same)
    moved_id = moved["data"]["ingest_id"]
    check("moved SHA keeps spent attempts", ingest_attempts_info(parse_journal(cctx.journal_path),
          pctx.log_state(), moved_id, 1)["available"] == 0)
    run_op(ingest.ingest_cancel, pctx, moved_id, "Отменяю")
    moved_path.rename(root / "raw/a/spec.md")
    same = moved_id
    (root / "raw/a/spec.md").write_text("# Спец\n\nОпределение клиента: 99.\n", encoding="utf-8")
    src["expected_sha256"] = sha256_file(root / "raw/a/spec.md")
    r = run_op(ingest.ingest_begin, pctx, [src], continues=same)
    newer = r["data"]["ingest_id"]
    check("new version separate limit", r["data"]["attempts"]["used"] == 0 and
          r["data"]["attempts"]["available"] == 1 and
          r["data"]["attempts"]["base_limit"] == 1, str(r))
    pages = ingest_page_set(pctx.wiki, ingest_states(pctx.log_state())[newer])[1]
    n = len(fake.calls)
    r = run_op(ingest.ingest_finish, pctx, newer)
    check("new source checked not reused", r["outcome"] == "completed" and len(fake.calls) == n
          and not r["data"]["lint"]["reused"], str(r))
    st = parse_journal(cctx.journal_path)
    check("old history retained", any(x.get("target_id") == iid for x in st.records) and
          ingest_attempts_info(st, pctx.log_state(), iid, 1)["used"] == 1)
    (root / "raw/a/spec.md").write_text("Источник изменён снова\n", encoding="utf-8")
    n = len(fake.calls)
    r = run_op(K.ingest_lint_run, cctx, newer, pages)
    check("changed source rejects old verdict same pages", code(r) == "version_conflict" and
          len(fake.calls) == n, str(r))
    status = run_op(ingest.ingest_status, pctx, newer)
    check("status stale source verdict", not status["data"]["lint"]["applies_to_current_sources"])
    src["expected_sha256"] = sha256_file(root / "raw/a/spec.md")
    r = run_op(ingest.ingest_begin, pctx, [src])
    check("finished successor does not leave cancelled block", r["outcome"] == "completed", str(r))

    # Прежний неизвестный модельный исход ingest остаётся учтённым, не блокирует отмену
    # и не блокирует скриптовый lint продолжения (платного запроса в нём больше нет).
    unknown_root = root / "unknown"
    make_vault(unknown_root)
    fake2 = FakeModel()
    cc = K.CheckerCtx(unknown_root, RULES, model=model_service(), post=fake2)
    pc = Ctx(unknown_root, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=bridge(cc)))
    old, *_ = do_ingest(pc, unknown_root, "Определение клиента: 42.")
    from wikicore.areas.checks.reviewlog import append as jappend
    rid = "RV-20000101-001"
    jappend(cc.journal_path, parse_journal(cc.journal_path), [
        {"type": "attempt", "event": "script_run", "scope": "ingest", "target_id": old,
         "review_id": rid, "versions": {"pages_sha256": "1" * 64}, "result": "passed"},
        {"type": "attempt", "event": "model_send", "scope": "ingest", "target_id": old,
         "review_id": rid, "versions": {"pages_sha256": "1" * 64}}])
    r = run_op(ingest.ingest_cancel, pc, old, "Прекратить, unknown оставить")
    check("cancel legacy unknown listed", r["data"]["unknown_model_outcomes"][0]["review_id"] == rid,
          str(r))
    check("unknown allows cancel", r["data"]["cancelled"] and
          model_sent(parse_journal(cc.journal_path), "ingest", old) == 1)
    (unknown_root / "raw/a/spec.md").write_text("# Спец\n\nОпределение клиента: 42.\nНовая версия\n", encoding="utf-8")
    source = {"path": "raw/a/spec.md", "expected_sha256": sha256_file(unknown_root / "raw/a/spec.md")}
    r = run_op(ingest.ingest_begin, pc, [source], continues=old)
    child = r["data"]["ingest_id"]
    n = len(fake2.calls)
    r = run_op(ingest.ingest_finish, pc, child)
    check("legacy unknown does not block script lint", r["outcome"] == "completed"
          and len(fake2.calls) == n, str(r))
    check("unknown status retained", run_op(K.review_status, cc, rid)["data"]["status"] == "unknown"
          and model_sent(parse_journal(cc.journal_path), "ingest", old) == 1)

    # Отмена во время lint не даёт позднего completed/SOURCES.
    racing = root / "racing"
    make_vault(racing)
    holder = {}
    cc = K.CheckerCtx(racing, RULES, model=model_service(), post=FakeModel())
    inner = bridge(cc)
    def cancelling_post(url, json=None, headers=None, timeout=None):
        holder["cancel"] = run_op(ingest.ingest_cancel, holder["pc"], holder["iid"], "Отмена в ожидании")
        return inner(url, json=json, headers=headers, timeout=timeout)
    pc = Ctx(racing, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=cancelling_post))
    iid, *_ = do_ingest(pc, racing, "Определение клиента: 42.")
    holder.update(pc=pc, iid=iid)
    r = run_op(ingest.ingest_finish, pc, iid)
    js = parse_journal(cc.journal_path)
    check("cancel during lint blocks late finalization", holder["cancel"]["data"]["cancelled"] and
          r["outcome"] != "completed" and not pc.sources_path.exists() and
          not any(x["type"] == "verdict" for x in js.records), str(r))
    n = len(js.records)
    r = run_op(K.ingest_lint_run, cc, iid, ingest_page_set(pc.wiki, ingest_states(pc.log_state())[iid])[1])
    check("cancelled direct checker no new attempts", code(r) == "operation_incomplete" and
          len(parse_journal(cc.journal_path).records) == n)

    # В смешанном комплекте новая версия одного источника не обнуляет другой.
    mixed = root / "mixed"
    make_vault(mixed)
    (mixed / "raw/a/other.md").write_text("Другой источник\n", encoding="utf-8")
    cc = K.CheckerCtx(mixed, RULES, model=None,
                      limits={"lint_script_runs_per_ingest": 1})
    pc = Ctx(mixed, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=bridge(cc)))
    sources = [{"path": p, "expected_sha256": sha256_file(mixed / p)}
               for p in ("raw/a/spec.md", "raw/a/other.md")]
    iid = run_op(ingest.ingest_begin, pc, sources)["data"]["ingest_id"]
    run_op(pagewrite.wiki_page_create, pc, iid, "SUM", "spec", SUM)
    run_op(pagewrite.wiki_page_create, pc, iid, "DEF", "klient", DEF.format(exc="неверная цитата 99"))
    run_op(ingest.ingest_finish, pc, iid)
    run_op(ingest.ingest_cancel, pc, iid, "Отмена")
    r = run_op(ingest.ingest_begin, pc, sources, continues=iid, source_links=[
        {"previous_path": "raw/a/spec.md", "path": "raw/a/other.md"},
        {"previous_path": "raw/a/other.md", "path": "raw/a/spec.md"}])
    check("explicit remap cannot reset identity", code(r) == "invalid_argument", str(r))
    (mixed / "raw/a/spec.md").write_text("Новая версия первого источника\n", encoding="utf-8")
    sources[0]["expected_sha256"] = sha256_file(mixed / sources[0]["path"])
    child = run_op(ingest.ingest_begin, pc, sources, continues=iid)["data"]["ingest_id"]
    info = ingest_attempts_info(parse_journal(cc.journal_path), pc.log_state(), child, 1)
    check("mixed source limiting budget", sorted(x["used"] for x in info["sources"]) == [0, 1]
          and info["available"] == 0, str(info))
    r = run_op(ingest.ingest_finish, pc, child)
    check("mixed exhausted source blocks", code(r) == "limit_exceeded", str(r))
    run_op(K.review_extend, cc, "ingest", child, "Дополнительный запуск")
    info = ingest_attempts_info(parse_journal(cc.journal_path), pc.log_state(), child, 1)
    check("mixed extension preserves history", info["available"] == 1 and info["used"] == 1)
    # Возврат к прежнему SHA восстанавливает прежний расход, не создаёт свежий лимит.
    run_op(ingest.ingest_cancel, pc, child, "Отмена")
    (mixed / "raw/a/spec.md").write_text("# Спец\n\nОпределение клиента: 42.\n", encoding="utf-8")
    sources[0]["expected_sha256"] = sha256_file(mixed / sources[0]["path"])
    grandchild = run_op(ingest.ingest_begin, pc, sources, continues=child)["data"]["ingest_id"]
    info = ingest_attempts_info(parse_journal(cc.journal_path), pc.log_state(), grandchild, 1)
    check("old SHA restores spent count", all(x["used"] == 1 for x in info["sources"]), str(info))


def make_web_page(root, text: str, *, shared=True):
    """Веб-запись и загруженная страница её источника #1 без сети."""
    from wikicore.areas.web.web_record_store import RecordStore, build_sources
    from wikicore.areas.web.web_page import PageStore, extract
    store = RecordStore(root, shared_only=shared)
    response = {"choices": [{"message": {"content": "Ответ [1] [2]."}}],
                "citations": ["https://example.invalid/one", "https://example.invalid/two"]}
    receipt = store.save({"query": "тест"}, response, sources=build_sources(response)[0])
    body = text.encode("utf-8")
    ct = "text/plain; charset=utf-8"
    meta = PageStore(store).save(
        task_id="T-test", source_ref=receipt.record_id + "#1",
        source_url="https://example.invalid/one",
        fetched={"final_url": "https://example.invalid/one", "redirects": [],
                 "http_status": 200, "content_type": ct, "kind": "text", "body": body},
        extracted=extract("text", body, ct))
    return store, receipt, meta


def web_page_checks(root):
    from wikicore.areas.wiki.lintcheck import run_lint
    make_vault(root)
    page_text = ("Отчёт компании\nВыручка выросла на 12,5 % — до 1 234 567 руб. за год.\n"
                 "Прочий текст страницы.\n")
    _, receipt, meta = make_web_page(root, page_text)
    rid, pid = receipt.record_id, meta["page_id"]
    ctx = K.CheckerCtx(root, RULES)

    def cite(excerpt, place="строка 2", ref=None, page=None):
        return (f"Рост выручки ({ref or rid + '#1'}, страница {page or pid}, {place}, "
                f"«{excerpt}»).")

    def checks_of(out):
        return [f["check"] for f in out.findings]

    good = cite("выросла на 12.5 % - до 1234567 руб.")
    def lint(body):
        (root / "wiki/CON-0001-web.md").write_text(
            "---\nstatus: draft\nsources: []\n---\n# Веб\n\n" + body + "\n", encoding="utf-8")
        return run_lint(root, ctx.rules)

    out = lint(good)
    check("lint page excerpt found", not any(c.startswith("web_page_excerpt")
                                            for c in checks_of(out)) and
          out.checked["web_page_citations"] == 1, str(out.findings))
    out = lint(cite("выросла на 99 %"))
    check("lint page excerpt missing fails", out.failed and "web_page_excerpt" in checks_of(out))
    check("wrong line", "web_page_place" in checks_of(lint(cite("выросла на 12,5 %", place="строка 3"))))
    check("other citation", "web_page_excerpt" in checks_of(lint(cite("выросла на 12,5 %", ref=rid + "#2"))))
    check("fence ignored", lint("```\n" + cite("нет") + "\n```").checked["web_page_citations"] == 0)
    txt = root / meta["text_path"]
    txt.write_bytes(txt.read_bytes() + b"x")
    check("tampered text", "web_page_excerpt" in checks_of(lint(good)))
    (root / "wiki/CON-0001-web.md").unlink()


def web_citation_checks(root):
    from wikicore.base.fsutil import canonical_json, record_sha256
    from wikicore.areas.web.web_record_store import RecordStore, build_sources, SCHEMA_VERSION
    from wikicore.areas.wiki.lintcheck import run_lint
    make_vault(root)
    store = RecordStore(root, shared_only=True)
    response = {"choices": [{"message": {"content": "Ответ [1]"}}],
                "citations": ["https://example.invalid/source"]}
    receipt = store.save({"query": "тест"}, response, sources=build_sources(response)[0])
    path = root / receipt.path
    original = path.read_bytes()
    ledger = store.ledger.read_bytes()
    ctx = K.CheckerCtx(root, RULES)

    def lint_reference(label, ref, expected):
        text = f"# Итог\n\nСсылка {ref}.\n"
        (root / "wiki/CON-0001-web.md").write_text(
            "---\nstatus: draft\nsources: []\n---\n" + text, encoding="utf-8")
        out = run_lint(root, ctx.rules)
        bad = any(f.get("check") == "web_citation" for f in out.findings)
        check(f"web {label}", out.checked["web_citations"] == 1 and bad != expected)
        if expected:
            check(f"web excerpt not claimed {label}", bool(out.unverified_parts)
                  and out.checked["excerpts_verified"] == 0)

    lint_reference("valid", receipt.record_id + "#1", True)
    lint_reference("missing", "20990101-000000-000000#1", False)
    lint_reference("bad number", receipt.record_id + "#9", False)
    lint_reference("zero", receipt.record_id + "#0", False)
    path.write_bytes(original.replace(f'"schema_version": {SCHEMA_VERSION}'.encode(),
                                      b'"schema_version": 9'))
    lint_reference("tampered", receipt.record_id + "#1", False)
    path.write_bytes(original)
    store.ledger.write_bytes(ledger.replace(receipt.sha256.encode(), b"0" * 64))
    lint_reference("ledger mismatch", receipt.record_id + "#1", False)
    store.ledger.write_bytes(ledger + ledger)
    lint_reference("duplicate ledger", receipt.record_id + "#1", False)
    store.ledger.write_bytes(ledger)
    rec = json.loads(original)
    rec["sources"][0]["n"] = 2
    rec["sha256"] = record_sha256(rec)
    path.write_text(canonical_json(rec), encoding="utf-8")
    store.ledger.write_bytes(ledger.replace(receipt.sha256.encode(), rec["sha256"].encode()))
    lint_reference("bad schema sources", receipt.record_id + "#1", False)
    # Схема 1 и прежний WEB-префикс используют тот же ledger/hash-механизм.
    for rid in ("20250101-120000-a1b2c3", "WEB-old"):
        old = {"record_id": rid, "schema_version": 1, "response": response}
        old["sha256"] = record_sha256(old)
        p = path.with_name(rid + ".json")
        p.write_text(canonical_json(old), encoding="utf-8")
        entry = {"record_id": rid, "path": p.relative_to(root).as_posix(),
                 "sha256": old["sha256"], "status": "ok"}
        store.ledger.write_text(canonical_json(entry) + "\n", encoding="utf-8")
        lint_reference("legacy " + rid, rid + "#1", True)


async def mcp_checks(cctx):
    from fastmcp import Client
    srv = CS.build_server(cctx)
    async with Client(srv) as c:
        tools = {t.name: t for t in await c.list_tools()}
        check("mcp tools", set(tools) == {"wiki_lint_run", "review_read",
                                         "review_status", "review_mark", "review_extend",
                                         "second_opinion", "codex_consult",
                                         "ingest_budget_link"},
              str(sorted(tools)))
        check("ingest_lint_run not published", "ingest_lint_run" not in tools)
        check("ro annotation", tools["review_read"].annotations.read_only_hint is True
              and tools["second_opinion"].annotations.open_world_hint is True)
        r = await c.call_tool("review_status", {"review_id": "RV-20990101-001"},
                              raise_on_error=False)
        check("mcp review_status not_found", (r.structured_content or {}).get("error", {})
              .get("code") == "not_found", str(r.structured_content))


if __name__ == "__main__":
    main()
