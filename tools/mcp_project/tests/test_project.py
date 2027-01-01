"""Проверки сервера проекта: источники, ingest, wiki (временный корень, подставной checker)."""
from __future__ import annotations
from testsupport.paths import vault_rules


import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

from wikicore.areas.wiki import (  # noqa: E402
    ingest as ingest_ops, pageread, pagewrite, sources, wikicatalog,
)
from wikicore.base.errors import run_op  # noqa: E402
from wikicore.base.fsutil import sha256_bytes, sha256_file  # noqa: E402
from wikicore.formats.ledger import parse_log, parse_sources  # noqa: E402
from wikicore.formats.lintversion import LINT_REVISION  # noqa: E402
from testsupport.checker_stub import CheckerClient  # noqa: E402
from wikicore.areas.wiki.project_base import Ctx  # noqa: E402

RULES = vault_rules()
FAILS: list[str] = []
COUNT = 0


def check(name, cond, detail=""):
    global COUNT
    COUNT += 1
    if not cond:
        FAILS.append(name)
        print(f"FAIL {name} {detail}"[:2000])


class Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._b = body

    def json(self):
        if self._b is None:
            raise ValueError
        return self._b


class FakeChecker:
    def __init__(self):
        self.calls = []
        self.verdict = "passed"
        self.fail_with = None

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url, json))
        if self.fail_with:
            raise self.fail_with
        if url.endswith("/ingest_lint_run"):
            return Resp(200, {"outcome": "completed",
                              "data": {"verdict": self.verdict, "review_id": f"RV-{len(self.calls)}",
                                       "findings_count": 0,
                                       "versions": {"lint_revision": LINT_REVISION}}})
        return Resp(200, {"outcome": "completed",
                          "data": {"verdict": "passed", "review_id": "RV-L", "findings_count": 0}})


def op(fn, *a, **k):
    return run_op(fn, *a, **k)


def code(r):
    return (r.get("error") or {}).get("code")


SUM = """---
status: draft
sources: [{src}]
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

См. [[SUM-0001-spec#Раздел]].
"""


def main():
    tmp = Path(tempfile.mkdtemp(prefix="product-agent-test-"))
    try:
        run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"checks: {COUNT}, failed: {len(FAILS)}")
    sys.exit(1 if FAILS else 0)


