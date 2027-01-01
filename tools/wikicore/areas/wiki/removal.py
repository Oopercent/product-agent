"""Resolve conversion outputs from receipts, ingest provenance and portable copies."""
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
import re
from urllib.parse import unquote

from wikicore.areas.conversion.conversion import load_state, portable_header
from wikicore.base.fsutil import sha256_bytes, sha256_file
from wikicore.formats.ledger import file_sha_or_none, ingest_states, parse_log, parse_sources
from wikicore.base.paths import Vault
from wikicore.base.errors import OpError
from wikicore.formats import catalog
from wikicore.formats.markdown import as_list

from .pagewrite import load_for_write, validate_new
from .project_base import write_page
from .wikicatalog import existing_stems, rebuild_catalog
from .wikilog import append_records, write_sources


current = ContextVar("removal", default=None)


@dataclass(frozen=True)
class Snapshot:
    paths: Callable[[str], set[str]]
    read: Callable[[str], bytes | None]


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


def source_remove(res, ctx, path, changes=None, owner_statement=None, choices=None):
    """Preflight every affected page before making any change."""
    p = ctx.vault.resolve_vault_rel(path, [ctx.vault.raw])
    path = ctx.vault.rel(p)
    with ctx.wiki_lock():
        if p.exists():
            raise OpError("invalid_argument", "Документ ещё существует", path)
        st = ctx.log_state()
        entries, errors = parse_sources(ctx.sources_path)
        files, authors = current.get() or (members(ctx.vault.root, path, entries), {})
        removed = set(files)
        registered = removed.intersection(entries)
        if errors or not registered:
            raise OpError("operation_incomplete", "Проверьте регистрацию в SOURCES.md", path)
        if any(not i.finished and not i.cancelled and any(s["path"] in removed for s in i.sources)
               for i in ingest_states(st).values()):
            raise OpError("operation_incomplete", "Сначала завершите ingest")
        build = catalog.build(ctx.wiki, ctx.rules)
        deleted, required, protected = set(), {}, []
        for name, page in build.parsed.items():
            if not page:
                raise OpError("invalid_content", "Не удалось разобрать страницу", name)
        # A summary can itself be the sole basis of another page.
        while True:
            targets = {n[:-3] for n in deleted}
            cascade = set()
            for name, page in build.parsed.items():
                refs = {s.removeprefix("wiki/").removesuffix(".md") if s.startswith("wiki/") else
                        s.removesuffix(".md") if not s.startswith("raw/") else s
                        for s in as_list(page.meta.get("sources"))}
                if refs and refs <= targets | removed and page.meta.get("status") != "approved":
                    cascade.add(name)
            if cascade <= deleted:
                break
            deleted.update(cascade)
        for name, page in build.parsed.items():
            if name in deleted:
                continue
            places = [i for i, line in enumerate(build.texts[name].splitlines(), 1)
                      if any(t in line for t in targets | removed)]
            if page.meta.get("status") == "approved":
                if places:
                    protected.append(name)
            elif places or removed.intersection(as_list(page.meta.get("sources"))):
                required[name] = dict(page=name, lines=places, expected_sha256=build.page_sha[name])
        res.data.update(deleted_pages=sorted(deleted), required=list(required.values()),
                        protected=protected, preview=True, files=sorted(files), authors=authors)
        if changes == []:
            return
        if authors and (not isinstance(owner_statement, str) or not owner_statement.strip()):
            raise OpError("confirmation_required", "Подтвердите удаление чужой версии в owner_statement", authors)
        if required and changes is None:
            return
        updates = {ctx.page_name(c["page"]): c for c in changes or []}
        if set(updates) != set(required) or len(updates) != len(changes or []):
            raise OpError("operation_incomplete", "Исправьте все перечисленные страницы и ссылки")
        for name, item in updates.items():
            load_for_write(ctx, name, item["expected_sha256"])
            text = item["content"]
            page = validate_new(ctx, name, text, existing_stems(ctx) - targets)
            if removed.intersection(as_list(page.meta.get("sources"))) or any(t in text for t in targets | removed):
                raise OpError("invalid_content", "Осталась ссылка на удаляемое знание", name)
        for name in deleted | set(updates):
            if file_sha_or_none(ctx.page_path(name)) != build.page_sha[name]:
                raise OpError("version_conflict", "Страница изменилась", name)
        pending = {}
        for rel, expected in files.items():
            target = ctx.vault.resolve_vault_rel(rel, [ctx.vault.raw])
            if target.exists():
                digest = sha256_file(target)
                if rel == path or (expected and digest != expected):
                    raise OpError("version_conflict", "Файл изменён, удаление остановлено", rel)
                pending[target] = digest
        record = dict(type="source_remove", original=path, files=sorted(files),
                      max_number=catalog.max_number(ctx.wiki), deleted=sorted(deleted),
                      updated=sorted(updates), owner_statement=owner_statement)
        hashes = {rel: entries[rel]["sha256"] for rel in sorted(registered)}
        primary = path if path in hashes else min(hashes)
        record.update(path=primary, source_sha256=hashes[primary], removed_sources=hashes)
        append_records(ctx.log_path, st, [record], heading="Удаление знаний", atomic=True)
        res.done("запись удаления")
        for name, item in updates.items():
            write_page(ctx, res, st, name, build.page_sha[name], item["content"].encode(),
                       dict(source_remove=path))
        for name in sorted(deleted):
            ctx.page_path(name).unlink()
        for target, digest in pending.items():
            if file_sha_or_none(target) != digest:
                raise OpError("version_conflict", "Файл изменён во время удаления", ctx.vault.rel(target))
            target.unlink()
        for rel in registered:
            del entries[rel]
        write_sources(ctx.sources_path, entries)
        rebuild_catalog(ctx, st, res, "удаление знаний")
        res.data["preview"] = False
        res.done("обновление страниц и каталога")
