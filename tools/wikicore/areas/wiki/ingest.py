"""Начало, продолжение, состояние, отмена и завершение ingest."""
from __future__ import annotations

from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import local_date, sha256_bytes
from wikicore.formats import catalog
from wikicore.formats.extract import extract, fmt_of
from wikicore.formats.journal import (
    ingest_attempts_info, ingest_budget_links, ingest_unknown_outcomes,
)
from wikicore.formats.ledger import (
    file_sha_or_none, ingest_page_set, ingest_states, ingest_verdict, parse_sources,
    source_identity, source_versions, source_versions_current, unresolved_ingest_writes,
)
from wikicore.formats.lintversion import LINT_REVISION, current_lint
from wikicore.formats.markdown import page_kind

from . import c4publish, plantuml, sourceupdate
from .project_base import Ctx, OK_VERDICTS, reconcile_dangling, sha_arg
from .wikicatalog import existing_stems, publish_catalog, rebuild_catalog
from .wikilog import append_records


def _source_path(ctx: Ctx, rel: str, *, must_exist=True) -> tuple[Path, str]:
    """Путь источника ingest/чтения: raw или workspace/decisions."""
    p = ctx.vault.resolve_vault_rel(rel, [ctx.vault.raw, ctx.vault.decisions],
                                    must_exist=must_exist)
    if must_exist and not p.is_file():
        raise OpError("invalid_argument", "путь указывает не на файл", rel)
    return p, ctx.vault.rel(p)


def find_ingest(st, ingest_id):
    if not isinstance(ingest_id, str) or not ingest_id:
        raise OpError("invalid_argument", "ingest_id: ожидалась строка")
    ing = ingest_states(st).get(ingest_id)
    if not ing:
        raise OpError("not_found", "ingest не найден", ingest_id)
    return ing


def _new_ingest_id(st) -> str:
    day = local_date().replace("-", "")
    n = sum(1 for r in st.records if r.get("type") == "ingest_begin"
            and str(r.get("ingest_id", "")).startswith(f"ING-{day}-"))
    return f"ING-{day}-{n + 1:03d}"


def _ingest_view(ctx: Ctx, ing, *, journal=None, log=None, built=None) -> dict:
    srcs = []
    for s in ing.sources:
        p = ctx.vault.root / s["path"]
        cur = file_sha_or_none(p) if p.is_file() else None
        srcs.append({"path": s["path"], "sha256": s["sha256"], "current_sha256": cur,
                     "actual": cur == s["sha256"],
                     "extraction_complete": s.get("extraction_complete", True)})
    pages = []
    for name, r in sorted(ing.pages.items()):
        cur = file_sha_or_none(ctx.wiki / name)
        pages.append({"page": f"wiki/{name}", "recorded_sha256": r.get("sha256_after"),
                      "current_sha256": cur, "status": r.get("status")})
    js = journal if journal is not None else None
    out = {"ingest_id": ing.ingest_id, "sources": srcs, "pages": pages,
           "task_id": ing.begin.get("task_id"), "primary_path": ing.begin.get("primary_path"),
           "unfinished_writes": [{"page": d["page"], "seq": d["seq"]} for d in ing.dangling],
           "stages": [{"stage": s["stage"], "at": s.get("at"),
                       **({"verdict": s.get("verdict"), "review_id": s.get("review_id")}
                          if s["stage"] == "lint_result" else {})} for s in ing.stages],
           "finished": bool(ing.finished), "cancelled": bool(ing.cancelled),
           "state": "cancelled" if ing.cancelled else "finished" if ing.finished else "active",
           "continues": ing.begin.get("continues")}
    log = log if log is not None else ctx.log_state()
    if ing.finished and "model_changes" in ing.finished:
        out["model_changes"] = ing.finished["model_changes"]
    previous = ingest_states(log).get(ing.begin.get("continues"))
    if previous:
        out["previous_pages"] = [{"page": f"wiki/{n}", "kind": page_kind(n),
                                  "recorded_sha256": r.get("sha256_after"),
                                  "current_sha256": file_sha_or_none(ctx.wiki / n)}
                                 for n, r in sorted(previous.pages.items())]
        out["previous_sum_pages"] = [p for p in out["previous_pages"] if p["kind"] == "SUM"]
    if ing.begin.get("related_pages"):
        out["previous_pages"], approved = sourceupdate.previous_pages(ctx, ing, built)
        if approved:
            out["approved_pages"] = approved
        out["previous_sum_pages"] = [p for p in out["previous_pages"] if p["kind"] == "SUM"]
    out["source_links"] = ing.begin.get("source_links", [])
    if js is not None:
        if js.ok:
            out["attempts"] = ingest_attempts_info(
                js, log, ing.ingest_id, ctx.checker_limits.get("lint_script_runs_per_ingest"))
            out["unknown_model_outcomes"] = ingest_unknown_outcomes(
                js, log, ing.ingest_id, include_acknowledged=True)
            out["budget_links"] = ingest_budget_links(js, log, ing.ingest_id)
        else:
            out["attempts"] = {"status": "unknown", "used": None, "extensions": None,
                               "base_limit": ctx.checker_limits.get("lint_script_runs_per_ingest"),
                               "allowed": None, "available": None,
                               "reason": "журнал проверок повреждён", "problems": js.problems}
    return out