def run(tmp: Path):
    root = tmp / "vault"
    for d in ("raw/a", "wiki", "workspace/verdicts", "workspace/decisions"):
        (root / d).mkdir(parents=True)
    fake = FakeChecker()
    ctx = Ctx(root, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=fake))
    raw = root / "raw" / "a"
    (raw / "spec.md").write_text("# Спец\n\nОпределение клиента: 42.\n", encoding="utf-8")
    (raw / "copy.md").write_bytes((raw / "spec.md").read_bytes())
    (raw / "pic.bin").write_bytes(b"\x00\x01")
    (raw / "empty.txt").write_bytes(b"")
    sha = sha256_file(raw / "spec.md")

    # ---- source_scan / read
    r = op(sources.source_scan, ctx)
    cats = {i["path"]: i["category"] for i in r["data"]["items"]}
    check("scan ok", r["outcome"] == "completed" and r["data"]["complete"], str(r))
    check("scan categories", cats.get("raw/a/spec.md") == "duplicate"
          and cats.get("raw/a/pic.bin") == "unsupported", str(cats))
    r = op(sources.source_scan, ctx, ["workspace/config"])
    check("scan outside raw", code(r) == "path_forbidden", str(r))
    r = op(sources.source_read, ctx, "raw/a/spec.md", sha)
    check("read ok", r["outcome"] == "completed" and "42" in r["data"]["content"][0]["text"], str(r))
    r = op(sources.source_read, ctx, "raw/a/spec.md", "0" * 64)
    check("read version", code(r) == "version_conflict")
    r = op(sources.source_read, ctx, "raw/a/../../wiki/x.md", sha)
    check("read traversal", code(r) in ("path_forbidden", "invalid_argument"), str(r))
    r = op(sources.source_read, ctx, "raw/a/pic.bin", sha256_file(raw / "pic.bin"))
    check("read unsupported", code(r) == "unsupported_format")

    # ---- ingest_begin
    r = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/a/empty.txt",
                                  "expected_sha256": sha256_file(raw / "empty.txt")}])
    check("begin empty source", code(r) == "extraction_incomplete", str(r))
    r = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/a/spec.md", "expected_sha256": "1" * 64}])
    check("begin version", code(r) == "version_conflict")
    r = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/a/spec.md", "expected_sha256": sha}], "T-1")
    check("begin ok", r["outcome"] == "completed" and not r["data"]["resumed"], str(r))
    iid = r["data"]["ingest_id"]
    r2 = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/a/spec.md", "expected_sha256": sha}])
    check("begin resumed", r2["data"].get("resumed") and r2["data"]["ingest_id"] == iid, str(r2))
    r3 = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/a/spec.md", "expected_sha256": sha},
                                  {"path": "raw/a/copy.md", "expected_sha256": sha}])
    check("begin overlap other set", code(r3) == "already_exists", str(r3))

    # ---- create
    r = op(pagewrite.wiki_page_create, ctx, iid, "SUM", "spec", SUM.format(src="raw/a/spec.md"))
    check("create sum", r["outcome"] == "completed" and r["data"]["page"] == "wiki/SUM-0001-spec.md",
          str(r))
    sum_sha = r["data"]["sha256"]
    r = op(pagewrite.wiki_page_create, ctx, iid, "DEF", "klient", DEF)
    check("create def numbered", r["data"]["page"] == "wiki/DEF-0002-klient.md", str(r))
    def_sha = r["data"]["sha256"]
    r = op(pagewrite.wiki_page_create, ctx, iid, "DEF", "bad", "без frontmatter\n")
    check("create bad form", code(r) == "invalid_argument", str(r))
    r = op(pagewrite.wiki_page_create, ctx, iid, "DEF", "appr",
           DEF.replace("status: draft", "status: approved"))
    check("create approved forbidden", code(r) == "protected_object", str(r))
    r = op(pagewrite.wiki_page_create, ctx, "ING-nope", "DEF", "x", DEF)
    check("create unknown ingest", code(r) == "not_found")
    r = op(pagewrite.wiki_page_create, ctx, iid, "DEF", "Bad_Slug", DEF)
    check("create bad slug", code(r) == "invalid_argument")
    r = op(pagewrite.wiki_page_create, ctx, iid, "SUM", "crlf", SUM.format(src="x").replace("\n", "\r\n"))
    check("create crlf", code(r) == "invalid_argument")

    # ---- read / list / search / graph
    r = op(pageread.wiki_page_read, ctx, "DEF-0002-klient")
    check("read page", r["data"]["sha256"] == def_sha and r["data"]["text"].startswith("1\t---"),
          str(r))
    r = op(pageread.wiki_page_read, ctx, "wiki/DEF-0002-klient.md", {"start_line": 6, "end_line": 7})
    check("read range", r["data"]["text"] == "6\t# Клиент", str(r))
    r = op(pageread.wiki_page_read, ctx, "log.md")
    check("read service file", r["outcome"] == "completed")
    r = op(pageread.wiki_page_read, ctx, "../AGENTS")
    check("read outside", code(r) in ("invalid_argument", "path_forbidden"), str(r))
    r = op(pageread.wiki_page_list, ctx, "DEF")
    check("list kind", [p["page"] for p in r["data"]["pages"]] == ["wiki/DEF-0002-klient.md"], str(r))
    r = op(pageread.wiki_page_search, ctx, "клиент")
    check("search literal casefold", r["data"]["total_matches"] >= 2, str(r))
    r = op(pageread.wiki_page_search, ctx, "[[SUM", ["DEF"])
    check("search no regex", r["data"]["total_matches"] == 1, str(r))
    r = op(pageread.wiki_graph_read, ctx, page="DEF-0002-klient", hops=1)
    names = {n["name"] for n in r["data"]["nodes"]}
    check("graph hop", names == {"DEF-0002-klient", "SUM-0001-spec"}, str(r))
    check("graph stale warn", any("graph.json" in w for w in r.get("warnings", [])))
    r = op(pageread.wiki_graph_read, ctx, query="Клиент", detail="sections", hops=0)
    check("graph sections", r["data"]["headings"] and r["data"]["nodes"][0]["name"] ==
          "DEF-0002-klient", str(r))
    r = op(pageread.wiki_graph_read, ctx, hops=4)
    check("graph hops limit", code(r) == "invalid_argument")

    # ---- patch / replace
    r = op(pagewrite.wiki_page_patch, ctx, "DEF-0002-klient", "0" * 64,
           [{"start_line": 8, "end_line": 9, "new_text": "x\n"}], {"ingest_id": iid})
    check("patch version", code(r) == "version_conflict")
    r = op(pagewrite.wiki_page_patch, ctx, "DEF-0002-klient", def_sha,
           [{"start_line": 8, "end_line": 9, "new_text": "См. [[SUM-0001-spec]].\n"}],
           {"ingest_id": iid})
    check("patch ok", r["outcome"] == "completed" and r["data"]["replacements"] == 1, str(r))
    def_sha = r["data"]["sha256"]
    r = op(pagewrite.wiki_page_patch, ctx, "DEF-0002-klient", def_sha,
           [{"start_line": 2, "end_line": 3, "new_text": "status: approved\n"}], {"ingest_id": iid})
    check("patch to approved forbidden", code(r) == "protected_object", str(r))
    r = op(pagewrite.wiki_page_replace, ctx, "DEF-0002-klient", def_sha, DEF, {"ingest_id": iid,
                                                                       "x": 1})
    check("context exactly one", code(r) == "invalid_argument")

    # ---- ingest_status / finish
    r = op(ingest_ops.ingest_status, ctx, iid)
    check("status pages", len(r["data"]["pages"]) == 2 and "ingest_finish" in r["data"]["remaining"],
          str(r))
    fake.verdict = "failed"
    r = op(ingest_ops.ingest_finish, ctx, iid)
    check("finish failed lint not closed", r["outcome"] == "partial" and code(r) ==
          "operation_incomplete" and not op(ingest_ops.ingest_status, ctx, iid)["data"]["finished"], str(r))
    check("finish checker called", fake.calls[-1][0].endswith("/ingest_lint_run")
          and fake.calls[-1][1]["ingest_id"] == iid)
    n_calls = len(fake.calls)
    r = op(ingest_ops.ingest_finish, ctx, iid)
    check("finish reuses failed verdict", len(fake.calls) == n_calls and code(r) ==
          "operation_incomplete", str(r))
    # правка страниц меняет набор → новый lint
    r = op(pagewrite.wiki_page_replace, ctx, "DEF-0002-klient", def_sha,
           DEF.replace("См.", "Смотри"), {"ingest_id": iid})
    check("replace ok", r["outcome"] == "completed", str(r))
    def_sha = r["data"]["sha256"]
    import httpx
    fake.fail_with = httpx.ConnectError("refused")
    r = op(ingest_ops.ingest_finish, ctx, iid)
    check("finish checker unavailable", code(r) == "dependency_unavailable", str(r))
    fake.fail_with = None
    fake.verdict = "passed_with_notes"
    r = op(ingest_ops.ingest_finish, ctx, iid)
    check("finish ok", r["outcome"] == "completed" and r["data"]["finished"], str(r))
    check("finish notes warn", any("passed_with_notes" in w for w in r.get("warnings", [])))
    ent, probs = parse_sources(ctx.sources_path)
    check("sources registered", ent.get("raw/a/spec.md", {}).get("sha256") == sha and not probs,
          str(ent))
    check("catalog written", (root / "wiki" / "graph.json").exists() and
          (root / "wiki" / "index.md").exists())
    r = op(ingest_ops.ingest_finish, ctx, iid)
    check("finish idempotent", r["outcome"] == "completed" and r["data"].get("already_finished"))
    r = op(pagewrite.wiki_page_create, ctx, iid, "CON", "late", SUM.format(src="x"))
    check("create in finished ingest", code(r) == "invalid_argument")
    r = op(pageread.wiki_graph_read, ctx)
    check("graph current after finish", r["data"]["stored_graph_current"], str(r.get("warnings")))
    st = parse_log(ctx.log_path)
    check("log chain ok", st.ok and st.records, str(st.problems))

    # ---- scan after ingest
    r = op(sources.source_scan, ctx)
    cats = {i["path"]: i["category"] for i in r["data"]["items"]}
    check("scan unchanged", cats.get("raw/a/spec.md") == "unchanged", str(cats))
    check("scan duplicate", cats.get("raw/a/copy.md") == "duplicate", str(cats))

    # ---- review_correction
    rc = {"review_correction": {"basis": "подтверждение владельца: опечатка",
                                "change": {"page": "DEF-0002-klient",
                                           "expected_sha256": def_sha, "content": DEF}}}
    before = (root / "wiki/DEF-0002-klient.md").read_bytes()
    r = op(pagewrite.wiki_page_replace, ctx, "DEF-0002-klient", def_sha, DEF + "Лишнее.\n", rc)
    check("correction broader rejected", code(r) == "invalid_argument" and
          (root / "wiki/DEF-0002-klient.md").read_bytes() == before, str(r))
    stale = {"review_correction": {"basis": "подтверждение владельца", "change": {
        "page": "DEF-0002-klient", "expected_sha256": "0" * 64, "content": DEF}}}
    r = op(pagewrite.wiki_page_replace, ctx, "DEF-0002-klient", def_sha, DEF, stale)
    check("correction stale allowed version", code(r) == "version_conflict", str(r))
    missing = {"review_correction": {"basis": "RV-20261031-001#M1", "change":
                                    rc["review_correction"]["change"]}}
    r = op(pagewrite.wiki_page_replace, ctx, "DEF-0002-klient", def_sha, DEF, missing)
    check("correction finding resolves", code(r) == "not_found", str(r))
    from wikicore.areas.checks.reviewlog import append
    from wikicore.formats.journal import parse_journal
    append(ctx.journal_path, parse_journal(ctx.journal_path), [{"type": "finding",
        "review_id": "RV-20261031-001", "finding_id": "M1", "location": {"page": "wiki/DEF-0002-klient.md"},
        "reason": "опечатка"}])
    r = op(pagewrite.wiki_page_replace, ctx, "DEF-0002-klient", def_sha, DEF, missing)
    check("review_correction ok", r["outcome"] == "completed" and
          r["data"].get("script_lint", {}).get("verdict") == "passed", str(r))
    check("review_correction lint scripts", fake.calls[-1][0].endswith("/wiki_lint_run"))
    def_sha = r["data"]["sha256"]
    r = op(pagewrite.wiki_page_replace, ctx, "DEF-0002-klient", def_sha, DEF + "\n",
           {"review_correction": {"basis": "x"}})
    check("review_correction fields", code(r) == "invalid_argument")

    changed = DEF.replace("# Клиент", "# Клиенты")
    rc2 = {"review_correction": {"basis": "владелец: исправить заголовок", "change": {
        "page": "DEF-0002-klient", "expected_sha256": def_sha,
        "replacements": [{"start_line": 6, "end_line": 7, "new_text": "# Клиенты\n"}]}}}
    fake.fail_with = httpx.ConnectError("refused")
    r = op(pagewrite.wiki_page_replace, ctx, "DEF-0002-klient", def_sha, changed, rc2)
    check("correction checker unavailable partial", r["outcome"] == "partial" and
          code(r) == "operation_incomplete" and r["data"]["sha256"] ==
          sha256_bytes(changed.encode()) and "скриптовый lint" in r["pending_steps"], str(r))
    check("correction page and catalog saved", (root / "wiki/DEF-0002-klient.md").read_text(
        encoding="utf-8") == changed and op(pageread.wiki_graph_read, ctx)["data"]["stored_graph_current"])
    def_sha = r["data"]["sha256"]
    fake.fail_with = None

    # ---- wiki_page_correct_batch
    sum_p, def_p = root / "wiki/SUM-0001-spec.md", root / "wiki/DEF-0002-klient.md"
    sum_t, def_t = sum_p.read_text(encoding="utf-8"), def_p.read_text(encoding="utf-8")
    sum_new, def_new = sum_t.replace("Текст.", "Текст исправлен."), def_t.replace("См.", "См. также")
    good = [{"page": "SUM-0001-spec", "expected_sha256": sha256_bytes(sum_t.encode()),
             "content": sum_new},
            {"page": "DEF-0002-klient", "expected_sha256": sha256_bytes(def_t.encode()),
             "content": def_new}]
    bad = [good[0], {**good[1], "expected_sha256": "0" * 64}]
    r = op(pagewrite.wiki_page_correct_batch, ctx, "владелец: пакет", bad)
    check("batch preflight all-or-nothing", r["outcome"] == "not_applied" and
          code(r) == "version_conflict" and sum_p.read_text(encoding="utf-8") == sum_t, str(r))
    r = op(pagewrite.wiki_page_correct_batch, ctx, "владелец: пакет", [good[0], good[0]])
    check("batch duplicate page", code(r) == "invalid_argument", str(r))
    r = op(pagewrite.wiki_page_correct_batch, ctx, "владелец: пакет", [])
    check("batch empty", code(r) == "invalid_argument", str(r))
    srcs_changed = [{**good[0], "content": sum_t.replace("sources: [raw/a/spec.md]",
                                                         "sources: [raw/a/copy.md]")}]
    r = op(pagewrite.wiki_page_correct_batch, ctx, "владелец: пакет", srcs_changed)
    check("batch sources protected", code(r) == "invalid_argument", str(r))
    n_lint = sum(1 for u, _ in fake.calls if u.endswith("/wiki_lint_run"))
    r = op(pagewrite.wiki_page_correct_batch, ctx, "владелец: исправить формулировки", good)
    check("batch ok", r["outcome"] == "completed" and r["data"]["pages"] == 2 and
          r["data"]["script_lint"]["verdict"] == "passed", str(r))
    check("batch one lint", sum(1 for u, _ in fake.calls if u.endswith("/wiki_lint_run"))
          == n_lint + 1)
    check("batch written", sum_p.read_text(encoding="utf-8") == sum_new and
          def_p.read_text(encoding="utf-8") == def_new)
    recs = [x for x in parse_log(ctx.log_path).records if x.get("type") == "review_correction"]
    check("batch log per page", {x["page"] for x in recs[-2:]} ==
          {"wiki/SUM-0001-spec.md", "wiki/DEF-0002-klient.md"}, str(recs[-2:]))
    check("batch catalog current", op(pageread.wiki_graph_read, ctx)["data"]["stored_graph_current"])
    def_sha = sha256_bytes(def_new.encode())

    # ---- approved protection (вручную помеченная страница)
    p = root / "wiki" / "SUM-0001-spec.md"
    t = p.read_text(encoding="utf-8").replace("status: draft", "status: approved")
    p.write_bytes(t.encode("utf-8"))
    r = op(pagewrite.wiki_page_replace, ctx, "SUM-0001-spec", sha256_bytes(t.encode("utf-8")), t + "x\n",
           rc)
    check("approved protected", code(r) == "protected_object", str(r))

    # ---- source changed after begin
    (raw / "new.md").write_text("Новый.\n", encoding="utf-8")
    nsha = sha256_file(raw / "new.md")
    r = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/a/new.md", "expected_sha256": nsha}])
    iid2 = r["data"]["ingest_id"]
    check("second ingest id", iid2 != iid, iid2)
    r = op(pagewrite.wiki_page_create, ctx, iid2, "SUM", "new", SUM.format(src="raw/a/new.md"))
    check("create in second", r["outcome"] == "completed", str(r))
    (raw / "new.md").write_text("Изменён.\n", encoding="utf-8")
    r = op(ingest_ops.ingest_finish, ctx, iid2)
    check("finish source changed", code(r) == "version_conflict", str(r))
    r = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/a/new.md",
                                  "expected_sha256": sha256_file(raw / "new.md")}])
    check("begin over changed version", code(r) == "version_conflict", str(r))

    # ---- dangling intent reconciliation
    st = parse_log(ctx.log_path)
    from wikicore.areas.wiki.wikilog import append_records
    tgt = "---\nstatus: draft\nsources: [raw/a/new.md]\n---\n# Висящая\n".encode("utf-8")
    append_records(ctx.log_path, st, [{"type": "write_intent", "ingest_id": iid2,
                                       "page": "CON-0099-hang.md", "before": None,
                                       "target": sha256_bytes(tgt)}])
    (root / "wiki" / "CON-0099-hang.md").write_bytes(tgt)
    r = op(wikicatalog.wiki_catalog_rebuild, ctx)
    check("dangling recovered warn", any("recovered" in w for w in r.get("warnings", [])), str(r))
    r = op(ingest_ops.ingest_status, ctx, iid2)
    check("recovered page in ingest", any(pg["page"] == "wiki/CON-0099-hang.md"
                                          for pg in r["data"]["pages"]), str(r))

    # ---- relink
    (root / "raw" / "b").mkdir()
    shutil.move(str(raw / "spec.md"), str(root / "raw" / "b" / "spec.md"))
    r = op(sources.source_scan, ctx)
    it = {i["path"]: i for i in r["data"]["items"]}
    check("scan ambiguous move is duplicate", it["raw/b/spec.md"]["category"] == "duplicate"
          and it["raw/b/spec.md"].get("possible_move_of") == ["raw/a/spec.md"], str(it))
    (raw / "copy.md").unlink()  # временный корень теста
    p.write_bytes(p.read_bytes().replace(b"status: approved", b"status: draft"))
    r = op(sources.source_scan, ctx)
    cats = {i["path"]: i["category"] for i in r["data"]["items"]}
    check("scan moved", cats.get("raw/b/spec.md") == "moved", str(cats))
    # путь в теле: обычная страница и страница, опирающаяся на запись решения с этим путём
    p.write_bytes(p.read_bytes() + "\nИсточник: raw/a/spec.md, строки 1–3.\n".encode("utf-8"))
    (root / "workspace/decisions/DR-2026-01-01-01.md").write_text(
        "Решение по raw/a/spec.md, хэш закреплён.\n", encoding="utf-8")
    pinned = root / "wiki" / "CON-0098-pinned.md"
    pinned_t = ("---\nstatus: draft\nsources: [\"workspace/decisions/DR-2026-01-01-01.md\"]\n"
                "---\n# Закреплённый\n\nИсточник в решении: raw/a/spec.md.\n")
    pinned.write_bytes(pinned_t.encode("utf-8"))
    r = op(sources.source_relink, ctx, "raw/a/spec.md", "raw/b/spec.md", sha)
    check("relink ok", r["outcome"] in ("completed", "partial") and r["data"]["affected"], str(r))
    ent, _ = parse_sources(ctx.sources_path)
    check("relink sources", "raw/b/spec.md" in ent and "raw/a/spec.md" not in ent)
    pt = p.read_text(encoding="utf-8")
    check("relink page", "raw/b/spec.md" in pt and "raw/a/spec.md" not in pt, pt)
    check("relink body lines reported", any(a.get("body_lines") for a in r["data"]["affected"]),
          str(r["data"]["affected"]))
    check("relink decision-pinned body kept", pinned.read_text(encoding="utf-8") == pinned_t and
          any(x["page"] == "wiki/CON-0098-pinned.md" for x in r["data"]["pending"]),
          str(r["data"]["pending"]))
    # lint: прежний путь в теле → note; закреплённый записью решения → без note
    from wikicore.areas.wiki.lintcheck import run_lint
    p.write_bytes(p.read_bytes() + "Старое: raw/a/spec.md.\n".encode("utf-8"))
    out = run_lint(root, ctx.rules)
    rel = [f for f in out.findings if f["check"] == "relinked_path"]
    check("lint relinked path note", len(rel) == 1 and rel[0]["severity"] == "note" and
          rel[0]["location"]["page"] == "wiki/SUM-0001-spec.md", str(rel))
    check("lint relinked path in checks", "relinked_paths" in out.checked["checks"])

    cancellation_checks(tmp / "cancellation")
    configured_limits_checks(tmp / "configured-limits")
    example_config_checks(tmp / "example-config")

    # ---- MCP через fastmcp Client (in-memory)
    asyncio.run(mcp_checks(ctx))
    asyncio.run(single_correction_mcp_checks(tmp / "single-correction"))


