"""Создание и правка страниц wiki.

Запись под блокировкой wiki проходит через project_base.write_page в три шага
от намерения до записи страницы и фиксации итога. Долгий вызов checker выполняется
без блокировки."""
from __future__ import annotations

import re
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import canonical_json, sha256_bytes
from wikicore.formats import catalog
from wikicore.formats.lines import (
    MAX_NEW_TEXT_BYTES, apply_replacements, check_new_text, decode_utf8,
)
from wikicore.formats.lintrules import form_problems
from wikicore.formats.markdown import PageFormatError, SLUG_RE, as_list, parse_page

from . import plantuml
from .ingest import find_ingest
from .project_base import Ctx, OK_VERDICTS, reconcile_dangling, sha_arg, write_page
from .wikicatalog import existing_stems, rebuild_catalog
from .wikilog import append_records

MAX_BATCH_PAGES = 100


def _check_context(st, context) -> dict:
    if not isinstance(context, dict) or len(context) != 1 or \
            next(iter(context)) not in ("ingest_id", "review_correction"):
        raise OpError("invalid_argument",
                      "context: ровно одно из {ingest_id} или {review_correction}")
    if "ingest_id" in context:
        ing = find_ingest(st, context["ingest_id"])
        if ing.cancelled:
            raise OpError("invalid_argument", "ingest отменён; используйте ingest_begin с continues")
        if ing.finished:
            raise OpError("invalid_argument", "ingest уже завершён; для новой правки нужен новый "
                          "ingest или review_correction", ing.ingest_id)
        return {"ingest_id": ing.ingest_id}
    rc = context["review_correction"]
    if not isinstance(rc, dict) or set(rc) != {"basis", "change"} or \
            not isinstance(rc["basis"], str) or not rc["basis"].strip() or \
            not isinstance(rc["change"], dict):
        raise OpError("invalid_argument", "review_correction: basis — замечание review_id#finding_id "
                      "или подтверждение владельца; change — {page, expected_sha256, "
                      "replacements} либо {page, expected_sha256, content}")
    ch = rc["change"]
    if set(ch) not in ({"page", "expected_sha256", "replacements"},
                       {"page", "expected_sha256", "content"}):
        raise OpError("invalid_argument", "change: page, expected_sha256 и ровно одно из "
                      "replacements/content")
    sha_arg(ch["expected_sha256"], "review_correction.change.expected_sha256")
    if len(rc["basis"]) > 2000 or len(canonical_json(ch).encode("utf-8")) > 2 * MAX_NEW_TEXT_BYTES:
        raise OpError("limit_exceeded", "review_correction: превышен размер basis/change")
    return {"review_correction": {"basis": rc["basis"], "change": dict(ch)}}


def _check_correction(ctx: Ctx, rc: dict, name: str, data: bytes, new_text: str):
    ch = rc["change"]
    before_sha = sha256_bytes(data)
    if ctx.page_name(ch["page"]) != name or ch["expected_sha256"] != before_sha:
        raise OpError("version_conflict", "подтверждённая правка относится к другой странице/версии")
    old_text = decode_utf8(data, f"wiki/{name}")
    if "replacements" in ch:
        allowed, _ = apply_replacements(old_text, ch["replacements"])
    else:
        allowed = ch["content"]
        if not isinstance(allowed, str):
            raise OpError("invalid_argument", "change.content: ожидалась строка")
        check_new_text(allowed, "change.content")
    if new_text != allowed:
        raise OpError("invalid_argument", "фактическое изменение шире или отличается от "
                      "review_correction.change; запись не выполнена")
    old_page = parse_page(name, old_text)
    new_page = parse_page(name, new_text)
    if old_page.meta.get("sources") != new_page.meta.get("sources"):
        raise OpError("invalid_argument", "review_correction не меняет источники; новое знание "
                      "проводится через ingest")
    refs = re.findall(r"\b(RV-(?:\d{8}-\d{3,}|\d{6}-\d{3,}(?:-[a-z0-9]{4})?))#([A-Za-z][A-Za-z0-9_-]*)\b", rc["basis"])
    if "RV-" in rc["basis"] and not refs:
        raise OpError("invalid_argument", "basis: некорректная ссылка review_id#finding_id")
    if refs:
        js = ctx.journal()
        if not js.ok:
            raise OpError("operation_incomplete", "журнал замечаний повреждён", js.problems)
        for rid, fid in refs:
            finding = next((r for r in js.records if r.get("type") == "finding" and
                            r.get("review_id") == rid and r.get("finding_id") == fid), None)
            if finding is None:
                raise OpError("not_found", "сохранённое замечание не найдено", f"{rid}#{fid}")
    rc["before_sha256"] = before_sha
    rc["change_sha256"] = sha256_bytes(canonical_json(ch).encode("utf-8"))


