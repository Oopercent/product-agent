"""Офлайн-проверка описания графики с настоящим codex.exe и локальным имитатором поставщика.

Модель не вызывается: `codex exec` направлен на имитатор Responses API на 127.0.0.1,
вход ChatGPT не используется (временный CODEX_HOME с пустым auth.json). Пачка идёт через
адаптер графики (graphicsrequest.request_batch → graphicsprovider.request_batch_codex).
Проверяется:
  - что изображения из ключей -i дошли до поставщика, в каком виде (тип, размер, байты,
    detail) и в каком порядке относительно текста;
  - что объявлено модели (ожидается только request_user_input);
  - что ответ разобран и прошёл проверки описаний;
  - что CLI делает с изображением больше обычного рендера (4000×3000).

Не входит в run_tests.py: зависит от установленного codex.exe. Запуск:
  & $env:AGENT_PYTHON -B mcp_project\\tests\\check_codex_graphics.py
Код выхода 0 — все условия выполнены. Итог печатается JSON.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent))

import synthetic_graphics as S  # noqa: E402
from wikicore.external import modelcodex as MC  # noqa: E402
from wikicore.base.config import CodexSettings  # noqa: E402
from wikicore.areas.conversion.graphicsrequest import request_batch  # noqa: E402

ALLOWED_TOOLS = {"message_user.request_user_input"}


def request_tools(body: dict) -> list[str]:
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
            out.append(f"{ns}.{name}" if ns else name)
    for t in top:
        walk(t, "")
    return out


def png_size(data: bytes):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return list(struct.unpack(">II", data[16:24]))
    return None


def describe_parts(body: dict) -> list[dict]:
    """Части пользовательских сообщений по порядку: тип, начало текста, сведения об
    изображении (без самих байтов)."""
    out = []
    for item in body.get("input") or []:
        if not isinstance(item, dict) or item.get("type") not in (None, "message"):
            continue
        content = item.get("content")
        if isinstance(content, str):
            content = [{"type": "input_text", "text": content}]
        for part in content or []:
            if not isinstance(part, dict):
                continue
            p = {"role": item.get("role"), "type": part.get("type")}
            if isinstance(part.get("text"), str):
                p["text_head"] = part["text"][:80]
                p["text_chars"] = len(part["text"])
            url = part.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if isinstance(url, str):
                m = re.match(r"data:([^;]+);base64,(.*)", url, re.S)
                if m:
                    data = base64.b64decode(m.group(2))
                    p.update(mime=m.group(1), bytes=len(data), png_size=png_size(data),
                             sha256=hashlib.sha256(data).hexdigest())
                else:
                    p["url_head"] = url[:60]
            for k in ("detail", "file_id"):
                if k in part:
                    p[k] = part[k]
            out.append(p)
    return out


class Mock:
    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()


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
            text = json.dumps(req, ensure_ascii=False)
            ids = re.findall(r"id=([A-Za-z0-9_.:-]+)", text)
            ids = list(dict.fromkeys(ids))
            answer = {"descriptions": [
                {"id": i, "kind": "diagram", "topic": ["Проверочное описание"],
                 "structure": ["Элементы расположены слева направо"], "pattern": []}
                for i in ids]}
            item = {"type": "message", "role": "assistant", "id": "msg_final",
                    "content": [{"type": "output_text",
                                 "text": json.dumps(answer, ensure_ascii=False)}]}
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


def options(home: Path) -> dict:
    return {"provider_protocol": "codex_cli", "timeout_seconds": 180,
            "codex": {"model": "gpt-6.3-astra", "reasoning_effort": "high",
                      "codex_home": str(home), "context_window_tokens": 272000,
                      "effective_context_window_percent": 95, "materials_limit_tokens": 200000,
                      "executable": None}}


def run(scope: Path, items: list[dict], home: Path, port: int, mock: Mock):
    provider = ('model_provider="mock"', 'model_providers.mock.name="mock"',
                f'model_providers.mock.base_url="http://127.0.0.1:{port}/v1"',
                'model_providers.mock.wire_api="responses"',
                "model_providers.mock.request_max_retries=0",
                "model_providers.mock.stream_max_retries=0")
    start = len(mock.requests)
    from dataclasses import replace

    from wikicore.areas.conversion import graphicsprovider as GP
    real = GP.graphics_profile()
    profile = replace(real, name="check-graphics", config_overrides=provider)
    with patch.object(GP, "graphics_profile", return_value=profile):
        result = request_batch(scope, items, "gpt-6.3-astra", options=options(home))
    return result, mock.requests[start:]


def help_lines(exe: list[str], env: dict, cwd: str) -> list[str]:
    try:
        p = subprocess.run(list(exe) + ["exec", "--help"], cwd=cwd, env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return [f"ошибка запуска справки: {type(e).__name__}"]
    text = p.stdout.decode("utf-8", "replace")
    lines = text.splitlines()
    out = []
    for i, line in enumerate(lines):
        if re.search(r"image", line, re.I):
            out += [x.rstrip() for x in lines[i:i + 3]]
    return out[:20]


def main() -> int:
    tmp = tempfile.TemporaryDirectory(prefix="product-agent-codex-graphics-")
    base = Path(tmp.name)
    home = base / "codex_home"
    home.mkdir()
    (home / "auth.json").write_text("{}", encoding="utf-8")
    mock = Mock()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(mock))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    items = S.items()
    big = S.Canvas(4000, 3000)
    big.rect(500, 500, 3500, 2500, S.BLUE)
    big_item = [{"id": "synthetic-big", "text": "Рисунок 9. Синий прямоугольник.",
                 "data": big.png()}]
    try:
        with patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            r, reqs = run(base / "a1", items, home, port, mock)
            rb, reqs_big = run(base / "a2", big_item, home, port, mock)
            exe = MC.find_codex(CodexSettings("m", "high", str(home), 1, 95, 1))
            usage = help_lines(exe, MC.child_env(str(home)), str(base)) if exe else ["нет codex.exe"]
    finally:
        srv.shutdown()

    parts = describe_parts(reqs[0]) if reqs else []
    images = [p for p in parts if p["type"] == "input_image"]
    sent = [hashlib.sha256(i["data"]).hexdigest() for i in items]
    first_image = next((n for n, p in enumerate(parts) if p["type"] == "input_image"), None)
    pkg_text = next((n for n, p in enumerate(parts)
                     if "Изображение 1" in p.get("text_head", "") or
                     (p["type"] == "input_text" and "id=synthetic-chart" in
                      json.dumps(reqs[0], ensure_ascii=False))), None)
    big_parts = [p for p in describe_parts(reqs_big[0]) if p["type"] == "input_image"] \
        if reqs_big else []
    declared = sorted({t for q in reqs + reqs_big for t in request_tools(q)})
    summary = {
        "codex": exe,
        "status": r.get("status"), "reason": r.get("reason"),
        "diag": (r.get("diagnostics") or {}).get("codex"),
        "requests": len(reqs),
        "parts": parts,
        "images_unchanged": [p.get("sha256") == s for p, s in zip(images, sent)],
        "big_image": {"status": rb.get("status"), "sent_png_size": [4000, 3000],
                      "sent_bytes": len(big_item[0]["data"]),
                      "received": [{k: p.get(k) for k in ("mime", "bytes", "png_size", "detail")}
                                   for p in big_parts]},
        "declared": declared,
        "help_image_lines": usage,
        "text_format": (reqs[0].get("text") or {}).get("format", {}).get("type") if reqs else None,
    }
    checks = {
        "completed": r.get("status") == "completed",
        "three_images_sent": len(images) == 3,
        "image_order_kept": [p.get("png_size") for p in images] ==
        [[1200, 800], [1200, 700], [1400, 500]] or all(summary["images_unchanged"]),
        "only_request_user_input_declared": set(declared) <= ALLOWED_TOOLS,
        "schema_sent": summary["text_format"] == "json_schema",
        "big_image_answer": rb.get("status") == "completed",
    }
    summary["first_image_part_index"] = first_image
    summary["package_text_part_index"] = pkg_text
    summary["checks"] = checks
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    tmp.cleanup()
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