def cancellation_checks(root):
    from wikicore.areas.wiki.wikilog import append_records
    from wikicore.formats.ledger import ingest_states
    root.mkdir()
    (root / "raw").mkdir()
    (root / "wiki").mkdir()
    (root / "raw/a.md").write_text("Источник A\n", encoding="utf-8")
    ctx = Ctx(root, RULES)
    source = {"path": "raw/a.md", "expected_sha256": sha256_file(root / "raw/a.md")}
    iid = op(ingest_ops.ingest_begin, ctx, [source])["data"]["ingest_id"]
    r = op(pagewrite.wiki_page_create, ctx, iid, "SUM", "old", SUM.format(src="raw/a.md"))
    page = r["data"]["page"]
    original = (root / page).read_bytes()
    r = op(ingest_ops.ingest_cancel, ctx, iid, "Отменяю обработку")
    check("cancel partial pages retained", r["outcome"] == "completed" and
          r["data"]["cancelled"] and not r["data"]["finished"] and
          (root / page).read_bytes() == original and not ctx.sources_path.exists(), str(r))
    before_log = ctx.log_path.read_bytes()
    r = op(ingest_ops.ingest_cancel, ctx, iid, "Повтор")
    check("cancel idempotent", r["data"]["already_cancelled"] and ctx.log_path.read_bytes() == before_log)
    check("cancel no finish", code(op(ingest_ops.ingest_finish, ctx, iid)) == "invalid_argument")
    check("cancel no create", code(op(pagewrite.wiki_page_create, ctx, iid, "CON", "late",
                                      SUM.format(src="raw/a.md"))) == "invalid_argument")
    check("cancel no patch", code(op(pagewrite.wiki_page_replace, ctx, page, sha256_bytes(original),
                                    original.decode() + "X\n", {"ingest_id": iid})) == "invalid_argument")
    r = op(ingest_ops.ingest_begin, ctx, [source])
    check("cancel link required", code(r) == "confirmation_required")
    before_pages = sorted(p.name for p in ctx.wiki.glob("*.md") if p.name != "log.md")
    r = op(ingest_ops.ingest_begin, ctx, [source], continues=iid)
    child = r["data"]["ingest_id"]
    check("continue returns SUM without duplicate", r["outcome"] == "completed" and
          r["data"]["previous_sum_pages"][0]["page"] == page and len(r["data"]["pages"]) == 1 and
          sorted(p.name for p in ctx.wiki.glob("*.md") if p.name != "log.md") == before_pages, str(r))
    check("continue active rejected", code(op(ingest_ops.ingest_begin, ctx, [source], continues=child)) == "invalid_argument")
    r = op(ingest_ops.ingest_begin, ctx, [source], continues=iid)
    check("continue repeat resumes child", r["data"].get("resumed") and r["data"]["ingest_id"] == child)
    reopened = Ctx(root, RULES)
    status = op(ingest_ops.ingest_status, reopened, child)
    check("continue state survives context restart", status["data"]["continues"] == iid and
          status["data"]["previous_sum_pages"][0]["page"] == page, str(status))
    op(ingest_ops.ingest_cancel, ctx, child, "Отменяю")
    (root / "raw/a.md").rename(root / "raw/moved.md")
    moved = {"path": "raw/moved.md", "expected_sha256": source["expected_sha256"]}
    r = op(ingest_ops.ingest_begin, ctx, [moved], continues=child)
    check("moved identity retained", r["data"]["attempts"]["sources"][0]["identity"] ==
          f"{iid}:raw/a.md", str(r))
    op(ingest_ops.ingest_cancel, ctx, r["data"]["ingest_id"], "Отменяю")

    # Неопределённое намерение сверяется, но diverged не превращается в cancelled.
    (root / "raw/b.md").write_text("B\n", encoding="utf-8")
    sid = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/b.md", "expected_sha256":
                                    sha256_file(root / "raw/b.md")}])["data"]["ingest_id"]
    target = SUM.format(src="raw/b.md").encode()
    name = "SUM-0099-intent.md"
    append_records(ctx.log_path, ctx.log_state(), [{"type": "write_intent", "ingest_id": sid,
        "page": name, "before": None, "target": sha256_bytes(target)}])
    (ctx.wiki / name).write_bytes(b"different\n")
    r = op(ingest_ops.ingest_cancel, ctx, sid, "Отменяю")
    check("cancel unresolved not cancelled", code(r) == "operation_incomplete" and
          not ingest_states(ctx.log_state())[sid].cancelled, str(r))
    (ctx.wiki / name).write_bytes(target)
    r = op(ingest_ops.ingest_cancel, ctx, sid, "Сверить и отменить")
    check("cancel recovered retained", r["data"]["cancelled"] and any(
          p["page"] == "wiki/" + name and p["status"] == "recovered" for p in r["data"]["pages"]), str(r))
    # Отсутствующий файл нового create соответствует before=None: not_written, не страница.
    (root / "raw/c.md").write_text("C\n", encoding="utf-8")
    cid = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/c.md", "expected_sha256":
                                    sha256_file(root / "raw/c.md")}])["data"]["ingest_id"]
    append_records(ctx.log_path, ctx.log_state(), [{"type": "write_intent", "ingest_id": cid,
        "page": "SUM-0100-absent.md", "before": None, "target": sha256_bytes(target)}])
    r = op(ingest_ops.ingest_cancel, ctx, cid, "Отменяю")
    check("cancel not written", r["data"]["cancelled"] and not r["data"]["pages"], str(r))
    # Несколько изменившихся путей требуют явной связи, без догадки по порядку.
    for n in ("d", "e", "f", "g"):
        (root / f"raw/{n}.md").write_text(n, encoding="utf-8")
    def sources(names):
        return [{"path": f"raw/{n}.md", "expected_sha256": sha256_file(root / f"raw/{n}.md")}
                for n in names]
    mid = op(ingest_ops.ingest_begin, ctx, sources("de"))["data"]["ingest_id"]
    op(ingest_ops.ingest_cancel, ctx, mid, "Отменяю")
    r = op(ingest_ops.ingest_begin, ctx, sources("fg"), continues=mid)
    check("ambiguous source link stops", code(r) == "confirmation_required", str(r))
    r = op(ingest_ops.ingest_begin, ctx, sources("fg"), continues=mid, source_links=[
        {"previous_path": "raw/d.md", "path": "raw/f.md"},
        {"previous_path": "raw/e.md", "path": "raw/g.md"}])
    check("explicit source links accepted", r["outcome"] == "completed", str(r))
    # Существующая регистрация прежней версии остаётся побайтно неизменной.
    from wikicore.formats.ledger import render_sources
    ctx.sources_path.write_bytes(render_sources({"raw/a.md": {"path": "raw/a.md",
        "sha256": "0" * 64, "ingest_id": "OLD"}}))
    prior_sources = ctx.sources_path.read_bytes()
    op(ingest_ops.ingest_cancel, ctx, r["data"]["ingest_id"], "Прекратить")
    check("cancel preserves old SOURCES bytes", ctx.sources_path.read_bytes() == prior_sources)

    (root / "raw/race.md").write_text("Race\n", encoding="utf-8")
    rid = op(ingest_ops.ingest_begin, ctx, [{"path": "raw/race.md", "expected_sha256":
                                    sha256_file(root / "raw/race.md")}])["data"]["ingest_id"]
    op(pagewrite.wiki_page_create, ctx, rid, "CON", "race", SUM.format(src="raw/race.md"))
    def cancel_before_return(*a, **kw):
        op(ingest_ops.ingest_cancel, ctx, rid, "Отменить пока checker отвечает")
        return Resp(200, {"outcome": "completed", "data": {"verdict": "passed", "review_id": "RV-race",
                             "versions": {"lint_revision": LINT_REVISION}}})
    ctx.checker = CheckerClient("http://127.0.0.1:1", 10, post=cancel_before_return)
    r = op(ingest_ops.ingest_finish, ctx, rid)
    check("project refuses late checker success", code(r) == "operation_incomplete" and
          r["data"]["cancelled"] and ctx.sources_path.read_bytes() == prior_sources, str(r))


