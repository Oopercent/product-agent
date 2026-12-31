"""План, порции, версии и сохранение результата до изменения статуса."""
from __future__ import annotations

from wikicore.areas.audit.common import REASONS, TYPES, Store, digest, require, text
from wikicore.areas.audit.discovery import discover_sources, snapshot, source_pages, validate_evidence


def create_iteration(settings, iteration, selected=None, from_iteration=None):
    store = Store(settings, iteration)
    require(not store.directory.exists(), "Итерация уже существует", "already_exists")
    if from_iteration:
        require(selected is None, "Нельзя одновременно selected и from_iteration")
        prior = Store(settings, from_iteration).read("plan.json")
        selected = [{k: s[k] for k in ("path", "label", "kind")} for s in prior["sources"]]
    require(isinstance(selected, list) and 1 <= len(selected) <= 15, "План: от 1 до 15 источников")
    found = discover_sources(settings)
    by_path = {s["path"]: s for s in found["sources"]}
    rows = []
    for s in selected:
        require(isinstance(s, dict) and s.get("path") in by_path, "Источник отсутствует в обнаруженном списке")
        require(s["path"] not in {r["path"] for r in rows}, "Повтор источника в плане")
        rows.append({"path": s["path"], "label": text(s.get("label"), "label"), "kind": text(s.get("kind"), "kind"),
                     "status": "не начат", "stale": False, "planned": snapshot(by_path[s["path"]], settings.model)})
    plan = {"schema_version": 1, "iteration": iteration, "sources": rows, "approved": None,
            "discovery_complete": found["complete"], "discovery_issues": found["issues"]}
    store.directory.mkdir(parents=True, exist_ok=False)
    store.write("settings.json", settings.snapshot(), create=True)
    store.write("types.json", {"types": TYPES, "mappings": {}}, create=True)
    store.write("batches.json", {"batches": []}, create=True)
    store.write("marks.json", {}, create=True)
    store.write("plan.json", plan, create=True)
    return {"plan": plan, "plan_sha256": plan_hash(plan)}


def plan_hash(plan):
    return digest([{k: s[k] for k in ("path", "label", "kind", "planned")} for s in plan["sources"]])


def edit_plan(settings, store, expected, selected):
    plan = store.read("plan.json")
    require(plan_hash(plan) == expected, "План изменился", "version_conflict")
    require(not store.read("batches.json")["batches"], "После начала порций список не меняется")
    require(isinstance(selected, list) and 1 <= len(selected) <= 15, "План: от 1 до 15 источников")
    found = discover_sources(settings)
    by_path = {s["path"]: s for s in found["sources"]}
    rows = []
    for s in selected:
        require(isinstance(s, dict) and s.get("path") in by_path, "Источник отсутствует")
        require(s["path"] not in {r["path"] for r in rows}, "Повтор источника")
        rows.append({"path": s["path"], "label": text(s.get("label"), "label"), "kind": text(s.get("kind"), "kind"),
                     "status": "не начат", "stale": False, "planned": snapshot(by_path[s["path"]], settings.model)})
    plan.update(sources=rows, approved=None, discovery_complete=found["complete"], discovery_issues=found["issues"])
    store.write("plan.json", plan)
    return {"plan": plan, "plan_sha256": plan_hash(plan)}


def approve_plan(store, expected, owner_statement):
    plan = store.read("plan.json")
    require(plan_hash(plan) == expected, "План изменился", "version_conflict")
    plan["approved"] = {"plan_sha256": expected, "owner_statement": text(owner_statement, "owner_statement")}
    store.write("plan.json", plan)
    return {"approved": True}


def result_name(store, source):
    return "results/" + store.key(source) + ".json"


def package_name(store, source):
    return "packages/" + store.key(source) + ".json"


def check_versions(settings, store, *, persist=True):
    plan = store.read("plan.json")
    found = discover_sources(settings)
    current = {s["path"]: s for s in found["sources"]}
    changes = []
    for row in plan["sources"]:
        result = store.read(result_name(store, row["path"])) if store.exists(result_name(store, row["path"])) else None
        baseline = result["snapshot"] if result else row["planned"]
        actual = snapshot(current[row["path"]], settings.model) if row["path"] in current else None
        if actual is not None:
            extra = {}
            for name in baseline.get("additional_pages", {}):
                try:
                    _, pages = source_pages(settings, row["path"], [name])
                    extra[name] = next(p["sha256"] for p in pages if p["name"] == name)
                except Exception:
                    extra[name] = None
            actual["additional_pages"] = extra
        stale = actual != baseline
        row["stale"] = stale
        if stale:
            changes.append({"source": row["path"], "previous": baseline, "current": actual})
        elif result:
            row["status"] = "готов"
    if persist:
        store.write("plan.json", plan)
    return {"plan": plan, "changes": changes, "discovery_complete": found["complete"]}