def validate_new(ctx: Ctx, name: str, text: str, existing: set[str]):
    check_new_text(text, "content")
    if len(text.encode("utf-8")) > MAX_NEW_TEXT_BYTES:
        raise OpError("limit_exceeded", "страница больше 1 МиБ")
    plantuml.preflight(ctx, text)
    probs, page = form_problems(name, text, ctx.rules, existing=existing)
    if page is not None and page.meta.get("status") == "approved":
        raise OpError("protected_object", "статус approved ставится только процедурой "
                      "wiki_page_approve", name)
    if probs:
        raise OpError("invalid_argument", "страница не прошла проверку формы",
                      {"page": name, "problems": probs})
    return page


def _after_correction(ctx: Ctx, st, res, receipt: dict, ctxrec: dict):
    rc = ctxrec["review_correction"]
    append_records(ctx.log_path, st, [{"type": "review_correction", "page": receipt["page"],
                                       "sha256_before": rc["before_sha256"],
                                       "sha256_after": receipt["sha256"], "basis": rc["basis"],
                                       "change_sha256": rc["change_sha256"]}],
                   heading=f"исправление {receipt['page']}")
    res.done("запись в log")
    rebuild_catalog(ctx, st, res, reason="review_correction")
    res.done("каталог, graph, index")


def _correction_lint(ctx: Ctx, res):
    """Скриптовый lint после review_correction: только скрипты, модель не вызывается."""
    try:
        body = ctx.need_checker().call("/wiki_lint_run", {"scope": "all"})
    except OpError as e:
        res.data["script_lint"] = {"status": "unknown" if e.code == "outcome_unknown" else
                                  "not_performed", "error": e.as_dict()}
        raise OpError("operation_incomplete", "страница сохранена, но скриптовый lint не "
                      "завершён; повторно применять старую правку нельзя", e.as_dict()) from None
    d = body.get("data") or {}
    if body.get("outcome") != "completed" or d.get("verdict") not in (*OK_VERDICTS, "failed"):
        res.data["script_lint"] = {"status": "incomplete", "checker_outcome": body.get("outcome"),
                                  "error": body.get("error")}
        raise OpError("operation_incomplete", "страница сохранена, но checker не завершил lint",
                      res.data["script_lint"])
    res.data["script_lint"] = {"status": "completed", "verdict": d["verdict"],
                               "review_id": d.get("review_id"),
                               "findings_count": d.get("findings_count")}
    res.done("скриптовый lint")
    if d["verdict"] == "failed":
        raise OpError("operation_incomplete", "страница сохранена; скриптовый lint провален",
                      res.data["script_lint"])