def temporary_example(root):
    """Синтетический образец структуры servers.yaml; рабочий конфиг не копируется."""
    import yaml
    config = {
        "schema_version": 1, "storage": {"root": str(root)},
        "providers": {"test": {"protocol": "openai_chat_completions",
                               "url": "https://example.invalid/v1",
                               "api_key_env": "AGENT_TEST_API_KEY"}},
        "services": {
            "web_search": {"provider": "test", "model": "test/search",
                           "generation": {"max_tokens": 4000},
                           "response_reserve_tokens": 4000, "timeout_seconds": 180,
                           "verified_filters": []},
            "checker": {"limits": {"lint_script_runs_per_ingest": 3},
                        "provider": "test",
                        "generation": {"max_tokens": 8000}, "context_tokens": 1000000,
                        "response_reserve_tokens": 8000, "timeout_seconds": 300},
            "project": {"calculation": {"timeout_seconds": 300,
                                        "output_limit_bytes": 65536}},
        },
    }
    folder = root / "workspace/config"
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(RULES, folder / "lint.yaml")
    path = folder / "servers.v1.example.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return path


def configured_limits_checks(root):
    import os
    from unittest.mock import patch
    with patch.dict(os.environ, {"CHECKER_MODEL": "test/checker"}):
        _configured_limits_checks(root)


