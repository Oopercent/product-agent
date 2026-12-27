"""Адресная регрессия вложений: временная база, сеть и рабочие данные закрыты.

Запуск: python -B test_attachments.py
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parents[2]
VAULT = Path(os.environ["KNOWLEDGE_ROOT"])
TMP = Path(tempfile.mkdtemp(prefix="product-agent-attachments-"))
tempfile.tempdir = str(TMP)


def no_network(*args, **kwargs):
    raise AssertionError("сеть запрещена")


socket.create_connection = socket.getaddrinfo = no_network
for method in ("connect", "connect_ex", "bind", "sendto", "sendmsg"):
    if hasattr(socket.socket, method):
        setattr(socket.socket, method, no_network)


def guard_path(value, writing=False):
    if not isinstance(value, (str, bytes, os.PathLike)):
        return
    p = Path(os.fsdecode(value)).resolve()
    if writing and not p.is_relative_to(TMP):
        raise AssertionError(f"запись вне временной базы: {p}")
    if p.is_relative_to(VAULT) and not p.is_relative_to(TOOLS):
        raise AssertionError(f"доступ к рабочей базе: {p}")


def audit(event, args):
    if event in ("socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto"):
        no_network()
    if event == "open":
        mode, flags = args[1:3]
        guard_path(args[0], bool(mode and any(c in mode for c in "wax+")) or bool(
            flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))
    elif event in ("os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime"):
        guard_path(args[0], True)
    elif event in ("os.rename", "os.link", "os.symlink"):
        guard_path(args[0], True)
        guard_path(args[1], True)
    elif event in ("os.listdir", "os.scandir"):
        guard_path(args[0])
    elif event in ("subprocess.Popen", "os.system", "os.startfile"):
        raise AssertionError("дочерние процессы запрещены")


sys.addaudithook(audit)

from wikicore import catalog, checkops as K, wikiops as W, ledger, project_base  # noqa: E402
from wikicore.attachments import AttachmentResolver, ATTACHMENT_LIMITATION  # noqa: E402
from wikicore.errors import run_op  # noqa: E402
from wikicore.fsutil import sha256_file  # noqa: E402
from wikicore.journal import append, parse_journal  # noqa: E402
from wikicore.lintrules import Rules  # noqa: E402
from wikicore.lintcheck import run_lint  # noqa: E402
from wikicore.lintversion import LINT_REVISION  # noqa: E402
from wikicore.markdown import PAGE_RE, parse_page  # noqa: E402
from testsupport.checker_stub import CheckerClient  # noqa: E402
from wikicore.project_base import Ctx  # noqa: E402

RULES = Rules(PAGE_RE, {k: ["draft", "superseded"] for k in
                       ("DEF", "CON", "ENT", "SUM", "CMP", "SYN")}, {"DEF"},
              "overview.md", ["draft"], ["index.md", "graph.json", "SOURCES.md", "log.md"],
              ["status", "sources"], ["aliases"], ["superseded_by"], 3, ["md"], {})
COUNT = 0


def check(name, cond, detail=""):
    global COUNT
    COUNT += 1
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"PASS {name}")


def put(path, text="image bytes not interpreted"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def page(body, sources="raw/a/spec.md"):
    return f"---\nstatus: draft\nsources: [{sources}]\n---\n# Test\n\n{body}\n"


def tests():
    try:
        socket.create_connection(("example.invalid", 443))
    except AssertionError:
        check("network guard", True)
    try:
        (VAULT / "wiki/SOURCES.md").read_bytes()
    except AssertionError:
        check("vault guard", True)
    root = TMP / "unit"
    put(root / "raw/a/spec.md", "# source")
    put(root / "raw/a/seq_base.png")
    r = AttachmentResolver(root)
    check("existing and width", r.resolve("seq_base.png", []) == ("raw/a/seq_base.png", None))
    check("missing", "не найдено" in r.resolve("missing.png", [])[1])
    p = parse_page("SUM-0001-test.md", page("![[seq_base.png|600]]\n[[SUM-0002-other]]"))
    check("parser attachment target", p.attachments[0].target == "seq_base.png")
    check("parser wiki link retained", len(p.links) == 1 and p.links[0].target == "SUM-0002-other")
    p = parse_page("x", page("`![[inline.png]]`\n```\n![[fenced.png]]\n```\n    ![[indented.png]]"))
    check("code ignored", not p.attachments and not p.links)
    p = parse_page("x", page("![[SUM-0002-other]] ![[SUM-0002-other.md]]"))
    check("embedded wiki pages retained", len(p.links) == 2 and not p.attachments)
    put(root / "raw/b/seq_base.png")
    put(root / "raw/b/spec.md", "# source")
    r = AttachmentResolver(root)
    problem = r.resolve("seq_base.png", [])[1]
    check("duplicate lists both", "неоднозначное" in problem and "raw/a/seq_base.png" in problem
          and "raw/b/seq_base.png" in problem)
    check("explicit raw path", r.resolve("raw/a/seq_base.png", [])[0] == "raw/a/seq_base.png")
    check("relative source", r.resolve("./seq_base.png", ["raw/a/spec.md"])[0] == "raw/a/seq_base.png")
    check("relative multiple sources ambiguous", "неоднозначное" in r.resolve(
        "./seq_base.png", ["raw/a/spec.md", "raw/b/spec.md"])[1])
    check("relative same folder deduplicated", r.resolve("./seq_base.png", [
        "raw/a/spec.md", "raw/a/other.md"])[0] == "raw/a/seq_base.png")
    check("escape rejected", "выходит за raw" in r.resolve("../../outside.png", ["raw/a/spec.md"])[1])
    check("absolute rejected", "недопустимый" in r.resolve("C\x3a/outside.png", [])[1])
    with patch("wikicore.attachments.os.walk", side_effect=PermissionError("test")):
        check("incomplete scan cannot claim unique", "не удалось проверить" in
              AttachmentResolver(root).resolve("seq_base.png", [])[1])
    with patch("wikicore.attachments._is_link_or_junction", side_effect=lambda p: p.name == "seq_base.png"):
        check("junction target rejected", "junction" in
              AttachmentResolver(root).resolve("raw/a/seq_base.png", [])[1])
    check("relative without sources missing", "не найдено" in r.resolve("./seq_base.png", [])[1])
    put(root / "wiki/SUM-0001-test.md", page("![[raw/a/seq_base.png|600]]\n[[SUM-0002-other]]"))
    put(root / "wiki/SUM-0002-other.md", page("target"))
    b = catalog.build(root / "wiki", RULES)
    check("catalog attachment no wiki edge", not b.diagnostics and [e["to"] for e in b.graph["edges"]
          if e["type"] == "links"] == ["SUM-0002-other"], b.diagnostics)
    put(root / "wiki/SUM-0001-test.md", page("![[seq_base.png|600]]\n[[SUM-9999-missing]]"))
    b = catalog.build(root / "wiki", RULES)
    check("catalog ambiguity and broken wiki", len(b.diagnostics) == 2 and
          {d.get("check", "structure") for d in b.diagnostics} == {"attachments", "structure"}, b.diagnostics)
    put(root / "wiki/SUM-0001-test.md", page("![[raw/a/seq_base.png|600]]"))
    b = catalog.build(root / "wiki", RULES)
    (root / "wiki/graph.json").write_bytes(b.graph_bytes)
    (root / "wiki/index.md").write_bytes(b.index_bytes)
    out = run_lint(root, RULES)
    check("lint presence not content", not out.failed and out.checked["attachments"] == 1
          and ATTACHMENT_LIMITATION in out.limitations, out.findings)
    ctx = K.CheckerCtx(root, Path("unused"))
    out = K._verify_scripts(ctx, root, [{"role": "primary"}], {"result.md": page("![[raw/a/seq_base.png|600]]")})
    check("verify attachment not wiki", not out.failed and out.checked["attachments"] == 1, out.findings)
    out = K._verify_scripts(ctx, root, [{"role": "primary"}], {"result.md": page("![[missing.png|600]]")})
    check("verify missing attachment", out.failed and out.findings[0]["check"] == "attachments")
    integration(TMP / "integration")


class Response:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def integration(root):
    put(root / "raw/a/spec.md", "# Source\nText\n")
    put(root / "raw/a/seq_base.png")
    (root / "wiki").mkdir()
    ctx = K.CheckerCtx(root, Path("unused"), model=None, model_problem="test: no model")
    calls = []

    def bridge(url, json=None, **kwargs):
        calls.append(json)
        return Response(run_op(K.ingest_lint_run, ctx, json["ingest_id"], json["expected_pages_sha256"]))

    pc = Ctx(root, "unused", checker=CheckerClient("http://example.invalid", 1, post=bridge))
    begin = run_op(W.ingest_begin, pc, [{"path": "raw/a/spec.md", "expected_sha256": sha256_file(root / "raw/a/spec.md")}])
    iid = begin["data"]["ingest_id"]
    created = run_op(W.wiki_page_create, pc, iid, "SUM", "test", page("![[seq_base.png|600]]"))
    check("ingest fixture", created["outcome"] == "completed", created)
    ing = ledger.ingest_states(pc.log_state())[iid]
    _, psha = ledger.ingest_page_set(pc.wiki, ing)
    old_versions = {"pages_sha256": psha, "sources": ledger.source_versions(ing)}
    append(ctx.journal_path, ctx.journal(), [
        {"type": "attempt", "event": "script_run", "scope": "ingest", "target_id": iid,
         "review_id": "RV-20000101-001", "versions": old_versions, "result": "failed"},
        {"type": "verdict", "scope": "ingest", "target_id": iid, "review_id": "RV-20000101-001",
         "versions": old_versions, "verdict": "failed"}])
    ledger.append_records(pc.log_path, pc.log_state(), [{"type": "ingest_stage", "ingest_id": iid,
        "stage": "lint_result", "pages_sha256": psha, "sources": ledger.source_versions(ing),
        "verdict": "failed", "review_id": "RV-20000101-001"}])
    status = run_op(W.ingest_status, pc, iid)
    check("old stage not applicable", not status["data"]["lint"]["applies_to_current_pages"])
    before = ctx.journal_path.read_bytes()
    result = run_op(W.ingest_finish, pc, iid)
    check("same ingest unchanged link completes", result["outcome"] == "completed" and len(calls) == 1, result)
    check("old journal prefix unchanged", ctx.journal_path.read_bytes().startswith(before))
    js = ctx.journal()
    attempts = [v for v in js.records if v.get("event") == "script_run"]
    check("attempt count not reset", len(attempts) == 2)
    verdict = ledger.ingest_verdict(js, ing, psha)
    check("new revision recorded", verdict["versions"]["lint_revision"] == LINT_REVISION)
    repeated = run_op(K.ingest_lint_run, ctx, iid, psha)
    check("current verdict reused", repeated["data"].get("reused") is True)
    check("reuse no attempts", len([v for v in ctx.journal().records if v.get("event") == "script_run"]) == 2)
    # Незавершённый ingest: смена версии не отменяет лимит. Прежний неизвестный модельный
    # исход скриптовый lint не блокирует (модельной части больше нет), лимит — блокирует.
    root2 = TMP / "blocked"
    put(root2 / "raw/a/spec.md", "# Source")
    (root2 / "wiki").mkdir()
    c2 = K.CheckerCtx(root2, Path("unused"))
    p2 = Ctx(root2, "unused")
    iid2 = run_op(W.ingest_begin, p2, [{"path": "raw/a/spec.md", "expected_sha256": sha256_file(root2 / "raw/a/spec.md")}])["data"]["ingest_id"]
    run_op(W.wiki_page_create, p2, iid2, "SUM", "test", page("text"))
    ing2 = ledger.ingest_states(p2.log_state())[iid2]
    _, hash2 = ledger.ingest_page_set(p2.wiki, ing2)
    old2 = {"pages_sha256": hash2, "sources": ledger.source_versions(ing2)}
    append(c2.journal_path, c2.journal(), [
        {"type": "attempt", "event": "script_run", "scope": "ingest", "target_id": iid2,
         "review_id": f"RV-20000101-{i:03d}", "versions": old2, "result": "failed"}
        for i in range(1, 4)])
    blocked = run_op(K.ingest_lint_run, c2, iid2, hash2)
    check("limit still blocks", blocked["error"]["code"] == "limit_exceeded", blocked)
    with patch.object(K, "ingest_unknown_outcomes", return_value=[{"review_id": "unknown-old"}]):
        blocked = run_op(K.ingest_lint_run, c2, iid2, hash2)
    check("legacy unknown does not replace limit block",
          blocked["error"]["code"] == "limit_exceeded", blocked)


if __name__ == "__main__":
    try:
        with patch.object(K, "load_rules", return_value=RULES), patch.object(project_base, "load_rules", return_value=RULES):
            tests()
        print(f"checks: {COUNT}, failed: 0")
    finally:
        shutil.rmtree(TMP)