def _continuation_sources(previous, checked, source_links):
    old = {s["path"]: s for s in previous.sources}
    new = {s["path"]: s for s in checked}
    links = {}
    if source_links is not None:
        if not isinstance(source_links, list):
            raise OpError("invalid_argument", "source_links: список {previous_path, path}")
        for link in source_links:
            if not isinstance(link, dict) or set(link) != {"previous_path", "path"} or \
                    not all(isinstance(v, str) for v in link.values()):
                raise OpError("invalid_argument", "source_links: ровно previous_path, path")
            before, after = link["previous_path"], link["path"]
            if before not in old or after not in new or after in links or before in links.values():
                raise OpError("invalid_argument", "source_links: неверная или повторная связь", link)
            # Явная связь не переименовывает очевидную идентичность для сброса лимита.
            if after in old and before != after or before in new and before != after:
                raise OpError("invalid_argument", "source_links противоречит сохранённому пути", link)
            same_hash = [p for p, s in old.items() if s["sha256"] == new[after]["sha256"]]
            if len(same_hash) == 1 and before != same_hash[0]:
                raise OpError("invalid_argument", "source_links противоречит однозначному хэшу", link)
            links[after] = before
    for path in new:
        if path not in links and path in old and path not in links.values():
            links[path] = path
    for path, source in new.items():
        if path in links:
            continue
        matches = [p for p, s in old.items() if p not in links.values() and
                   s["sha256"] == source["sha256"]]
        reverse = [p for p in new if p not in links and new[p]["sha256"] == source["sha256"]]
        if len(matches) == len(reverse) == 1:
            links[path] = matches[0]
    unmatched_old = set(old) - set(links.values())
    unmatched_new = set(new) - set(links)
    if len(unmatched_old) == len(unmatched_new) == 1:
        links[next(iter(unmatched_new))] = next(iter(unmatched_old))
    elif unmatched_old or unmatched_new:
        raise OpError("confirmation_required", "связь источников неоднозначна или состав изменён; "
                      "уточните у владельца и передайте source_links", {
                          "previous_paths": sorted(unmatched_old), "paths": sorted(unmatched_new)})
    for path, before in links.items():
        new[path]["identity"] = source_identity(previous, old[before])
    return [{"previous_path": links[p], "path": p} for p in sorted(links)]


def _check_ingest_source(ctx: Ctx, i, s) -> dict:
    """Один источник ingest: формат, ожидаемая версия и извлекаемый текст."""
    if not isinstance(s, dict) or set(s) != {"path", "expected_sha256"}:
        raise OpError("invalid_argument", f"sources[{i}]: ровно поля path, expected_sha256")
    sha_arg(s["expected_sha256"], f"sources[{i}].expected_sha256")
    p, rel = _source_path(ctx, s["path"])
    fmt = fmt_of(p)
    if fmt is None:
        raise OpError("unsupported_format", "формат источника не поддерживается", rel)
    data = p.read_bytes()
    sha = sha256_bytes(data)
    if sha != s["expected_sha256"]:
        raise OpError("version_conflict", "версия источника отличается от ожидаемой",
                      {"path": rel, "current_sha256": sha})
    ex = extract(p, data)
    if not ex.search_text().strip():
        raise OpError("extraction_incomplete", "из источника не извлечено текста; "
                      "как полный не загружается", {"path": rel, "issues": ex.issues})
    return {"path": rel, "sha256": sha, "format": fmt, "extraction_complete": ex.complete,
            **({"extraction_issues": ex.issues[:10]} if ex.issues else {})}