def _configured_limits_checks(root):
    import os
    from unittest.mock import patch
    import yaml
    from mcp_project import project_server as PS
    from wikicore.base.config import load
    from wikicore.areas.checks.reviewlog import append
    root.mkdir()
    (root / "raw").mkdir()
    (root / "wiki").mkdir()
    example = temporary_example(root)
    config = yaml.safe_load(example.read_text(encoding="utf-8"))
    config["storage"]["root"] = str(root)
    config["services"]["checker"]["limits"]["lint_script_runs_per_ingest"] = 5
    path = root / "workspace/config/servers.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    cfg = load("checker", path)
    ctx = PS.make_ctx(path, post=lambda *a, **k: (_ for _ in ()).throw(AssertionError("нет сети")))
    check("project configured checker limit loaded", ctx.checker_limits == cfg.project["limits"]
          and ctx.checker_limits["lint_script_runs_per_ingest"] == 5)
    check("project lint in process", type(ctx.checker).__name__ == "LocalChecker"
          and ctx.checker.cctx.limits["lint_script_runs_per_ingest"] == 5)
    with patch.dict(os.environ):
        os.environ.pop("CHECKER_MODEL", None)
        no_model = PS.make_ctx(path)
    check("project without CHECKER_MODEL: script lint available",
          type(no_model.checker).__name__ == "LocalChecker"
          and no_model.checker.cctx.model is None and no_model.checker_problem is None)
    check("project lint never uses model", ctx.checker.cctx.model is None)
    (root / "raw/a.md").write_text("Источник\n", encoding="utf-8")
    source = {"path": "raw/a.md", "expected_sha256": sha256_file(root / "raw/a.md")}
    r = op(ingest_ops.ingest_begin, ctx, [source])
    old = r["data"]["ingest_id"]
    check("project nondefault initial budget", r["data"]["attempts"]["status"] == "known" and
          r["data"]["attempts"]["base_limit"] == 5 and r["data"]["attempts"]["available"] == 5, str(r))
    # Синтетические события только в журнале временной базы.
    append(ctx.journal_path, ctx.journal(), [
        {"type": "attempt", "event": "script_run", "scope": "ingest", "target_id": old},
        {"type": "attempt", "event": "script_run", "scope": "ingest", "target_id": old},
        {"type": "attempt", "event": "extension", "scope": "ingest", "target_id": old}])
    r = op(ingest_ops.ingest_cancel, ctx, old, "Отменяю")
    check("project cancelled budget configured", r["data"]["attempts"]["used"] == 2 and
          r["data"]["attempts"]["allowed"] == 6 and r["data"]["attempts"]["available"] == 4, str(r))
    r = op(ingest_ops.ingest_begin, ctx, [source], continues=old)
    child = r["data"]["ingest_id"]
    check("project inherited budget configured", r["data"]["attempts"]["used"] == 2 and
          r["data"]["attempts"]["extensions"] == 1 and r["data"]["attempts"]["available"] == 4, str(r))
    r = op(ingest_ops.ingest_status, PS.make_ctx(path), child)
    check("project reloaded budget configured", r["data"]["attempts"]["base_limit"] == 5 and
          r["data"]["attempts"]["available"] == 4, str(r))
    r = op(ingest_ops.ingest_status, Ctx(root, RULES), child)
    budget = r["data"]["attempts"]
    check("project unknown config not default 3", budget["status"] == "unknown" and
          budget["available"] is None and budget["allowed"] is None and
          budget["base_limit"] is None and budget["sources"][0]["used"] == 2, str(r))
    js = ctx.journal()
    js.problems.append("контрольная ошибка")
    with patch.object(ctx, "journal", return_value=js):
        r = op(ingest_ops.ingest_status, ctx, child)
    budget = r["data"]["attempts"]
    check("project corrupt journal unknown remaining", budget["status"] == "unknown" and
          budget["available"] is None and budget["used"] is None and budget["base_limit"] == 5, str(r))
    # Контекст остаётся целым числом и должен превышать резерв.
    for field, value in (("context_tokens", "1M"),
                         ("context_tokens", 1000000.0), ("context_tokens", 8000)):
        changed = json.loads(json.dumps(config))
        changed["services"]["checker"][field] = value
        path.write_text(yaml.safe_dump(changed), encoding="utf-8")
        invalid = load("checker", path)
        check("example rejects profile/context " + str(value), invalid.checker is None and
              invalid.checker_problem is not None)
    # Валидация лимита у project/checker одинакова, без зависимости от API-профиля.
    config["services"]["checker"]["limits"]["lint_script_runs_per_ingest"] = "5"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    from wikicore.base.config import ConfigError
    for service in ("project", "checker"):
        try:
            load(service, path)
            check("invalid limit rejected " + service, False)
        except ConfigError:
            check("invalid limit rejected " + service, True)


