"""Публикация комплекта в raw и удаление сверенных рабочих копий."""
from __future__ import annotations

import json

from wikicore.base.errors import OpError
from wikicore.base.fsutil import (
    atomic_create, atomic_replace, record_sha256, sha256_bytes, utc_now_iso,
)
from wikicore.formats.extract import fmt_of
from wikicore.formats.taskmodel import CALC_DIR, SEC_RESULT, placement_sha256

from .results import verified_set
from .taskbase import accepted, load_card, norm_rel, sha_arg, task_path, write_card


def _publish_target(res, ctx, task_id, i, ds, by_name, seen_f, seen_t) -> dict:
    """Проверка одного назначения публикации: файл комплекта, цель в raw и её версия."""
    if not isinstance(ds, dict) or not {"result_file", "raw_path"} <= set(ds) or \
            set(ds) - {"result_file", "raw_path", "expected_target_sha256"}:
        raise OpError("invalid_argument", f"destinations[{i}]: result_file, raw_path, "
                      "expected_target_sha256?")
    rf = norm_rel(str(ds["result_file"]))
    f = by_name.get(rf)
    if f is None:
        raise OpError("invalid_argument", f"destinations[{i}]: файл не входит в "
                      "комплект", rf)
    if rf in seen_f:
        raise OpError("invalid_argument", "файл комплекта указан дважды", rf)
    seen_f.add(rf)
    if f["actual_sha256"] != f["sha256"]:
        # рабочая копия могла быть удалена после прежней сверенной публикации
        raise OpError("version_conflict", "рабочая копия отсутствует или изменилась", rf)
    src = task_path(ctx, task_id, rf)
    tp = ctx.vault.resolve_vault_rel(ds["raw_path"], [ctx.vault.raw])
    rel_t = ctx.vault.rel(tp)
    if rel_t.lower() in seen_t:
        raise OpError("invalid_argument", "одна цель для двух файлов", rel_t)
    seen_t.add(rel_t.lower())
    exp = ds.get("expected_target_sha256")
    if tp.exists():
        if not tp.is_file():
            raise OpError("invalid_argument", "цель не файл", rel_t)
        act = sha256_bytes(tp.read_bytes())
        if exp is None:
            raise OpError("already_exists", "цель существует; замена требует "
                          "expected_target_sha256 и согласования", {"path": rel_t,
                                                                    "sha256": act})
        sha_arg(exp, f"destinations[{i}].expected_target_sha256")
        if act != exp:
            raise OpError("version_conflict", "цель другой версии",
                          {"path": rel_t, "sha256": act})
        action = "replace"
    else:
        if exp is not None:
            raise OpError("not_found", "цель отсутствует, а expected_target_sha256 "
                          "задан", rel_t)
        action = "create"
    if fmt_of(tp) is None:
        res.warn(f"{rel_t}: формат не поддерживается ingest")
    return {"role": f["role"], "result_file": rf, "src": src, "target": tp,
            "path": rel_t, "sha256": f["sha256"], "action": action}


def _publish_plan(res, ctx, task_id, destinations, cur) -> list[dict]:
    """План публикации всего комплекта; неполный список назначений отклоняется."""
    by_name = {f["relative_name"]: f for f in cur["files"]}
    seen_t, seen_f = set(), set()
    plan = [_publish_target(res, ctx, task_id, i, ds, by_name, seen_f, seen_t)
            for i, ds in enumerate(destinations)]
    missing = [n for n in by_name if n not in seen_f]
    if missing:
        raise OpError("invalid_argument", "публикуется весь комплект; не указаны файлы",
                      missing)
    return plan


def _publish_files(res, plan) -> list[dict]:
    """Запись файлов по плану с проверкой хэша; останавливается на первой неудаче."""
    receipts = []
    for x in plan:
        step = f"публикация {x['path']}"
        try:
            data = x["src"].read_bytes()
            if sha256_bytes(data) != x["sha256"]:
                raise OpError("version_conflict", "рабочая копия изменилась", x["result_file"])
            if x["action"] == "create":
                atomic_create(x["target"], data)
            else:
                atomic_replace(x["target"], data)
            ok = sha256_bytes(x["target"].read_bytes()) == x["sha256"]
        except OpError as e:
            receipts.append({"result_file": x["result_file"], "path": x["path"],
                             "status": "failed", "error": e.as_dict()})
            break
        except OSError as e:
            receipts.append({"result_file": x["result_file"], "path": x["path"],
                             "status": "unknown", "error": f"{type(e).__name__}"})
            break
        receipts.append({"result_file": x["result_file"], "path": x["path"],
                         "role": x["role"], "sha256": x["sha256"], "action": x["action"],
                         "status": "verified" if ok else "mismatch"})
        if not ok:
            break
        res.done(step)
    return receipts


def _record_placements(res, p, card, done, complete) -> dict:
    """Размещения сверенных файлов в карточке; печать размещения — только у полного комплекта."""
    val = dict(card.result)
    if not done:
        return val
    placements = [{"role": r["role"], "path": r["path"], "sha256": r["sha256"]} for r in done]
    old_pl = {x["path"]: x for x in (val.get("placements") or [])}
    for x in placements:
        old_pl[x["path"]] = x
    val["placements"] = sorted(old_pl.values(), key=lambda q: q["path"])
    if complete:
        val["placement_sha256"] = placement_sha256(placements)
    val["published_at"] = utc_now_iso()
    write_card(p, card.with_server(SEC_RESULT, val))
    res.done("запись размещения в карточке")
    return val


