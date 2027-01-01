"""Состав, основания, принятие и экспорт комплекта результата."""
from __future__ import annotations

import json
import mimetypes
import re
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import canonical_json, sha256_bytes, utc_now_iso
from wikicore.formats.pagecheck import page_receipt
from wikicore.formats.taskmodel import (
    CALC_DIR, CARD_NAME, HANDOFF_NAME, SEC_CONFIRM, SEC_RESULT, check_task_id, content_sha256,
    current_result,
)

from .taskbase import (
    CALC_ID_RE, MAX_STATEMENT, STATEMENT_NOTE, accepted, check_expected_card, load_card,
    norm_rel, sha_arg, task_dir, task_path, text_arg, write_card,
)

MAX_REFS = 200
MAX_ATTACHMENTS = 50
MAX_EXPORT = 20 * 1024 * 1024
REF_KINDS = ("calc", "source", "wiki", "web", "decision", "assumption", "task_file")


def result_file(ctx, task_id: str, rel, what: str) -> tuple[str, str]:
    if not isinstance(rel, str):
        raise OpError("invalid_argument", f"{what}: ожидалось имя файла задачи")
    p = task_path(ctx, task_id, rel, must_exist=True)
    if not p.is_file():
        raise OpError("invalid_argument", f"{what}: не файл", rel)
    n = norm_rel(rel)
    if n in (CARD_NAME, HANDOFF_NAME):
        raise OpError("invalid_argument", f"{what}: карточка и handoff не входят в комплект")
    return n, sha256_bytes(p.read_bytes())


def _check_web_page_ref(ctx, r: dict, i: int, pages) -> None:
    """Основание kind=web на загруженную страницу: страница цела, хэш исходника совпадает,
    страница загружена для ref=record_id#n, record_sha256 — текущая версия записи."""
    from wikicore.areas.web.webpages import reference_problem
    what = f"basis_references[{i}]"
    problem = reference_problem(pages, r["ref"], r.get("page_id"), r.get("page_sha256"))
    if problem:
        raise OpError(problem[0], f"{what}: {problem[1]}", r.get("page_id"))
    sha = r.get("record_sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise OpError("invalid_argument", f"{what}: для страницы нужен record_sha256 записи "
                      "(web_record_read)")
    try:
        from wikicore.areas.web.web_record_store import RecordStore
        rec = RecordStore(ctx.vault.root, read_only=True).read(r["ref"].split("#")[0])
    except Exception as exc:
        raise OpError("invalid_content", f"{what}: веб-запись недоступна "
                      f"({type(exc).__name__})", r["ref"]) from None
    if not rec.get("integrity_ok"):
        raise OpError("invalid_content", f"{what}: целостность веб-записи не подтверждена",
                      r["ref"])
    if rec.get("sha256") != sha:
        raise OpError("version_conflict", f"{what}: record_sha256 не совпадает с записью",
                      {"record_sha256": rec.get("sha256")})


def _check_refs(ctx, task_id: str, d: Path, refs) -> tuple[list, list[str]]:
    if refs is None:
        return [], []
    if not isinstance(refs, list) or len(refs) > MAX_REFS:
        raise OpError("invalid_argument", f"basis_references: список до {MAX_REFS}")
    from wikicore.areas.web.webpages import PageSet
    out, warns = [], []
    pages = PageSet(ctx.vault.root)
    wiki_receipts = {}
    for i, r in enumerate(refs):
        if not isinstance(r, dict) or "kind" not in r or "ref" not in r:
            raise OpError("invalid_argument", f"basis_references[{i}]: {{kind, ref, ...}}")
        if r["kind"] not in REF_KINDS:
            raise OpError("invalid_argument", f"basis_references[{i}].kind: {REF_KINDS}")
        if not isinstance(r["ref"], str) or not r["ref"].strip() or len(r["ref"]) > 500:
            raise OpError("invalid_argument", f"basis_references[{i}].ref: строка до 500")
        item = dict(r)
        if r["kind"] == "wiki":
            # Квитанцию при повторной регистрации формирует сервер.
            item.pop("approval_check", None)
        if len(canonical_json(item)) > 4000:
            raise OpError("limit_exceeded", f"basis_references[{i}]: слишком велик")
        if r["kind"] != "web" and ("page_id" in r or "page_sha256" in r):
            raise OpError("invalid_argument",
                          f"basis_references[{i}]: page_id/page_sha256 только для kind=web")
        if r["kind"] == "calc":
            if not CALC_ID_RE.match(r["ref"]):
                raise OpError("invalid_argument", f"basis_references[{i}]: calc ref C-NNN")
            rp = d / CALC_DIR / r["ref"] / "record.json"
            if not rp.is_file():
                raise OpError("not_found", "запись расчёта не найдена", r["ref"])
            try:
                rec = json.loads(rp.read_text(encoding="utf-8"))
            except ValueError:
                raise OpError("operation_incomplete", "запись расчёта не разбирается",
                              r["ref"]) from None
            item["record_sha256"] = rec.get("sha256")
            if rec.get("status") != "succeeded":
                warns.append(f"{r['ref']}: расчёт со статусом {rec.get('status')}")
        elif r["kind"] in ("source", "wiki"):
            try:
                if r["kind"] == "wiki":
                    sp = ctx.page_path(ctx.page_name(r["ref"]), must_exist=True)
                else:
                    sp = ctx.vault.resolve_vault_rel(r["ref"], [ctx.vault.raw], must_exist=True)
                if not sp.is_file():
                    raise OpError("invalid_argument", "основание: не файл")
                if r["kind"] == "wiki":
                    if sp not in wiki_receipts:
                        data = sp.read_bytes()
                        receipt = page_receipt(ctx, sp.name, sha256_bytes(data), data)
                        wiki_receipts[sp] = receipt
                        warns.extend(f"{sp.name}: {msg}" for msg in receipt["problems"])
                    item["approval_check"] = wiki_receipts[sp]
                    actual = wiki_receipts[sp]["page_sha256"]
                else:
                    actual = sha256_bytes(sp.read_bytes())
                if "sha256" in r:
                    sha_arg(r["sha256"], f"basis_references[{i}].sha256")
                    if r["sha256"] != actual:
                        raise OpError("version_conflict", "версия основания изменилась",
                                      {"sha256": actual})
                item["sha256"] = actual
            except OpError as e:
                raise OpError(e.code, f"basis_references[{i}]: {e.message}", r["ref"]) from None
        elif r["kind"] == "task_file":
            n, sh = result_file(ctx, task_id, r["ref"], f"basis_references[{i}]")
            item.update({"ref": n, "sha256": sh})
        elif r["kind"] == "web" and ("page_id" in r or "page_sha256" in r):
            _check_web_page_ref(ctx, r, i, pages)
        out.append(item)
    return out, warns


