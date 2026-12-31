"""Сверка полной версии страницы и связи с открытыми сравнениями."""
from . import catalog
from wikicore.base.errors import OpError
from .ledger import file_sha_or_none
from .markdown import PageFormatError, as_list, page_kind, parse_meta, parse_page, split_frontmatter


def unchecked(name, sha=None, reason=None):
    problems = ["сверка не выполнена: " + str(reason)] if reason else []
    return dict(page="wiki/" + name, page_sha256=sha, baseline_sha256=None,
                state="not_checked", status=None, superseded_by=None,
                problems=problems, success=False, decisions=[])


def page_receipt(ctx, name, sha, text, *, check_baseline=True):
    row = unchecked(name, sha)
    if name in ctx.rules.service_files:
        row["state"] = "not_applicable"
        return row
    try:
        if isinstance(text, bytes):
            text = text.decode("utf-8")
        fm, _ = split_frontmatter(text)
        if fm is None:
            raise PageFormatError("нет frontmatter")
        meta = parse_meta(fm)
        if not isinstance(meta.get("status"), str):
            raise PageFormatError("нет статуса страницы")
        row["status"] = meta["status"]
        replacement = meta.get("superseded_by")
        if replacement is not None and not isinstance(replacement, str):
            raise PageFormatError("superseded_by должен быть именем страницы")
        row["superseded_by"] = replacement
        if meta["status"] != "approved":
            row["state"] = "not_approved"
            return row
        if not check_baseline:
            return row
        prefix = "workspace/decisions/"
        row["decisions"] = [s for s in as_list(meta.get("sources"))
                            if isinstance(s, str) and s.startswith(prefix)]
        baseline = file_sha_or_none(ctx.vault.resolve_in(ctx.vault.approved_copies, name))
        row["baseline_sha256"] = baseline
        row["state"] = "missing_baseline" if baseline is None else (
            "match" if baseline == sha else "differs")
        if baseline != sha:
            row["problems"].append("нет эталона" if baseline is None else
                                   "страница отличается от эталона")
        for source in row["decisions"]:
            path = ctx.vault.resolve_in(ctx.vault.workspace / "decisions", source[len(prefix):])
            if not path.is_file():
                row["problems"].append("запись решения не найдена: " + source)
        if not row["decisions"]:
            row["problems"].append("в sources нет записи решения")
        row["success"] = row["state"] == "match" and not row["problems"]
    except (OSError, OpError, PageFormatError, UnicodeError) as exc:
        row["state"] = "not_checked"
        row["problems"].append("сверка не выполнена: " + str(exc))
    return row


def open_comparisons(ctx, res, built=None):
    references = {}
    names = built.parsed if built else catalog.list_wiki_files(ctx.wiki)
    for name in names:
        if page_kind(name) != "CMP":
            continue
        if built:
            page = built.parsed[name]
        else:
            try:
                page = parse_page(name, ctx.page_path(name).read_bytes().decode("utf-8"))
            except (OpError, OSError, PageFormatError, UnicodeError):
                page = None
        if page is None:
            res.warn(f"Не удалось прочитать сравнение wiki/{name}")
            continue
        if page.meta.get("status") == "draft":
            targets = {link.target for link in page.links}
            targets.update(str(ref).removeprefix("wiki/").removesuffix(".md")
                           for ref in as_list(page.meta.get("sources")))
            for target in targets:
                references.setdefault(target, []).append("wiki/" + name)
    return references
