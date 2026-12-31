"""Resolve conversion outputs from receipts, ingest provenance and portable copies."""
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
import json
import re
from urllib.parse import unquote

from .conversion import load_state
from .fsutil import sha256_bytes
from .ledger import ingest_states, parse_log
from .paths import Vault


current = ContextVar("removal", default=None)


@dataclass(frozen=True)
class Snapshot:
    paths: Callable[[str], set[str]]
    read: Callable[[str], bytes | None]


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


def recorded_pairs(root):
    pairs = {}
    for ing in ingest_states(parse_log(root / "wiki/log.md")).values():
        if ing.finished:
            for source in ing.sources:
                if source.get("pair_original"):
                    pairs.setdefault(source["pair_original"], set()).add(source["path"])
    return pairs


def members(root, original, entries, snapshot: Snapshot | None = None, pairs=None):
    """Return file names with expected digests. Never delete an entire book directory."""
    files = {original: None}
    pdf = original.lower().endswith(".pdf")
    if not pdf and not original.lower().endswith(".epub"):
        return files
    vault = Vault(root)
    prefix = original[:-5] + "/"
    state = load_state(root, original) or {}
    published = state.get("published_files", {})
    known = set(state.get("outputs", [])) | set(published)
    known.update((recorded_pairs(root) if pairs is None else pairs).get(original, ()))
    if pdf:
        candidates = {original + ".md"}
    else:
        folder = vault.resolve_vault_rel(prefix[:-1], [vault.raw])
        candidates = {p for p in set(entries) | known if p.startswith(prefix)}
        candidates.update(vault.rel(p) for p in folder.glob("*.md"))
        if snapshot:
            candidates.update(snapshot.paths(prefix))
    for rel in sorted(candidates):
        if not rel.endswith(".md") or (not pdf and "/" in rel[len(prefix):]):
            continue
        p = vault.resolve_vault_rel(rel, [vault.raw])
        data = p.read_bytes() if p.is_file() else None
        if data is None and snapshot:
            data = snapshot.read(rel)
        if rel not in known and not (pdf and rel in entries) and not portable_header(data or b"", original):
            continue
        files[rel] = published.get(rel) or entries.get(rel, {}).get("sha256") or (
            sha256_bytes(data) if data is not None else None)
        if not pdf and data:
            for ref in re.findall(r"""(?:\(|<|["'])(media/[^)"'<>\r\n]+)""", data.decode("utf8")):
                image = prefix + unquote(ref)
                if ".." not in image.split("/") and "\\" not in image:
                    files.setdefault(image, published.get(image))
    if not pdf:
        files.update({p: digest for p, digest in published.items() if p.startswith(prefix)})
    for rel in files:
        vault.resolve_vault_rel(rel, [vault.raw])
    return files


def missing(root, entries, deleted=(), snapshot: Snapshot | None = None):
    absent = {rel for rel in entries if rel.startswith("raw/") and not (root / rel).exists()}
    candidates = set(deleted)
    # A nested Markdown file alone does not imply a missing EPUB. Avoid scanning
    # every directory (and running ls-tree for it) on every queue operation.
    vault = Vault(root)
    for rel in entries:
        if rel.lower().endswith(".pdf.md"):
            candidates.add(rel[:-3])
        if rel.startswith("raw/") and rel.count("/") > 1 and rel.endswith(".md"):
            book = rel.rsplit("/", 1)[0] + ".epub"
            if book not in candidates and not (root / book).is_file():
                p = vault.resolve_vault_rel(rel, [vault.raw])
                if p.is_file():
                    with p.open("rb") as stream:
                        if portable_header(stream.read(16384), book):
                            candidates.add(book)
                elif load_state(root, book):
                    candidates.add(book)
    pairs = None
    for rel in candidates:
        if (rel.startswith("raw/") and rel.lower().endswith((".pdf", ".epub"))
                and not (root / rel).exists()):
            if pairs is None:
                pairs = recorded_pairs(root)
            if set(members(root, rel, entries, snapshot, pairs)) & entries.keys():
                absent.add(rel)
    return sorted(absent)