def _check_result_names(files):
    names = [f["relative_name"].lower() for f in files]
    if len(set(names)) != len(names):
        raise OpError("invalid_argument", "файл указан в комплекте дважды")


def _write_result_locked(res, ctx, task_id, p, card, files, refs, warns):
    """Обе операции сверяют байты и записывают весь комплект под блокировкой задачи."""
    for f in files:
        path = task_path(ctx, task_id, f["relative_name"])
        data = path.read_bytes() if path.is_file() else None
        if data is None or sha256_bytes(data) != f["sha256"]:
            raise OpError("version_conflict", "файл комплекта изменился или отсутствует",
                          f["relative_name"])
        if f["role"] == "primary":
            try:
                primary = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                primary = None
            binary_format = path.suffix.lower() in (".pdf", ".docx", ".xlsx", ".pptx", ".epub", ".bin")
            if primary is None or binary_format or re.search(r"[\x00-\x08\x0e-\x1f]", primary):
                warns.append("Объём не посчитан: двоичный основной файл")
            elif len(primary) > 15000:
                count = f"{len(primary):,}".replace(",", " ")
                warns.append(f"В основном файле {count} знаков с пробелами. Мера — 15 000 "
                             "без расчётных таблиц. Если в файле есть такие таблицы, "
                             "проверьте объём остального текста.")
    csha = content_sha256(files)
    old = card.result
    placements = old.get("placements") or [] if old.get("content_sha256") == csha else []
    val = {"files": files, "content_sha256": csha, "basis_references": refs,
           "recorded_at": utc_now_iso(), "placements": placements}
    if placements:
        val["placement_sha256"] = old.get("placement_sha256")
    sha = write_card(p, card.with_server(SEC_RESULT, val))
    res.done("запись состава результата")
    res.data.update({"task_id": task_id, "content_sha256": csha, "files": files,
                     "card_sha256": sha, "basis_references": len(refs)})
    for w in warns:
        res.warn(w)
    if old.get("content_sha256") and old["content_sha256"] != csha:
        res.warn("версия комплекта изменилась: прежнее принятие её не подтверждает")


def result_update(res, ctx, task_id, expected_card_sha256, primary_file, attachments=None,
                  basis_references=None):
    if not isinstance(basis_references, list):
        raise OpError("invalid_argument", "basis_references: явный список, допустим []")
    if not isinstance(attachments, list) or len(attachments) > MAX_ATTACHMENTS:
        raise OpError("invalid_argument", f"attachments: список до {MAX_ATTACHMENTS} имён")
    d = task_dir(ctx, task_id)
    files = []
    pn, ps = result_file(ctx, task_id, primary_file, "primary_file")
    files.append({"role": "primary", "relative_name": pn, "sha256": ps})
    for i, a in enumerate(attachments):
        an, ash = result_file(ctx, task_id, a, f"attachments[{i}]")
        files.append({"role": "attachment", "relative_name": an, "sha256": ash})
    _check_result_names(files)
    res.plan("запись состава результата")
    with ctx.task_lock(task_id):
        p, card = load_card(ctx, task_id)
        check_expected_card(card, expected_card_sha256)
        refs, warns = _check_refs(ctx, task_id, d, basis_references)
        _write_result_locked(res, ctx, task_id, p, card, files, refs, warns)