def batch_for(store, source, batch_id=None):
    batches = store.read("batches.json")["batches"]
    batch = next((b for b in batches if not b["closed"] and source in b["sources"]
                  and (batch_id is None or b["id"] == batch_id)), None)
    require(batch is not None, "Источник не в текущей порции", "state_incomplete")
    return batch


def next_batch(settings, store):
    info = check_versions(settings, store)
    plan = info["plan"]
    require(plan.get("approved") and plan["approved"]["plan_sha256"] == plan_hash(plan), "Список источников не утверждён", "confirmation_required")
    batches = store.read("batches.json")
    active = next((b for b in batches["batches"] if not b["closed"]), None)
    if active is None:
        candidates = [s["path"] for s in plan["sources"] if s["status"] != "готов" and not s["stale"]]
        if not candidates:
            return {"batch": None, "remaining": sum(s["status"] != "готов" or s["stale"] for s in plan["sources"]), "changes": info["changes"]}
        active = {"id": len(batches["batches"]) + 1, "sources": candidates[:settings.batch_size], "closed": False,
                  "summary": None, "usage_events": []}
        batches["batches"].append(active)
        store.write("batches.json", batches)
    for row in plan["sources"]:
        if row["path"] in active["sources"] and row["status"] != "готов" and not row["stale"]:
            row["status"] = "в работе"
    store.write("plan.json", plan)
    return {"batch": active, "sources": [s for s in plan["sources"] if s["path"] in active["sources"]], "changes": info["changes"]}


def resume_batch(settings, store, batch_id, sources, owner_statement):
    statement = text(owner_statement, "owner_statement")
    require(type(batch_id) is int, "batch_id: нужен номер порции")
    require(isinstance(sources, list) and sources and all(isinstance(s, str) for s in sources)
            and len(sources) == len(set(sources)), "Нужен непустой список источников без повторов")
    batches = store.read("batches.json")
    prior = next((b for b in batches["batches"] if b["id"] == batch_id), None)
    require(prior and prior["closed"] and prior.get("incomplete"), "Продолжать можно только закрытую неполную порцию")
    require(set(sources) <= set(prior["sources"]), "Источники должны входить в исходную порцию")
    active = next((b for b in batches["batches"] if not b["closed"]), None)
    if active:
        require(active.get("resumes") == batch_id and active["sources"] == sources,
                "Уже есть другая открытая порция", "state_incomplete")
        return {"batch": active, "reused": True}
    info = check_versions(settings, store, persist=False)
    plan = info["plan"]
    require(plan.get("approved") and plan["approved"]["plan_sha256"] == plan_hash(plan),
            "Список источников не утверждён", "confirmation_required")
    checks = {}
    for source in sources:
        ensure_current(settings, store, source)
        require(not any(c["source"] == source and c["status"] in ("intent", "unknown")
                        for c in store.records("calls")), "Есть неизвестный исход", "outcome_unknown")
        package = store.read(package_name(store, source))
        checked = store.read("checks/" + store.key(source) + ".json")
        from wikicore.areas.audit.instructions import current_instructions
        require(current_instructions(settings, checked), "Инструкция проверки изменилась", "version_conflict")
        origin = prior.get("check_origins", {}).get(source, batch_id)
        require(checked.get("valid") and checked.get("batch_id") == origin
                and checked["snapshot"] == package["snapshot"], "Нет действующей проверки исходной порции")
        call = next((c for c in store.records("calls") if c["id"] == checked.get("call_id")), None)
        require(call and call.get("valid") and call["status"] == "received" and call["source"] == source
                and call["batch_id"] == origin and call["grades"] == checked["grades"]
                and call["package_sha256"] == checked["package_sha256"], "Нет подтверждённого результата обращения")
        item, pages = source_pages(settings, source, checked.get("answer_pages", {}))
        actual_extra = {p["name"]: p["sha256"] for p in pages if not p["related"]}
        require(package["snapshot"] == snapshot(item, settings.model)
                and actual_extra == checked.get("answer_pages", {}), "Основания проверки изменились", "version_conflict")
        checks[source] = digest(checked)
    active = {"id": len(batches["batches"]) + 1, "sources": sources, "closed": False,
              "summary": None, "usage_events": [], "resumes": batch_id, "owner_statement": statement,
              "saved_checks": checks,
              "check_origins": {s: prior.get("check_origins", {}).get(s, batch_id) for s in sources}}
    batches["batches"].append(active)
    store.write("batches.json", batches)
    return {"batch": active, "reused": False}


