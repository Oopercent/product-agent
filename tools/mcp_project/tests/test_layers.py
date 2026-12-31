"""Границы ядра и серверов (ADR-0007). Учитываются и отложенные импорты."""
from __future__ import annotations

import ast
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
import unittest

TOOLS = Path(__file__).resolve().parents[2]
LEVEL = {"base": 1, "formats": 2, "external": 2, "areas": 3, "entry": 4}
AREAS = {"wiki", "tasks", "checks", "web", "conversion", "learn", "audit"}


def module(path: Path) -> str:
    name = path.with_suffix("")
    if name.name == "__init__":
        name = name.parent
    return ".".join(name.parts)


def location(path: Path) -> bool:
    parts = path.parts
    if parts[0] != "wikicore" or parts == ("wikicore", "__init__.py"):
        return True
    if len(parts) < 3 or parts[1] not in LEVEL:
        return False
    if parts[1] == "areas" and parts[2:] != ("__init__.py",):
        return len(parts) >= 4 and parts[2] in AREAS
    return True


def layer(name: str) -> str:
    parts = name.split(".")
    return parts[1] if parts[0] == "wikicore" and len(parts) > 1 else ""


def area(name: str) -> str:
    parts = name.split(".")
    return parts[2] if layer(name) == "areas" and len(parts) > 2 else ""


