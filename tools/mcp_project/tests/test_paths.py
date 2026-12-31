"""Scan tracked names and contents, including new files staged for publication."""
from pathlib import Path
import subprocess
import re

ROOT = Path(__file__).resolve().parents[3]
OLD = "wiki" + "llm"
QUEUE = "B" + "A"
UNSAFE = re.compile("|".join((OLD, "knowledge" + "-tools", "vl" + "aude",
    r"(?<![%\w])" + QUEUE + r"(?!\w)", r"(?<![a-z0-9])[a-z]:[/\\]",
    r"//[a-z]/", r"[/\\]users[/\\]", r"/(?:home|Users)/[^/]+/")), re.I)


def main():
    for value in (OLD, QUEUE, "Q:" + "/demo", "knowledge" + "-tools", "vl" + "aude"):
        assert UNSAFE.search(value)
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    errors = []
    for name in names.decode("utf8").split("\0"):
        path = ROOT / name
        if not name or not path.is_file() or name in {
                "tools/wikicore/base/legacy.py", "tools/mcp_project/tests/test_legacy.py"}:
            continue
        data = path.read_bytes()
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf8"
        for number, line in enumerate([name, *data.decode(encoding, "replace").splitlines()]):
            if UNSAFE.search(line):
                errors.append(f"{name}:{number}: {UNSAFE.search(line)[0]}")
    if errors:
        raise SystemExit("\n".join(errors))


if __name__ == "__main__":
    main()