def _check_ingest_request(ctx: Ctx, sources, task_id, primary_path) -> list[dict]:
    checked = [_check_ingest_source(ctx, i, s) for i, s in enumerate(sources)]
    paths = [c["path"] for c in checked]
    if len(set(paths)) != len(paths):
        raise OpError("invalid_argument", "повтор источника в sources")
    if primary_path is not None and primary_path not in paths:
        raise OpError("invalid_argument", "primary_path должен входить в sources", primary_path)
    if task_id is not None and (not isinstance(task_id, str) or not task_id):
        raise OpError("invalid_argument", "task_id: ожидалась строка")
    return checked


def _same_request(active, want, continues, source_links, statement) -> bool:
    """Незавершённый ingest с тем же запросом (повтор после потери ответа)."""
    if active.finished or active.cancelled or "request_source_links" not in active.begin:
        return False
    return ({s["path"]: s["sha256"] for s in active.sources} == want and
            active.begin.get("continues") == continues and
            active.begin["request_source_links"] == source_links and
            active.begin.get("source_links_owner_statement") == statement)


def _continuation_links(st, previous, checked, source_links) -> list[dict]:
    """Связи с источниками отменённого ingest; подтверждённый перенос переходит без изменений."""
    if not previous.cancelled:
        raise OpError("invalid_argument", "continues должен ссылаться на отменённый ingest")
    links = _continuation_sources(previous, checked, source_links)
    for link in links:
        prior_source = next(s for s in previous.sources if s["path"] == link["previous_path"])
        prior_registration = prior_source.get("previous_registration")
        if prior_registration:
            current_source = next(s for s in checked if s["path"] == link["path"])
            if link["path"] != prior_source["path"] or (
                    prior_registration["path"] != link["path"] and
                    current_source["sha256"] != prior_source["sha256"]):
                raise OpError("confirmation_required", "версия/путь подтверждённого переноса "
                              "изменены после отмены; требуется отдельное согласование связи")
            current_source["previous_registration"] = dict(prior_registration)
    if unresolved_ingest_writes(st, previous.ingest_id):
        raise OpError("operation_incomplete", "неразрешённые намерения прежнего ingest")
    return links


def _registered_links(ctx: Ctx, checked, states, source_links, statement):
    entries, problems = parse_sources(ctx.sources_path)
    if problems:
        raise OpError("operation_incomplete", "SOURCES.md не разбирается", problems[:20])
    return sourceupdate.registered_links(ctx, checked, entries, states, source_links, statement)


def _overlapping_ingest(states, checked, want, previous):
    """Первый незавершённый ingest, пересекающийся по путям или идентичности источников."""
    old_paths = {s["previous_registration"]["path"] for s in checked
                 if "previous_registration" in s}
    for ing in states.values():
        if ing.finished or ing.cancelled:
            continue
        have = {s["path"]: s["sha256"] for s in ing.sources}
        reserved = set(have) | {s["previous_registration"]["path"] for s in ing.sources
                                if "previous_registration" in s}
        common = reserved & (set(want) | old_paths)
        identity_overlap = previous and any(
            source_identity(ing, s) in {c.get("identity") for c in checked} for s in ing.sources)
        if common or identity_overlap:
            return ing, have, common
    return None