def ensure_current(settings, store, source):
    info = check_versions(settings, store, persist=False)
    row = next((s for s in info["plan"]["sources"] if s["path"] == source), None)
    require(row is not None and not row["stale"], "Источник или страницы изменились; нужен явный пересчёт", "version_conflict")
    require(row["status"] != "готов", "Источник уже готов; пересчёт только по команде", "already_exists")
    return row


def prepare_questions(settings, store, source, questions, size_class="short", coverage_note=None):
    batch = batch_for(store, source)
    require("resumes" not in batch, "В продолжении вопросы не меняются")
    ensure_current(settings, store, source)
    require(settings.model, "CHECKER_MODEL не настроена", "dependency_unavailable")
    require(size_class in ("short", "large"), "size_class: short/large")
    low = settings.short_min if size_class == "short" else settings.min_questions
    high = settings.short_max if size_class == "short" else settings.max_questions
    require(isinstance(questions, list) and low <= len(questions) <= high, f"Число вопросов: {low}–{high}")
    types = store.read("types.json")["types"]
    ids = set()
    source_path = settings.vault.resolve_vault_rel(source, [settings.vault.raw], must_exist=True)
    from wikicore.formats.extract import extract, normalize_ws
    receipt = store.read("reads/" + store.key(source) + "-source.json")
    ex = extract(source_path, full_tables=True)
    # Табличное представление совпадает с read(full_tables=True), не с сырым CSV.
    source_text = normalize_ws(ex.search_text() if ex.format in ("md", "txt")
                               else "\n".join(s.text for s in ex.segments))
    for q in questions:
        require(isinstance(q, dict), "Вопрос: нужен объект")
        for key in ("question_id", "question", "expected_answer", "loss_type", "location", "quote"):
            text(q.get(key), key)
        require(q["question_id"] not in ids, "Повтор номера вопроса")
        ids.add(q["question_id"])
        require(q["loss_type"] in types, "Неизвестный тип вопроса")
        if normalize_ws(q["quote"]) not in source_text:
            from wikicore.areas.audit.common import AuditError
            raise AuditError("invalid_argument", "Выдержка вопроса отсутствует в источнике",
                             {"stage": "quote_validation", "question_id": q["question_id"],
                              "normalization": "unicode_whitespace_v1", "quote_chars": len(q["quote"]),
                              "quote_sha256": digest(q["quote"]),
                              "hint": "Копируйте текст без номеров строк, сохраняя Markdown, регистр и пунктуацию."})
    item, _ = source_pages(settings, source)
    require(receipt["snapshot"] == snapshot(item, settings.model), "Источник изменился после чтения", "version_conflict")
    require(receipt["complete"], "Источник прочитан не полностью; продолжите чтение/полное представление таблиц", "extraction_incomplete")
    package = {"source": source, "questions": questions, "snapshot": snapshot(item, settings.model),
               "size_class": size_class, "coverage_note": text(coverage_note, "coverage_note"), "coverage": receipt["coverage"]}
    name = package_name(store, source)
    if store.exists(name):
        require(store.read(name) == package, "Сохранённые вопросы отличаются; явный пересчёт обязателен", "version_conflict")
    else:
        store.write(name, package, create=True)
    return {"package_sha256": digest(package), "answer_prompt": [{"question_id": q["question_id"], "question": q["question"]} for q in questions]}


def validate_answers(package, answers):
    require(isinstance(answers, list), "answers: нужен список")
    expected = {q["question_id"] for q in package["questions"]}
    require(len(answers) == len(expected) and {a.get("question_id") for a in answers} == expected, "Нужен один ответ на каждый вопрос")
    for a in answers:
        text(a.get("answer"), "answer")
        require(isinstance(a.get("evidence"), list), "evidence: нужен список")
        for e in a["evidence"]:
            require(isinstance(e, dict), "evidence: нужен объект")
            for k in ("page", "title", "section", "quote"):
                text(e.get(k), k)
        require(a.get("completeness") in ("complete", "incomplete"), "completeness: complete/incomplete")
        require(a["completeness"] == "complete", "Ответ субагента усечён/неполон; продолжите тот же запуск", "extraction_incomplete")


