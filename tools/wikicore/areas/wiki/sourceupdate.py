"""Обновление регистрации: явные связи, страницы и восстановление SOURCES.

Все функции записи вызываются при удерживаемой wiki-lock. Подтверждение владельца
фиксируется, но не удостоверяется независимо сервером.
"""
from __future__ import annotations

from pathlib import PurePosixPath

from wikicore.formats import catalog
from wikicore.base.errors import OpError
from wikicore.base.fsutil import sha256_bytes
from .wikilog import append_records, write_sources
from wikicore.formats.ledger import (approved_source_moves, file_sha_or_none, ingest_states,
                     parse_sources, render_sources,
                     source_identity)
from wikicore.formats.markdown import as_list, page_kind


def move_candidates(entries, path, root):
    """Только предложения по имени; прежние байты обычно уже недоступны."""
    name = PurePosixPath(path).name.casefold()
    return [{**e, "match": "filename"} for p, e in sorted(entries.items())
            if p != path and PurePosixPath(p).name.casefold() == name
            and not (root / p).exists()]


def registered_links(ctx, checked, entries, states, links, owner_statement):
    by_path = {s["path"]: s for s in checked}
    explicit = {}
    if links is not None:
        if not isinstance(links, list):
            raise OpError("invalid_argument", "source_links: ожидался список")
        for link in links:
            if not isinstance(link, dict) or set(link) != {
                    "previous_path", "previous_sha256", "path"} or not all(
                        isinstance(v, str) for v in link.values()):
                raise OpError("invalid_argument", "source_links: ровно previous_path, "
                              "previous_sha256, path")
            old_p = ctx.vault.resolve_vault_rel(link["previous_path"],
                                               [ctx.vault.raw, ctx.vault.decisions])
            old = ctx.vault.rel(old_p)
            sha = link["previous_sha256"]
            if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                raise OpError("invalid_argument", "previous_sha256: ожидался SHA-256")
            _, new = _new_path(ctx, link["path"])
            if new not in by_path or new in explicit or any(
                    x["previous_path"] == old for x in explicit.values()):
                raise OpError("invalid_argument", "повторная или посторонняя связь", link)
            prior = entries.get(old)
            if not prior or prior["sha256"] != link["previous_sha256"]:
                raise OpError("version_conflict", "прежняя регистрация или SHA изменились", link)
            if old != new and (old_p.exists() or new in entries or old in by_path):
                raise OpError("version_conflict", "перенос конфликтует с существующим путём", link)
            explicit[new] = {"previous_path": old, "previous_sha256": prior["sha256"], "path": new}
    moved = [l for l in explicit.values() if l["previous_path"] != l["path"]]
    if moved and (not isinstance(owner_statement, str) or not owner_statement.strip()):
        raise OpError("confirmation_required", "пару переноса с правкой должен подтвердить "
                      "владелец; передайте source_links_owner_statement", moved)
    if owner_statement is not None and (not isinstance(owner_statement, str) or
                                       not owner_statement.strip() or len(owner_statement) > 2000):
        raise OpError("invalid_argument", "source_links_owner_statement: 1–2000 символов")
    if owner_statement is not None and not moved:
        raise OpError("invalid_argument", "подтверждение передано без связи переноса")
    result = []
    for source in checked:
        path = source["path"]
        link = explicit.get(path)
        if link is None and path in entries:
            prior = entries[path]
            link = {"previous_path": path, "previous_sha256": prior["sha256"], "path": path}
        if link is None:
            candidates = move_candidates(entries, path, ctx.vault.root)
            missing = [p for p in entries if not (ctx.vault.root / p).exists()]
            if candidates or links is not None:
                raise OpError("confirmation_required", "возможен перенос изменённого источника; "
                              "уточните пару у владельца и передайте source_links", {
                                  "path": path, "candidates": candidates,
                                  "unmatched_registered_paths": missing,
                                  "content_similarity": "unavailable: прежние байты не сохранены"})
            continue
        prior = entries[link["previous_path"]]
        if link["previous_path"] != path and prior["sha256"] == source["sha256"]:
            raise OpError("invalid_argument", "чистый перенос: используйте source_relink", link)
        source["previous_registration"] = dict(prior)
        old_ing = states.get(prior["ingest_id"])
        old_source = next((s for s in old_ing.sources if s["path"] == prior["path"]), None) \
            if old_ing else None
        if old_ing and old_source is None:
            matches = [s for s in old_ing.sources if s["sha256"] == prior["sha256"]]
            old_source = matches[0] if len(matches) == 1 else None
        source["identity"] = source_identity(old_ing, old_source) if old_source else \
            f"registered:{prior['ingest_id']}:{prior['path']}"
        result.append(link)
    return sorted(result, key=lambda l: l["path"])