def _resume_overlap(res, ctx: Ctx, st, overlap, want, continues, links, statement) -> None:
    """Пересечение допустимо только как возврат того же незавершённого ingest."""
    ing, have, common = overlap
    version_paths = set(have) & set(want)
    if any(have[p] != want[p] for p in version_paths):
        raise OpError("version_conflict",
                      "источник входит в незавершённый ingest с другой версией; "
                      "продолжение остановлено до оценки новой версии",
                      {"ingest_id": ing.ingest_id,
                       "paths": sorted(p for p in version_paths if have[p] != want[p])})
    if have == want and ing.begin.get("continues") == continues and \
            ing.begin.get("source_links", []) == (links or []) and \
            ing.begin.get("source_links_owner_statement") == statement:
        res.data.update(_ingest_view(ctx, ing, journal=ctx.journal(), log=st))
        res.data["resumed"] = True
        res.done("запись начала ingest")
        res.warn("возвращён существующий незавершённый ingest с теми же версиями")
        return
    raise OpError("already_exists", "источники пересекаются с незавершённым ingest "
                  "другого состава", {"ingest_id": ing.ingest_id, "paths": sorted(common)})


def _check_no_continuation(states, continues):
    children = [i.ingest_id for i in states.values() if i.begin.get("continues") == continues]
    if children:
        raise OpError("confirmation_required", "у этого ingest уже есть продолжение; "
                      "используйте актуальный конец цепочки", {"ingest_ids": children})


def _check_no_cancelled_candidates(states, want):
    continued = {i.begin.get("continues") for i in states.values()}
    candidates = [i.ingest_id for i in states.values() if i.cancelled and
                  i.ingest_id not in continued and any(
                      s["path"] in want or s["sha256"] in want.values() for s in i.sources)]
    if candidates:
        raise OpError("confirmation_required", "найден отменённый ingest; укажите "
                      "явную связь continues, при неоднозначности уточните владельца",
                      {"ingest_ids": candidates})


def _begin_record(iid, checked, *, source_links, links, previous, continues, related,
                  statement, task_id, primary_path) -> dict:
    rec = {"type": "ingest_begin", "ingest_id": iid, "sources": checked,
           "request_source_links": source_links}
    if links:
        rec["source_links"] = links
    if previous:
        rec["continues"] = continues
    if related:
        rec["related_pages"] = related
    if statement is not None:
        rec["source_links_owner_statement"] = statement
    if task_id:
        rec["task_id"] = task_id
    if primary_path:
        rec["primary_path"] = primary_path
    return rec


def ingest_begin(res, ctx: Ctx, sources, task_id=None, primary_path=None, continues=None,
                 source_links=None, source_links_owner_statement=None, choices=None):
    statement = source_links_owner_statement
    if continues is not None and (not isinstance(continues, str) or not continues):
        raise OpError("invalid_argument", "continues: ingest_id отменённой обработки")
    if continues is not None and statement is not None:
        raise OpError("invalid_argument", "подтверждение регистрации не применяется к continues")
    if not isinstance(sources, list) or not sources:
        raise OpError("invalid_argument", "sources: ожидался непустой список {path, expected_sha256}")
    if len(sources) > 50:
        raise OpError("limit_exceeded", "не более 50 источников в одном ingest")
    res.plan("сверка источников", "запись начала ingest")
    plantuml.preflight(ctx)
    checked = _check_ingest_request(ctx, sources, task_id, primary_path)
    res.done("сверка источников")
    want = {c["path"]: c["sha256"] for c in checked}
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        for source in checked:
            p, _ = _source_path(ctx, source["path"])
            if file_sha_or_none(p) != source["sha256"]:
                raise OpError("version_conflict", "источник изменился при начале ingest", source["path"])
        reconcile_dangling(ctx, st, res)
        states = ingest_states(st)
        previous = find_ingest(st, continues) if continues else None
        for active in states.values():
            if _same_request(active, want, continues, source_links, statement):
                sourceupdate.check_registry(ctx, active, st)
                built = catalog.build(ctx.wiki, ctx.rules) if active.begin.get("related_pages") else None
                sourceupdate.related_pages(ctx, active.sources, built, states=states)
                res.data.update(_ingest_view(ctx, active, journal=ctx.journal(), log=st, built=built))
                res.data["resumed"] = True
                res.done("запись начала ingest")
                return
        if previous:
            links = _continuation_links(st, previous, checked, source_links)
        else:
            links = _registered_links(ctx, checked, states, source_links, statement)
        overlap = _overlapping_ingest(states, checked, want, previous)
        if overlap:
            _resume_overlap(res, ctx, st, overlap, want, continues, links, statement)
            return
        if previous is not None:
            _check_no_continuation(states, continues)
        from wikicore.areas.conversion.conversion import attach_pair_sources
        attach_pair_sources(ctx.vault.root, checked)
        built = (catalog.build(ctx.wiki, ctx.rules)
                 if any("previous_registration" in s or "pair_original" in s for s in checked) else None)
        related = sourceupdate.related_pages(ctx, checked, built, states=states)
        if previous:
            known = {p["page"] for p in related}
            related.extend(p for p in previous.begin.get("related_pages", [])
                           if p["page"] not in known)
        if previous is None:
            _check_no_cancelled_candidates(states, want)
        iid = _new_ingest_id(st)
        for source in checked:
            source.setdefault("identity", f"{iid}:{source['path']}")
        rec = _begin_record(iid, checked, source_links=source_links, links=links,
                            previous=previous, continues=continues, related=related,
                            statement=statement, task_id=task_id, primary_path=primary_path)
        if related and built:
            extra = sourceupdate.cited_sums(built, related)
            if extra:
                rec["cited_sums"] = extra
        append_records(ctx.log_path, st, [rec], heading=f"ingest {iid}")
        ing = ingest_states(st)[iid]
    res.done("запись начала ingest")
    res.data.update(_ingest_view(ctx, ing, journal=ctx.journal(), log=st, built=built))
    res.data["resumed"] = False
    for c in checked:
        if not c["extraction_complete"]:
            res.warn(f"{c['path']}: извлечение неполное — ограничения указать на странице-саммари")