def save_source_result(settings, store, source, analyses, usage=None):
    batch = batch_for(store, source)
    ensure_current(settings, store, source)
    package = store.read(package_name(store, source))
    checked = store.read("checks/" + store.key(source) + ".json")
    from wikicore.areas.audit.instructions import current_instructions
    require(current_instructions(settings, checked), "Инструкция проверки изменилась", "version_conflict")
    require(checked.get("valid") and checked["snapshot"] == package["snapshot"], "Нет действующей проверки")
    if "resumes" in batch:
        require(digest(checked) == batch["saved_checks"].get(source),
                "Сохранённая проверка продолжения изменилась", "version_conflict")
    misses = {g["question_id"] for g in checked["grades"] if g["grade"] != "верно"}
    require(isinstance(analyses, list) and len(analyses) == len(misses)
            and {a.get("question_id") for a in analyses} == misses, "Нужен один разбор каждого промаха")
    types = store.read("types.json")["types"]
    read_name = "reads/" + store.key(source) + "-pages.json"
    if misses:
        require(store.exists(read_name), "Перед разбором прочитайте связанные страницы")
        receipt = store.read(read_name)
        require(receipt["complete"] and receipt["snapshot"] == package["snapshot"], "Связанные страницы прочитаны не полностью/изменились", "extraction_incomplete")
    for a in analyses:
        require(a.get("reason") in REASONS and a.get("loss_type") in types, "Неизвестная причина или тип")
        require(a.get("completeness") == "complete", "Недостаточно данных для разбора", "extraction_incomplete")
        text(a.get("explanation"), "explanation")
        if a["loss_type"] == "другое":
            text(a.get("other_description"), "other_description")
        require(a.get("found_in_other_source") in ("не найдено", "найдено частично", "найдено полностью"),
                "found_in_other_source: не найдено / найдено частично / найдено полностью")
        require(isinstance(a.get("evidence"), list) and bool(a["evidence"]), "Нужно указать проверенную страницу и раздел каждого промаха")
        for e in a["evidence"]:
            for k in ("page", "title", "section", "quote"):
                text(e.get(k), k)
        if a["reason"] == "есть, но не найдено":
            require(bool(a["evidence"]), "Нужна выдержка найденного ответа")
    extra_names = {e["page"] for a in analyses for e in a["evidence"]} | {e["page"] for a in checked["answers"] for e in a["evidence"]}
    item, pages = source_pages(settings, source, extra_names)
    validate_evidence(pages, [e for a in analyses for e in a["evidence"]])
    related_names = {p["name"] for p in pages if p["related"]}
    for a in analyses:
        if a["found_in_other_source"] != "не найдено":
            require(any(e["page"] not in related_names for e in a["evidence"]),
                    "Для находки нужна цитата дополнительной страницы в разборе")
        if a["reason"] == "есть, но не найдено":
            require(any(e["page"] in related_names for e in a["evidence"]), "Ответ на другом источнике не доказывает его наличия в связанных страницах")
    # Проверенные ответы привязаны к версиям использованных страниц, не только связанных.
    current_extra = {p["name"]: p["sha256"] for p in pages if not p["related"]}
    require(all(current_extra.get(k) == v for k, v in checked.get("answer_pages", {}).items()), "Страница ответа изменилась после проверки", "version_conflict")
    final_snapshot = snapshot(item, settings.model, current_extra)
    require(package["snapshot"] == snapshot(item, settings.model), "Версии изменились", "version_conflict")
    result = {"source": source, "batch_id": batch["id"], "snapshot": final_snapshot, "converted": item["converted"],
              "package_sha256": checked["package_sha256"], "questions": package["questions"], "answers": checked["answers"],
              "grades": checked["grades"], "analyses": analyses, "coverage": package["coverage"],
              "coverage_note": package["coverage_note"], "usage": store.remember_usage(usage)}
    store.write(result_name(store, source), result)
    plan = store.read("plan.json")
    next(s for s in plan["sources"] if s["path"] == source)["status"] = "готов"
    store.write("plan.json", plan)
    return {"saved": True, "misses": len(misses)}


def reset_source(settings, store, source, owner_statement):
    text(owner_statement, "owner_statement")
    require(not any(b for b in store.read("batches.json")["batches"] if not b["closed"]), "Сначала завершите или остановите текущую порцию")
    # Unknown не обходится командой пересчёта или новым пакетом.
    for p in store.path("calls").glob("*.json"):
        call = store.read("calls/" + p.name)
        require(not (call["source"] == source and call["status"] in ("intent", "unknown")), "Неизвестный исход блокирует пересчёт", "outcome_unknown")
    item, _ = source_pages(settings, source)
    plan = store.read("plan.json")
    row = next((s for s in plan["sources"] if s["path"] == source), None)
    require(row is not None, "Источник не в плане")
    for name in (result_name(store, source), package_name(store, source), "checks/" + store.key(source) + ".json"):
        if store.exists(name):
            value = store.read(name)
            store.write("history/" + digest([name, value]) + ".json", value)
            # Архивная копия сохранена; удаляются только рабочие файлы новой итерации.
            store.path(name).unlink()
    row.update(status="не начат", stale=False, planned=snapshot(item, settings.model))
    plan["approved"] = {"plan_sha256": plan_hash(plan), "owner_statement": owner_statement}
    store.write("plan.json", plan)
    store.write("resets/" + digest([source, row["planned"]]) + ".json", {"source": source, "owner_statement": owner_statement})
    return {"reset": True}