def wiki_page_create(res, ctx: Ctx, ingest_id, kind, slug, content):
    kinds = set(ctx.rules.kind_statuses) | {"overview"}
    if kind not in kinds:
        raise OpError("invalid_argument", f"kind: одно из {sorted(kinds)}")
    if kind != "overview" and (not isinstance(slug, str) or not SLUG_RE.match(slug)
                               or len(slug) > 80):
        raise OpError("invalid_argument", "slug: строчные латинские буквы, цифры и дефисы")
    if not isinstance(content, str):
        raise OpError("invalid_argument", "content: ожидалась строка")
    res.plan("проверка формы", "запись страницы")
    plantuml.preflight(ctx, content)
    with ctx.wiki_lock():
        plantuml.preflight(ctx, content)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        cx = _check_context(st, {"ingest_id": ingest_id})
        ing = find_ingest(st, ingest_id)
        if kind == "SUM" and ing.begin.get("related_pages"):
            try:
                candidate = parse_page("SUM-0000-candidate.md", content)
            except PageFormatError as e:
                raise OpError("invalid_argument", "страница не разбирается", str(e)) from None
            incoming = {str(s) for s in as_list(candidate.meta.get("sources"))}
            linked = {s["path"] for s in ing.sources if "previous_registration" in s}
            prior_paths = {s["path"]: s["previous_registration"]["path"]
                           for s in ing.sources if "previous_registration" in s}
            if any(p["kind"] == "SUM" and any(
                    prior_paths[path] in p.get("source_paths", []) for path in incoming & linked)
                   for p in ing.begin["related_pages"]):
                raise OpError("already_exists", "переиспользуйте прежний SUM через replace/patch",
                              ing.begin["related_pages"])
        if kind == "overview":
            name = ctx.rules.overview_name
            if (ctx.wiki / name).exists():
                raise OpError("already_exists", "overview.md уже существует", name)
        else:
            reserved = [r.get("max_number", 0) for r in st.records if r.get("type") == "source_remove"]
            num = max([catalog.max_number(ctx.wiki), *reserved]) + 1
            if num > 9999:
                raise OpError("limit_exceeded", "номера страниц исчерпаны")
            name = f"{kind}-{num:04d}-{slug}.md"
        stems = existing_stems(ctx) | {name[:-3]}
        validate_new(ctx, name, content, stems)
        res.done("проверка формы")
        receipt = write_page(ctx, res, st, name, None, content.encode("utf-8"), cx)
    res.done("запись страницы")
    res.data.update(receipt)


def load_for_write(ctx: Ctx, page, expected_sha256) -> tuple[str, Path, bytes]:
    sha_arg(expected_sha256, "expected_sha256")
    name = ctx.page_name(page)
    p = ctx.page_path(name, must_exist=True)
    data = p.read_bytes()
    sha = sha256_bytes(data)
    if sha != expected_sha256:
        raise OpError("version_conflict", "страница изменилась; перечитайте текущую версию",
                      {"page": f"wiki/{name}", "current_sha256": sha, "content": data.decode("utf8")})
    text = decode_utf8(data, f"wiki/{name}")
    try:
        cur = parse_page(name, text)
        if cur.meta.get("status") == "approved":
            raise OpError("protected_object", "утверждённая страница меняется только процедурой "
                          "wiki_page_amend", f"wiki/{name}")
    except PageFormatError:
        pass
    return name, p, data


def _write_existing(res, ctx: Ctx, page, expected_sha256, context, make_text):
    res.plan("проверка формы", "запись страницы")
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        cx = _check_context(st, context)
        if "review_correction" in cx:
            res.plan("запись в log", "каталог, graph, index", "скриптовый lint")
        name, p, data = load_for_write(ctx, page, expected_sha256)
        new_text, count = make_text(decode_utf8(data, f"wiki/{name}"))
        if new_text.encode("utf-8") == data:
            ing = find_ingest(st, cx["ingest_id"]) if "ingest_id" in cx else None
            if ing is None or not any(p["page"] == f"wiki/{name}"
                                      for p in ing.begin.get("related_pages", [])):
                raise OpError("invalid_argument", "новый текст совпадает с текущим")
            append_records(ctx.log_path, st, [{"type": "page_reviewed", "ingest_id": ing.ingest_id,
                                               "page": name, "sha256_after": sha256_bytes(data)}])
            for step in list(res.pending_steps):
                res.done(step)
            res.data.update({"page": f"wiki/{name}", "sha256": sha256_bytes(data),
                             "unchanged": True, "reviewed": True})
            return
        validate_new(ctx, name, new_text, existing_stems(ctx))
        if "review_correction" in cx:
            _check_correction(ctx, cx["review_correction"], name, data, new_text)
        res.done("проверка формы")
        write_context = cx
        if "review_correction" in cx:
            rc = cx["review_correction"]
            write_context = {"review_correction": {"basis": rc["basis"],
                             "change_sha256": rc["change_sha256"]}}
        receipt = write_page(ctx, res, st, name, sha256_bytes(data), new_text.encode("utf-8"),
                             write_context)
        res.done("запись страницы")
        if count is not None:
            receipt["replacements"] = count
        res.data.update(receipt)
        if "review_correction" in cx:
            _after_correction(ctx, st, res, receipt, cx)
    if "review_correction" in cx:
        _correction_lint(ctx, res)