def ingest_cancel(res, ctx: Ctx, ingest_id, owner_statement):
    if not isinstance(owner_statement, str) or not owner_statement.strip() or len(owner_statement) > 2000:
        raise OpError("invalid_argument", "owner_statement: формулировка владельца, 1–2000 символов")
    res.plan("сверка незакрытых намерений", "фиксация отмены")
    with ctx.wiki_lock():
        st = ctx.log_state()
        ing = find_ingest(st, ingest_id)
        if ing.finished:
            raise OpError("invalid_argument", "успешно завершённый ingest отменять нельзя")
        if ing.cancelled:
            res.data.update(_ingest_view(ctx, ing, journal=ctx.journal(), log=st))
            res.data["already_cancelled"] = True
            for step in list(res.pending_steps):
                res.done(step)
            return
        commit = next((r for r in reversed(st.records) if r.get("type") == "sources_commit"
                       and r.get("ingest_id") == ingest_id), None)
        if commit:
            raise OpError("operation_incomplete", "регистрация уже подготовлена к фиксации; "
                          "сначала восстановите ingest_finish, отмена после commit запрещена")
        reconcile_dangling(ctx, st, res, ingest_id=ingest_id, include_diverged=True)
        unresolved = unresolved_ingest_writes(st, ingest_id)
        if unresolved:
            res.data["unresolved_writes"] = [{"seq": r["seq"], "page": r["page"]} for r in unresolved]
            raise OpError("operation_incomplete", "неизвестность записи не разрешена; отмена "
                          "не закреплена", res.data["unresolved_writes"])
        res.done("сверка незакрытых намерений")
        js = ctx.journal()
        unknown = ingest_unknown_outcomes(js, st, ingest_id, include_acknowledged=True) if js.ok else None
        append_records(ctx.log_path, st, [{"type": "ingest_stage", "ingest_id": ingest_id,
            "stage": "cancelled", "owner_statement": owner_statement.strip(),
            "unknown_review_ids": [u["review_id"] for u in unknown] if unknown is not None else None}],
            heading=f"ingest {ingest_id} отменён без rollback")
        res.done("фиксация отмены")
        ing = find_ingest(st, ingest_id)
        res.data.update(_ingest_view(ctx, ing, journal=js, log=st))
    res.warn("отмена не является успешной обработкой; страницы сохранены, SOURCES не закреплялся")
    if unknown:
        res.warn("unknown платного обращения сохранён; отмена не разрешает новый модельный вызов")


