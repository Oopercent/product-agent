"""Проверки решений, эталонов, задач, расчётов, результатов и handoff.

Временный корень, подставной checker; платных и сетевых вызовов нет.
"""
from __future__ import annotations
from testsupport.paths import vault_rules


import asyncio
import builtins
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent

from wikicore.areas.wiki import approval as A  # noqa: E402
from wikicore.areas.tasks import (  # noqa: E402
    calculations, handoff, publishing, results, taskcard, taskfiles, taskstate,
)
from wikicore.areas.wiki import ingest, pagewrite  # noqa: E402
from wikicore.base.errors import run_op  # noqa: E402
from wikicore.base.fsutil import seal, sha256_bytes, sha256_file  # noqa: E402
from wikicore.formats.ledger import parse_log  # noqa: E402
from wikicore.formats.lintversion import LINT_REVISION  # noqa: E402
from testsupport.checker_stub import CheckerClient  # noqa: E402
from wikicore.areas.wiki.project_base import Ctx  # noqa: E402
from wikicore.formats.taskmodel import Card, PLAN_HASH_SCHEMA, SEC_CONFIRM, SEC_RESULT  # noqa: E402

RULES = vault_rules()
FAILS: list[str] = []
COUNT = 0


def check(name, cond, detail=""):
    global COUNT
    COUNT += 1
    if not cond:
        FAILS.append(name)
        print(f"FAIL {name} {detail}"[:2500])


class Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._b = body

    def json(self):
        return self._b


def fake_post(url, json=None, headers=None, timeout=None):
    return Resp(200, {"outcome": "completed",
                      "data": {"verdict": "passed", "review_id": "RV-1", "findings_count": 0,
                               "versions": {"lint_revision": LINT_REVISION}}})


def op(fn, *a, **k):
    return run_op(fn, *a, **k)


def code(r):
    return (r.get("error") or {}).get("code")