def _protected_inputs(res, ctx, p, plan, cur) -> set:
    """Файлы, которые нельзя удалять: входы и скрипты calc_records и основания комплекта."""
    protected = set()
    for rp in (p.parent / CALC_DIR).glob("*/record.json"):
        try:
            rec = json.loads(rp.read_text(encoding="utf-8"))
            if rec.get("sha256") != record_sha256(rec):
                raise ValueError("неверная печать calc_record")
            protected.update(it["original_path"] for it in rec.get("inputs", []))
            protected.add(rec["script"]["original_path"])
        except (OSError, ValueError, KeyError, TypeError):
            protected.update(ctx.vault.rel(x["src"]) for x in plan)
            res.warn("calc_record не сверён: удаление рабочих копий не выполняется")
    protected.update(r["ref"] for r in cur["basis_references"] if r.get("kind") == "task_file")
    return protected


def _remove_working_copies(res, ctx, p, plan, cur) -> tuple[list, list]:
    protected = _protected_inputs(res, ctx, p, plan, cur)
    removed, kept = [], []
    all_verified = all(sha256_bytes(x["target"].read_bytes()) == x["sha256"] for x in plan)
    for x in plan:
        if not all_verified or norm_rel(x["result_file"]).split("/")[0] == CALC_DIR or \
                x["src"].suffix.lower() in (".py", ".r", ".sql") or \
                ctx.vault.rel(x["src"]) in protected or x["result_file"] in protected:
            kept.append(x["result_file"])
            continue
        if sha256_bytes(x["src"].read_bytes()) == x["sha256"] and \
                sha256_bytes(x["target"].read_bytes()) == x["sha256"]:
            x["src"].unlink()
            removed.append(x["result_file"])
        else:
            kept.append(x["result_file"])
    return removed, kept


def result_publish(res, ctx, task_id, expected_content_sha256, destinations,
                   remove_working_copies=False):
    if not isinstance(remove_working_copies, bool):
        raise OpError("invalid_argument", "remove_working_copies: true/false")
    if not isinstance(destinations, list) or not destinations:
        raise OpError("invalid_argument", "destinations: непустой список {result_file, "
                      "raw_path, expected_target_sha256?}")
    with ctx.task_lock(task_id):
        p, card = load_card(ctx, task_id)
        cur = verified_set(ctx, task_id, card, expected_content_sha256)
        lvl = card.require_level()
        if lvl == "L0":
            res.warn("L0 автоматически не архивируется; публикация выполняется только по "
                     "явной команде владельца")
        if lvl == "L2" and not accepted(card, cur["content_sha256"]):
            raise OpError("confirmation_required", "нужен result_accept владельца для этой "
                          "версии комплекта",
                          {"content_sha256": cur["content_sha256"]})
        plan = _publish_plan(res, ctx, task_id, destinations, cur)
        res.plan(*[f"публикация {x['path']}" for x in plan], "запись размещения в карточке")
        receipts = _publish_files(res, plan)
        done = [r for r in receipts if r["status"] == "verified"]
        complete = len(done) == len(plan)
        transfer_error = None
        if done:
            from wikicore.areas.web.split import basis, references, promote
            ids = basis(cur["basis_references"])
            try:
                for item in plan[:len(done)]:
                    ids.update(references(item["target"]))
                promote(ctx.vault.root, ids)
            except Exception as exc:
                transfer_error = OpError("operation_incomplete",
                    "Не удалось передать веб-основания: " + type(exc).__name__,
                    {"record_ids": sorted(ids), "files": [item["path"] for item in done]})
                res.warn(transfer_error.message + " " + ", ".join(sorted(ids)))
                complete = False
        val = _record_placements(res, p, card, done, complete)
        removed, kept = [], []
        if remove_working_copies and complete:
            removed, kept = _remove_working_copies(res, ctx, p, plan, cur)
        elif remove_working_copies:
            res.warn("публикация неполная: рабочие копии не удалялись")
    res.data.update({"task_id": task_id, "content_sha256": cur["content_sha256"],
                     "receipts": receipts, "complete": complete,
                     "working_copies_removed": removed, "working_copies_kept": kept or
                     [x["result_file"] for x in plan if x["result_file"] not in removed]})
    if transfer_error:
        return res.fail(transfer_error, outcome="partial")
    if complete:
        res.data["placement_sha256"] = val["placement_sha256"]
        primary = next(r["path"] for r in done if r["role"] == "primary")
        res.data["ingest_pending"] = {"sources": [{"path": r["path"], "expected_sha256":
                                                   r["sha256"]} for r in done],
                                      "task_id": task_id, "primary_path": primary,
                                      "note": "ingest не начат; следующий шаг — ingest_begin"}
        return res.finish()
    res.warn("комплект опубликован не полностью: ingest неполного комплекта не начинается")
    bad = receipts[-1] if receipts else None
    err = OpError("operation_incomplete", "публикация прервана", bad)
    return res.fail(err, outcome="partial" if done else (
        "unknown" if bad and bad["status"] == "unknown" else "not_applied"))