def result_add_attachment(res, ctx, task_id, expected_card_sha256, attachment):
    check_task_id(task_id)
    res.plan("запись состава результата")
    with ctx.task_lock(task_id):
        p, card = load_card(ctx, task_id)
        check_expected_card(card, expected_card_sha256)
        old = card.result
        files = old.get("files")
        if not files:
            raise OpError("not_found", "сначала зарегистрируйте комплект через result_update", task_id)
        roles = [f["role"] for f in files]
        if roles.count("primary") != 1 or roles.count("attachment") != len(files) - 1:
            raise OpError("invalid_content", "ошибка ролей в зарегистрированном комплекте")
        if content_sha256(files) != old.get("content_sha256"):
            raise OpError("version_conflict", "состав не совпадает с версией комплекта", task_id)
        if roles.count("attachment") >= MAX_ATTACHMENTS:
            raise OpError("invalid_argument", f"attachments: список до {MAX_ATTACHMENTS} имён")
        name, sha = result_file(ctx, task_id, attachment, "attachment")
        files = [*files, {"role": "attachment", "relative_name": name, "sha256": sha}]
        _check_result_names(files)
        if any(f["relative_name"].lower() in (CARD_NAME, HANDOFF_NAME) for f in files):
            raise OpError("invalid_argument", "карточка и handoff не входят в комплект")
        refs = old.get("basis_references", [])
        if not isinstance(refs, list):
            raise OpError("invalid_content", "basis_references: в карточке ожидался список")
        checked, warns = _check_refs(ctx, task_id, p.parent, refs)
        for saved, current in zip(refs, checked):
            # В старой карточке некоторые реквизиты могут отсутствовать.
            if any(current[key] != value for key, value in saved.items()):
                raise OpError("version_conflict", "версия основания изменилась", saved["ref"])
        _write_result_locked(res, ctx, task_id, p, card, files, refs, warns)


def verified_set(ctx, task_id, card, expected):
    sha_arg(expected, "expected_content_sha256")
    cur = current_result(ctx.vault.root, task_id, card)
    if cur["content_sha256"] != expected:
        raise OpError("version_conflict", "в карточке другая версия комплекта",
                      {"content_sha256": cur["content_sha256"]})
    return cur


def result_accept(res, ctx, task_id, expected_content_sha256, scope, owner_statement):
    scope = text_arg(scope, "scope", 500)
    stmt = text_arg(owner_statement, "owner_statement", MAX_STATEMENT)
    res.plan("запись принятия")
    with ctx.task_lock(task_id):
        p, card = load_card(ctx, task_id)
        cur = verified_set(ctx, task_id, card, expected_content_sha256)
        if cur["actual_content_sha256"] != cur["content_sha256"]:
            raise OpError("version_conflict", "рабочие файлы комплекта изменились после "
                          "result_update", [f["relative_name"] for f in cur["files"]
                                            if f["actual_sha256"] != f["sha256"]])
        rec = {"kind": "result", "scope": scope, "content_sha256": cur["content_sha256"],
               "level": card.level, "owner_statement": stmt, "recorded_at": utc_now_iso()}
        lst = list(card.confirmations) + [rec]
        sha = write_card(p, card.with_server(SEC_CONFIRM, lst))
        res.done("запись принятия")
    res.data.update({"task_id": task_id, "acceptance": rec, "card_sha256": sha,
                     "note": STATEMENT_NOTE})
    if card.level != "L2":
        res.warn(f"уровень карточки {card.level}: обязательное принятие требуется только L2")


def result_export(res, ctx, task_id, expected_content_sha256):
    """Сверка комплекта и чтение байтов для транспорта; ничего не пишет."""
    _, card = load_card(ctx, task_id)
    cur = verified_set(ctx, task_id, card, expected_content_sha256)
    if cur["actual_content_sha256"] != cur["content_sha256"]:
        raise OpError("version_conflict", "рабочие файлы комплекта отсутствуют или изменились",
                      [f["relative_name"] for f in cur["files"]
                       if f["actual_sha256"] != f["sha256"]])
    total = 0
    items = []
    for f in cur["files"]:
        b = task_path(ctx, task_id, f["relative_name"]).read_bytes()
        total += len(b)
        if total > MAX_EXPORT:
            raise OpError("limit_exceeded", f"комплект больше {MAX_EXPORT} байт")
        mime = mimetypes.guess_type(f["relative_name"])[0] or "application/octet-stream"
        items.append({"role": f["role"], "relative_name": f["relative_name"],
                      "sha256": f["sha256"], "bytes": len(b), "mime_type": mime, "_data": b})
    if card.level == "L2" and not accepted(card, cur["content_sha256"]):
        res.warn("L2: комплект этой версии владельцем не принят")
    res.data.update({"task_id": task_id, "content_sha256": cur["content_sha256"],
                     "files": items,
                     "note": "файлы подготовлены для передачи; доставка пользователю этим не "
                             "подтверждается; raw и ingest не менялись"})