def wb(p: Path, s: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(s.encode("utf-8"))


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

См. [[SUM-0001-spec#Раздел]].
"""

DECISION = """---
title: Методика сегментации
kind: methodology
status: accepted
decision_maker: owner
scope: сегментация клиентов
sources: [raw/a/spec.md]
---
## Контекст

Нужна единая методика.

## Решение и обоснование

Принять методику A.

## Последствия

Пересчёт не требуется.
"""

CARD = """## Цель

Сравнить два подхода.

## Уровень

L2

## Критерии готовности

Таблица и основания.
"""

SCRIPT = """import json, os, pathlib
inp = json.load(open(os.environ["AGENT_CALC_INPUTS"], encoding="utf-8"))
par = json.load(open(os.environ["AGENT_CALC_PARAMS"], encoding="utf-8"))
out = pathlib.Path(os.environ["AGENT_CALC_OUT"])
rows = pathlib.Path(inp[0]["local_path"]).read_text(encoding="utf-8").strip().split("\\n")[1:]
total = sum(int(r.split(",")[1]) for r in rows) * par.get("k", 1)
(out / "total.json").write_text(json.dumps({"total": total, "secret_seen":
    any(k == "AGENT_TEST_SECRET" for k in os.environ)}), encoding="utf-8")
print("ok", total)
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
    for d in ("raw/a", "wiki", "workspace/verdicts", "workspace/decisions",
              "workspace/approved_copies", "workspace/tasks", "workspace/incoming"):
        (root / d).mkdir(parents=True)
    os.environ["AGENT_TEST_SECRET"] = "s3cr3t-value"
    ctx = Ctx(root, RULES, checker=CheckerClient("http://127.0.0.1:1", 10, post=fake_post),
              calc={"python": sys.executable, "timeout_seconds": 60,
                    "output_limit_bytes": 100000},
              secret_envs=["AGENT_TEST_SECRET"])
    wb(root / "raw/a/spec.md", "# Спец\n\nОпределение клиента: 42.\n")
    approval_checks(ctx, root)
    task_checks(ctx, root)
    cleanup_checks(ctx, root)
    reference_checks(ctx, root)
    web_page_reference_checks(ctx, root)
    attachment_checks(ctx, root)
    plan_checks(ctx, root)
    gate_checks(ctx, root)
    fail_fast_checks(ctx)
    asyncio.run(mcp_checks(ctx))


# ======================================================================== approval

def approval_checks(ctx, root):
    # решения
    r = op(A.decision_create, ctx, DECISION)
    check("decision create", r["outcome"] == "completed", str(r))
    did = r["data"]["decision_id"]
    check("decision id format", did.startswith("DR-") and len(did) == len("DR-261031-01"),
          did)
    r = op(A.decision_create, ctx, DECISION.replace("kind: methodology", "kind: other"))
    check("decision bad kind", code(r) == "invalid_argument")
    r = op(A.decision_create, ctx, DECISION.replace("## Последствия\n\nПересчёт не требуется.\n",
                                                    ""))
    check("decision missing section", code(r) == "invalid_argument", str(r))
    r = op(A.decision_create, ctx, DECISION.replace("decision_maker: owner",
                                                    "decision_maker: Евгений"))
    check("decision maker warn", r["outcome"] == "completed"
          and any("owner" in w for w in r.get("warnings", [])), str(r))
    r = op(A.decision_read, ctx, did)
    check("decision read", r["data"]["status"] == "accepted" and f"id: {did}" in r["data"]["text"],
          str(r))
    dsha = r["data"]["sha256"]
    r = op(A.decision_supersede, ctx, did, "0" * 64, DECISION)
    check("supersede version", code(r) == "version_conflict")
    r = op(A.decision_supersede, ctx, did, dsha, DECISION.replace("методику A", "методику B"))
    check("supersede ok", r["outcome"] == "completed" and r["data"]["supersedes"] == did, str(r))
    new_id = r["data"]["decision_id"]
    old = op(A.decision_read, ctx, did)["data"]
    check("supersede old marked", old["status"] == "superseded"
          and f"superseded_by: {new_id}" in old["text"], old["text"][:300])
    check("supersede new links", f"supersedes: {did}" in op(A.decision_read, ctx,
                                                             new_id)["data"]["text"])
    r = op(A.decision_supersede, ctx, did, old["sha256"], DECISION)
    check("supersede twice", code(r) == "invalid_argument", str(r))
    check("no placeholder file", not any("0000" in p.name for p in
                                         (root / "workspace/decisions").iterdir()))

    # страницы через ingest
    sha = sha256_file(root / "raw/a/spec.md")
    r = op(ingest.ingest_begin, ctx, [{"path": "raw/a/spec.md", "expected_sha256": sha}])
    iid = r["data"]["ingest_id"]
    op(pagewrite.wiki_page_create, ctx, iid, "SUM", "spec", SUM)
    r = op(pagewrite.wiki_page_create, ctx, iid, "DEF", "klient", DEF)
    def_sha = r["data"]["sha256"]
    r = op(ingest.ingest_finish, ctx, iid)
    check("ingest finished", r["outcome"] == "completed", str(r))

    # approve
    r = op(A.wiki_page_approve, ctx, "DEF-0002-klient", def_sha,
           DEF.replace("Раздел]].", "Раздел]]. Иное."), "утверждаю")
    check("approve content differs", code(r) == "invalid_argument", str(r))
    r = op(A.wiki_page_approve, ctx, "SUM-0001-spec",
           sha256_file(root / "wiki/SUM-0001-spec.md"), SUM, "x")
    check("approve kind not approvable", code(r) == "invalid_argument", str(r))
    r = op(A.wiki_page_approve, ctx, "DEF-0002-klient", def_sha, DEF, "утверждаю, владелец")
    check("approve ok", r["outcome"] == "completed", str(r))
    adid = (r.get("data") or {}).get("decision_id")
    page = (root / "wiki/DEF-0002-klient.md").read_text(encoding="utf-8")
    base = root / "workspace/approved_copies/DEF-0002-klient.md"
    check("approve page status", "status: approved" in page and
          f"workspace/decisions/{adid}.md" in page, page)
    check("approve baseline equal", base.is_file() and base.read_bytes() ==
          (root / "wiki/DEF-0002-klient.md").read_bytes())
    check("approve decision exists", (root / f"workspace/decisions/{adid}.md").is_file())
    lst = parse_log(ctx.log_path)
    check("approve logged", any(x.get("type") == "approval" for x in lst.records))
    r = op(A.wiki_approval_check, ctx)
    check("approval check ok", r["data"]["all_ok"] and r["data"]["checked"] == 1, str(r))
    page_sha = sha256_file(root / "wiki/DEF-0002-klient.md")
    r = op(A.wiki_page_approve, ctx, "DEF-0002-klient", page_sha, page, "ещё")
    check("approve twice", code(r) == "invalid_argument")

    # amend
    new_text = page.replace("См. [[SUM-0001-spec#Раздел]].", "См. [[SUM-0001-spec]].")
    r = op(A.wiki_page_amend, ctx, "DEF-0002-klient", page_sha, "0" * 64, new_text, "правка")
    check("amend baseline version", code(r) == "version_conflict")
    r = op(A.wiki_page_amend, ctx, "DEF-0002-klient", page_sha, page_sha,
           new_text.replace("status: approved", "status: draft"), "правка")
    check("amend keeps approved", code(r) == "invalid_argument")
    r = op(A.wiki_page_amend, ctx, "DEF-0002-klient", page_sha, page_sha, new_text,
           "уточнение ссылки")
    check("amend ok", r["outcome"] == "completed" and r["data"]["changed_lines"] >= 1, str(r))
    page2 = (root / "wiki/DEF-0002-klient.md").read_bytes()
    check("amend baseline synced", base.read_bytes() == page2)
    mdid = r["data"]["decision_id"]
    dtext = (root / f"workspace/decisions/{mdid}.md").read_text(encoding="utf-8")
    check("amend decision keeps old text", "### Старый текст" in dtext
          and "#Раздел]]" in dtext, dtext[:500])

    # расхождение эталона
    wb(base, base.read_text(encoding="utf-8") + "лишнее\n")
    r = op(A.wiki_approval_check, ctx, ["DEF-0002-klient"])
    check("approval check differs", not r["data"]["all_ok"] and
          r["data"]["pages"][0]["state"] == "differs", str(r))
    p2 = sha256_bytes(page2)
    r = op(A.wiki_page_amend, ctx, "DEF-0002-klient", p2, sha256_file(base), new_text + "x\n",
           "ещё")
    check("amend stops on mismatch", code(r) == "protected_object", str(r))
    base.write_bytes(page2)  # восстановление во временном корне


# ======================================================================== tasks

def task_checks(ctx, root):
    r = op(taskcard.task_create, ctx, "Сравнение подходов", CARD, next_step="Проверить")
    check("task create", r["outcome"] == "completed" and r["data"]["level"] == "L2", str(r))
    tid = r["data"]["task_id"]
    card_sha, plan_sha = r["data"]["card_sha256"], r["data"]["plan_sha256"]
    r2 = op(taskcard.task_create, ctx, "Вторая", "## Цель\n\nX.\n", next_step="Проверить")
    check("task id sequence", r2["data"]["task_id"][:-3] == tid[:-3]
          and int(r2["data"]["task_id"][-3:]) == int(tid[-3:]) + 1, str(r2))
    check("task no level warn", any("уровень" in w for w in r2.get("warnings", [])))
    r = op(taskcard.task_create, ctx, "X", "## Состав результата\n\nподделка\n", next_step="Проверить")
    check("task create server section", code(r) == "protected_object", str(r))
    r = op(taskcard.task_create, ctx, "X", "a\r\nb", next_step="Проверить")
    check("task create crlf", code(r) == "invalid_argument")
    r = op(taskstate.task_read, ctx, "T-1")
    check("task read bad id", code(r) == "invalid_argument")
    r = op(taskstate.task_read, ctx, tid)
    check("task read", r["data"]["card_sha256"] == card_sha and r["data"]["text"].startswith(
        "# Сравнение подходов"), str(r))

    # подтверждение плана
    r = op(taskcard.task_confirm, ctx, tid, "план целиком", "0" * 64, "Подтверждаю план")
    check("confirm stale plan", code(r) == "version_conflict")
    r = op(taskcard.task_confirm, ctx, tid, "план целиком", plan_sha, "Подтверждаю план")
    check("confirm ok", r["outcome"] == "completed" and "не является" in r["data"]["note"], str(r))
    card_sha = r["data"]["card_sha256"]
    check("confirm keeps plan sha", Card((root / f"workspace/tasks/{tid}/task_card.md")
                                        .read_text(encoding="utf-8")).plan_sha256 == plan_sha)

    # update
    r = op(taskcard.task_update, ctx, tid, card_sha, [{"section": "Подтверждения и принятие",
                                                "content": "x"}])
    check("update server forbidden", code(r) == "protected_object")
    r = op(taskcard.task_update, ctx, tid, "1" * 64, [{"section": "Цель", "content": "Y"}])
    check("update version", code(r) == "version_conflict")
    r = op(taskcard.task_update, ctx, tid, card_sha, [{"section": "Оставшаяся работа",
                                                "content": "Расчёт итога."}])
    check("update add", r["outcome"] == "completed" and r["data"]["applied"][0]["action"] ==
          "added", str(r))
    card_sha = r["data"]["card_sha256"]
    check("update remaining work keeps plan", r["data"]["plan_sha256"] == plan_sha
          and not any("подтвердите план" in w for w in r.get("warnings", [])), str(r))
    plan_sha = r["data"]["plan_sha256"]
    txt = (root / f"workspace/tasks/{tid}/task_card.md").read_text(encoding="utf-8")
    check("update keeps confirmations", "Подтверждаю план" in txt and
          txt.index("Оставшаяся работа") < txt.index("Подтверждения и принятие"), txt)
    r = op(taskcard.task_update, ctx, tid, card_sha, [{"section": "Уровень", "content": "L1"}])
    check("update level down warn", any("понижен" in w for w in r.get("warnings", [])), str(r))
    card_sha = r["data"]["card_sha256"]
    r = op(taskcard.task_update, ctx, tid, card_sha, [{"section": "Уровень", "content": "L2"}])
    card_sha, plan_sha = r["data"]["card_sha256"], r["data"]["plan_sha256"]
    r = op(taskcard.task_confirm, ctx, tid, "план целиком", plan_sha, "Подтверждаю новый план")
    card_sha = r["data"]["card_sha256"]

    # файлы задачи
    r = op(taskfiles.task_file_create, ctx, tid, "calc.py", SCRIPT)
    check("file create", r["outcome"] == "completed", str(r))
    script_sha = r["data"]["sha256"]
    r = op(taskfiles.task_file_create, ctx, tid, "calc.py", SCRIPT)
    check("file create exists", code(r) == "already_exists", str(r))
    for bad in ("calc_records/x.txt", "task_card.md", "handoff.md", "../T-x/a.md",
                ".tmp-product-agent-a"):
        r = op(taskfiles.task_file_create, ctx, tid, bad, "x")
        check(f"file create protected {bad}", code(r) in ("protected_object", "path_forbidden",
                                                          "invalid_argument"), str(r))
    r = op(taskfiles.task_file_read, ctx, tid, "calc.py", {"start_line": 1, "end_line": 1})
    check("file read range", r["data"]["text"].startswith("import json") and
          r["data"]["end_line"] == 1 and r["data"]["sha256"] == script_sha, str(r))
    r = op(taskfiles.task_file_replace, ctx, tid, "calc.py", "0" * 64, "x")
    check("file replace version", code(r) == "version_conflict")
    r = op(taskfiles.task_file_replace, ctx, tid, "task_card.md", card_sha, "x")
    check("file replace card protected", code(r) == "protected_object", str(r))
    wb(root / "raw/a/data.csv", "id,v\n1,10\n2,32\n")
    data_sha = sha256_file(root / "raw/a/data.csv")

    # расчёт
    inp = [{"path": "raw/a/data.csv", "expected_sha256": data_sha}]
    r = op(calculations.calculation_run, ctx, tid, "calc.py", "0" * 64, inp, {})
    check("calc script version", code(r) == "version_conflict")
    r = op(calculations.calculation_run, ctx, tid, "calc.py", script_sha,
           [{"path": "raw/a/data.csv", "expected_sha256": "0" * 64}], {})
    check("calc input version", code(r) == "version_conflict")
    r = op(calculations.calculation_run, ctx, tid, "calc.py", script_sha,
           [{"path": "config/servers.yaml", "expected_sha256": "0" * 64}], {})
    check("calc input forbidden area", code(r) == "path_forbidden", str(r))
    r = op(calculations.calculation_run, ctx, tid, "calc.py", script_sha, inp, {"k": 2}, ["total.json"])
    check("calc ok", r["outcome"] == "completed" and r["data"]["status"] == "succeeded", str(r))
    cid = r["data"]["calculation_id"]
    rec_dir = root / f"workspace/tasks/{tid}/calc_records/{cid}"
    out = json.loads((rec_dir / "outputs/total.json").read_text(encoding="utf-8"))
    check("calc result by code", out["total"] == 84, str(out))
    check("calc secret removed", out["secret_seen"] is False, str(out))
    rec = json.loads((rec_dir / "record.json").read_text(encoding="utf-8"))
    check("calc record keys", {"calculation_id", "script", "inputs", "parameters", "outputs",
                               "status", "exit_code", "environment"} <= set(rec), str(rec))
    check("calc record no secret value", "s3cr3t-value" not in
          (rec_dir / "record.json").read_text(encoding="utf-8"))
    check("calc record removed env names", "AGENT_TEST_SECRET" in
          rec["environment"]["removed_env_names"])
    r = op(calculations.calculation_read, ctx, tid, cid)
    check("calc read", r["data"]["checks"]["seal_ok"] and r["data"]["checks"]["script_copy_ok"]
          and "ok 84" in r["data"]["stream_heads"]["stdout"], str(r)[:800])
    r = op(calculations.calculation_run, ctx, tid, from_record=cid, script_path="calc.py")
    check("calc from_record exclusive", code(r) == "invalid_argument")
    r = op(calculations.calculation_run, ctx, tid, from_record=cid)
    check("calc from_record new id", r["data"]["status"] == "succeeded" and
          r["data"]["calculation_id"] != cid, str(r))
    r = op(calculations.calculation_run, ctx, tid, "calc.py", script_sha, inp)
    check("calc parameters explicit", code(r) == "invalid_argument", str(r))
    r = op(calculations.calculation_run, ctx, tid, "calc.py", script_sha, parameters={})
    check("calc inputs explicit", code(r) == "invalid_argument", str(r))
    # падающий скрипт
    op(taskfiles.task_file_create, ctx, tid, "bad.py", "raise SystemExit(3)\n")
    r = op(calculations.calculation_run, ctx, tid, "bad.py", sha256_bytes(b"raise SystemExit(3)\n"), [], {})
    check("calc failure not success", r["data"]["status"] == "failed" and
          r["data"]["exit_code"] == 3 and r.get("warnings"), str(r))
    r = op(calculations.calculation_run, ctx, tid, "calc.py", script_sha, inp, {}, ["nope.json"])
    check("calc missing output", r["data"]["status"] == "output_missing", str(r))
    # таймаут
    slow = "import time\ntime.sleep(30)\n"
    op(taskfiles.task_file_create, ctx, tid, "slow.py", slow)
    ctx.calc["timeout_seconds"] = 2
    r = op(calculations.calculation_run, ctx, tid, "slow.py", sha256_bytes(slow.encode()), [], {})
    check("calc timeout", r["data"]["status"] == "timeout", str(r))
    ctx.calc["timeout_seconds"] = 60
    r = op(taskfiles.task_file_replace, ctx, tid, f"calc_records/{cid}/record.json",
           sha256_file(rec_dir / "record.json"), "x")
    check("calc record protected", code(r) == "protected_object", str(r))

    # результат
    op(taskfiles.task_file_create, ctx, tid, "report.md", "# Отчёт\n\nИтог 84 (расчёт).\n")
    op(taskfiles.task_file_create, ctx, tid, "table.csv", "a,b\n1,2\n")
    r = op(results.result_update, ctx, tid, card_sha, "report.md", ["table.csv"],
           [{"kind": "calc", "ref": cid}, {"kind": "source", "ref": "raw/a/data.csv"}])
    check("result update", r["outcome"] == "completed", str(r))
    csha = r["data"]["content_sha256"]
    card_sha = r["data"]["card_sha256"]
    r = op(results.result_update, ctx, tid, card_sha, "report.md", ["report.md"], [])
    check("result duplicate file", code(r) == "invalid_argument")
    r = op(results.result_update, ctx, tid, card_sha, "report.md", [], [{"kind": "calc",
                                                                   "ref": "C-999"}])
    check("result missing calc", code(r) == "not_found")
    for att, refs in ((None, []), ([], None)):
        r = op(results.result_update, ctx, tid, card_sha, "report.md", att, refs)
        check("result explicit lists " + str(att), code(r) == "invalid_argument", str(r))
    r = op(taskstate.task_status, ctx, tid)
    st = r["data"]
    check("status result", st["result"]["content_sha256"] == csha and
          st["result"]["working_files_match"] and not st["result"]["accepted_current_version"],
          str(st)[:1500])
    check("status calcs", len(st["calculations"]) >= 4 and st["calculations"][0]["seal_ok"],
          str(st["calculations"]))
    check("status plan confirmed", any(c["kind"] == "plan" and c["current"]
                                       for c in st["confirmations"]), str(st["confirmations"]))
    check("status checks", set(st["checks"]) == {"unknown_paid_outcomes"}, str(st))

    card_path = root / f"workspace/tasks/{tid}/task_card.md"
    original_card = card_path.read_bytes()
    for level in ("", "L3", "L1 и L2"):
        card_path.write_bytes(original_card.replace(b"\nL2\n", ("\n" + level + "\n").encode()))
        r = op(publishing.result_publish, ctx, tid, csha, [
            {"result_file": "report.md", "raw_path": "raw/invalid-level/report.md"}])
        check("publish invalid card level " + level, code(r) == "invalid_argument" and
              not (root / "raw/invalid-level").exists(), str(r))
    card_path.write_bytes(original_card)

    # публикация до принятия L2
    dest = [{"result_file": "report.md", "raw_path": "raw/results/report.md"},
            {"result_file": "table.csv", "raw_path": "raw/results/table.csv"}]
    r = op(publishing.result_publish, ctx, tid, csha, dest)
    check("publish needs accept", code(r) == "confirmation_required", str(r))
    r = op(results.result_accept, ctx, tid, "0" * 64, "весь комплект", "Принимаю")
    check("accept version", code(r) == "version_conflict")
    r = op(results.result_accept, ctx, tid, csha, "весь комплект", "Принимаю отчёт")
    check("accept ok", r["outcome"] == "completed", str(r))
    r = op(publishing.result_publish, ctx, tid, csha, dest[:1])
    check("publish whole set", code(r) == "invalid_argument", str(r))
    r = op(publishing.result_publish, ctx, tid, csha, [dest[0], {"result_file": "table.csv",
                                                        "raw_path": "wiki/x.csv"}])
    check("publish outside raw", code(r) == "path_forbidden", str(r))
    wb(root / "raw/results/table.csv", "существующий\n")
    r = op(publishing.result_publish, ctx, tid, csha, dest)
    check("publish target exists", code(r) == "already_exists"
          and not (root / "raw/results/report.md").exists(), str(r))
    (root / "raw/results/table.csv").unlink()
    r = op(publishing.result_publish, ctx, tid, csha, dest)
    check("publish ok", r["outcome"] == "completed" and r["data"]["complete"]
          and len(r["data"]["ingest_pending"]["sources"]) == 2, str(r))
    check("publish bytes", (root / "raw/results/report.md").read_bytes() ==
          (root / f"workspace/tasks/{tid}/report.md").read_bytes())
    check("publish kept working copies", (root / f"workspace/tasks/{tid}/report.md").is_file())
    r = op(taskstate.task_status, ctx, tid)
    pl = r["data"]["result"]["placements"]
    check("status placements", len(pl) == 2 and all(x["state"] == "matches" for x in pl), str(pl))
    # ingest продолжается штатно
    ip = op(publishing.result_publish, ctx, tid, csha, dest)
    check("publish repeat exists", code(ip) == "already_exists")

    # export
    r = op(results.result_export, ctx, tid, csha)
    check("export prepared", r["outcome"] == "completed" and len(r["data"]["files"]) == 2
          and "не подтверждается" in r["data"]["note"], str(r)[:500])

    # изменение файла комплекта меняет версию
    rsha = sha256_file(root / f"workspace/tasks/{tid}/report.md")
    r = op(taskfiles.task_file_replace, ctx, tid, "report.md", rsha, "# Отчёт\n\nИтог иной.\n")
    check("replace result file warns", any("версия комплекта" in w
                                           for w in r.get("warnings", [])), str(r))
    r = op(results.result_export, ctx, tid, csha)
    check("export stale files", code(r) == "version_conflict", str(r))
    r = op(publishing.result_publish, ctx, tid, csha, dest)
    check("publish stale files", code(r) in ("version_conflict", "already_exists"), str(r))

    # handoff
    card_sha = op(taskstate.task_read, ctx, tid)["data"]["card_sha256"]
    r = op(handoff.handoff_save, ctx, tid, card_sha,
           "## Состояние\n\nОтчёт опубликован.\n\n## Следующий шаг\n\ningest_begin.\n", csha)
    check("handoff save", r["outcome"] == "completed", str(r))
    hsha = r["data"]["sha256"]
    r = op(handoff.handoff_save, ctx, tid, card_sha, "новый")
    check("handoff exists needs sha", code(r) == "already_exists")
    r = op(handoff.handoff_read, ctx, tid)
    check("handoff read", r["data"]["sha256"] == hsha and
          r["data"]["header"]["content_sha256"] == csha and
          not r["data"]["versions_changed_since"], str(r)[:800])
    op(taskcard.task_update, ctx, tid, card_sha, [{"section": "Оставшаяся работа",
                                            "content": "ingest."}])
    r = op(handoff.handoff_read, ctx, tid)
    check("handoff progress changes card not plan", "card" in r["data"]["versions_changed_since"]
          and "plan" not in r["data"]["versions_changed_since"], str(r))
    r = op(taskstate.task_status, ctx, tid)
    check("status handoff", r["data"]["handoff"]["sha256"] == hsha, str(r["data"]["handoff"]))


def cleanup_checks(ctx, root):
    r = op(taskcard.task_create, ctx, "Удаление только итогов", CARD.replace("L2", "L1"), next_step="Проверить")
    tid = r["data"]["task_id"]
    card_sha = r["data"]["card_sha256"]
    td = root / "workspace/tasks" / tid
    wb(td / "r.md", "# Итог\n")
    wb(td / "input.csv", "x\n1\n")
    wb(td / "keep.py", "print('сохранить')\n")
    wb(td / "calc_input.csv", "x\n2\n")
    calc = op(calculations.calculation_run, ctx, tid, "keep.py", sha256_file(td / "keep.py"),
              [{"path": f"workspace/tasks/{tid}/calc_input.csv",
                "expected_sha256": sha256_file(td / "calc_input.csv")}], {})
    calc_id = calc["data"]["calculation_id"]
    r = op(results.result_update, ctx, tid, card_sha, "r.md", ["input.csv", "keep.py", "calc_input.csv"],
           [{"kind": "task_file", "ref": "input.csv"}])
    sha = r["data"]["content_sha256"]
    dest = [{"result_file": n, "raw_path": f"raw/cleanup/{n}"}
            for n in ("r.md", "input.csv", "keep.py", "calc_input.csv")]
    original = publishing.atomic_create
    def broken(path, data):
        if path.name == "input.csv":
            raise OSError("контрольный сбой во временной базе")
        return original(path, data)
    publishing.atomic_create = broken
    try:
        r = op(publishing.result_publish, ctx, tid, sha, dest, True)
    finally:
        publishing.atomic_create = original
    check("cleanup partial keeps all", r["outcome"] == "partial" and
          all((td / n).is_file() for n in ("r.md", "input.csv", "keep.py")), str(r))
    dest[0]["expected_target_sha256"] = sha256_file(root / "raw/cleanup/r.md")
    r = op(publishing.result_publish, ctx, tid, sha, dest, True)
    check("cleanup only final copy removed", r["outcome"] == "completed" and
          not (td / "r.md").exists() and all((td / n).is_file() for n in
              ("input.csv", "keep.py", "calc_input.csv", f"calc_records/{calc_id}/record.json")), str(r))
    r = op(taskcard.task_create, ctx, "Mismatch", CARD.replace("L2", "L1"), next_step="Проверить")
    tid2 = r["data"]["task_id"]
    td2 = root / "workspace/tasks" / tid2
    wb(td2 / "r.md", "# R\n")
    r = op(results.result_update, ctx, tid2, r["data"]["card_sha256"], "r.md", [], [])
    sha2 = r["data"]["content_sha256"]
    def mismatch(path, data):
        return original(path, b"mismatch\n")
    publishing.atomic_create = mismatch
    try:
        r = op(publishing.result_publish, ctx, tid2, sha2,
               [{"result_file": "r.md", "raw_path": "raw/mismatch/r.md"}], True)
    finally:
        publishing.atomic_create = original
    check("cleanup mismatch keeps working", r["outcome"] != "completed" and
          (td2 / "r.md").is_file() and not r["data"]["working_copies_removed"], str(r))


def gate_checks(ctx, root):
    script = "print('gate test')\n"
    sh = sha256_bytes(script.encode())
    def create(level):
        r = op(taskcard.task_create, ctx, "Gate " + level, CARD.replace("L2", level), next_step="Проверить")
        tid = r["data"]["task_id"]
        td = root / "workspace/tasks" / tid
        wb(td / "run.py", script)
        return tid, td, td / "task_card.md"
    tid, td, path = create("L1")
    def run(**kwargs):
        if "from_record" in kwargs:
            return op(calculations.calculation_run, ctx, tid, **kwargs)
        return op(calculations.calculation_run, ctx, tid, "run.py", sh, [], {}, **kwargs)
    def confirm():
        c = Card(path.read_text(encoding="utf-8"))
        return op(taskcard.task_confirm, ctx, tid, "любая свободная область", c.plan_sha256,
                  "Подтверждаю актуальный план")
    def denied(name, expected="confirmation_required", **kwargs):
        before = sorted(p.name for p in (td / "calc_records").glob("C-*"))
        with patch.object(calculations, "_new_calc_dir") as allocation, \
                patch.object(calculations.subprocess, "Popen") as start:
            r = run(**kwargs)
        after = sorted(p.name for p in (td / "calc_records").glob("C-*"))
        check(name, code(r) == expected and r["outcome"] == "not_applied" and
              not allocation.called and not start.called and before == after, str(r))
    r = run()
    check("L1 no confirmation empty inputs params", r["data"]["status"] == "succeeded", str(r))
    cid = r["data"]["calculation_id"]
    rec_path = td / "calc_records" / cid / "record.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    check("L1 records plan hash", rec["plan_sha256"] == Card(path.read_text(encoding="utf-8"))
          .plan_sha256)
    # Старая запись без нового поля остаётся пригодной для from_record и не переписывается.
    rec.pop("plan_sha256")
    rec_path.write_text(json.dumps(seal(rec)), encoding="utf-8")
    old_record = rec_path.read_bytes()
    r = run(from_record=cid)
    check("L1 from_record no confirmation", r["data"]["status"] == "succeeded" and
          rec_path.read_bytes() == old_record, str(r))
    for arg, value in (("script_path", "run.py"), ("expected_script_sha256", sh),
                       ("inputs", []), ("parameters", {}), ("output_names", [])):
        r = op(calculations.calculation_run, ctx, tid, from_record=cid, **{arg: value})
        check("from_record exclusive " + arg, code(r) == "invalid_argument", str(r))
    op(taskcard.task_update, ctx, tid, sha256_file(path), [{"section": "Уровень", "content": "L2"}])
    blank_l2 = path.read_text(encoding="utf-8")
    plan = Card(blank_l2).plan_sha256
    denied("L1 raised to L2 requires confirmation")
    denied("L2 from_record requires confirmation", from_record=cid)
    foreign = Card("# Другой план\n\n## Уровень\n\nL2\n").plan_sha256
    for name, changes in (("foreign hash", {"plan_sha256": foreign}),
                           ("old schema missing", {"plan_hash_schema": None}),
                           ("old schema explicit", {"plan_hash_schema": 1}),
                           ("empty owner", {"owner_statement": "   "}),
                           ("missing owner", {"owner_statement": None}),
                           ("wrong kind", {"kind": "result"})):
        c = {"kind": "plan", "plan_sha256": plan, "plan_hash_schema": PLAN_HASH_SCHEMA,
             "owner_statement": "Подтверждаю", **changes}
        if changes.get("plan_hash_schema", 0) is None:
            c.pop("plan_hash_schema")
        wb(path, Card(blank_l2).with_server(SEC_CONFIRM, [c]))
        denied("L2 denies " + name)
        denied("L2 replay denies " + name, from_record=cid)
    wb(path, blank_l2)
    confirm()
    op(taskcard.task_update, ctx, tid, sha256_file(path), [{"section": "Цель", "content": "Иная"}])
    denied("L2 stale hash")
    denied("L2 replay stale hash", from_record=cid)
    confirm()
    op(taskcard.task_update, ctx, tid, sha256_file(path), [{"section": "Прогресс", "content": "Готово"}])
    depth = 0
    lock = ctx.task_lock
    allocate = calculations._new_calc_dir
    popen = calculations.subprocess.Popen
    @contextmanager
    def tracked(task):
        nonlocal depth
        with lock(task):
            depth += 1
            try:
                yield
            finally:
                depth -= 1
    def locked_allocate(*args):
        check("allocation under task lock", depth == 1)
        return allocate(*args)
    def locked_start(*args, **kwargs):
        check("process start under task lock", depth == 1)
        return popen(*args, **kwargs)
    with patch.object(ctx, "task_lock", tracked), patch.object(calculations, "_new_calc_dir", locked_allocate), \
            patch.object(calculations.subprocess, "Popen", locked_start):
        r = run()
    check("L2 current confirmation runs", r["data"]["status"] == "succeeded", str(r))
    r = run(from_record=cid)
    record = op(calculations.calculation_read, ctx, tid, r["data"]["calculation_id"])["data"]["record"]
    check("L2 replay current plan not old record", record["plan_sha256"] ==
          Card(path.read_text(encoding="utf-8")).plan_sha256 and
          rec_path.read_bytes() == old_record and record["from_record"] == cid)
    valid = path.read_text(encoding="utf-8")
    for level in ("", "L3", "L1 и L2"):
        wb(path, valid.replace("\nL2\n", "\n" + level + "\n"))
        denied("invalid calculation level " + level, "invalid_argument")
        denied("invalid replay level " + level, "invalid_argument", from_record=cid)
    for replay in (False, True):
        wb(path, valid)
        environment = calculations._calc_env
        def update_before_start(context):
            # Штатное обновление возможно, пока готовится временная папка.
            op(taskcard.task_update, ctx, tid, sha256_file(path),
               [{"section": "Прогресс", "content": "Изменилось перед стартом"}])
            return environment(context)
        with patch.object(calculations, "_calc_env", side_effect=update_before_start):
            denied("card changed before start " + str(replay), "version_conflict",
                   **({"from_record": cid} if replay else {}))
        wb(path, valid)
        before = sorted(p.name for p in (td / "calc_records").glob("C-*"))
        original_create = calculations.atomic_create
        def external_edit(target, data):
            out = original_create(target, data)
            if target.name == "script.py":
                wb(path, valid + "\n## Внешняя правка\n\nИзменено перед стартом.\n")
            return out
        with patch.object(calculations, "atomic_create", side_effect=external_edit), \
                patch.object(calculations.subprocess, "Popen") as start:
            r = run(**({"from_record": cid} if replay else {}))
        check("card changed during copies no record " + str(replay),
              code(r) == "version_conflict" and not start.called and
              before == sorted(p.name for p in (td / "calc_records").glob("C-*")) and
              "calculation_id" not in r.get("data", {}), str(r))
    wb(path, valid)
    # Подтверждение уровня L1 не разрешает расчёт после повышения до L2.
    raised, raised_dir, raised_path = create("L1")
    c = Card(raised_path.read_text(encoding="utf-8"))
    op(taskcard.task_confirm, ctx, raised, "план", c.plan_sha256, "Подтверждаю L1")
    op(taskcard.task_update, ctx, raised, sha256_file(raised_path),
       [{"section": "Уровень", "content": "L2"}])
    with patch.object(calculations.subprocess, "Popen") as start:
        r = op(calculations.calculation_run, ctx, raised, "run.py", sh, [], {})
    check("L1 confirmation invalid on upgrade", code(r) == "confirmation_required" and
          not start.called and not (raised_dir / "calc_records").exists(), str(r))
    tid0, td0, path0 = create("L0")
    r = op(calculations.calculation_run, ctx, tid0, "run.py", sh, [], {})
    check("L0 no extra gate", r["data"]["status"] == "succeeded", str(r))
    r = op(calculations.calculation_run, ctx, tid0, from_record=r["data"]["calculation_id"])
    check("L0 replay no extra gate", r["data"]["status"] == "succeeded", str(r))
    # У свежей L2-задачи отказ не создаёт даже calc_records.
    fresh, fresh_dir, fresh_path = create("L2")
    with patch.object(calculations.subprocess, "Popen") as start:
        r = op(calculations.calculation_run, ctx, fresh, "run.py", sh, [], {})
    check("fresh L2 no calc directory or process", code(r) == "confirmation_required" and
          not (fresh_dir / "calc_records").exists() and not start.called, str(r))


def plan_checks(ctx, root):
    r = op(taskcard.task_create, ctx, "Хэш плана", CARD + "\n## Метод\n\nA\n\n## Данные\n\nB\n"
           "\n## Ограничения\n\nC\n", next_step="Проверить")
    tid = r["data"]["task_id"]
    path = root / "workspace/tasks" / tid / "task_card.md"
    initial = path.read_text(encoding="utf-8")
    plan = Card(initial).plan_sha256
    r = op(taskcard.task_confirm, ctx, tid, "произвольная область", plan, "Подтверждаю")
    check("plan confirmation schema", r["data"]["confirmation"]["plan_hash_schema"] ==
          PLAN_HASH_SCHEMA and PLAN_HASH_SCHEMA == 2)
    for section in ("Оставшаяся работа", "Оставшаяся работа, блокеры и следующий шаг",
                    "Прогресс", "Выполнено", "Блокеры", "Следующий шаг"):
        for body in ("A", "B", None):
            r = op(taskcard.task_update, ctx, tid, sha256_file(path),
                   [{"section": section, "content": body}])
            st = op(taskstate.task_status, ctx, tid)
            check("operational hash " + section + " " + str(body),
                  r["outcome"] == "completed" and r["data"]["plan_sha256"] == plan and
                  st["data"]["confirmations"][0]["current"] and
                  not any("подтвердите план" in w for w in r.get("warnings", [])), str(r))
    for section in (SEC_RESULT, SEC_CONFIRM):
        altered = Card(Card(initial).with_server(section, {"arbitrary": "new"}))
        check("server section keeps plan " + section, altered.plan_sha256 == plan)
    for section in ("Цель", "Метод", "Данные", "Уровень", "Ограничения",
                    "Неизвестный рабочий раздел", "Прогресс проекта", "прогресс"):
        r = op(taskcard.task_update, ctx, tid, sha256_file(path),
               [{"section": section, "content": "L1" if section == "Уровень" else "Иное"}])
        st = op(taskstate.task_status, ctx, tid)
        check("substantive hash invalidates " + section,
              r["data"]["plan_sha256"] != plan and not st["data"]["confirmations"][0]["current"]
              and any("подтвердите план заново" in w for w in r.get("warnings", [])), str(r))
        path.write_text(Card(initial).with_server(SEC_CONFIRM, [{
            "kind": "plan", "plan_sha256": plan, "plan_hash_schema": PLAN_HASH_SCHEMA,
            "owner_statement": "Подтверждаю"}]), encoding="utf-8", newline="\n")
    # Даже при совпадении байтового хэша старая схема не становится новой.
    legacy = {"kind": "plan", "plan_sha256": plan, "owner_statement": "Старое подтверждение"}
    wb(path, Card(initial).with_server(SEC_CONFIRM, [legacy]))
    r = op(taskstate.task_status, ctx, tid)
    check("legacy schema not current", not r["data"]["confirmations"][0]["current"] and
          any("подтвердите план заново" in w for w in r.get("warnings", [])), str(r))
    r = op(taskcard.task_update, ctx, tid, sha256_file(path), [{"section": "Прогресс", "content": "A"}])
    check("legacy update asks reconfirm", r["data"]["plan_sha256"] == plan and
          any("подтвердите план заново" in w for w in r.get("warnings", [])) and
          Card(path.read_text(encoding="utf-8")).confirmations == [legacy], str(r))
    r = op(taskcard.task_confirm, ctx, tid, "область не классифицируется", plan, "Подтверждаю заново")
    st = op(taskstate.task_status, ctx, tid)
    check("legacy kept after new confirmation", Card(path.read_text(encoding="utf-8"))
          .confirmations[0] == legacy and st["data"]["confirmations"][1]["current"] and
          not st.get("warnings"), str(st))
    old_format = Card("# Старый формат\n\n## Прогресс\n\nУровень: L2\n")
    check("working text old level unchanged", old_format.level == "L2" and
          "Уровень: L2" in old_format.working_text() and
          "Уровень: L2" not in old_format.plan_text())


def reference_checks(ctx, root):
    r = op(taskcard.task_create, ctx, "Основания", CARD.replace("L2", "L1"), next_step="Проверить")
    tid = r["data"]["task_id"]
    td = root / "workspace/tasks" / tid
    wb(td / "report.md", "# Итог\n")
    card_path = td / "task_card.md"
    def update(refs):
        return op(results.result_update, ctx, tid, sha256_file(card_path), "report.md", [], refs)
    page = root / "wiki/SUM-0001-spec.md"
    page_sha = sha256_file(page)
    for ref in ("SUM-0001-spec", "SUM-0001-spec.md", "wiki/SUM-0001-spec.md"):
        r = update([{"kind": "wiki", "ref": ref}])
        stored = Card(card_path.read_text(encoding="utf-8")).result["basis_references"]
        check("wiki basis captures hash " + ref, r["outcome"] == "completed" and
              len(stored) == 1 and stored[0]["approval_check"]["page_sha256"] == page_sha and
              {k: v for k, v in stored[0].items() if k != "approval_check"} ==
              {"kind": "wiki", "ref": ref, "sha256": page_sha}, str(r))
    r = update([{"kind": "wiki", "ref": "SUM-0001-spec", "sha256": page_sha}])
    check("wiki basis explicit matching hash", r["outcome"] == "completed", str(r))
    for kind, ref in (("wiki", "SUM-0001-spec"), ("source", "raw/a/spec.md")):
        before = card_path.read_bytes()
        r = update([{"kind": kind, "ref": ref, "sha256": "0" * 64}])
        check("basis stale hash " + kind, code(r) == "version_conflict" and
              card_path.read_bytes() == before, str(r))
        r = update([{"kind": kind, "ref": ref, "sha256": "bad"}])
        check("basis malformed hash " + kind, code(r) == "invalid_argument", str(r))
    for ref, expected in (("SUM-9999-missing", "not_found"),
                          ("../raw/a/spec.md", "invalid_argument"),
                          ("log.md", "invalid_argument")):
        r = update([{"kind": "wiki", "ref": ref}])
        check("wiki basis invalid " + ref, code(r) == expected, str(r))
    r = update([{"kind": "wiki", "ref": "SUM-0001-spec"}])
    content = r["data"]["content_sha256"]
    op(results.result_accept, ctx, tid, content, "комплект", "Принимаю")
    before = card_path.read_bytes()
    text = page.read_bytes()
    try:
        page.write_bytes(text + b"\n")
        check("existing basis is snapshot", Card(card_path.read_text(encoding="utf-8"))
              .result["basis_references"][0]["sha256"] == page_sha and
              card_path.read_bytes() == before)
        r = op(taskstate.task_status, ctx, tid)
        check("basis change does not rewrite acceptance", r["data"]["result"]
              ["accepted_current_version"], str(r))
    finally:
        page.write_bytes(text)


def make_web_page(root, text: str):
    """Веб-запись и загруженная страница её источника #1 без сети."""
    from wikicore.areas.web.web_record_store import RecordStore, build_sources
    from wikicore.areas.web.web_page import PageStore, extract
    store = RecordStore(root)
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


def web_page_reference_checks(ctx, root):
    r = op(taskcard.task_create, ctx, "Основание страница", CARD.replace("L2", "L1"), next_step="Проверить")
    tid = r["data"]["task_id"]
    td = root / "workspace/tasks" / tid
    wb(td / "report.md", "# Итог\n")
    card_path = td / "task_card.md"
    _, receipt, meta = make_web_page(root, "Заголовок\nВыручка выросла на 12,5 % за год.\n")
    rid = receipt.record_id

    def update(refs):
        return op(results.result_update, ctx, tid, sha256_file(card_path), "report.md", [], refs)

    def ref(**over):
        item = {"kind": "web", "ref": rid + "#1", "record_sha256": receipt.sha256,
                "page_id": meta["page_id"], "page_sha256": meta["bytes_sha256"]}
        item.update(over)
        return {k: v for k, v in item.items() if v is not None}

    r = update([ref()])
    stored = Card(card_path.read_text(encoding="utf-8")).result["basis_references"]
    check("page basis accepted", r["outcome"] == "completed" and stored == [ref()], str(r))
    r = update([{"kind": "web", "ref": rid + "#1"}, {"kind": "web", "ref": rid}])
    check("legacy web basis unchanged", r["outcome"] == "completed", str(r))
    for label, item, expected in (
            ("hash mismatch", ref(page_sha256="0" * 64), "version_conflict"),
            ("text hash is not source hash", ref(page_sha256=meta["text_sha256"]),
             "version_conflict"),
            ("other citation", ref(ref=rid + "#2"), "invalid_argument"),
            ("whole record ref", ref(ref=rid), "invalid_argument"),
            ("missing page hash", ref(page_sha256=None), "invalid_argument"),
            ("bad page id", ref(page_id="P-1"), "invalid_argument"),
            ("unknown page", ref(page_id="P-20990101-000000-abcdef"), "not_found"),
            ("missing record hash", ref(record_sha256=None), "invalid_argument"),
            ("record hash mismatch", ref(record_sha256="0" * 64), "version_conflict"),
            ("page fields on wiki", {"kind": "wiki", "ref": "SUM-0001-spec",
                                     "page_id": meta["page_id"]}, "invalid_argument")):
        before = card_path.read_bytes()
        r = update([item])
        check("page basis reject " + label, code(r) == expected and
              card_path.read_bytes() == before, str(r))
    txt = root / meta["text_path"]
    saved = txt.read_bytes()
    try:
        txt.write_bytes(saved + b"x")
        r = update([ref()])
        check("page basis tampered text", code(r) == "invalid_content", str(r))
    finally:
        txt.write_bytes(saved)
    check("page basis restored", update([ref()])["outcome"] == "completed")


def attachment_checks(ctx, root):
    task = op(taskcard.task_create, ctx, "Дополнение комплекта", CARD, next_step="Проверить")["data"]
    tid = task["task_id"]
    folder = ctx.vault.tasks / tid
    card_path = folder / "task_card.md"

    def card():
        return Card(card_path.read_text(encoding="utf-8"))

    def reject(expected, *, attachment="new.md", card_sha=None):
        before = card_path.read_bytes()
        r = op(results.result_add_attachment, ctx, tid, card_sha or sha256_file(card_path), attachment)
        check(f"append rejects {expected} for {attachment}", r["outcome"] == "not_applied"
              and code(r) == expected and card_path.read_bytes() == before, str(r))

    for name in ("main.md", "data/old.csv", "new.md", "notes.md"):
        wb(folder / name, name)
    reject("not_found")
    _, receipt, meta = make_web_page(root, "Первичный источник")
    calc = folder / "calc_records/C-001/record.json"
    wb(calc, json.dumps(seal({"status": "succeeded"})))
    refs = [
        {"kind": "web", "ref": receipt.record_id + "#1", "record_sha256": receipt.sha256,
         "page_id": meta["page_id"], "page_sha256": meta["bytes_sha256"], "location": "строка 1"},
        {"kind": "wiki", "ref": "SUM-0001-spec", "section": "Раздел"},
        {"kind": "source", "ref": "raw/a/spec.md", "excerpt": "Определение клиента"},
        {"kind": "calc", "ref": "C-001"}, {"kind": "task_file", "ref": "notes.md"},
        {"kind": "assumption", "ref": "условие", "detail": {"scope": ["внутренняя"]}}]
    r = op(results.result_update, ctx, tid, task["card_sha256"], "main.md", ["data/old.csv"], refs)
    old = card().result
    old_card = r["data"]["card_sha256"]
    reject("version_conflict", card_sha=task["card_sha256"])
    for name, error in (("data/old.csv", "invalid_argument"), ("main.md", "invalid_argument"),
                        ("absent.md", "not_found"), ("task_card.md", "invalid_argument"),
                        ("../new.md", "path_forbidden")):
        reject(error, attachment=name)
    for file in (folder / "main.md", folder / "data/old.csv", folder / "notes.md",
                 root / "raw/a/spec.md", root / "wiki/SUM-0001-spec.md", calc):
        before = file.read_bytes()
        try:
            if file == calc:
                wb(file, json.dumps(seal({"status": "succeeded", "generation": 2})))
            else:
                file.write_bytes(before + b"x")
            reject("version_conflict")
        finally:
            file.write_bytes(before)
    (folder / "data/old.csv").unlink()
    reject("version_conflict")
    wb(folder / "data/old.csv", "data/old.csv")
    r = op(results.result_add_attachment, ctx, tid, old_card, "new.md")
    added = card().result
    check("append preserves files and rich refs", r["outcome"] == "completed"
          and added["files"][:-1] == old["files"] and added["basis_references"] == old["basis_references"]
          and added["content_sha256"] != old["content_sha256"], str(r))
    reject("version_conflict", card_sha=old_card)
    reject("invalid_argument")
    r = op(results.result_update, ctx, tid, card().sha256, "main.md", ["data/old.csv", "new.md"], refs)
    full = card().result
    check("append matches full update", r["outcome"] == "completed" and
          all(added[k] == full[k] for k in ("files", "basis_references", "content_sha256")), str(r))

    # Старая карточка могла содержать wiki-основание без зафиксированного хэша.
    legacy = dict(old, basis_references=[{"kind": "wiki", "ref": "SUM-0001-spec"}])
    wb(card_path, card().with_server(SEC_RESULT, legacy))
    r = op(results.result_add_attachment, ctx, tid, card().sha256, "new.md")
    check("append preserves legacy ref exactly", r["outcome"] == "completed"
          and card().result["basis_references"] == legacy["basis_references"], str(r))
    broken = dict(legacy, content_sha256="0" * 64)
    wb(card_path, card().with_server(SEC_RESULT, broken))
    reject("version_conflict")
    # Зарегистрированная ссылка на веб-страницу снова проходит полную проверку.
    broken = dict(old, basis_references=[dict(refs[0], page_sha256="0" * 64)])
    wb(card_path, card().with_server(SEC_RESULT, broken))
    reject("version_conflict")

    names = [f"n{i}.txt" for i in range(50)]
    for name in names:
        wb(folder / name, name)
    op(results.result_update, ctx, tid, card().sha256, "main.md", names[:-1], [])
    r = op(results.result_add_attachment, ctx, tid, card().sha256, names[-1])
    check("append 50th file", r["outcome"] == "completed" and len(card().result["files"]) == 51, str(r))
    reject("invalid_argument")


def fail_fast_checks(ctx: Ctx) -> None:
    from mcp_project import project_server as PS
    original = builtins.__import__
    message = "Не удалось загрузить модули операций; запуск сервера отменён"
    declarations = ("approval_tools", "learn_tools", "task_tools", "wiki_tools")
    modules = {
        "mcp_project": declarations,
        "wikicore.areas.wiki": ("approval", "ingest", "pageread", "pagewrite", "removal",
                                "sources", "wikicatalog"),
        "wikicore.areas.tasks": ("calculations", "handoff", "publishing", "results",
                                 "taskcard", "taskfiles", "taskstate"),
        "wikicore.areas.learn": ("learn",),
        "wikicore.areas.conversion": ("convertresponse",),
        "wikicore.entry": ("team",),
    }
    for package, module in ((p, m) for p, names in modules.items() for m in names):
        def missing(name, globals=None, locals=None, fromlist=(), level=0):
            if name == package and module in (fromlist or ()):
                raise ImportError("test missing " + module)
            return original(name, globals, locals, fromlist, level)
        with patch.dict(sys.modules), patch("builtins.__import__", missing), \
                patch.object(PS.logging.getLogger(PS.__name__), "exception") as log:
            # В кэше могут остаться объявления, уже загрузившие проверяемый модуль.
            sys.modules.pop("mcp_project", None)
            for name in declarations:
                sys.modules.pop("mcp_project." + name, None)
            try:
                PS.build_server(ctx)
                exit_code = 0
            except SystemExit as e:
                exit_code = e.code
        check("fail fast " + module, exit_code == 1 and log.call_count == 1 and
              message == log.call_args.args[0])
        diagnostic = f"""import builtins, sys
from mcp_project import project_server as PS
original = builtins.__import__
def missing(name, globals=None, locals=None, fromlist=(), level=0):
    if name == {package!r} and {module!r} in (fromlist or ()):
        raise ImportError('test missing {module}')
    return original(name, globals, locals, fromlist, level)
builtins.__import__ = missing
PS.make_ctx = lambda: None
PS.main()
"""
        r = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", diagnostic],
                           capture_output=True, text=True, encoding="utf-8", timeout=30,
                           cwd=str(ctx.vault.root))
        check("fail fast process exit and stderr " + module, r.returncode == 1 and
              message in r.stderr and "test missing " + module in r.stderr and
              not r.stdout, r.stderr)


async def mcp_checks(ctx):
    from fastmcp import Client
    from mcp_project import project_server as PS
    srv = PS.build_server(ctx)
    async with Client(srv) as c:
        tools = {t.name: t for t in await c.list_tools()}
        need = {"wiki_approval_check", "wiki_page_approve", "wiki_page_amend", "decision_read",
                "decision_create", "decision_supersede", "task_create", "task_read",
                "task_decision_add", "task_decision_change", "task_archive_read",
                "task_update", "task_confirm", "task_status", "task_list", "task_set_status", "task_file_read",
                "task_file_create", "task_file_replace", "task_file_patch", "calculation_run", "calculation_read",
                "result_update", "result_add_attachment", "result_accept", "result_publish", "result_export",
                "handoff_read", "handoff_save"}
        check("mcp all tools", need <= set(tools), str(sorted(need - set(tools))))
        check("mcp no ingest_lint_run", "ingest_lint_run" not in tools)
        expected = need | {
            "source_scan", "source_read", "source_relink", "raw_sync", "source_remove", "ingest_begin", "ingest_status",
            "ingest_finish", "ingest_cancel", "wiki_page_list", "wiki_page_read", "wiki_page_search",
            "wiki_graph_read", "wiki_page_create", "wiki_page_replace", "wiki_page_patch",
            "wiki_page_correct_batch", "wiki_catalog_rebuild", "convert",
            "learn_read", "learn_list", "learn_write"}
        check("mcp exact tools", set(tools) == expected,
              str({"missing": sorted(expected - set(tools)), "unexpected": sorted(set(tools) - expected)}))
        check("mcp tool count", len(tools) == len(expected), str(len(tools)))
        check("mcp publish hash still required", "expected_content_sha256" in
              tools["result_publish"].input_schema["required"])
        check("mcp result explicit lists", {"attachments", "basis_references"} <=
              set(tools["result_update"].input_schema["required"]))
        short_keys = {"task_id", "expected_card_sha256", "attachment"}
        short_schema = tools["result_add_attachment"].input_schema
        check("mcp append schema", set(short_schema["properties"]) == short_keys
              and set(short_schema["required"]) == short_keys)
        check("mcp ro hints", tools["task_status"].annotations.read_only_hint and
              tools["task_list"].annotations.read_only_hint and
              not tools["task_set_status"].annotations.read_only_hint and
              tools["wiki_approval_check"].annotations.read_only_hint and
              not tools["result_publish"].annotations.read_only_hint and
              not tools["task_file_patch"].annotations.read_only_hint)
        res = await c.call_tool("task_create", {"next_step": "Проверить", "title": "MCP", "card": "## Уровень\n\nL1\n"},
                                raise_on_error=False)
        d = res.structured_content
        check("mcp task_create", d and d["outcome"] == "completed", str(d))
        tid = d["data"]["task_id"]
        card = d["data"]["card_sha256"]
        check("mcp required step", "next_step" in tools["task_create"].input_schema["required"])
        updated = await c.call_tool("task_set_status", {
            "task_id": tid, "expected_card_sha256": card, "status": "Ожидание",
            "explanation": {"waiting_for": "Автор", "waiting_on": "Текст"}})
        card = updated.structured_content["data"]["card_sha256"]
        listed = await c.call_tool("task_list", {"statuses": ["Ожидание"], "title": "mcp"})
        check("mcp task list", any(x["task_id"] == tid and x["card_sha256"] == card
                                   for x in listed.structured_content["data"]["tasks"]))
        file_args = {"task_id": tid, "relative_path": "r.md"}
        await c.call_tool("task_file_create", {**file_args, "content": "# R\n"})
        read = (await c.call_tool("task_file_read", file_args)).structured_content["data"]
        eof = read["line_count"] + 1
        patched = await c.call_tool("task_file_patch", {**file_args, "expected_sha256": read["sha256"],
                                    "replacements": [{"start_line": eof, "end_line": eof, "new_text": "x"}]})
        check("mcp file patch", patched.structured_content["data"]["line_count"] == 2)
        changed = await c.call_tool("task_update", {"task_id": tid, "expected_card_sha256": card,
                                    "changes": [{"section": "Прогресс", "append": "Проверено"}]})
        card = changed.structured_content["data"]["card_sha256"]
        await c.call_tool("task_file_create", {"task_id": tid, "relative_path": "t.csv",
                                               "content": "a\n1\n"})
        res = await c.call_tool("result_update", {"task_id": tid, "expected_card_sha256": card,
                                                  "primary_file": "r.md",
                                                  "attachments": ["t.csv"], "basis_references": []},
                                raise_on_error=False)
        csha = res.structured_content["data"]["content_sha256"]
        res_card = res.structured_content["data"]["card_sha256"]
        res = await c.call_tool("result_export", {"task_id": tid,
                                                  "expected_content_sha256": csha},
                                raise_on_error=False)
        kinds = [type(b).__name__ for b in res.content]
        check("mcp export blocks", kinds.count("EmbeddedResource") == 2, str(kinds))
        sc = res.structured_content
        check("mcp export structured no bytes", sc and sc["outcome"] == "completed" and
              all("_data" not in f for f in sc["data"]["files"]), str(sc)[:500])
        for missing in ("primary_file", "attachments", "basis_references"):
            full = {"task_id": tid, "expected_card_sha256": res_card, "primary_file": "r.md",
                    "attachments": [], "basis_references": []}
            del full[missing]
            refused = await c.call_tool("result_update", full, raise_on_error=False)
            check(f"mcp full update requires {missing}", refused.is_error)
        candidates = ["note.md", "other.md"]
        for name in candidates:
            await c.call_tool("task_file_create", {"task_id": tid, "relative_path": name,
                                                   "content": "Приложение"})
        replies = await asyncio.gather(*(c.call_tool("result_add_attachment", {
            "task_id": tid, "expected_card_sha256": res_card, "attachment": name})
            for name in candidates))
        outcomes = [reply.structured_content for reply in replies]
        check("mcp concurrent append one winner",
              sorted(r["outcome"] for r in outcomes) == ["completed", "not_applied"])
        for name, result in zip(candidates, outcomes):
            if result["outcome"] == "completed":
                data = result["data"]
                check("mcp append single file", data["content_sha256"] != csha and
                      [f["relative_name"] for f in data["files"]] == ["r.md", "t.csv", name])
                status = (await c.call_tool("task_status", {"task_id": tid})).structured_content["data"]
                check("mcp winning card is current", status["card_sha256"] == data["card_sha256"])
            else:
                check("mcp competing append rejected", code(result) == "version_conflict", str(result))


if __name__ == "__main__":
    main()
