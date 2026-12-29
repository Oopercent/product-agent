"""Offline split and publication of web evidence. Paths inside signed files stay intact."""
from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

from mcp_web_search.web_record_store import _file_lock, SHARED, DEFAULT_WEB_DIR, LEDGER_NAME
from .fsutil import atomic_replace, canonical_json, record_sha256
from .journal import PERSONAL, TEAM, parse_single
from .taskmodel import Card

ID = re.compile(r"(?<![\w-])(?:(?:P-)?\d{8}-\d{6}-[a-f0-9]{6}|WEB-[A-Za-z0-9_-]+(?=#\d))\b")


def references(path):
    if path.suffix.lower() in {".docx", ".xlsx", ".pptx", ".epub"} and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as book:
            return {rid for name in book.namelist() if name.endswith((".xml", ".html", ".xhtml"))
                    for rid in ID.findall(book.read(name).decode("utf-8", "ignore"))}
    if path.suffix.lower() == ".pdf":
        import pymupdf
        with pymupdf.open(path) as doc:
            return {rid for page in doc for rid in ID.findall(page.get_text())}
    return set(ID.findall(path.read_bytes().decode("utf-8", "replace")))


def basis(refs):
    return {item["ref"].split("#")[0] for item in refs
            if item.get("kind") == "web" and item.get("ref")}


def published(root):
    refs = set()
    from .paths import mac_metadata
    for path in (root / "raw").rglob("*"):
        if mac_metadata(path.name):
            continue
        if path.is_file() and path.resolve().is_relative_to(root / "raw"):
            refs.update(references(path))
    for path in (root / "workspace/tasks").glob("*/task_card.md"):
        result = Card(path.read_text(encoding="utf-8-sig")).result
        if result.get("placements") or result.get("published_at"):
            refs.update(basis(result.get("basis_references") or []))
    return refs


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()] if path.exists() else []


def pack(entries):
    return "".join(canonical_json(e) + "\n" for e in entries).encode("utf-8")


def replace_if_changed(path, data):
    if not path.exists() or path.read_bytes() != data:
        atomic_replace(path, data)


def review_split(path):
    state = parse_single(path)
    if not state.ok:
        raise ValueError(state.problems[:3])
    scopes = {}
    for entry in state.records:
        rid, scope = entry.get("review_id"), entry.get("scope")
        if rid and scope and scopes.setdefault(rid, scope) != scope:
            raise ValueError(f"Разные области проверки {rid}")
    groups = ([], [])
    for entry in state.records:
        scope = entry.get("scope") or scopes.get(entry.get("review_id"))
        if scope not in TEAM | PERSONAL:
            raise ValueError(f"Неизвестная область, seq {entry['seq']}")
        group = groups[scope in PERSONAL]
        item = dict(entry, seq=len(group)+1, prev=group[-1]["sha256"] if group else None)
        item.pop("sha256")
        item["sha256"] = record_sha256(item)
        group.append(item)
    return groups


def entry_id(e):
    return e.get("record_id") or (e.get("source") or "").split("#")[0]


def check_path(root, path):
    if path.resolve() != path or not path.is_relative_to(root) or ".." in path.parts:
        raise ValueError("Недопустимый путь веб-записи")
    return path


def transfer(root, entries, dest, apply):
    """Move a complete record or page. A restart can find each file on either side."""
    source = DEFAULT_WEB_DIR if dest == SHARED else SHARED
    for e in entries:
        if e["status"] not in ("ok", "page_saved"):
            continue
        rel = Path(e["path"])
        if rel.is_relative_to(dest):
            continue
        suffix = rel.relative_to(source)
        name = e.get("page_id") or e.get("record_id")
        if suffix.name != name + ".json" or len(suffix.parts) not in (2, 3):
            raise ValueError(name)
        old = check_path(root / source, root / source / suffix)
        new = check_path(root / dest, root / dest / suffix)
        doc = json.loads((old if old.exists() else new).read_bytes())
        if doc["sha256"] != e["sha256"] or record_sha256(doc) != e["sha256"]:
            raise ValueError(f"Контрольная сумма {name}")
        assets = [".json"]
        if e.get("page_id"):
            assets += [".src", ".txt"]
            if doc.get("markdown_path"):
                assets.append(".md")
        for ext in assets:
            src = check_path(root / source, old.with_suffix(ext))
            dst = check_path(root / dest, new.with_suffix(ext))
            if src.is_file() == dst.is_file():
                raise ValueError(f"Ожидался один файл {name}{ext}")
            if apply and src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dst)
        if apply:
            e["path"] = new.relative_to(root).as_posix()


