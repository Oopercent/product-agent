"""Start a local stdio server with explicit paths. Only standard library required."""
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

WINDOWS = os.name == "nt"
SERVERS = {"project": "mcp_project/project_server.py",
           "web_search": "mcp_web_search/web_search_server.py",
           "checker": "mcp_checker/checker_server.py",
           "audit": "mcp_audit/audit_server.py",
           "wiki_ro": "mcp_wiki_ro/wiki_ro_server.py"}


import re
import shutil

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
from wikicore.base.legacy import OLD_FIELDS

REQUIRED = ("KNOWLEDGE_ROOT", "AGENT_ROOT", "AGENT_CONFIG", "AGENT_AUDIT_CONFIG", "AGENT_PYTHON")
OPTIONAL = ("AGENT_JAVA", "AGENT_PLANTUML_JAR", "AGENT_GRAPHVIZ_DOT", "AGENT_PANDOC",
            "AGENT_CODEX", "AGENT_CODEX_HOME", "AGENT_EXTENSION_ROOT")
OPTIONS = ("AGENT_CHECKS", "AGENT_CHECK_MODEL", "AGENT_MODEL_API_URL",
           "KNOWLEDGE_GIT_URL", "KNOWLEDGE_GIT_NAME", "AGENT_EXTENSION_URL", "AGENT_EXTENSION_KEY_ENV")


def read(path):
    return json.loads(path.read_text("utf-8-sig"))


def settings(path):
    data = read(path)
    for k in data:
        if k in OLD_FIELDS:
            sys.exit(f"Замените {k} на {OLD_FIELDS[k]}")
        if k not in REQUIRED + OPTIONAL + OPTIONS:
            sys.exit(f"Неизвестное поле {k}")
        if not isinstance(data[k], str) or not data[k].strip() or "\0" in data[k]:
            sys.exit(f"{k}: требуется непустая строка")
    for k in REQUIRED + OPTIONAL:
        if (k in REQUIRED or k in data) and not Path(data.get(k, "")).is_absolute():
            sys.exit(f"{k}: требуется абсолютный путь")
    if data.get("AGENT_CHECKS") not in ("codex", "api", "off"):
        sys.exit("AGENT_CHECKS: укажите codex, api или off")
    for a, b in (("KNOWLEDGE_GIT_URL", "KNOWLEDGE_GIT_NAME"),
                 ("AGENT_EXTENSION_URL", "AGENT_EXTENSION_KEY_ENV")):
        if (a in data) != (b in data):
            sys.exit(f"Укажите {a} и {b} вместе")
    if "AGENT_EXTENSION_ROOT" in data and "AGENT_EXTENSION_URL" in data:
        sys.exit("Выберите либо папку, либо адрес внешнего сервера")
    return data


def new_base(root, agent, args):
    if args not in ([], ["--example"]):
        sys.exit("new-base [--example]")
    from wikicore.base.paths import mac_metadata
    if root.exists() and (not root.is_dir() or any(
            not mac_metadata(p.name) or not p.is_file() or p.is_symlink() for p in root.iterdir())):
        sys.exit("KNOWLEDGE_ROOT: нужна пустая папка, ничего не изменено")
    from wikicore.formats import catalog, ledger, lintrules
    cfg = agent / "config"
    rules = lintrules.load_rules(cfg / "lint.yaml")
    for name in ("wiki", "raw", "workspace"):
        (root / name).mkdir(parents=True, exist_ok=True)
    for name in ("config decisions approved_copies verdicts verdicts_personal web_search "
                 "web_search_personal tasks task_archives incoming learn conversion "
                 "audit").split():
        (root / "workspace" / name).mkdir()
    shutil.copyfile(cfg / "lint.yaml", root / "workspace/config/lint.yaml")
    write_json(root / "workspace/config/team.json", {"lease_minutes": 60})
    shutil.copyfile(cfg / "base.ignore", root / ".gitignore")
    shutil.copyfile(cfg / "base-readme.md", root / "README.md")
    (root / ".gitattributes").write_bytes(b"* -text\n")
    wiki = root / "wiki"
    (wiki / "log.md").write_bytes(ledger.LOG_HEADER.encode())
    (wiki / "SOURCES.md").write_bytes(ledger.render_sources({}))
    build = catalog.build(wiki, rules)
    (wiki / "graph.json").write_bytes(build.graph_bytes)
    (wiki / "index.md").write_bytes(build.index_bytes)
    if args:
        folder = root / "raw/Пример"
        folder.mkdir()
        shutil.copyfile(cfg / "Учебный документ.md", folder / "Учебный документ.md")