def example_config_checks(root):
    import os
    from unittest.mock import patch
    with patch.dict(os.environ, {"CHECKER_MODEL": "test/checker"}):
        _example_config_checks(root)


def _example_config_checks(root):
    from dataclasses import replace
    from unittest.mock import patch
    from mcp_project import project_server as PS
    from wikicore.base import config as C
    from wikicore.external.modelapi import endpoint, request_body
    from mcp_checker import checker_server as CS
    from mcp_web_search import web_search_server as WS
    from wikicore.areas.web.web_record_store import RecordStore
    path = temporary_example(root)
    blocked = AssertionError("конфигурация не должна вызывать сеть")
    with patch("socket.socket.connect", side_effect=blocked), \
            patch("socket.create_connection", side_effect=blocked), \
            patch("httpx.post", side_effect=blocked):
        configs = {service: C.load(service, path) for service in ("project", "checker", "web_search")}
        pc = PS.make_ctx(path)
        cc = CS.make_ctx(path)
        settings = WS.WebSettings.from_config(configs["web_search"])
        # Веб-сервер обычно создаёт write-probe; здесь только read_only store, без запуска stdio/HTTP.
        web = WS.build_server(store=RecordStore(configs["web_search"].root, read_only=True),
                              settings=settings)
        check("example all three server configurations load offline", pc is not None and
              cc.model is not None and web is not None and cc.model_problem is None)
        url = configs["web_search"].web_search.provider.url
        check("example provider URL plain scalar", isinstance(url, str) and
              url == "https://example.invalid/v1")
        for provider_url in (url, url + "/", url + "/chat/completions", url + "/chat/completions/"):
            service = replace(cc.model, provider=replace(cc.model.provider, url=provider_url))
            web_settings = WS.WebSettings(provider_url, settings.model, settings.api_key_env,
                                          settings.generation, settings.timeout, settings.verified_filters)
            check("example identical URL semantics " + provider_url,
                  endpoint(service) == web_settings.url == "https://example.invalid/v1/chat/completions")
        check("example model IDs", settings.model == "test/search" and
              cc.model.model == "test/checker")
        check("example checker context", type(cc.model.context_tokens) is int and cc.model.context_tokens == 1000000 and
              cc.model.generation == {"max_tokens": 8000} and cc.model.response_reserve_tokens == 8000)
        check("profile not API capability", "profile" not in request_body(cc.model, []) and
              "context_tokens" not in request_body(cc.model, []))
        check("example project checker limits agree", pc.checker_limits == cc.limits)
        print("example loaded offline: project, checker, web_search; URL=" + url +
              "; endpoint=" + settings.url + "; checker=" + cc.model.model)