def wiki_page_replace(res, ctx: Ctx, page, expected_sha256, content, context):
    if not isinstance(content, str):
        raise OpError("invalid_argument", "content: ожидалась строка")
    check_new_text(content, "content")
    plantuml.preflight(ctx, content)
    return _write_existing(res, ctx, page, expected_sha256, context, lambda t: (content, None))


def wiki_page_patch(res, ctx: Ctx, page, expected_sha256, replacements, context):
    return _write_existing(res, ctx, page, expected_sha256, context,
                           lambda t: apply_replacements(t, replacements))


def wiki_page_correct_batch(res, ctx: Ctx, basis, changes):
    """Одна подтверждённая review_correction на одной или нескольких неутверждённых страницах.

    Сначала проверяются все страницы; при любой ошибке ничего не записывается. Затем
    запись по страницам, log, одна пересборка каталога и один скриптовый lint.
    """
    if not isinstance(changes, list) or not changes:
        raise OpError("invalid_argument", "changes: непустой список "
                      "{page, expected_sha256, replacements|content}")
    if len(changes) > MAX_BATCH_PAGES:
        raise OpError("limit_exceeded", f"не более {MAX_BATCH_PAGES} страниц за вызов")
    res.plan("проверка всех страниц", "запись страниц", "запись в log", "каталог, graph, index",
             "скриптовый lint")
    written: list[dict] = []
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        reconcile_dangling(ctx, st, res)
        prepared, seen = [], set()
        for i, ch in enumerate(changes):
            try:
                if not isinstance(ch, dict):
                    raise OpError("invalid_argument", "элемент changes должен быть объектом")
                cx = _check_context(st, {"review_correction": {"basis": basis, "change": ch}})
                rc = cx["review_correction"]
                name, _, data = load_for_write(ctx, ch["page"], ch["expected_sha256"])
                if name in seen:
                    raise OpError("invalid_argument", "страница повторяется в пакете", name)
                seen.add(name)
                old_text = decode_utf8(data, f"wiki/{name}")
                if "replacements" in ch:
                    new_text, _ = apply_replacements(old_text, ch["replacements"])
                else:
                    new_text = ch["content"]
                    if not isinstance(new_text, str):
                        raise OpError("invalid_argument", "change.content: ожидалась строка")
                if new_text == old_text:
                    raise OpError("invalid_argument", "новый текст совпадает с текущим", name)
                validate_new(ctx, name, new_text, existing_stems(ctx))
                _check_correction(ctx, rc, name, data, new_text)
            except OpError as e:
                raise OpError(e.code, f"changes[{i}]: {e.message}; ничего не записано",
                              e.obj) from None
            prepared.append((name, data, new_text, rc))
        res.done("проверка всех страниц")
        try:
            for name, data, new_text, rc in prepared:
                receipt = write_page(ctx, res, st, name, sha256_bytes(data),
                                     new_text.encode("utf-8"),
                                     {"review_correction": {"basis": rc["basis"],
                                                            "change_sha256": rc["change_sha256"]}})
                append_records(ctx.log_path, st, [{
                    "type": "review_correction", "page": receipt["page"],
                    "sha256_before": rc["before_sha256"], "sha256_after": receipt["sha256"],
                    "basis": rc["basis"], "change_sha256": rc["change_sha256"]}],
                    heading=f"исправление {receipt['page']} (пакет)")
                written.append(receipt)
        except OpError as e:
            res.data.update({"written": written,
                             "not_written": [f"wiki/{n}" for n, *_ in prepared[len(written):]]})
            if written:
                rebuild_catalog(ctx, st, res, reason="review_correction")
            raise OpError("operation_incomplete", "пакет записан частично; см. written/"
                          "not_written; повторять записанные правки нельзя", e.as_dict()) from None
        res.done("запись страниц")
        res.done("запись в log")
        rebuild_catalog(ctx, st, res, reason="review_correction")
        res.done("каталог, graph, index")
    res.data.update({"written": written, "pages": len(written)})
    _correction_lint(ctx, res)