def managed_link(link, target):
    expected = link.is_junction() if WINDOWS else link.is_symlink()
    return expected and link.resolve() == target


def ensure_junction(link, target):
    if os.path.lexists(link):
        if not managed_link(link, target):
            sys.exit(f"Путь занят: {link}. Ожидается ссылка на {target}")
        return
    if not WINDOWS:
        link.symlink_to(target, target_is_directory=True)
        return
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    "$ErrorActionPreference='Stop'; New-Item -ItemType Junction "
                    "-Path $env:SKILL_LINK -Target $env:SKILL_TARGET | Out-Null"],
                   env={**os.environ, "SKILL_LINK": str(link), "SKILL_TARGET": str(target)},
                   check=True)


def write_json(path, data):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf8")
    tmp.replace(path)
    if read(path) != data:
        sys.exit(f"Не удалось сохранить настройки {path}")


def migrate_workspace(workspace):
    moves = []
    for old, new in (("dialog_memory", "learn"), ("ingest_audit", "audit")):
        source, target = workspace / old, workspace / new
        if not os.path.lexists(source):
            continue
        if os.path.lexists(target):
            sys.exit(f"Найдены обе папки: {source} и {target}. Перенос отменён.")
        if not source.is_dir() or source.is_symlink() or source.is_junction():
            sys.exit(f"Ожидалась обычная папка: {source}")
        moves.append((source, target))
    for source, target in moves:
        try:
            source.rename(target)
        except OSError as exc:
            sys.exit(f"Не удалось переименовать {source} в {target}: {exc}. "
                     "Закройте Claude Code и программы, использующие эту папку, и повторите setup.")


def permission_name(op):
    if op in ("mcp__ingest_audit", "mcp__ingest_audit__*", "mcp__ingest_audit__ingest_audit"):
        return op.replace("ingest_audit", "audit")
    if op in ("mcp__project__dialog_memory_" + action for action in ("read", "list", "write")):
        return op.replace("dialog_memory_", "learn_")
    return op


