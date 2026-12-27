"""Офлайн-приёмка result_verify: настоящий CLI и локальный имитатор Responses."""
import json
import sys
import tempfile
from pathlib import Path

import check_codex_wiki_ro as fixture
from wikicore import checkops, wikiro
from wikicore.errors import run_op
from wikicore.fsutil import sha256_file
from wikicore.taskmodel import Card, SEC_RESULT, content_sha256

PAGE = "wiki/DEF-0001-klient.md"
QUOTE = "Клиент — тот, кто платит."
CLAIM = "Любой посетитель считается клиентом."
FINDING = {"category": "grounding", "location": "result.md:1", "claim_or_fragment": CLAIM,
           "basis_ref": PAGE, "excerpt": QUOTE, "basis": "Критерий оплаты",
           "reason": "Посетитель мог не платить", "consequence": "Число клиентов завышено"}


def setup_case(root):
    fixture.T.make_vault(root)
    (root / PAGE).write_text("---\nstatus: draft\nsources: []\n---\n# Клиент\n" + QUOTE,
                             encoding="utf-8")
    tid = "T-20261128-001"
    td = root / "workspace/tasks" / tid
    td.mkdir()
    primary = td / "result.md"
    primary.write_text(CLAIM, encoding="utf-8")
    files = [{"role": "primary", "relative_name": primary.name, "sha256": sha256_file(primary)}]
    sha = content_sha256(files)
    card = Card("# Проба\n\n## Цель\nПроверка определения\n\n## Уровень\nL1\n")
    (td / "task_card.md").write_text(card.with_server(SEC_RESULT, {
        "files": files, "content_sha256": sha,
        "basis_references": [{"kind": "wiki", "ref": PAGE, "sha256": sha256_file(root / PAGE)}]}),
        encoding="utf-8")
    return tid, sha


def main():
    mock = fixture.ScriptedMock([("mcp__wiki_ro", "wiki_page_read", {"page": PAGE})],
                                {"findings": [FINDING], "limitations": [], "unverified_parts": []})
    with tempfile.TemporaryDirectory(prefix="verify-cli-") as tmp:
        base = Path(tmp)
        root = base / "vault"
        tid, sha = setup_case(root)
        with fixture.local_cli(base / "home", mock) as service:
            ctx = checkops.CheckerCtx(root, fixture.T.RULES, model=service)
            result = run_op(checkops.result_verify, ctx, tid, sha)
            if result["outcome"] != "completed":
                raise AssertionError(result)
            data = result["data"]
            review = run_op(checkops.review_read, ctx, data["review_id"])["data"]
        receipts = (review.get("wiki_reads") or {}).get("receipts", [])
        finding = next((f for f in review["findings"] if f.get("origin") == "model"), {})
        declared = {t["full"] for q in mock.requests for t in fixture.request_tools(q)}
        required = {f"mcp__wiki_ro.{op}" for op in wikiro.OPERATIONS} | fixture.RESOURCE_FUNCS
        checks = {
            "received": review["model_request"] == "received",
            "tool_set": required <= declared and len(declared - required) == 1
                        and declared - required <= fixture.ALLOWED_EXTRA,
            "mistake": finding.get("claim_or_fragment") == CLAIM,
            "found_in_read": finding.get("excerpt_check") == "found_in_read",
            "receipt": len(receipts) == 1 and receipts[0].get("delivered") is True
                       and receipts[0].get("matched_by") == "receipt_id"
                       and receipts[0].get("receipt_id")
                       == finding.get("location", {}).get("read", {}).get("receipt_id"),
            "verdict": data.get("verdict") == "passed_with_notes",
        }
        print(json.dumps({"checks": checks, "coverage": review.get("coverage"),
                          "declared": sorted(declared)}, ensure_ascii=False))
        return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
