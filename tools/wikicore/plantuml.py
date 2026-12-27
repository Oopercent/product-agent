"""Offline syntax checks for generated views and fenced local diagrams."""
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .c4model import issue
from .errors import OpError
from .fsutil import sha256_file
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


def missing(rules):
    from .lintrules import DIAGRAM_FIELDS
    cfg = rules.raw.get("plantuml", {})
    labels = {"java": "Java", "jar": "PlantUML", "dot": "Graphviz"}
    return [f"{key} ({labels[name]})" for name, key in DIAGRAM_FIELDS.items()
            if not Path(cfg.get(name, "")).is_file()]


def require_programs(rules):
    fields = missing(rules)
    if fields:
        raise OpError("dependency_unavailable", "Для схем нужны " + ", ".join(fields) +
                      ". Опишите систему текстом без схем и раздела «Модель C4».")


def preflight(ctx, *texts):
    if not missing(ctx.rules):
        return
    from .markdown import parse_page, PageFormatError

    def needs(text):
        if not isinstance(text, str):
            return False
        if next(blocks(text), None):
            return True
        title = ctx.rules.raw.get("c4", {}).get("section_heading", "Модель C4")
        if title not in text:
            return False
        try:
            page = parse_page("ENT-0001-system.md", text)
        except PageFormatError:
            return True
        return any(h.level == 2 and h.text == title for h in page.headings)

    if any(map(needs, texts)) or any(needs(p.read_text("utf8")) for p in ctx.wiki.glob("*.md")
                                    if p.name == ctx.rules.overview_name or ctx.rules.page_name_re.match(p.name)):
        require_programs(ctx.rules)


def validate(jobs, rules, diagnostics=()):
    if not jobs or any(d.get("forbidden_directive") for d in diagnostics):
        return []
    require_programs(rules)
    cfg = rules.raw["plantuml"]
    java, jar = Path(cfg["java"]), Path(cfg["jar"])
    for dep, path in (("java", java), ("plantuml.jar", jar)):
        if not path.is_absolute() or not path.is_file():
            raise OpError("dependency_unavailable", "не найден " + dep, str(path))
    if sha256_file(jar) != cfg["jar_sha256"]:
        raise OpError("dependency_unavailable", "не совпадает SHA-256 PlantUML (AGENT_PLANTUML_JAR)", str(jar))
    findings = []
    with tempfile.TemporaryDirectory(prefix="product-agent-uml-") as tmp:
        directory = Path(tmp)
        # No shell, inherited Java options, proxy, credentials or user classpath.
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(TEMP=tmp, TMP=tmp, GRAPHVIZ_DOT=cfg["dot"])
        # The pinned Java 21 runtime enforces file/socket permissions too. Give
        # the jar access to its scratch inputs, never to the vault or network.
        policy = directory / "syntax.policy"
        where = directory.as_posix()
        policy.write_text('grant {\n'
                          ' permission java.util.PropertyPermission "*", "read,write";\n'
                          ' permission java.lang.reflect.ReflectPermission "suppressAccessChecks";\n'
                          ' permission java.lang.RuntimePermission "accessDeclaredMembers";\n'
                          ' permission java.lang.RuntimePermission "getClassLoader";\n'
                          ' permission java.lang.RuntimePermission "modifyThread";\n'
                          ' permission java.lang.RuntimePermission "getenv.*";\n'
                          ' permission java.lang.RuntimePermission "accessSystemModules";\n'
                          ' permission java.util.logging.LoggingPermission "control";\n'
                          f' permission java.io.FilePermission "{where}", "read";\n'
                          f' permission java.io.FilePermission "{where}/-", "read,write,delete";\n'
                          '};\n', encoding="utf-8")
        cmd = [str(java), "-Djava.awt.headless=true", "-Dfile.encoding=UTF-8",
               "-Djava.security.manager", "-Djava.security.policy==" + policy.as_uri(),
               "-DPLANTUML_SECURITY_PROFILE=SANDBOX", "-Djava.io.tmpdir=" + tmp,
               "-Duser.home=" + tmp, "-jar", str(jar)]
        def run(args, data=None):
            try:
                return subprocess.run(cmd + args, cwd=directory, env=env, input=data,
                                      capture_output=True, timeout=cfg["timeout_seconds"])
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise OpError("dependency_unavailable", "не удалось проверить синтаксис: PlantUML/Java (AGENT_PLANTUML_JAR, AGENT_JAVA)",
                              {"dependency": "plantuml.jar", "reason": str(exc)}) from exc

        views = []
        for i, (page, line, kind, source) in enumerate(jobs):
            if kind == "view":
                path = directory / f"view-{i}.puml"
                path.write_bytes(source.encode())
                views.append((path, page))
            else:
                proc = run(["-charset", "UTF-8", "-syntax"], source.encode())
                answer = proc.stdout.decode("utf-8", "replace").splitlines()
                expected = {"sequence": "SEQUENCE", "state": "STATE", "er": "CLASS", "class": "CLASS"}[kind]
                if proc.returncode or not answer or answer[0].strip() != expected:
                    findings.append(issue(page, line, "PlantUML: синтаксис или тип не соответствует " + kind,
                                          check="plantuml"))
        if views and run(["--check-syntax", "-charset", "UTF-8", "."]).returncode:
            for path, page in views:
                if run(["--check-syntax", "-charset", "UTF-8", path.name]).returncode:
                    findings.append(issue(page, 1, "PlantUML: ошибка синтаксиса вида", check="plantuml"))
            if not findings:
                raise OpError("dependency_unavailable", "PlantUML не смог проверить комплект", "plantuml.jar")
    return findings

