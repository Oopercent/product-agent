"""One-off acceptance in a disposable Apple Silicon Actions checkout."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import launch

VERSION = "0.180.0-alpha.5.1"
PACKAGE = "codex-package-aarch64-apple-darwin.tar.gz"
DIGEST = "6ea9732bb2256324b086c6110e28653668af1e5109e7a4a30ca27a8e2a2d8d49"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def accept(agent, tmp):
    archive = tmp / PACKAGE
    url = f"https://github.com/openai/codex/releases/download/rust-v{VERSION}/{PACKAGE}"
    subprocess.run(["curl", "-fsSL", "--retry", "3", url, "-o", archive], check=True)
    assert digest(archive) == DIGEST
    original = tmp / "original"
    original.mkdir()
    subprocess.run(["tar", "-xzf", archive, "-C", original], check=True)
    check_package(agent, tmp, original, "codex")


def check_package(agent, tmp, original, binary):
    copy = shutil.copytree(original, tmp / VERSION)
    for path in original.rglob("*"):
        if path.is_file():
            assert digest(path) == digest(copy / path.relative_to(original))
    candidates = [p for p in copy.rglob(binary) if p.is_file()]
    if len(candidates) != 1:
        print([str(p.relative_to(copy)) for p in copy.rglob("*")][:30])
        raise ValueError("Expected one codex executable")
    exe, = candidates
    vault = tmp / "vault"
    launch.new_base(vault, agent, [])
    env = dict(os.environ, KNOWLEDGE_ROOT=str(vault), AGENT_ROOT=str(tmp),
               AGENT_CODEX=str(exe), CODEX_HOME=str(tmp / "home"),
               LOCALAPPDATA=str(tmp / "local"), AGENT_PYTHON=sys.executable,
               PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    env.pop("AGENT_CODEX_HOME", None)
    version = subprocess.check_output([exe, "--version"], env=env, text=True).strip()
    assert version == "codex-cli " + VERSION, version
    candidate = (version, digest(exe), "gpt-6.3-astra")
    print(f"::notice title=Mac CLI::{candidate}", flush=True)
    tools = shutil.copytree(agent / "tools", tmp / "tools")
    config = shutil.copytree(agent / "config", tmp / "config") / "servers.yaml"
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["providers"]["codex"]["executable"] = str(exe)
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    env.update(AGENT_CONFIG=str(config), PYTHONPATH=str(tools),
               AGENT_AUDIT_CONFIG=str(tmp / "config/audit.yaml"))
    newer = tmp / "local/OpenAI/Codex/bin/newer" / binary
    newer.parent.mkdir(parents=True)
    newer.touch()

    def run(*args):
        process = subprocess.run([sys.executable, "-B", *args], cwd=tools, env=env,
                                 capture_output=True, encoding="utf-8", timeout=600)
        result = process.stdout + process.stderr
        print(result, flush=True)
        if process.returncode:
            from run_tests import annotate
            annotate(Path(args[-1]).name, result)
            process.check_returncode()
        return process.stdout.strip().splitlines()

    first = tools / "mcp_checker/tests/check_codex_instructions.py"
    result = run(first)
    assert repr(candidate) in result and result[-1] == "OK"
    module = tools / "wikicore/external/modelcodex.py"
    with module.open("a") as out:
        print(f"\nVERIFIED_CLI.add({candidate!r})", file=out)
    wrapper = """
import os, runpy, sys
from dataclasses import replace
from wikicore.external import modelcodex as cli
original = cli.find_codex
def pinned(settings):
    path = os.environ['AGENT_CODEX']
    command = original(replace(settings, executable=path))
    assert command == [path]
    return command
cli.find_codex = pinned
sys.path.insert(0, os.path.dirname(sys.argv[1]))
runpy.run_path(sys.argv[1], run_name='__main__')
"""
    for test in sorted(tools.glob("mcp_*/tests/check_codex_*.py")):
        if test != first:
            run("-c", wrapper, test)
    run("run_tests.py", "mcp_checker", "test_graphics", "test_convert_graphics", "test_audit")
    print(f"::notice title=Offline acceptance OK::{candidate}")


if __name__ == "__main__":
    if sys.platform != "darwin" or os.getenv("GITHUB_ACTIONS") != "true" or not __debug__:
        sys.exit("Requires macOS Actions with assertions")
    with tempfile.TemporaryDirectory() as folder:
        accept(Path(__file__).resolve().parents[1], Path(folder).resolve())
