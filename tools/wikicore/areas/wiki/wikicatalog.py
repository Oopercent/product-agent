"""Сборка и публикация каталога wiki, список имён страниц."""
from __future__ import annotations

from wikicore.base.errors import OpError
from wikicore.base.fsutil import sha256_bytes
from wikicore.formats import catalog
from wikicore.formats.ledger import file_sha_or_none

from . import c4publish, plantuml
from .project_base import Ctx, reconcile_dangling
from .wikilog import append_records


def publish_catalog(ctx, st, b, reason):
    def record(changed, token):
        append_records(ctx.log_path, st, [{"type": "catalog", "reason": reason,
                                          "graph_sha256": sha256_bytes(b.graph_bytes),
                                          "index_sha256": sha256_bytes(b.index_bytes), "changed": changed,
                                          "publication": token}], atomic=True)
    return c4publish.publish(ctx.wiki, b, record)


def rebuild_catalog(ctx: Ctx, st, res, reason: str, *, ingest=False) -> dict:
    c4publish.recover(ctx.wiki)
    try:
        b = catalog.build(ctx.wiki, ctx.rules)
        b.diagnostics.extend(plantuml.validate(b.diagram_jobs, ctx.rules, b.diagnostics))
    except OpError:
        raise
    except Exception as exc:
        raise OpError("operation_incomplete", "не удалось подготовить поколение каталога",
                      {"available_generation": file_sha_or_none(ctx.wiki / "graph.json"),
                       "reason": str(exc)}) from exc
    invalid = [d for d in b.diagnostics if d.get("check") in ("c4", "plantuml")
               and d.get("severity") == "error"]
    g_sha, i_sha = sha256_bytes(b.graph_bytes), sha256_bytes(b.index_bytes)

    if invalid and not ingest:
        raise OpError("operation_incomplete", "ошибки модели или схем; сохранено прежнее поколение",
                      {"diagnostics": invalid, "available_generation": file_sha_or_none(ctx.wiki / "graph.json")})
    staged = ingest and bool(b.diagram_jobs or invalid or c4publish.stored(ctx.wiki).get("views"))
    changed = [] if staged else publish_catalog(ctx, st, b, reason)
    return {"graph_sha256": g_sha, "index_sha256": i_sha, "changed": changed,
            "pages": len(b.graph["pages"]), "diagnostics": b.diagnostics, "build": b,
            "staged": staged, "valid": not invalid}


def wiki_catalog_rebuild(res, ctx: Ctx):
    res.plan("сборка graph.json и index.md")
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        out = rebuild_catalog(ctx, st, res, reason="manual")
    out.pop("build")
    res.done("сборка graph.json и index.md")
    res.data.update(out)


def existing_stems(ctx: Ctx) -> set[str]:
    return {n[:-3] for n in catalog.list_wiki_files(ctx.wiki)
            if n.endswith(".md") and n not in ctx.rules.service_files}