async def mcp_checks(ctx):
    from fastmcp import Client
    from mcp_project import project_server as PS
    srv = PS.build_server(ctx)
    async with Client(srv) as c:
        tools = {t.name: t for t in await c.list_tools()}
        need = {"source_scan", "source_read", "source_relink", "ingest_begin", "ingest_status",
                "ingest_finish", "ingest_cancel", "wiki_page_list", "wiki_page_read", "wiki_page_search",
                "wiki_graph_read", "wiki_page_create", "wiki_page_replace", "wiki_page_patch",
                "wiki_page_correct_batch", "wiki_catalog_rebuild"}
        check("mcp tools registered", need <= set(tools), str(sorted(tools)))
        check("mcp no ingest_lint_run", "ingest_lint_run" not in tools)
        check("mcp cancel confirmation contract", set(tools["ingest_cancel"].input_schema["required"]) ==
              {"ingest_id", "owner_statement"} and not tools["ingest_cancel"].annotations.read_only_hint)
        check("mcp continuation parameters", {"continues", "source_links"} <=
              set(tools["ingest_begin"].input_schema["properties"]))
        check("mcp readonly annotation", tools["wiki_page_read"].annotations.read_only_hint is True)
        check("mcp finish description", "автоматический lint" in tools["ingest_finish"].description)
        res = await c.call_tool("wiki_page_list", {"kind": "DEF"})
        data = res.structured_content
        check("mcp call list", data and data["outcome"] == "completed", str(data))
        res = await c.call_tool("wiki_page_read", {"page": "nope"}, raise_on_error=False)
        data = res.structured_content
        check("mcp error as outcome", data and data["outcome"] == "not_applied", str(data))