def _new_path(ctx, path):
    p = ctx.vault.resolve_vault_rel(path, [ctx.vault.raw, ctx.vault.decisions], must_exist=True)
    return p, ctx.vault.rel(p)


def related_pages(ctx, sources, built=None, *, states=None):
    old_paths = {s["previous_registration"]["path"] for s in sources
                 if "previous_registration" in s}
    pair_paths = {path for s in sources if "pair_original" in s
                  for path in (s["pair_original"], s["path"], *s.get("removed_outputs", []))}
    if not old_paths and not pair_paths:
        return []
    b = built or catalog.build(ctx.wiki, ctx.rules)
    if any(page is None for page in b.parsed.values()):
        raise OpError("operation_incomplete", "не удалось разобрать все страницы для связи источника")
    out = []
    if states is None:
        states = ingest_states(ctx.log_state())
    moves = approved_source_moves(ctx.vault.root, states)
    for name, page in sorted(b.parsed.items()):
        paths = [str(s) for s in as_list(page.meta.get("sources"))]
        if old_paths.intersection(paths) or (page.meta.get("status") == "approved" and
                                            (pair_paths.intersection(paths) or
                                             any(moves.get(s) in old_paths for s in paths))):
            out.append({"page": f"wiki/{name}", "kind": page_kind(name),
                        "recorded_sha256": b.page_sha[name], "status": page.meta.get("status"),
                        "source_paths": paths})
    return out


def cited_sums(built, related):
    """Дополняем снимок SUM, которые сами не связаны с обновляемым файлом."""
    from .lintcheck import find_citations
    known = {p["page"] for p in related}
    result = {}
    for item in related:
        name = item["page"].removeprefix("wiki/")
        page = built.parsed.get(name)
        if not page or item["kind"] == "SUM":
            continue
        for c in find_citations(name, built.texts[name], page.body_start):
            summary = built.parsed.get(c.sum_page + ".md")
            if summary and f"wiki/{c.sum_page}.md" not in known:
                result[c.sum_page] = [str(s) for s in as_list(summary.meta.get("sources"))]
    return result


def approved_reviews(ctx, ing, built, names):
    from .lintcheck import ReviewSources, SourceTexts, excerpt_status, find_citations

    review = ReviewSources(ing, parse_sources(ctx.sources_path)[0])
    texts = SourceTexts(ctx.vault.root)
    reviews = {}
    for path in sorted(names):
        name = path.removeprefix("wiki/")
        page = built.parsed.get(name)
        if not page or page.meta.get("status") != "approved":
            continue
        citations = []
        sources = {str(s) for s in as_list(page.meta.get("sources"))}
        removed = review.removed.intersection(sources)
        for c in find_citations(name, built.texts[name], page.body_start):
            summary_name = c.sum_page + ".md"
            summary = built.parsed.get(summary_name)
            targets = review.targets(c.sum_page, summary)
            status, reasons = excerpt_status(targets, c.excerpt, texts, review.pinned,
                                              entries=review.entries)
            if removed and (removed.intersection(review.original.get(c.sum_page, []))
                            or len(sources) == 1):
                status, reasons = "unverifiable", ["В новой паре нет главы: " + ", ".join(sorted(removed))]
            item = {"sum_page": c.sum_page, "line": c.line, "place": c.place,
                    "excerpt": c.excerpt, "sources": targets, "status": status}
            if status == "unverifiable":
                item["reason"] = "; ".join(reasons)
            citations.append(item)
        reviews[path] = {"page": path, "current_sha256": built.page_sha[name],
                         "citations": citations,
                         "missing_citations": [c for c in citations if c["status"] != "found"]}
        if removed:
            reviews[path]["removed_sources"] = sorted(removed)
    return reviews


