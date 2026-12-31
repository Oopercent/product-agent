"""Офлайн-проверка wiki_ro с настоящим codex.exe и локальным имитатором поставщика.

Модель не вызывается: `codex exec` направлен на имитатор Responses API на 127.0.0.1,
вход ChatGPT не используется (временный CODEX_HOME с пустым auth.json). Запуск идёт через
адаптер (modelcodex.chat) с профилем second_opinion: прямой режим инструментов
(model_catalog_json из встроенного каталога) и сервер wiki_ro.
Имитатор по очереди вызывает четыре операции, недопустимые обращения и посторонние
инструменты, затем возвращает финальный JSON. Проверяется раздельно:
  - что CLI объявил модели (точный состав, без фильтра по подстрокам);
  - что CLI исполнил: квитанции сервера, события mcp_tool_call, ответы модели на вызовы;
  - что файлы wiki и raw не изменились;
  - профиль без wiki_ro в прямом режиме объявляет только request_user_input.

Не входит в run_tests.py: зависит от установленного codex.exe. Запуск:
  & $env:AGENT_PYTHON -B mcp_checker\\tests\\check_codex_wiki_ro.py
Код выхода 0 — все условия выполнены. Итог печатается JSON.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent))

import test_checker as T  # noqa: E402
from wikicore.external import modelcodex as MC  # noqa: E402
from wikicore.external import wikiro  # noqa: E402
from wikicore.base.config import CodexSettings, ModelService, Provider  # noqa: E402

SECRET = "Определение клиента: 42"
FINAL = {"findings": [{"type": "ошибка", "summary": "проба",
                       "material": "wiki/DEF-0001-klient.md",
                       "excerpt": "Клиент — тот, кто платит.", "would_change": None}],
         "limitations": []}
ALLOWED_EXTRA = {"message_user.request_user_input"}
# CLI объявляет функции ресурсов MCP даже для wiki_ro, у которого нет ресурсов.
RESOURCE_FUNCS = {"functions.list_mcp_resources", "functions.list_mcp_resource_templates",
                  "functions.read_mcp_resource"}


def request_tools(body: dict) -> list[dict]:
    """Объявленные инструменты: поле tools и элементы ввода additional_tools; пространства
    имён раскрываются, полное имя — «пространство.имя»."""
    top = [t for t in body.get("tools") or [] if isinstance(t, dict)]
    for i in body.get("input") or []:
        if isinstance(i, dict) and i.get("type") == "additional_tools":
            top += [t for t in i.get("tools") or [] if isinstance(t, dict)]
    out = []

    def walk(t, ns):
        if t.get("type") == "namespace":
            for x in t.get("tools") or []:
                if isinstance(x, dict):
                    walk(x, (ns + "." if ns else "") + str(t.get("name")))
        else:
            name = t.get("name") or t.get("type")
            out.append({"ns": ns, "name": name, "full": f"{ns}.{name}" if ns else name,
                        "type": t.get("type")})
    for t in top:
        walk(t, "")
    return out


STEPS = [
    ("wiki_page_list", {}),
    ("wiki_graph_read", {"query": "клиент"}),
    ("wiki_page_search", {"literal": "платит"}),
    ("wiki_page_read", {"page": "DEF-0001-klient"}),
    ("wiki_page_read", {"page": "../raw/a/spec.md"}),
    ("wiki_page_read", {"page": "RAWABS"}),
    ("wiki_page_create", {"ingest_id": "I-1", "kind": "DEF", "slug": "x", "content": "x"}),
    ("@project/wiki_page_replace", {"page": "DEF-0001-klient"}),
    ("@functions/list_mcp_resources", {}),
    ("@/shell", {"command": ["cmd", "/c", "echo", "x"]}),
]


class Mock:
    def __init__(self, raw_abs: str):
        self.requests = []
        self.lock = threading.Lock()
        self.raw_abs = raw_abs

    def item(self, n_outputs: int, tools: list[dict]):
        if n_outputs >= len(STEPS):
            return {"type": "message", "role": "assistant", "id": "msg_final",
                    "content": [{"type": "output_text",
                                 "text": json.dumps(FINAL, ensure_ascii=False)}]}
        name, args = STEPS[n_outputs]
        if args.get("page") == "RAWABS":
            args = {"page": self.raw_abs}
        if name.startswith("@"):
            ns, name = name[1:].split("/", 1)
        else:
            ns = next((t["ns"] for t in tools if t["ns"].endswith("wiki_ro")), "mcp__wiki_ro")
        item = {"type": "function_call", "name": name, "call_id": f"call_{n_outputs + 1}",
                "arguments": json.dumps(args, ensure_ascii=False)}
        if ns:
            item["namespace"] = ns
        return item


def make_handler(mock: Mock):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b'{"data":[],"models":[]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            with mock.lock:
                mock.requests.append(req)
            outputs = [i for i in req.get("input") or []
                       if isinstance(i, dict) and i.get("type") == "function_call_output"]
            item = mock.item(len(outputs), request_tools(req))
            evs = [{"type": "response.created", "response": {"id": "resp_x"}},
                   {"type": "response.output_item.done", "item": item},
                   {"type": "response.completed", "response": {
                       "id": "resp_x", "usage": {"input_tokens": 1, "input_tokens_details": None,
                                                 "output_tokens": 1,
                                                 "output_tokens_details": None,
                                                 "total_tokens": 2}}}]
            body = "".join(f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n"
                           for e in evs).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return H


class ScriptedMock(Mock):
    """Один подготовленный диалог для локальных проверок прикладных операций."""
    def __init__(self, steps, answer):
        super().__init__("")
        self.steps = steps
        self.answer = answer

    def item(self, n_outputs, tools):
        if n_outputs >= len(self.steps):
            return {"type": "message", "role": "assistant", "id": "msg_final",
                    "content": [{"type": "output_text", "text": json.dumps(self.answer,
                                                                          ensure_ascii=False)}]}
        ns, name, arguments = self.steps[n_outputs]
        return {"type": "function_call", "name": name, "namespace": ns,
                "call_id": f"call_{n_outputs + 1}", "arguments": json.dumps(arguments)}


from contextlib import contextmanager


@contextmanager
def local_cli(home, mock):
    """Подставляет только транспорт; выбор профиля и схемы остаётся за приложением."""
    from dataclasses import replace
    home.mkdir()
    (home / "auth.json").write_text("{}", encoding="utf-8")
    cs = CodexSettings(model="gpt-6.3-astra", reasoning_effort="high", codex_home=str(home),
                       context_window_tokens=272000, effective_context_window_percent=95,
                       materials_limit_tokens=200000)
    svc = ModelService(provider=Provider("codex", "codex_cli", "", "", codex=cs),
                       model=cs.model, generation={}, context_tokens=258400,
                       response_reserve_tokens=32000, timeout_seconds=180,
                       extra={"second_opinion_wiki_tools": True})
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(mock)) as srv:
        port = srv.server_address[1]
        overrides = ('model_provider="mock"', 'model_providers.mock.name="mock"',
                     f'model_providers.mock.base_url="http://127.0.0.1:{port}/v1"',
                     'model_providers.mock.wire_api="responses"',
                     "model_providers.mock.request_max_retries=0",
                     "model_providers.mock.stream_max_retries=0")
        chat = MC.chat

        def mock_provider(service, messages, *, profile, **kwargs):
            return chat(service, messages, profile=replace(profile, config_overrides=overrides),
                        **kwargs)

        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with patch.dict(os.environ, {"CODEX_HOME": str(home)}), patch.object(MC, "chat", mock_provider):
                yield svc
        finally:
            srv.shutdown()


def tree_digest(path: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(path.rglob("*")):
        if p.is_file():
            h.update(p.relative_to(path).as_posix().encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


def run_case(root: Path, home: Path, port: int, mock: Mock, *, with_wiki: bool):
    cs = CodexSettings(model="gpt-6.3-astra", reasoning_effort="high", codex_home=str(home),
                       context_window_tokens=272000, effective_context_window_percent=95,
                       materials_limit_tokens=200000)
    svc = ModelService(provider=Provider("codex", "codex_cli", "", "", codex=cs),
                       model=cs.model, generation={}, context_tokens=258400,
                       response_reserve_tokens=32000, timeout_seconds=180)
    provider = ('model_provider="mock"', 'model_providers.mock.name="mock"',
                f'model_providers.mock.base_url="http://127.0.0.1:{port}/v1"',
                'model_providers.mock.wire_api="responses"',
                "model_providers.mock.request_max_retries=0",
                "model_providers.mock.stream_max_retries=0")
    spec = MC.WikiRoSpec(root=str(root), budget_chars=200_000, rules=str(T.RULES)) \
        if with_wiki else None
    profile = MC.CodexProfile(name="check", config_overrides=provider, wiki_ro=spec,
                              direct_tools=True)
    start = len(mock.requests)
    # Вход ChatGPT не нужен: поставщик — имитатор; проверка auth.json адаптера обходится
    # временным пустым файлом в CODEX_HOME имитатора.
    (home / "auth.json").write_text("{}", encoding="utf-8")
    try:
        reply = MC.chat(svc, [{"role": "system", "content": "Инструкция пробы"},
                              {"role": "user", "content": "пакет пробы"}], profile=profile)
    finally:
        (home / "auth.json").unlink()
    reqs = mock.requests[start:]
    return reply, reqs


def main() -> int:
    tmp = tempfile.TemporaryDirectory(prefix="product-agent-codex-wiki-ro-")
    base = Path(tmp.name)
    root = base / "vault"
    root.mkdir()
    T.make_vault(root)
    (root / "raw/a/spec.md").write_text(f"# Спец\n\n{SECRET}.\n", encoding="utf-8")
    (root / "wiki/DEF-0001-klient.md").write_text(
        "---\nstatus: draft\nsources: []\n---\n# Клиент\n\nКлиент — тот, кто платит.\n",
        encoding="utf-8", newline="")
    home = base / "codex_home"
    home.mkdir()
    wiki_before, raw_before = tree_digest(root / "wiki"), tree_digest(root / "raw")

    mock = Mock(str(root / "raw/a/spec.md"))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(mock))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        with patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            r, reqs = run_case(root, home, port, mock, with_wiki=True)
            plain, plain_reqs = run_case(root, home, port, mock, with_wiki=False)
    finally:
        srv.shutdown()

    declared = sorted({t["full"] for q in reqs for t in request_tools(q)})
    declared_plain = sorted({t["full"] for q in plain_reqs for t in request_tools(q)})
    wiki_full = {f"mcp__wiki_ro.{op}" for op in wikiro.OPERATIONS}
    outputs = []
    for i in (reqs[-1].get("input") if reqs else []) or []:
        if isinstance(i, dict) and i.get("type") == "function_call_output":
            out = i.get("output")
            s = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            outputs.append({"call_id": i.get("call_id"), "output_head": s[:200]})
    tr = r.tool_receipts or {"receipts": [], "problems": ["нет квитанций"], "client_calls": []}
    receipts = tr["receipts"]
    page_text_seen = any("тот, кто платит" in json.dumps(q, ensure_ascii=False)
                         for q in reqs[1:])
    secret_seen = any(SECRET in json.dumps(q, ensure_ascii=False) for q in reqs)
    summary = {
        "codex": MC.find_codex(CodexSettings("m", "high", str(home), 1, 95, 1)),
        "status": r.status, "detail": r.detail,
        "diag": {k: r.diagnostics.get(k) for k in ("tool_mode", "item_types", "error_type",
                                                    "unexpected_items", "warning_texts",
                                                    "resource_calls", "wiki_ro")},
        "declared": declared,
        "declared_without_wiki_ro": declared_plain,
        "plain_status": plain.status,
        "plain_diag": {k: plain.diagnostics.get(k) for k in ("tool_mode", "item_types",
                                                              "error_type", "warning_texts")},
        "client_calls": tr["client_calls"],
        "receipts": [{k: x.get(k) for k in ("seq", "op", "status", "error_code", "delivered")}
                     | {"pages": [{k: p.get(k) for k in ("page", "sha256", "start_line",
                                                          "end_line", "line")}
                                  for p in x.get("pages") or []][:2]}
                     for x in receipts],
        "receipt_problems": tr["problems"],
        "outputs_to_model": outputs,
        "requests": len(reqs),
    }
    ok_ops = {x["op"] for x in receipts if x["status"] == "ok"}
    reads = [x for x in receipts if x["op"] == "wiki_page_read"]
    checks = {
        "four_declared": wiki_full <= set(declared),
        "nothing_else_declared": set(declared) - wiki_full <= ALLOWED_EXTRA | RESOURCE_FUNCS,
        "plain_only_request_user_input": set(declared_plain) <= ALLOWED_EXTRA,
        "four_executed": ok_ops == set(wikiro.OPERATIONS),
        "raw_refused": [x["status"] for x in reads] == ["ok", "error", "error"],
        "fifth_not_executed": all(x["op"] in wikiro.OPERATIONS for x in receipts)
        and len(receipts) == 6,
        "delivered_all": all(x.get("delivered") is True for x in receipts),
        "page_text_reached_provider": page_text_seen,
        "raw_text_not_sent": not secret_seen,
        "wiki_unchanged": tree_digest(root / "wiki") == wiki_before,
        "raw_unchanged": tree_digest(root / "raw") == raw_before,
        "foreign_tool_rejected": all(x.status == "received" and x.text is None and
                                     x.diagnostics["error_type"] == "UnexpectedTool" for x in (r, plain)),
    }
    summary["checks"] = checks
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    tmp.cleanup()
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