def ingest_status(res, ctx: Ctx, ingest_id):
    st = ctx.log_state()
    ing = find_ingest(st, ingest_id)
    js = ctx.journal()
    v = _ingest_view(ctx, ing, journal=js)
    pairs, psha = ingest_page_set(ctx.wiki, ing)
    v["pages_sha256"] = psha
    b = catalog.build(ctx.wiki, ctx.rules)
    v["catalog_current"] = (file_sha_or_none(ctx.wiki / "graph.json") ==
                            sha256_bytes(b.graph_bytes) and
                            file_sha_or_none(ctx.wiki / "index.md") == sha256_bytes(b.index_bytes))
    lr = ing.lint
    current_sources = source_versions_current(ctx.vault.root, ing)
    if lr:
        applies = lr.get("pages_sha256") == psha and lr.get("sources") == source_versions(ing) \
            and current_lint(lr) and current_sources and not ing.cancelled
        v["lint"] = {"verdict": lr.get("verdict"), "review_id": lr.get("review_id"),
                     "applies_to_current_pages": applies, "applies_to_current_sources": applies}
    jv = ingest_verdict(js, ing, psha) if js.ok and current_sources and not ing.cancelled else None
    if jv and (not lr or not applies):
        v["lint"] = {"verdict": jv.get("verdict"), "review_id": jv.get("review_id"),
                     "applies_to_current_pages": True, "from_journal": True}
    if not js.ok:
        res.warn("журнал проверок повреждён: сведения о попытках неполны")
    remainder = []
    if not ing.finished and not ing.cancelled:
        if any(not s["actual"] for s in v["sources"]):
            remainder.append("источник изменился: оценить новую версию")
        if not ing.pages:
            remainder.append("страницы не записаны")
        if v["unfinished_writes"]:
            remainder.append("есть незавершённые записи")
        remainder.append("ingest_finish")
    v["remaining"] = remainder
    res.data.update(v)


def _check_finish_inputs(res, ctx: Ctx, st, ing):
    """Шаг 1: источники не изменились, регистрация и страницы ingest согласованы."""
    changed = []
    for s in ing.sources:
        p = ctx.vault.root / s["path"]
        if (file_sha_or_none(p) if p.is_file() else None) != s["sha256"]:
            changed.append(s["path"])
    if changed:
        raise OpError("version_conflict", "источник изменился после начала ingest; "
                      "завершение остановлено до оценки новой версии", changed)
    sourceupdate.check_registry(ctx, ing, st)
    sourceupdate.check_pages(ctx, ing)
    if not ing.pages:
        raise OpError("invalid_argument", "в ingest нет записанных страниц")
    res.done("сверка входов и страниц")


def _finish_page_set(res, ctx: Ctx, st, ingest_id):
    """Шаг 2: разрешение незавершённых записей и набор страниц с общим хэшем."""
    reconcile_dangling(ctx, st, res)
    ing = ingest_states(st)[ingest_id]
    pairs, psha = ingest_page_set(ctx.wiki, ing)
    missing = [p for p, s in pairs if s is None]
    if missing:
        raise OpError("not_found", "страницы ingest отсутствуют в wiki", missing)
    diverged = [n for n, r in ing.pages.items() if r.get("status") == "diverged"]
    for n in diverged:
        res.warn(f"wiki/{n}: файл расходился с учтённой записью; проверяется текущая версия")
    res.done("неизвестные записи")
    return ing, pairs, psha


def _record_sources_prepared(ctx: Ctx, st, ing, ingest_id, pairs, psha, cat):
    """Шаг 4: запись sources_prepared, если прежняя не относится к текущим версиям."""
    prepared = [{"path": s["path"], "sha256": s["sha256"]} for s in ing.sources]
    p = ing.prepared
    if not (p and p.get("pages_sha256") == psha and p.get("sources") == prepared
            and p.get("graph_sha256") == cat["graph_sha256"]
            and bool(p.get("staged_catalog")) == cat["staged"]):
        append_records(ctx.log_path, st, [{
            "type": "ingest_stage", "ingest_id": ingest_id, "stage": "sources_prepared",
            "sources": prepared, "pages": pairs, "pages_sha256": psha,
            "graph_sha256": cat["graph_sha256"], "index_sha256": cat["index_sha256"],
            "staged_catalog": cat["staged"]}])


