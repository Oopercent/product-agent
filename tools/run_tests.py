"""Запуск тестов серверов product-agent из каталога tools.

Каждый tests/test_*.py запускается отдельным процессом текущего Python.
Аргументы фильтруют файлы по подстроке пути. --samples добавляет локальную
конвертацию сгенерированных PDF и EPUB с помощью PyMuPDF и Pandoc.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
import tempfile
from contextlib import nullcontext
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVERS = ("mcp_project", "mcp_checker", "mcp_web_search", "mcp_ingest_audit")
TIMEOUT = 900


def annotate(name, output):
    # Only disposable Actions fixtures. Never publish credentials or user paths.
    lines = []
    for line in output.strip().splitlines()[-12:]:
        if re.search(r"(?i)secret|token|password|api.?key|authorization|bearer|sk-|@", line):
            line = "[redacted]"
        line = re.sub(r"[a-zA-Z0-9_+/=-]{36,}", "[redacted]", line)
        line = re.sub(r"(?i)(?:[a-z]:)?[/\\]+(?:users|home)[/\\]+[^/\\]+", "~", line)
        lines.append(line if len(line) <= 900 else line[:300] + " ... " + line[-580:])
    message = "\n".join(lines) or "No test output"
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::error title={name}::{message}", flush=True)


def main() -> int:
    filters = [a for a in sys.argv[1:] if a != "--samples"]
    patterns = ("test_*.py", "sample_*.py") if "--samples" in sys.argv else ("test_*.py",)
    files = [p for s in SERVERS for pat in patterns for p in sorted((HERE / s / "tests").glob(pat))]
    if filters:
        files = [p for p in files if any(f in str(p) for f in filters)]
    path = os.pathsep.join(p for p in (str(HERE), os.environ.get("PYTHONPATH")) if p)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
           "PYTHONPATH": path}
    # Unit fixtures supply independent provider profiles and fake transports.
    for key in ("KNOWLEDGE_GIT_URL", "KNOWLEDGE_GIT_NAME", "AGENT_CHECKS", "AGENT_CHECK_MODEL", "AGENT_MODEL_API_URL",
                "ROUTERAI_API_KEY", "ROUTERAI_API_KEY_WEB", "FIRECRAWL_API_KEY"):
        env.pop(key, None)
    failed = []
    for path in files:
        name = path.relative_to(HERE).as_posix()
        start = time.monotonic()
        try:
            # Keep the standalone audit log separate from earlier/manual test runs.
            isolated = path.name == "test_audit.py"
            with tempfile.TemporaryDirectory(prefix="pa-audit-") if isolated else nullcontext() as tmp:
                child = dict(env, TMPDIR=tmp, TEMP=tmp, TMP=tmp) if tmp else env
                proc = subprocess.run([sys.executable, "-B", str(path)], cwd=path.parent, env=child,
                                      capture_output=True, text=True, encoding="utf-8",
                                      errors="replace", timeout=TIMEOUT)
            code, output = proc.returncode, proc.stdout + proc.stderr
        except subprocess.TimeoutExpired:
            code, output = -1, f"timeout {TIMEOUT} s"
        lines = [line for line in output.strip().splitlines() if line.strip()]
        tail = lines[-1] if lines else ""
        status = "ok  " if code == 0 else "FAIL"
        print(f"{status} {name:<60} {time.monotonic() - start:6.1f}s  {tail[:100]}", flush=True)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            skipped = re.search(r"\bskipped=(\d+)\b", output)
            if skipped:
                print(f"::notice title={name}::Skipped tests: {skipped[1]}", flush=True)
            if code:
                annotate(name, output)
        if code != 0:
            failed.append((name, output))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::notice title=Test suites::Total {len(files)}, failed {len(failed)}")
    print(f"\nнаборов: {len(files)}, с ошибками: {len(failed)}")
    for name, output in failed:
        print(f"\n===== {name}")
        print("\n".join(output.strip().splitlines()[-40:]))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
