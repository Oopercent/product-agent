"""Чтение текущей базы и сравнение защищённых хешей. Нет API или правок базы."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parents[1]
from wikicore.areas.audit.common import load_settings
from wikicore.areas.audit.discovery import discover_sources
from wikicore.base.fsutil import atomic_replace, sha256_file

ROOT = Path(os.environ["KNOWLEDGE_ROOT"])
AGENT = Path(os.environ["AGENT_ROOT"])
if (ROOT / "workspace/ingest_audit").exists():
    sys.exit("Повторите setup перед проверкой аудита")
OUTPUT = ROOT / "workspace/audit/development-tests/current"
AREAS = ["raw", "wiki", "workspace/approved_copies", "workspace/verdicts", "tools/wikicore", "tools/mcp_project",
         "tools/mcp_checker", "tools/mcp_web_search"]
FILES = ["AGENTS.md", "config/servers.yaml", "workspace/config/lint.yaml"]


def manifest():
    entries = {}
    for area in AREAS:
        base = AGENT if area.startswith("tools/") else ROOT
        folder = base / area
        if not folder.exists():
            entries[area] = None
            continue
        for current, directories, files in os.walk(folder, followlinks=False):
            for name in sorted(files):
                path = Path(current) / name
                entries[path.relative_to(base).as_posix()] = sha256_file(path)
    for file in FILES:
        path = (ROOT if file.startswith("workspace/") else AGENT) / file
        entries[file] = sha256_file(path) if path.exists() else None
    return entries


if __name__ == "__main__":
    OUTPUT.mkdir(parents=True, exist_ok=True)
    if "--after-only" in sys.argv:
        before = json.loads((OUTPUT / "before.json").read_text(encoding="utf-8"))
        after = manifest()
        changed = [p for p in sorted(set(before) | set(after)) if before.get(p) != after.get(p)]
        final = {"protected_files": len(before), "changed": changed, "scope": "после всех локальных проверок"}
        atomic_replace(OUTPUT / "final-check.json", json.dumps(final, ensure_ascii=False, indent=2).encode("utf-8"))
        print(json.dumps(final, ensure_ascii=False))
        sys.exit(1 if changed else 0)
    before = manifest()
    atomic_replace(OUTPUT / "before.json", json.dumps(before, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    found = discover_sources(load_settings())
    atomic_replace(OUTPUT / "discovery.json", json.dumps(found, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"))
    after = manifest()
    atomic_replace(OUTPUT / "after.json", json.dumps(after, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    changed = [p for p in sorted(set(before) | set(after)) if before.get(p) != after.get(p)]
    result = {"protected_files": len(before), "changed": changed, "sources": len(found["sources"]),
              "pages": len({p["name"] for s in found["sources"] for p in s["pages"]}),
              "converted": sum(s["converted"] for s in found["sources"]), "discovery_complete": found["complete"],
              "issues": len(found["issues"]), "excluded": len(found["excluded"]), "api_calls": 0}
    atomic_replace(OUTPUT / "check.json", json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8"))
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(1 if changed else 0)
