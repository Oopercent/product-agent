"""Состояние конвертации PDF/EPUB отдельно от регистрации источников ingest."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_replace, canonical_json, sha256_bytes, sha256_file

REVISION = 1
# Worker-скрипты конвертации лежат в mcp_project и импортируют wikicore из tools.
WORKERS_DIR = Path(__file__).resolve().parent
TOOLS_DIR = WORKERS_DIR.parents[2]
MODES = ("auto", "all", "off")


def worker_env() -> dict:
    """Окружение worker: текущее плюс tools в PYTHONPATH."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(TOOLS_DIR), env.get("PYTHONPATH")) if p)
    return env


def state_dir(root, relative_path):
    identity = sha256_bytes(relative_path.encode("utf-8"))
    return Path(root) / "workspace" / "conversion" / identity


def load_state(root, relative_path):
    directory = state_dir(root, relative_path)
    path = directory / "state.json"
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("revision") != REVISION or state.get("original_path") != relative_path:
            raise ValueError("неподдерживаемая версия состояния")
        return state
    except (ValueError, OSError) as exc:
        raise OpError("operation_incomplete", "состояние конвертации повреждено", relative_path) from exc


def save_state(root, relative_path, state):
    return atomic_replace(state_dir(root, relative_path) / "state.json",
                          canonical_json(state).encode("utf-8"))


def attach_pair_sources(root, sources):
    """Фиксируем связь с публикацией в журнале ingest, не доверяя заголовку md."""
    from wikicore.base.paths import Vault
    vault = Vault(root)
    cache = {}
    recorded = set()
    for source in sources:
        path = source['path']
        if not path.startswith('raw/') or not path.lower().endswith('.md'):
            continue
        p = Path(path)
        candidates = []
        if path.lower().endswith('.pdf.md'):
            candidates.append(path[:-3])
        if p.parent != Path('raw'):
            candidates.append(p.parent.as_posix() + '.epub')
        if not candidates:
            continue
        with (Path(root) / path).open('rb') as stream:
            stream.readline(4096)
            line = stream.readline(4096)
        if line.startswith(b'original_file: '):
            try:
                original = json.loads(line[len(b'original_file: '):])
                if isinstance(original, str) and any(original.lower() == c.lower() for c in candidates):
                    candidates.insert(0, original)
            except (ValueError, RecursionError):
                pass
        for original in candidates:
            if original not in cache:
                state = load_state(root, original) or {}
                if not state:
                    file = vault.resolve_vault_rel(original, [vault.raw])
                    if file.is_file():
                        state = {"portable_hash": sha256_file(file)}
                cache[original] = state
            state = cache[original]
            if state.get("portable_hash"):
                with (Path(root) / path).open("rb") as stream:
                    header = stream.read(16384)
                if portable_header(header, original, state["portable_hash"]):
                    source["pair_original"] = original
                    break
            if state.get('status') == 'completed' and path in state['outputs']:
                source['pair_original'] = original
                if original not in recorded and state.get('removed_outputs'):
                    source['removed_outputs'] = state['removed_outputs']
                    recorded.add(original)
                break


def portable_outputs(root, relative_path, digest):
    """Recognize only adjacent published files. Never follow original_file from Markdown."""
    from wikicore.base.paths import Vault, filename_key, mac_metadata
    vault = Vault(root)
    try:
        source = vault.resolve_vault_rel(relative_path, [vault.raw], must_exist=True)
        if source.suffix.lower() == ".pdf":
            candidates = [Path(str(source) + ".md")]
        else:
            book = vault.resolve_vault_rel(Path(relative_path).with_suffix("").as_posix(),
                                           [vault.raw], must_exist=True)
            index = book / (source.stem + ".md")
            chapters = sorted(p for p in book.glob("*.md")
                              if filename_key(p.name) != filename_key(index.name) and not mac_metadata(p.name))
            if not chapters:
                return []
            candidates = [index, *chapters]
        outputs = []
        for candidate in candidates:
            rel = vault.rel(candidate)
            path = vault.resolve_vault_rel(rel, [vault.raw], must_exist=True)
            if not path.is_file():
                return []
            with path.open("rb") as stream:
                lines = stream.read(16384).splitlines()
            if not lines or lines[0] != b"---" or b"---" not in lines[1:]:
                return []
            header = lines[1:lines.index(b"---", 1)]
            hashes = [line for line in header if line.startswith(b"original_sha256:")]
            if hashes != [b"original_sha256: " + digest.encode("ascii")]:
                return []
            outputs.append(rel)
        return outputs
    except (OSError, OpError):
        return []


def pair_status(root, relative_path, original_sha):
    """Только чтение; хеши md не используют для решения о перегенерации."""
    state = load_state(root, relative_path)
    if state is None:
        outputs = portable_outputs(root, relative_path, original_sha)
        if outputs:
            return {"conversion_status": "ready", "converted_sources": outputs}
        return {"conversion_status": "required", "reason": "нет учтённой пары"}
    if state["original_sha256"] != original_sha:
        return {"conversion_status": "required", "reason": "оригинал изменился"}
    if state["status"] == "unreadable":
        return {"conversion_status": "unreadable", "reason": state.get("reason")}
    if state["status"] != "completed":
        return {"conversion_status": "pending", "reason": "конвертация не завершена"}
    outputs = state.get("outputs", [])
    from wikicore.base.paths import Vault
    vault = Vault(root)
    if not outputs or any(not vault.resolve_vault_rel(p, [vault.raw]).is_file() for p in outputs):
        return {"conversion_status": "required", "reason": "файл пары отсутствует"}
    return {"conversion_status": "ready", "converted_sources": outputs}


def portable_header(data, original, digest=None):
    lines = data[:16384].splitlines()
    if not lines or lines[0] != b"---" or b"---" not in lines[1:]:
        return False
    header = lines[1:lines.index(b"---", 1)]
    try:
        return (any(line.startswith(b"original_file: ") and json.loads(line[15:]) == original
                    for line in header) and
                any(re.fullmatch(rb"original_sha256: [0-9a-f]{64}", line)
                    and (not digest or line.endswith(digest.encode())) for line in header))
    except ValueError:
        return False


def provenance_header(relative_path, original_sha):
    # JSON безопасно представляет имя с кавычками, переводами строк и двоеточиями.
    return ("---\noriginal_file: " + json.dumps(relative_path, ensure_ascii=False)
            + "\noriginal_sha256: " + original_sha + "\n---\n\n")


def commit_unit(root, relative_path, state, unit_id, text):
    """Сначала содержимое пачки, затем квитанция. После сбоя готовые байты восстанавливаемы."""
    directory = state_dir(root, relative_path) / state["original_sha256"] / "units"
    name = f"{unit_id:06d}.md"
    digest = atomic_replace(directory / name, text.encode("utf-8"))
    state["units"][str(unit_id)] = {"file": name, "sha256": digest}
    save_state(root, relative_path, state)


def read_units(root, relative_path, state):
    directory = state_dir(root, relative_path) / state["original_sha256"] / "units"
    output = []
    for key in sorted(state["units"], key=int):
        receipt = state["units"][key]
        path = directory / receipt["file"]
        if sha256_file(path) != receipt["sha256"]:
            raise OpError("version_conflict", "сохранённая пачка изменена", key)
        output.append(path.read_text(encoding="utf-8"))
    return output
