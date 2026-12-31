"""Офлайн-приёмка check_answers через настоящий Codex CLI, без ввода пользователя."""
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TOOLS / "mcp_checker/tests"))
import check_codex_wiki_ro as fixture
from wikicore.areas.audit.auditops import Audit
from wikicore.areas.audit import instructions as checker
from wikicore.areas.audit.instructions import GRADES_SCHEMA
from wikicore.areas.audit.common import Settings
from wikicore.external.modelcodex import strict_output_schema


def exercise(root, service):
    source = "raw/source.md"
    page = "SUM-0001-test.md"
    quote = "Условие действует при согласии."
    fixture.T.make_vault(root)
    (root / source).write_text("# Источник\n\n" + quote, encoding="utf-8")
    (root / "wiki" / page).write_text(
        "---\nstatus: draft\nsources:\n  - raw/source.md\n---\n# Условия\n\n## Границы\n" + quote,
        encoding="utf-8")
    config = root / "workspace/config"
    config.mkdir(exist_ok=True)
    (config / "lint.yaml").write_bytes(fixture.T.RULES.read_bytes())
    audit = Audit(Settings(root, service))

    def call(op, **kwargs):
        answer = audit.result(op, "offline", kwargs)
        if answer["outcome"] != "completed":
            raise AssertionError((op, answer.get("error")))
        return answer["data"]

    plan = call("create_plan", sources=[{"path": source, "kind": "заметка", "label": "Источник"}])
    call("approve_plan", expected_plan_sha256=plan["plan_sha256"], owner_statement="Тест")
    call("next_batch")
    cursor = None
    while True:
        cursor = call("read", source=source, kind="source", cursor=cursor)["continuation"]
        if cursor is None:
            break
    call("prepare_questions", source=source, coverage_note="Проверены условия и границы источника.",
         questions=[{"question_id": str(n), "question": f"Какое условие {n}?",
                     "expected_answer": quote, "loss_type": "условия и оговорки",
                     "location": "строка 3", "quote": quote} for n in range(1, 6)])
    answers = [{"question_id": str(n), "answer": quote, "completeness": "complete",
                "limitations": [], "evidence": [{"page": page, "title": "Условия",
                "section": "Границы", "quote": quote}]} for n in range(1, 6)]
    first = call("check_answers", source=source, answers=answers)
    second = call("check_answers", source=source, answers=answers)
    with patch.object(checker, "SYSTEM", checker.SYSTEM + " Дополнение."):
        other = audit.result("check_answers", "offline", {"source": source, "answers": answers})
        stale = audit.result("save_result", "offline", {"source": source, "analyses": []})
        if (stale.get("error") or {}).get("code") != "version_conflict":
            raise AssertionError("Старая оценка не заблокирована")
    call("save_result", source=source, analyses=[])
    return first, second, (other.get("error") or {}).get("code")


def main():
    grades = [{"question_id": str(n), "grade": "верно", "reason": "Условие совпало"}
              for n in range(1, 6)]
    mock = fixture.ScriptedMock([], {"grades": grades})
    with tempfile.TemporaryDirectory(prefix="check-answers-cli-") as tmp:
        base = Path(tmp)
        with fixture.local_cli(base / "home", mock) as service:
            first, second, other_error = exercise(base / "vault", service)
    declared = {t["full"] for q in mock.requests for t in fixture.request_tools(q)}
    checks = {
        "only_request_user_input": len(declared) == 1 and declared <= fixture.ALLOWED_EXTRA,
        "usage": first["api_usage"] == {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1},
        "grades_schema": bool(mock.requests) and mock.requests[0]["text"]["format"]["schema"]
                         == strict_output_schema(GRADES_SCHEMA),
        "fresh_valid": first["valid"] and not first["reused"] and first["grades"] == grades,
        "received": first["model_status"] == "received",
        "reused": second["reused"] and first["call_id"] == second["call_id"],
        "distinct_instruction_misses_cache": other_error == "limit_exceeded",
    }
    print(json.dumps({"checks": checks, "declared": sorted(declared)}, ensure_ascii=False))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