def setup(agent, root, data, machine=None):
    migrate_workspace(root / "workspace")
    folder = agent / ".claude"
    local = folder / "settings.local.json"
    current = read(local) if local.exists() else {}
    perms = current.setdefault("permissions", {})
    env = current.setdefault("env", {})
    old_root = env.get("KNOWLEDGE_ROOT")
    for old, new in OLD_FIELDS.items():
        if new == "KNOWLEDGE_ROOT" and not old_root:
            old_root = env.get(old)
        env.pop(old, None)
    env.update({k: data[k] for k in REQUIRED[:2]})
    connections = read(agent / "config/connections.json")["mcpServers"]
    if sys.platform == "darwin":
        for name, server in connections.items():
            server.update(command=data["AGENT_PYTHON"],
                          args=["-B", str(Path(data["AGENT_ROOT"]) / "launch.py"), str(machine or agent / "machine.json"), name])
    state = folder / "extensions.json"
    previous = read(state) if state.exists() else {}
    for kind in ("ask", "allow", "deny"):
        if kind != "deny" or kind in perms:
            perms[kind] = list(dict.fromkeys(permission_name(op) for op in perms.get(kind, [])
                                             if op not in previous.get(kind, [])))
    managed = [str(root)]
    active = {}
    if "AGENT_EXTENSION_ROOT" in data:
        ext = Path(data["AGENT_EXTENSION_ROOT"]).resolve(strict=True)
        spec = read(ext / "agent-extension.json")
        if not shutil.which(spec["command"]):
            sys.exit(f"Команда {spec['command']} не найдена. Установите программу или "
                     "укажите полный путь к ней в command файла agent-extension.json.")
        name = spec["name"]
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name in connections:
            sys.exit("Проверьте имя подключения")
        prefix = f"mcp__{name}__"
        if (not spec["ask"] or set(spec["ask"]) & set(spec["allow"])
                or not set(spec.get("writes", [])) <= set(spec["ask"])):
            sys.exit("Проверьте подтверждения записи")
        for kind in ("ask", "allow"):
            active[kind] = []
            for op in spec[kind]:
                if not re.fullmatch(r"[a-z][a-z0-9_]*", op):
                    sys.exit("Недопустимое имя операции")
                active[kind].append(prefix + op)
            perms[kind].extend(active[kind])
        if any(x in perms["allow"] for x in active["ask"] + [prefix + "*", prefix[:-2], "mcp__*"]):
            sys.exit("Разрешение без подтверждения конфликтует с записью")
        active["links"] = {}
        for skill in spec["skills"]:
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", skill):
                sys.exit("Проверьте имя навыка")
            target = ext / ".claude/skills" / skill
            if not (target / "SKILL.md").is_file():
                sys.exit(f"Нет навыка {skill}")
            active["links"][skill] = str(target.resolve())
        managed.append(str(ext))
        connections[name] = dict(type="stdio", command=spec["command"],
                                 args=[*spec["args"][:-1], str((ext / spec["args"][-1]).resolve(strict=True))])
    if "AGENT_EXTENSION_URL" in data:
        from wikicore.external.extension import connection
        connection(data, perms, active, connections)
    if "KNOWLEDGE_GIT_URL" in data:
        from wikicore.entry.team import configure
        configure(root, data)
    old_dirs = previous.get("additionalDirectories")
    if old_dirs is None:
        # Legacy setup recorded the base in env and extension skill targets in links.
        old_dirs = [old_root] if old_root else []
        for target in map(Path, previous.get("links", {}).values()):
            if target.parent.parts[-2:] == (".claude", "skills"):
                old_dirs.append(str(target.parents[2]))
    directories = {Path(p): p for p in managed}
    active["additionalDirectories"] = list(directories.values())
    removed = set(map(Path, old_dirs))
    for entry in perms.get("additionalDirectories", []):
        if Path(entry) not in removed:
            directories.setdefault(Path(entry), entry)
    perms["additionalDirectories"] = list(directories.values())
    mcp = agent / ".mcp.json"
    document = read(mcp) if mcp.exists() else {}
    servers = document.setdefault("mcpServers", {})
    retired = {"ingest_audit"}
    for op in previous.get("ask", []) + previous.get("allow", []):
        if op.startswith("mcp__"):
            retired.add(op.split("__")[1])
    for name in retired:
        servers.pop(name, None)
    servers.update(connections)
    enabled = [name for name in current.get("enabledMcpjsonServers", []) if name not in retired]
    current["enabledMcpjsonServers"] = list(dict.fromkeys([*connections, *enabled]))
    if "disabledMcpjsonServers" in current:
        current["disabledMcpjsonServers"] = ["audit" if name == "ingest_audit" else name
                                              for name in current["disabledMcpjsonServers"]]
    write_json(local, current)
    if not set(active.get("ask", [])).issubset(read(local)["permissions"]["ask"]):
        sys.exit("Не удалось установить подтверждения записи")
    for skill, target in previous.get("links", {}).items():
        link = folder / "skills" / skill
        if link.parent == folder / "skills" and managed_link(link, Path(target)):
            if active.get("links", {}).get(skill) != target:
                if WINDOWS:
                    link.rmdir()
                else:
                    link.unlink()
    exclude = agent / ".git/info/exclude"
    if exclude.is_file():
        patterns = exclude.read_text("utf8").splitlines()
        for skill in active.get("links", {}):
            entry = "/.claude/skills/" + skill
            if entry not in patterns:
                with exclude.open("a", encoding="utf8") as file:
                    file.write("\n" + entry + "\n")
    for skill, target in active.get("links", {}).items():
        ensure_junction(folder / "skills" / skill, Path(target))
    write_json(state, active)
    write_json(mcp, document)
    folder = agent / ".agents/skills"
    for name in ("execute", "handoff", "ingest", "lint-report", "plan", "query", "verify"):
        link = folder / name
        if (folder.resolve() == folder.absolute() and
                managed_link(link, (agent / ".claude/skills" / name).resolve())):
            link.rmdir() if WINDOWS else link.unlink()

    def show(label, missing):
        print(label, "отключено, проверьте " + ", ".join(missing) if missing else "включено")

    def absent(*fields):
        return [k for k in fields if not data.get(k) or not Path(data[k]).exists()]

    print("Подключения", ", ".join(connections))
    show("База и задачи", [])
    show("EPUB (Pandoc)", absent("AGENT_PANDOC"))
    diagrams = absent(*OPTIONAL[:3])
    if not diagrams:
        import hashlib
        import yaml
        rules = yaml.safe_load((root / "workspace/config/lint.yaml").read_text("utf8"))
        with open(data["AGENT_PLANTUML_JAR"], "rb") as jar:
            if hashlib.file_digest(jar, "sha256").hexdigest() != rules["plantuml"]["jar_sha256"]:
                diagrams.append("AGENT_PLANTUML_JAR (неверная контрольная сумма)")
    show("Схемы (Java, PlantUML, Graphviz)", diagrams)
    mode = data["AGENT_CHECKS"]
    missing = (["AGENT_CHECKS=off"] if mode == "off" else
               absent("AGENT_CODEX", "AGENT_CODEX_HOME") if mode == "codex" else
               [] if os.getenv("ROUTERAI_API_KEY") else ["ROUTERAI_API_KEY"])
    if sys.platform == "darwin":
        if platform.machine() == "x86_64":
            print("На Mac с Intel чтение PDF недоступно.")
        if mode == "codex" and platform.machine() != "arm64":
            missing.append("сборка Codex для этого Mac не проверена. Выберите внешний API (AGENT_CHECKS=api)")
    show("Проверки, консультации, аудит и описание картинок (" + mode + ")", missing)
    for label, key in [("Поиск", "ROUTERAI_API_KEY_WEB"), ("Резервная загрузка", "FIRECRAWL_API_KEY")]:
        show(label, [] if os.getenv(key) else [key])