def qualified(node: ast.expr, aliases: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return qualified(node.value, aliases) + "." + node.attr
    return ""


def imports(path: Path, tree: ast.Module, modules: set[str]) -> list[tuple[int, str, str]]:
    """Строка, полный путь имени, способ обращения."""
    package = ".".join(path.parent.parts)
    aliases = {}
    uses = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                head = item.name.split(".")[0]
                aliases[item.asname or head] = item.name if item.asname else head
                uses.append((node.lineno, item.name, "import"))
        if isinstance(node, ast.ImportFrom):
            parent = resolve_name("." * node.level + (node.module or ""), package)
            for item in node.names:
                name = parent + "." + item.name
                aliases[item.asname or item.name] = name
                uses.append((node.lineno, name, "from"))

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            parent = qualified(node.value, aliases)
            if parent in modules:
                uses.append((node.lineno, parent + "." + node.attr, "attribute"))
        if not isinstance(node, ast.Call):
            continue
        fn = qualified(node.func, aliases)
        if fn not in {"__import__", "builtins.__import__", "importlib.__import__",
                      "importlib.import_module"}:
            continue
        arg = node.args[0] if node.args else next(
            (k.value for k in node.keywords if k.arg == "name"), None)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            name = resolve_name(arg.value, package)
        else:
            # При вычисляемом имени нельзя доказать, что это внешняя библиотека.
            name = "?"
        uses.append((node.lineno, name, "dynamic"))
    return uses


def violations(sources: dict[Path, str]) -> list[str]:
    modules = {module(p) for p in sources}
    packages = {p.parts[0] for p in sources if len(p.parts) > 1}
    servers = {p for p in packages if p.startswith("mcp_")}
    scripts = {p.stem for p in sources if p.parts[0] in servers}
    local = packages | modules | scripts
    edges, areas = TopologicalSorter(), TopologicalSorter()
    errors = []
    for path, code in sources.items():
        src = module(path)
        if not location(path):
            errors.append(f"папка: {path}")
        tree = ast.parse(code, filename=str(path))
        for line, name, how in imports(path, tree, modules):
            where = f"{path}:{line} → {name}"
            name = name.removeprefix("tools.")
            parts = name.split(".")
            if src != "wikicore.base.fsutil" and {"msvcrt", "fcntl"}.intersection(parts):
                errors.append(f"блокировка: {where}")
            server = servers.intersection(parts) or parts[0] in scripts
            if server and path.parts[0] not in servers:
                errors.append(f"сервер: {where}")
            if how == "dynamic" and (parts[0] in local or name == "?"):
                errors.append(f"строка: {where}")
            if parts[0] not in local:
                continue
            if any(part.startswith("_") for part in parts[1:]):
                errors.append(f"внутреннее имя: {where}")
            dst = name if name in modules or how == "import" else name.rpartition(".")[0]
            if dst in modules:
                edges.add(src, dst)
            if path.parts[0] != "wikicore" or not dst.startswith("wikicore."):
                continue
            a, b = layer(src), layer(dst)
            if a != b and LEVEL.get(a, 0) <= LEVEL.get(b, 0):
                errors.append(f"слой: {where}")
            if area(src) and area(dst) and area(src) != area(dst):
                areas.add(area(src), area(dst))
    for label, graph in (("модули", edges), ("области", areas)):
        try:
            graph.prepare()
        except CycleError as exc:
            errors.append(label + ": " + " → ".join(exc.args[1]))
    return errors


class Layers(unittest.TestCase):
    def test_project(self) -> None:
        files = {}
        for path in TOOLS.rglob("*.py"):
            rel = path.relative_to(TOOLS)
            if rel.parts[0].startswith("mcp_") and "tests" in rel.parts:
                continue
            files[rel] = path.read_text("utf-8-sig")
        problems = violations(files)
        self.assertFalse(problems, "\n".join(problems))

    def test_examples(self) -> None:
        base = "wikicore/base/a.py"
        fmt = "wikicore/formats/b.py"
        ext = "wikicore/external/c.py"
        wiki = "wikicore/areas/wiki/page.py"
        task = "wikicore/areas/tasks/card.py"
        server = "mcp_example/example_server.py"
        valid = {base: "", fmt: "from ..base.a import read", ext: "import wikicore.base.a",
                 wiki: "from wikicore.formats import b", task: "from ..wiki import page",
                 server: "from wikicore.areas.tasks import card",
                 "wikicore/base/fsutil.py": "import msvcrt, fcntl"}
        cases = [
            ("папка", {"wikicore/loose.py": ""}),
            ("папка", {"wikicore/misc/b.py": ""}),
            ("папка", {"wikicore/areas/a.py": ""}),
            ("папка", {"wikicore/areas/misc/b.py": ""}),
            ("слой", {base: "def f():\n    from ..entry import operations"}),
            ("слой", {"wikicore/__init__.py": "from .areas.tasks import card"}),
            ("слой", {fmt: "from ..external import c"}),
            ("слой", {ext: "import wikicore.formats.b as b"}),
            ("модули", {base: "from . import x", "wikicore/base/x.py": "from .a import f"}),
            ("области", {"wikicore/areas/wiki/x.py": "from ..tasks.card import read"}),
            ("внутреннее имя", {fmt: "from ..base.a import _read as read"}),
            ("внутреннее имя", {fmt: "from ..base import a as m\nm._read()"}),
            ("внутреннее имя", {fmt: "import wikicore.base.a\nwikicore.base.a._read()"}),
            ("строка", {fmt: "__import__('wikicore.base.a')"}),
            ("строка", {fmt: "import importlib as lib\nlib.import_module('wikicore.base.a')"}),
            ("строка", {fmt: "from importlib import import_module as get\nget('..base.a', p)"}),
            ("строка", {fmt: "def f(name):\n    return __import__(name)"}),
            ("сервер", {wiki: "from mcp_example import example_server"}),
            ("сервер", {ext: "import tools.mcp_example.example_server"}),
            ("сервер", {wiki: "import example_server"}),
            ("блокировка", {ext: "import msvcrt"}),
            ("блокировка", {server: "from fcntl import flock"}),
        ]
        for label, changes in [("", {}), *cases]:
            with self.subTest(changes=changes):
                problems = violations({Path(p): s for p, s in (valid | changes).items()})
                if label:
                    self.assertTrue(any(x.startswith(label + ":") for x in problems), problems)
                else:
                    self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
