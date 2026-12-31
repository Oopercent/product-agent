"""Offline syntax checks for generated views and fenced local diagrams."""
import os
from pathlib import Path
import subprocess
import tempfile

from wikicore.formats.c4model import issue
from wikicore.base.errors import OpError
from wikicore.base.fsutil import sha256_file
from wikicore.formats.diagrams import blocks


def missing(rules):
    from wikicore.formats.lintrules import DIAGRAM_FIELDS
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
    from wikicore.formats.markdown import parse_page, PageFormatError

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