def main():
    if len(sys.argv) < 3:
        sys.exit("launch.py PATH_TO_MACHINE_JSON SERVER")
    machine = Path(sys.argv[1]).absolute()
    data = settings(machine)
    agent = Path(data["AGENT_ROOT"])
    old_config = agent / "config/ingest-audit.yaml"
    update_config = Path(data["AGENT_AUDIT_CONFIG"]) == old_config
    if update_config:
        data["AGENT_AUDIT_CONFIG"] = str(agent / "config/audit.yaml")
    for key in ("AGENT_PYTHON", "AGENT_CONFIG", "AGENT_AUDIT_CONFIG"):
        if not Path(data[key]).is_file():
            sys.exit(f"{key}: файл не найден")
    name, *args = sys.argv[2:]
    root = Path(data["KNOWLEDGE_ROOT"])
    tools = agent / "tools"
    if not (tools / "wikicore").is_dir():
        sys.exit("AGENT_ROOT: нет tools/wikicore")
    if name == "new-base":
        return new_base(root, agent, args)
    if not (root / "workspace/config/lint.yaml").is_file():
        sys.exit("KNOWLEDGE_ROOT: нет workspace/config/lint.yaml")
    env = {**os.environ, **data, "PYTHONPATH": str(tools),
           "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    for k in OPTIONAL + OPTIONS:
        if k not in data:
            env.pop(k, None)
    if name == "setup":
        setup(agent, root, data, machine)
        if update_config:
            write_json(machine, data)
        return
    if name == "wiki_ro":
        args = ["--persistent"]
    elif name == "audit":
        args = ["--config", data["AGENT_AUDIT_CONFIG"]]
    entry = {"tests": "run_tests.py", "migrate": "migrate.py", **SERVERS}[name]
    cmd = [data["AGENT_PYTHON"], "-B", str(tools / entry), *args]
    return subprocess.call(cmd, env=env, cwd=agent)


if __name__ == "__main__":
    sys.exit(main())