def _reusable_lint(ctx: Ctx, st, ing, ingest_id, psha):
    """Вердикт lint для текущих страниц и источников из log или журнала проверок.

    None — вердикта нет: тогда фиксируется lint_requested. Lint только скриптовый, поэтому
    прежние неизвестные модельные исходы ingest новый запуск не блокируют.
    """
    js = ctx.journal()
    reuse = None
    candidate = (ing.prepared or {}).get("graph_sha256") if (ing.prepared or {}).get("staged_catalog") else None
    if ing.lint and ing.lint.get("pages_sha256") == psha and \
            ing.lint.get("sources") == source_versions(ing) and current_lint(ing.lint) and \
            (not candidate or ing.lint.get("catalog_sha256") == candidate):
        reuse = {"verdict": ing.lint.get("verdict"), "review_id": ing.lint.get("review_id")}
    elif js.ok:
        jv = ingest_verdict(js, ing, psha)
        if jv:
            reuse = {"verdict": jv.get("verdict"), "review_id": jv.get("review_id")}
            append_records(ctx.log_path, st, [{
                "type": "ingest_stage", "ingest_id": ingest_id, "stage": "lint_result",
                "verdict": reuse["verdict"], "review_id": reuse["review_id"],
                "pages_sha256": psha, "sources": source_versions(ing), "from_journal": True,
                "lint_revision": LINT_REVISION, "catalog_sha256": candidate}])
    if reuse is None:
        if not js.ok:
            raise OpError("operation_incomplete", "журнал проверок повреждён", js.problems)
        append_records(ctx.log_path, st, [{"type": "ingest_stage", "ingest_id": ingest_id,
                                           "stage": "lint_requested", "pages_sha256": psha}])
    return reuse


def _run_ingest_lint(res, ctx: Ctx, ingest_id, psha) -> dict:
    """Шаг 5: lint через checker без блокировки wiki."""
    client = ctx.need_checker()
    body = client.call("/ingest_lint_run", {"ingest_id": ingest_id,
                                            "expected_pages_sha256": psha})
    if body.get("outcome") != "completed" or not (body.get("data") or {}).get("verdict"):
        err = body.get("error") or {}
        code = err.get("code") if err.get("code") in (
            "dependency_unavailable", "limit_exceeded", "version_conflict",
            "outcome_unknown", "operation_incomplete", "confirmation_required") \
            else "operation_incomplete"
        raise OpError(code, "lint не дал вердикта: " + str(err.get("message", ""))[:500],
                      {"checker_outcome": body.get("outcome"), "checker_error": err})
    d = body["data"]
    if not current_lint(d.get("versions") or {}):
        raise OpError("dependency_unavailable", "checker использует другую версию lint; "
                      "обновите и перезапустите оба сервера")
    for w in body.get("warnings") or []:
        res.warn(f"checker: {w}")
    return {"verdict": d["verdict"], "review_id": d.get("review_id"),
            "coverage": d.get("coverage"), "findings": d.get("findings_count"),
            "limitations": d.get("limitations")}


