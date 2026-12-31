"""Publish catalogue files under the wiki lock, with durable rollback on restart."""
import base64
import json
import re
import uuid

from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_replace
from wikicore.formats.ledger import file_sha_or_none, parse_log
from wikicore.base.paths import is_link_or_junction

VIEW = re.compile(r"c4/(?:landscape(?:-asis)?|(?:ctx|cnt)-e_[0-9]{4})\.puml")


def stored(wiki):
    p = checked(wiki, "graph.json")
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_bytes()).get("model", {})
    except (ValueError, AttributeError):
        # A manual rebuild can restore a damaged graph, but cannot infer ownership.
        return {}


def checked(wiki, name):
    if name not in ("graph.json", "index.md") and not VIEW.fullmatch(name):
        raise OpError("operation_incomplete", "неверный путь в манифесте каталога", name)
    path = wiki / name
    if is_link_or_junction(path) or is_link_or_junction(path.parent):
        raise OpError("path_forbidden", "ссылка в пути каталога", name)
    return path


def journal(wiki):
    return wiki.parent / "workspace" / "product-agent-locks" / "catalog-rollback.json"


def recover(wiki):
    path = journal(wiki)
    if not path.exists():
        return
    try:
        undo = json.loads(path.read_bytes())
        log = parse_log(wiki / "log.md")
        if not log.ok:
            raise ValueError("не удалось определить фиксацию поколения по журналу")
        if any(r.get("publication") == undo["publication"] for r in reversed(log.records)):
            path.unlink()
            return
        for name, old in undo["files"].items():
            dest = checked(wiki, name)
            if old is None:
                dest.unlink(missing_ok=True)
            else:
                atomic_replace(dest, base64.b64decode(old, validate=True))
        path.unlink()
    except Exception as exc:
        raise OpError("operation_incomplete", "восстановление поколения каталога не завершено",
                      {"available_generation": "recovery_pending"}) from exc


def publish(wiki, build, record):
    previous = stored(wiki)
    targets = dict(build.views)
    targets.update({"graph.json": build.graph_bytes, "index.md": build.index_bytes})
    for view in previous.get("views", []):
        name = view["file"]
        if not VIEW.fullmatch(name):
            raise OpError("operation_incomplete", "неверное имя предыдущего вида", name)
        targets.setdefault(name, None)
    owned = {v["file"] for v in previous.get("views", [])}
    changes, original = {}, {}
    for name, new in targets.items():
        dest = checked(wiki, name)
        old = dest.read_bytes() if dest.exists() else None
        if name in build.views and name not in owned and old is not None:
            raise OpError("operation_incomplete", "имя вида занято файлом вне манифеста", name)
        if old != new:
            changes[name] = new
            original[name] = base64.b64encode(old).decode() if old is not None else None
    if not changes:
        return []
    path = journal(wiki)
    token = uuid.uuid4().hex
    try:
        atomic_replace(path, json.dumps({"publication": token, "files": original}).encode())
        for name, new in changes.items():
            dest = checked(wiki, name)
            if new is None:
                dest.unlink()
            else:
                atomic_replace(dest, new)
        record(list(changes), token)
        path.unlink()
    except Exception as exc:
        recover(wiki)
        raise OpError("operation_incomplete", "прервалась публикация каталога",
                      {"available_generation": file_sha_or_none(wiki / "graph.json"), "reason": str(exc)}) from exc
    return list(changes)


def changes(before, after, pages, graph_pages):
    scope = {name.removesuffix(".md") for name in pages}
    keys = {n["key"] for m in (before, after) for n in m.get("nodes", []) if n["page"] in scope}
    report = {}
    for section in ("nodes", "edges"):
        versions = [{v["key"]: v for v in model.get(section, [])
                     if v.get("from", v["key"]) in keys} for model in (before, after)]
        old, new = versions
        edits = []
        for k in sorted(old.keys() & new.keys()):
            fields = [{"field": f, "before": old[k].get(f), "after": new[k].get(f)}
                      for f in sorted(old[k].keys() | new[k].keys()) if old[k].get(f) != new[k].get(f)]
            if fields:
                edits.append({"key": k, "fields": fields})
        report[section] = dict(added=[new[k] for k in sorted(new.keys() - old.keys())],
                               removed=[old[k] for k in sorted(old.keys() - new.keys())], changed=edits)
    removed = {n["page"] for n in report["nodes"]["removed"]}
    successors = {n["page"] for n in after.get("nodes", [])}
    report["replacements"] = [{"before": p["name"], "after": p["superseded_by"]} for p in graph_pages
                              if p["name"] in removed and p["superseded_by"] in successors]
    return report