def previous_pages(ctx, ing, built=None):
    prior = ing.begin["related_pages"]
    built = built or catalog.build(ctx.wiki, ctx.rules)
    reviews = approved_reviews(ctx, ing, built, {p["page"] for p in prior})
    ordinary = [{**p, "current_sha256": built.page_sha.get(p["page"].removeprefix("wiki/"))}
                for p in prior if p["page"] not in reviews]
    return ordinary, list(reviews.values())


def check_pages(ctx, ing):
    """Обычные страницы требуют записи, утверждённые — сверки или правки."""
    expected = {p["page"] for p in ing.begin.get("related_pages", [])}
    if not expected and not any("previous_registration" in s or "pair_original" in s for s in ing.sources):
        return
    b = catalog.build(ctx.wiki, ctx.rules)
    current = related_pages(ctx, ing.sources, b)
    expected.update(p["page"] for p in current)
    reviews = approved_reviews(ctx, ing, b, expected)
    moved = {s["previous_registration"]["path"] for s in ing.sources
             if s.get("previous_registration", {}).get("path") not in (None, s["path"])}
    pending = []
    for page in sorted(expected):
        name = page.removeprefix("wiki/")
        parsed = b.parsed.get(name)
        receipt = ing.pages.get(name)
        if page in reviews:
            amended = (receipt and receipt.get("status") == "amended" and
                       receipt.get("sha256_after") == b.page_sha[name] and
                       receipt.get("ingest_id") == ing.ingest_id)
            if reviews[page].get("removed_sources") or (not amended and reviews[page]["missing_citations"]):
                pending.append(reviews[page])
            continue
        if not parsed or not receipt or receipt.get("sha256_after") != b.page_sha.get(name) or \
                moved.intersection(str(s) for s in as_list(parsed.meta.get("sources"))):
            pending.append(page)
    if pending:
        raise OpError("operation_incomplete", "связанные страницы нужно просмотреть/обновить "
                      "в текущем ingest", pending)


def check_registry(ctx, ing, st):
    entries, problems = parse_sources(ctx.sources_path)
    if problems:
        raise OpError("operation_incomplete", "SOURCES.md не разбирается", problems[:20])
    intent = next((r for r in reversed(st.records) if r.get("type") == "sources_commit" and
                   r.get("ingest_id") == ing.ingest_id), None)
    actual = file_sha_or_none(ctx.sources_path)
    if intent and actual == intent["target_sha256"]:
        return entries, intent, True
    if intent and actual != intent["before_sha256"]:
        raise OpError("version_conflict", "SOURCES изменён после намерения регистрации; "
                      "нужен разбор состояния", {"ingest_id": ing.ingest_id})
    for source in ing.sources:
        prior = source.get("previous_registration")
        if prior:
            if entries.get(prior["path"]) != prior:
                raise OpError("version_conflict", "прежняя регистрация изменилась", prior["path"])
            if source["path"] != prior["path"]:
                if entries.get(source["path"]) or (ctx.vault.root / prior["path"]).exists():
                    raise OpError("version_conflict", "конфликт старого/нового пути", source["path"])
        elif source["path"] in entries:
            raise OpError("version_conflict", "путь зарегистрирован после начала ingest", source["path"])
    return entries, intent, False


def commit_registry(ctx, ing, st):
    entries, intent, applied = check_registry(ctx, ing, st)
    if applied:
        return intent["target_sha256"]
    for source in ing.sources:
        prior = source.get("previous_registration")
        if prior:
            entries.pop(prior["path"])
    for source in ing.sources:
        entries[source["path"]] = {"path": source["path"], "sha256": source["sha256"],
                                   "ingest_id": ing.ingest_id}
    target = sha256_bytes(render_sources(entries))
    if intent and target != intent["target_sha256"]:
        raise OpError("version_conflict", "намерение регистрации не совпало с результатом")
    if intent is None:
        append_records(ctx.log_path, st, [{"type": "sources_commit", "ingest_id": ing.ingest_id,
            "before_sha256": file_sha_or_none(ctx.sources_path), "target_sha256": target,
            "previous_registrations": [s["previous_registration"] for s in ing.sources
                                       if "previous_registration" in s],
            "sources": [{"path": s["path"], "sha256": s["sha256"]} for s in ing.sources]}])
    result = write_sources(ctx.sources_path, entries)
    if file_sha_or_none(ctx.sources_path) != target or result != target:
        raise OpError("operation_incomplete", "SOURCES.md не совпал с намерением")
    return target