async def single_correction_mcp_checks(root):
    from fastmcp import Client
    from mcp_project import project_server as PS

    (root / "raw").mkdir(parents=True)
    (root / "wiki").mkdir()
    ctx = PS.make_ctx(temporary_example(root))
    source = root / "raw/a.md"
    source.write_text("Источник\n", encoding="utf-8")
    original = SUM.format(src="raw/a.md")
    ingest_id = op(ingest_ops.ingest_begin, ctx, [
        {"path": "raw/a.md", "expected_sha256": sha256_file(source)}])["data"]["ingest_id"]
    page = op(pagewrite.wiki_page_create, ctx, ingest_id, "SUM", "sample", original)["data"]["page"]
    ingest = op(ingest_ops.ingest_finish, ctx, ingest_id)
    check("single correction fixture ingested", ingest["outcome"] == "completed", str(ingest))

    basis = "Тестовое согласие владельца: заменить «Текст.» на «Исправленный текст.»"
    corrected = original.replace("Текст.", "Исправленный текст.")
    changed_line = original.splitlines().index("Текст.") + 1
    async with Client(PS.build_server(ctx)) as client:
        tool = next(t for t in await client.list_tools() if t.name == "wiki_page_correct_batch")
        check("mcp single correction described", "ровно один элемент changes" in tool.description
              and set(tool.input_schema["required"]) == {"basis", "changes"})
        current = (await client.call_tool("wiki_page_read", {"page": page})).structured_content
        sha_before = current["data"]["sha256"]
        args = {"basis": basis, "changes": [{
            "page": page, "expected_sha256": sha_before,
            "replacements": [{"start_line": changed_line, "end_line": changed_line + 1,
                              "new_text": "Исправленный текст.\n"}],
        }]}
        result = (await client.call_tool("wiki_page_correct_batch", args)).structured_content
        data = result.get("data") or {}
        check("mcp single correction saves one page and runs script lint",
              result["outcome"] == "completed" and data.get("pages") == 1
              and data.get("script_lint", {}).get("verdict") == "passed", str(result))
        page_file = root / page
        check("mcp single correction exact bytes", page_file.read_bytes() == corrected.encode("utf-8"))
        records = [r for r in parse_log(ctx.log_path).records if r.get("type") == "review_correction"]
        check("mcp single correction records basis and versions",
              len(records) == 1 and records[0]["page"] == page and records[0]["basis"] == basis
              and records[0]["sha256_before"] == sha_before
              and records[0]["sha256_after"] == sha256_file(page_file), str(records))
        log_after = ctx.log_path.read_bytes()
        stale = (await client.call_tool("wiki_page_correct_batch", args)).structured_content
        check("mcp single correction rejects stale version without writes",
              stale["outcome"] == "not_applied" and code(stale) == "version_conflict"
              and ctx.log_path.read_bytes() == log_after
              and page_file.read_bytes() == corrected.encode("utf-8"), str(stale))


if __name__ == "__main__":
    main()
