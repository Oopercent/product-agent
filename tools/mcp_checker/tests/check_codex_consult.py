"""Офлайн-проверка консультации (codex_consult) с настоящим codex.exe и имитатором.

Модель не вызывается: `codex exec` направлен на имитатор Responses API на 127.0.0.1,
вход ChatGPT не используется (временный CODEX_HOME с пустым auth.json). Операция
consult.codex_consult идёт целиком: пакет с папкой кода, прямой режим, сервер wiki_ro,
журнал во временной базе. Имитатор дважды вызывает одинаковое чтение страницы wiki, затем
возвращает ответ консультации длиной 40 000 символов. Проверяется:
  - что CLI объявил модели (только четыре операции wiki_ro, request_user_input и три
    функции ресурсов MCP);
  - parallel_tool_calls=false в запросах к поставщику;
  - номер квитанции доходит в событиях: обе одинаковые квитанции сопоставлены по номеру;
  - текст папки кода дошёл до поставщика, текст raw — нет;
  - ответ 40 000 символов прошёл схему и целиком читается из журнала (review_read);
  - wiki и raw не изменились.

Не входит в run_tests.py: зависит от установленного codex.exe. Запуск:
  & $env:AGENT_PYTHON -B mcp_checker\\tests\\check_codex_consult.py
Код выхода 0 — все условия выполнены. Итог печатается JSON.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent))

import check_codex_wiki_ro as CW  # noqa: E402
import test_checker as T  # noqa: E402
from wikicore.areas.checks import checkops as K, consult  # noqa: E402
from wikicore.external import modelcodex as MC, wikiro  # noqa: E402
from wikicore.base.config import CodexSettings, ModelService, Provider  # noqa: E402
from wikicore.base.errors import run_op  # noqa: E402

SECRET = "Определение клиента: 42"
CODE_MARK = "def proba_sverki():"
ANSWER = ("## Ответ\n\n" + ("Строка ответа консультации с кириллицей. " * 1200))[:40_000]
FINAL = {"answer": ANSWER,
         "claims": [{"statement": "в коде есть функция", "basis": "материал",
                     "material": "K1", "excerpt": CODE_MARK},
                    {"statement": "определение", "basis": "wiki",
                     "material": "wiki/DEF-0001-klient.md",
                     "excerpt": "Клиент — тот, кто платит."}],
         "open_questions": [], "limitations": []}
STEPS = [("wiki_page_read", {"page": "DEF-0001-klient"}),
         ("wiki_page_read", {"page": "DEF-0001-klient"})]


class Mock(CW.Mock):
    def item(self, n_outputs, tools):
        if n_outputs >= len(STEPS):
            return {"type": "message", "role": "assistant", "id": "msg_final",
                    "content": [{"type": "output_text",
                                 "text": json.dumps(FINAL, ensure_ascii=False)}]}
        name, args = STEPS[n_outputs]
        ns = next((t["ns"] for t in tools if t["ns"].endswith("wiki_ro")), "mcp__wiki_ro")
        return {"type": "function_call", "name": name, "namespace": ns,
                "call_id": f"call_{n_outputs + 1}",
                "arguments": json.dumps(args, ensure_ascii=False)}


def main() -> int:
    tmp = tempfile.TemporaryDirectory(prefix="product-agent-codex-consult-")
    base = Path(tmp.name)
    root = base / "vault"
    root.mkdir()
    T.make_vault(root)
    (root / "raw/a/spec.md").write_text(f"# Спец\n\n{SECRET}.\n", encoding="utf-8")
    (root / "wiki/DEF-0001-klient.md").write_text(
        "---\nstatus: draft\nsources: []\n---\n# Клиент\n\nКлиент — тот, кто платит.\n",
        encoding="utf-8", newline="")
    os.environ["AGENT_ROOT"] = str(base / "agent")
    shutil.copytree(HERE.parents[1], base / "agent/tools", ignore=shutil.ignore_patterns("__pycache__"))
    code = base / "agent/tools/pkg"
    code.mkdir(parents=True)
    (code / "a.py").write_text(f"{CODE_MARK}\n    return 1\n", encoding="utf-8", newline="")
    (code / "b.md").write_text("# Соседний файл\n", encoding="utf-8", newline="")
    tid = "T-20261120-001"
    td = root / "workspace/tasks" / tid
    td.mkdir(parents=True)
    (td / "task_card.md").write_text("# Задача\n\n## Цель\nПроба\n\n## Уровень\nL1\n",
                                     encoding="utf-8", newline="")
    home = base / "codex_home"
    home.mkdir()
    wiki_before, raw_before = CW.tree_digest(root / "wiki"), CW.tree_digest(root / "raw")

    mock = Mock(str(root / "raw/a/spec.md"))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), CW.make_handler(mock))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    provider = ('model_provider="mock"', 'model_providers.mock.name="mock"',
                f'model_providers.mock.base_url="http://127.0.0.1:{port}/v1"',
                'model_providers.mock.wire_api="responses"',
                "model_providers.mock.request_max_retries=0",
                "model_providers.mock.stream_max_retries=0")
    real_chat = MC.chat

    def chat_with_mock(svc, messages, *, profile=None, **kw):
        profile = dataclasses.replace(profile, config_overrides=tuple(
            profile.config_overrides) + provider)
        return real_chat(svc, messages, profile=profile, **kw)

    cs = CodexSettings(model="gpt-6.3-astra", reasoning_effort="high", codex_home=str(home),
                       context_window_tokens=272000, effective_context_window_percent=95,
                       materials_limit_tokens=200000)
    svc = ModelService(provider=Provider("codex", "codex_cli", "", "", codex=cs),
                       model=cs.model, generation={}, context_tokens=258400,
                       response_reserve_tokens=32000, timeout_seconds=180,
                       extra={"consult_enabled": True})
    ctx = K.CheckerCtx(root, T.RULES, model=svc)
    (home / "auth.json").write_text("{}", encoding="utf-8")
    try:
        with patch.dict(os.environ, {"CODEX_HOME": str(home)}), \
                patch.object(MC, "chat", chat_with_mock):
            r = run_op(consult.codex_consult, ctx, tid, "Как устроена функция проверки? "
                       "Смотри tools/pkg/a.py.",
                       [{"kind": "code", "ref": "tools/pkg"}], "Проба консультации",
                       None)
    finally:
        (home / "auth.json").unlink()
        srv.shutdown()
    reqs = mock.requests
    d = r.get("data") or {}
    declared = sorted({t["full"] for q in reqs for t in CW.request_tools(q)})
    wiki_full = {f"mcp__wiki_ro.{op}" for op in wikiro.OPERATIONS}
    st = ctx.journal()
    reads = next((x for x in st.records if x.get("event") == "wiki_reads"), {})
    receipts = reads.get("receipts") or []
    rr = run_op(K.review_read, ctx, d["review_id"]) if d.get("review_id") else {}
    summary = {
        "outcome": r.get("outcome"), "error": r.get("error"), "status": d.get("status"),
        "declared": declared,
        "parallel_tool_calls": sorted({str(q.get("parallel_tool_calls")) for q in reqs}),
        "receipts": [{k: x.get(k) for k in ("seq", "receipt_id", "op", "status", "delivered",
                                            "matched_by")} for x in receipts],
        "claims": [{k: c.get(k) for k in ("claim_id", "basis", "excerpt_check")}
                   for c in d.get("claims") or []],
        "answer_len": len(d.get("answer") or ""),
        "requests": len(reqs),
        "diag": (rr.get("data") or {}).get("model_diagnostics"),
    }
    checks = {
        "received": d.get("status") == "received",
        "only_agreed_declared": wiki_full <= set(declared)
        and set(declared) - wiki_full <= CW.ALLOWED_EXTRA | CW.RESOURCE_FUNCS,
        "parallel_off": bool(reqs) and all(q.get("parallel_tool_calls") is False for q in reqs),
        "two_receipts_by_id": len(receipts) == 2
        and all(x.get("matched_by") == "receipt_id" and x.get("delivered") is True
                for x in receipts)
        and len({x.get("receipt_id") for x in receipts}) == 2,
        "code_folder_sent": bool(reqs) and CODE_MARK in json.dumps(reqs[0], ensure_ascii=False)
        and "=== tools/pkg/b.md ===" in json.dumps(reqs[0], ensure_ascii=False),
        "raw_text_not_sent": not any(SECRET in json.dumps(q, ensure_ascii=False) for q in reqs),
        "answer_40000_intact": d.get("answer") == ANSWER
        and (rr.get("data") or {}).get("answer") == ANSWER,
        "claims_checked": [c.get("excerpt_check") for c in d.get("claims") or []]
        == ["found", "found_in_read"],
        "wiki_unchanged": CW.tree_digest(root / "wiki") == wiki_before,
        "raw_unchanged": CW.tree_digest(root / "raw") == raw_before,
    }
    summary["checks"] = checks
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    tmp.cleanup()
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
