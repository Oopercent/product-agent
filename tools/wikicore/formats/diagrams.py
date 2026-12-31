"""Локальные схемы в тексте страниц и их привязка к элементам C4."""
import re

from .c4model import issue
from wikicore.base.errors import OpError
from .markdown import FENCE_RE


def blocks(text):
    fence = None
    content = None
    for line, raw in enumerate(text.splitlines(), 1):
        m = FENCE_RE.match(raw)
        if fence:
            if m and m[1].startswith(fence) and raw.strip() == m[1]:
                if content is not None:
                    yield start, content, True
                fence, content = None, None
            elif content is not None:
                content.append(raw)
        elif m:
            fence = m[1]
            if raw[m.end():].strip().lower() == "plantuml":
                start, content = line + 1, []
    if content is not None:
        yield start, content, False


def inspect(texts, model, rules):
    config = rules.raw.get("local_diagrams")
    nodes = {n["key"]: n["name"] for n in model["nodes"]}
    jobs, diagnostics = [], []
    for page, text in texts.items():
        for start, lines, closed in blocks(text):
            if not config:
                raise OpError("dependency_unavailable", "нужны правила локальных схем", "lint.yaml")
            def problem(line, message, severity="error", **details):
                diagnostics.append({**issue(page, line, message, severity, "plantuml"), **details})
            before = len(diagnostics)
            header = re.fullmatch(config["header_pattern"], lines[1]) if len(lines) >= 2 else None
            if (not closed or not lines or lines[0].strip() != "@startuml"
                    or lines[-1].strip() != "@enduml" or not header):
                problem(start, "ожидались @startuml, служебная строка типа и @enduml")
                continue
            kind = header[1]
            key = header[2].split(": ")[-1] if header[2] else None
            if key not in nodes and (key or kind in config["binding_required"]):
                problem(start + 1, "отсутствует привязка к элементу модели")
            body = lines[2:-1]
            pragmas = config.get("allowed_pragmas", {}).get(kind, ())
            pragma_seen = False
            for i, raw in enumerate(body, start + 2):
                s = raw.strip()
                if s.startswith("'"):
                    continue
                if not pragma_seen and s in pragmas:
                    pragma_seen = True
                    continue
                if s.startswith(("!", "@")) and not (
                        s.startswith("!include ") and s[9:].strip() in config["allowed_includes"]):
                    problem(i, "директива вне разрешённого набора PlantUML", forbidden_directive=True)
                m = re.match(r'participant\s+"([^"]*)"\s+as\s+(e_\d+)\b', s)
                if m and nodes.get(m[2]) != m[1]:
                    problem(i, "подпись участника не совпадает с именем элемента модели")
                elif not m and re.match(r"participant\b.*\be_\d+\b", s):
                    problem(i, "для участника с ключом требуются имя и псевдоним")
            visible = "\n".join(s for s in body if not s.lstrip().startswith("'"))
            counts = {}
            if kind == "sequence":
                declared = re.findall(r'(?im)^\s*(?:participant|actor|boundary|control|entity|database|queue|collections)\s+("[^"]+"|\S+)(?:\s+as\s+(\w+))?', visible)
                messages = re.findall(r'(?m)^\s*("[^"]+"|[\w.]+)\s*<?[-.]+[<>ox]*\s*("[^"]+"|[\w.]+)', visible)
                names = {alias or name for name, alias in declared}
                names.update(item for pair in messages for item in pair)
                counts.update(participants=len(names), messages=len(messages))
            elif kind == "state":
                states = set(re.findall(r'(?m)^\s*state\s+("[^"]+"|\w+)', visible))
                for a, b in re.findall(r'(?m)^\s*(\w+|\[\*\])\s*-+>\s*(\w+|\[\*\])', visible):
                    states.update((a, b))
                states.discard("[*]")
                counts["states"] = len(states)
            elif kind == "class":
                counts["classes"] = len(re.findall(
                    r"(?im)^[ \t]*(?:abstract(?:[ \t]+class)?|class|interface|enum)[ \t]+\S+", visible))
            else:
                counts["entities"] = len(re.findall(r"(?im)^\s*entity\s+", visible))
                if not counts["entities"]:
                    problem(start, "ER требует объявления сущности")
            for name, value in counts.items():
                if value > config["size_advice"][kind][name]:
                    problem(start, f"превышен рекомендуемый размер: {name} = {value}", "note")
            if not any(d["severity"] == "error" for d in diagnostics[before:]):
                jobs.append((page, start, kind, "\n".join(lines) + "\n"))
    return jobs, diagnostics