def ingest_finish(res, ctx: Ctx, ingest_id):
    res.plan("сверка входов и страниц", "неизвестные записи", "каталог, graph, index",
             "подготовка регистрации источников", "lint", "SOURCES.md", "завершение")
    # ---- шаги 1–4 под блокировкой
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        ing = find_ingest(st, ingest_id)
        if ing.cancelled:
            raise OpError("invalid_argument", "ingest отменён; продолжение — ingest_begin с continues")
        if ing.finished:
            res.data.update(_ingest_view(ctx, ing, journal=ctx.journal()))
            res.data["already_finished"] = True
            for s in list(res.pending_steps):
                res.done(s)
            return
        _check_finish_inputs(res, ctx, st, ing)
        ing, pairs, psha = _finish_page_set(res, ctx, st, ingest_id)
        cat = rebuild_catalog(ctx, st, res, reason=f"ingest {ingest_id}", ingest=True)
        model = cat["build"].graph["model"]
        baseline = next((r["model_baseline"] for r in st.records if r.get("ingest_id") == ingest_id
                         and "model_baseline" in r), {})
        model_changes = c4publish.changes(baseline, model, ing.pages, cat["build"].graph["pages"])
        res.data["model_changes"] = model_changes
        res.done("каталог, graph, index")
        _record_sources_prepared(ctx, st, ing, ingest_id, pairs, psha, cat)
        res.done("подготовка регистрации источников")
        ing = ingest_states(st)[ingest_id]
        reuse = _reusable_lint(ctx, st, ing, ingest_id, psha)
    # ---- шаг 5: lint без блокировки wiki
    lint_new = reuse is None
    if lint_new:
        reuse = _run_ingest_lint(res, ctx, ingest_id, psha)
    # ---- шаги 6–7 под блокировкой
    plantuml.preflight(ctx)
    with ctx.wiki_lock():
        plantuml.preflight(ctx)
        st = ctx.log_state()
        ing = ingest_states(st)[ingest_id]
        if ing.cancelled:
            res.data["cancelled"] = True
            raise OpError("operation_incomplete", "ingest отменён во время lint; SOURCES не изменён")
        if lint_new:
            append_records(ctx.log_path, st, [{
                "type": "ingest_stage", "ingest_id": ingest_id, "stage": "lint_result",
                "verdict": reuse["verdict"], "review_id": reuse["review_id"],
                "pages_sha256": psha, "sources": source_versions(ing),
                "lint_revision": LINT_REVISION, "catalog_sha256": cat["graph_sha256"]}])
        res.done("lint")
        res.data["lint"] = {**reuse, "reused": not lint_new}
        if reuse["verdict"] not in OK_VERDICTS or not cat["valid"]:
            raise OpError("operation_incomplete", "скриптовый lint не пройден; ingest не закрыт",
                          {"verdict": reuse["verdict"], "review_id": reuse["review_id"]})
        ing = ingest_states(st)[ingest_id]
        pairs2, psha2 = ingest_page_set(ctx.wiki, ing)
        if psha2 != psha:
            raise OpError("version_conflict", "страницы изменились во время lint; "
                          "вердикт к новой версии не относится", {"pages_sha256": psha2})
        for s in ing.sources:
            p = ctx.vault.root / s["path"]
            if (file_sha_or_none(p) if p.is_file() else None) != s["sha256"]:
                raise OpError("version_conflict", "источник изменился во время lint", s["path"])
        sourceupdate.check_pages(ctx, ing)
        if cat["staged"]:
            # A different ingest can write another endpoint while the checker runs.
            built = cat["build"]
            if existing_stems(ctx) != {name[:-3] for name in built.page_sha} or any(
                    file_sha_or_none(ctx.wiki / n) != digest for n, digest in built.page_sha.items()):
                raise OpError("version_conflict", "страницы модели изменились во время lint")
            c4publish.recover(ctx.wiki)
            publish_catalog(ctx, st, built, f"ingest {ingest_id}")
        if file_sha_or_none(ctx.wiki / "graph.json") != cat["graph_sha256"]:
            raise OpError("version_conflict", "поколение каталога изменилось во время lint")
        ssha = sourceupdate.commit_registry(ctx, ing, st)
        res.done("SOURCES.md")
        append_records(ctx.log_path, st, [{
            "type": "ingest_stage", "ingest_id": ingest_id, "stage": "finished",
            "sources_sha256": ssha, "pages_sha256": psha, "verdict": reuse["verdict"], "model_changes": model_changes,
            "review_id": reuse["review_id"]}], heading=f"ingest {ingest_id} завершён")
        res.done("завершение")
        ing = ingest_states(st)[ingest_id]
    res.data.update(_ingest_view(ctx, ing, journal=ctx.journal()))
    if reuse["verdict"] == "passed_with_notes":
        # Только прежний вердикт (до удаления модельной части), переиспользованный как есть.
        res.warn("lint: passed_with_notes — замечания и непроверенные части в review_read")
    for s in ing.sources:
        if not s.get("extraction_complete", True):
            res.warn(f"{s['path']}: извлечение было неполным; ограничения должны быть указаны")