def resolve_ids(entries, refs):
    pages = {e["page_id"]: entry_id(e) for e in entries if e.get("page_id")}
    return {pages.get(ref, ref) for ref in refs}


def promote(root, ids):
    """Commit shared index first. On retry the private index still names all pending files."""
    if not ids:
        return
    root = root.resolve()
    shared = root / SHARED / LEDGER_NAME
    private = root / DEFAULT_WEB_DIR / LEDGER_NAME
    private.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(private):
        team, personal = rows(shared), rows(private)
        ids = resolve_ids(team + personal, ids)
        missing = ids - {e["record_id"] for e in team + personal if e["status"] == "ok"}
        if missing:
            raise ValueError("Отсутствуют записи " + ", ".join(sorted(missing)))
        selected, keep = [], []
        for e in personal:
            move = entry_id(e) in ids and e["status"] in ("ok", "page_saved")
            (selected if move else keep).append(e)
        if not selected:
            return
        transfer(root, selected, SHARED, False)
        transfer(root, selected, SHARED, True)
        known = {e.get("page_id") or e.get("record_id"): e for e in team}
        for e in selected:
            key = e.get("page_id") or e.get("record_id")
            if key not in known:
                team.append(e)
            elif e != known[key]:
                raise ValueError("Конфликт " + key)
        replace_if_changed(shared, pack(team))
        replace_if_changed(private, pack(keep))


def migrate(root, apply=False):
    root = root.resolve(strict=True)
    ws = root / "workspace"
    if not (root / "raw").is_dir() or not (ws / "config/lint.yaml").is_file():
        raise ValueError("Укажите корень базы")
    shared, private = root / SHARED / LEDGER_NAME, root / DEFAULT_WEB_DIR / LEDGER_NAME
    journal = ws / "verdicts/journal.jsonl"
    personal = ws / "verdicts_personal/journal.jsonl"
    for p in (shared, private, journal, personal):
        check_path(root, p)
    done = personal.parent / "split.complete"
    if done.exists():
        return {"status": "already split"}
    backup = personal.parent / "journal.original.jsonl"
    web_backup = private.parent / "ledger.original.jsonl"
    if (private.exists() and not web_backup.exists()) or (personal.exists() and not backup.exists()):
        raise ValueError("Личные журналы уже есть, сначала сверьте их с резервными копиями")
    originals = [(backup, journal), (web_backup, shared)]
    team, mine = review_split(backup if backup.exists() else journal)
    entries = rows(web_backup if web_backup.exists() else shared)
    ids = resolve_ids(entries, published(root))
    public, other = [], []
    for e in entries:
        keep = e["status"] in ("ok", "page_saved") and entry_id(e) in ids
        (public if keep else other).append(e)
    transfer(root, other, DEFAULT_WEB_DIR, False)
    summary = {"reviews": [len(team), len(mine)], "web": [len(public), len(other)],
               "records": [sum(e["status"] == "ok" for e in group) for group in (public, other)],
               "pages": [sum(e["status"] == "page_saved" for e in group) for group in (public, other)]}
    if apply:
        for copy, src in originals:
            if not copy.exists():
                atomic_replace(copy, src.read_bytes() if src.exists() else b"")
        transfer(root, other, DEFAULT_WEB_DIR, True)
        for path, group in ((personal, mine), (journal, team), (private, other), (shared, public)):
            replace_if_changed(path, pack(group))
        atomic_replace(done, pack([summary]))
    return summary
