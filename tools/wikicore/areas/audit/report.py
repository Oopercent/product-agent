"""Подсчёт вопросов, сохранение спорных отметок и один понятный отчёт."""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from wikicore.areas.audit.common import digest, require, text
from wikicore.areas.audit.state import check_versions, result_name

MARK = re.compile(r"<!-- audit-case:([0-9a-f]{64}) -->\s*\n(.*?)<!-- /audit-case -->", re.S)
DISPUTED = re.compile(r"^Спорный: (да|нет)\s*$", re.M)


def case_id(source, question, batch_id):
    return digest([source, question, batch_id])


def read_disputed_marks(store):
    marks = store.read("marks.json")
    if store.exists("report.md"):
        report = store.path("report.md").read_text(encoding="utf-8")
        seen = set()
        for key, body in MARK.findall(report):
            require(key not in seen, "Повтор скрытой метки случая в отчёте", "state_incomplete")
            seen.add(key)
            values = DISPUTED.findall(body)
            require(len(values) == 1, "В случае нужна одна строка Спорный: да/нет", "state_incomplete")
            marks[key] = values[0] == "да"
        # Пропавшие/повреждённые метки не должны молча стирать отметки.
        require(len(MARK.findall(report)) == report.count("<!-- audit-case:"), "Повреждены метки отчёта", "state_incomplete")
    store.write("marks.json", marks)
    return marks


def result_rows(store, plan):
    rows = []
    for source in plan["sources"]:
        if store.exists(result_name(store, source["path"])):
            rows.append((source, store.read(result_name(store, source["path"]))))
    return rows


def collect_patterns(settings, store):
    marks = read_disputed_marks(store)
    info = check_versions(settings, store)
    plan = info["plan"]
    type_state = store.read("types.json")
    counts = {}
    retrieval = []
    other_source = []
    disputed = 0
    cases = []
    for source, result in result_rows(store, plan):
        if source["stale"] or source["status"] != "готов":
            continue
        for analysis in result["analyses"]:
            key = case_id(source["path"], analysis["question_id"], result["batch_id"])
            if marks.get(key):
                disputed += 1
                continue
            entry = {"key": key, "source": source["path"], "label": source["label"], "converted": result["converted"], **analysis}
            entry["loss_type"] = type_state["mappings"].get(key, analysis["loss_type"])
            cases.append(entry)
            if analysis["found_in_other_source"] in ("найдено частично", "найдено полностью"):
                other_source.append(entry)
            if analysis["reason"] == "есть, но не найдено":
                retrieval.append(entry)
                continue
            kind = entry["loss_type"]
            count = counts.setdefault(kind, {"loss_type": kind, "cases": 0, "sources": set(), "reasons": Counter(),
                                             "converted_cases": 0, "converted_sources": set()})
            count["cases"] += 1
            count["sources"].add(source["path"])
            count["reasons"][entry["reason"]] += 1
            if result["converted"]:
                count["converted_cases"] += 1
                count["converted_sources"].add(source["path"])
    table = [{**c, "sources": len(c["sources"]), "converted_sources": len(c["converted_sources"]),
              "reasons": dict(c["reasons"])} for c in counts.values()]
    table.sort(key=lambda c: (-c["sources"], -c["cases"], c["loss_type"]))
    return {"patterns": table, "retrieval": retrieval, "other_source": other_source, "disputed": disputed,
            "cases": cases, "plan": plan, "changes": info["changes"]}


def readable(value):
    """Пользовательские поля не могут внедрять скрытые метки или видимые номера страниц."""
    value = str(value or "не указано").replace("<!--", "&lt;!--")
    value = re.sub(r"(?:DEF|CON|ENT|SUM|CMP|SYN)-[0-9]{4}-[a-z0-9-]+(?:\.md)?", "соответствующая страница", value)
    value = re.sub(r"\b[0-9a-f]{64}\b", "версия файла", value)
    return value


def cell(value):
    return readable(value).replace("|", "\\|").replace("\n", " ")


def table_lines(patterns, converted=False):
    out = ["| Тип потери | Число случаев | Число источников | Причина |", "| --- | ---: | ---: | --- |"]
    for row in patterns:
        count = row["converted_cases"] if converted else row["cases"]
        sources = row["converted_sources"] if converted else row["sources"]
        if not count:
            continue
        # Для конвертированных причин используется отдельный подсчёт ниже.
        reasons = row.get("converted_reasons", row["reasons"]) if converted else row["reasons"]
        description = "; ".join(f"{reason}: {n}" for reason, n in sorted(reasons.items()))
        out.append(f"| {cell(row['loss_type'])} | {count} | {sources} | {cell(description)} |")
    if len(out) == 2:
        out.append("| Содержательных потерь не установлено | 0 | 0 | — |")
    return out


def expense_lines(store, batches):
    calls = [store.read("calls/" + p.name) for p in store.path("calls").glob("*.json")]
    usage = {r["event_id"]: r for r in [store.read("usage/" + p.name) for p in store.path("usage").glob("*.json")]}
    out = ["## Расход", "", "Токены подписки — только фактически сообщённые окружением. Токены проверяющей модели — из ответа поставщика.", "",
           "| Порция | Токены подписки | Токены проверяющей модели | Стоимость проверки |", "| --- | --- | --- | --- |"]
    incomplete = False
    for batch in batches:
        records = [c for c in calls if c["batch_id"] == batch["id"]]
        measurements = [usage[e] for e in batch.get("usage_events", []) if e in usage]
        tokens = Counter()
        for m in measurements:
            vals = m.get("total_tokens")
            if vals is None:
                vals = m.get("input_tokens", m.get("prompt_tokens", 0)) + m.get("output_tokens", m.get("completion_tokens", 0))
            tokens[m["role"]] += vals
        sub = "; ".join(f"{label}: {tokens[role]}" for role, label in (("main", "основной агент"), ("answer", "ответы"), ("analyze", "разбор")) if role in tokens)
        complete_sub = all(role in tokens for role in ("main", "answer")) and ("analyze" in tokens or not batch.get("misses", 0))
        if not complete_sub:
            sub = (sub + "; " if sub else "") + "неполный учёт"
            incomplete = True
        api = 0
        api_complete = bool(records)
        sums = defaultdict(float)
        unknown = False
        for record in records:
            vals = record.get("usage", {})
            total = vals.get("total_tokens")
            if total is None and "input_tokens" in vals and "output_tokens" in vals:
                total = vals["input_tokens"] + vals["output_tokens"]
            if total is None and ("prompt_tokens" in vals and "completion_tokens" in vals):
                total = vals["prompt_tokens"] + vals["completion_tokens"]
            if total is None:
                api_complete = False
            else:
                api += total
            if record.get("cost"):
                sums[record["cost"]["currency"]] += record["cost"]["amount"]
            else:
                unknown = True
        api_label = str(api) if api_complete else (f"{api}; неполный учёт" if api else "не доступны")
        cost_label = "; ".join(f"{value:.6f} {currency}" for currency, value in sorted(sums.items()))
        if unknown or not records:
            cost_label = (cost_label + "; " if cost_label else "") + "стоимость недоступна" + (" для части обращений" if sums else "")
        incomplete |= not api_complete
        out.append(f"| {batch['id']} | {cell(sub)} | {cell(api_label)} | {cell(cost_label)} |")
    if not batches:
        out.append("| Порции ещё не выполнялись | не доступны | не доступны | стоимость недоступна |")
    currencies = defaultdict(float)
    for call in calls:
        if call.get("cost"):
            currencies[call["cost"]["currency"]] += call["cost"]["amount"]
    if currencies:
        amount = "; ".join(f"{value:.6f} {currency}" for currency, value in sorted(currencies.items()))
        out += ["", "Всего известной стоимости проверок: " + amount + ("; стоимость части обращений недоступна." if any(not c.get("cost") for c in calls) else ".")]
    else:
        out += ["", "Итоговая стоимость недоступна."]
    if incomplete:
        out += ["", "Учёт неполный: окружение или поставщик сообщили не все метрики. Отсутствующие значения не оценивались."]
    return out


def render_report(settings, store):
    info = collect_patterns(settings, store)
    plan = info["plan"]
    marks = store.read("marks.json")
    batches = store.read("batches.json")["batches"]
    done = sum(s["status"] == "готов" and not s["stale"] for s in plan["sources"])
    rows = result_rows(store, plan)
    object_limits = sorted({lim for _, r in rows for lim in r.get("coverage", {}).get("limitations", [])})
    losses = sum(p["cases"] for p in info["patterns"])
    out = ["# Аудит сохранности содержания", "", f"Итерация: {readable(store.name)}", "", "## Сводка", "",
           f"Проверено источников: {done} из {len(plan['sources'])}. Осталось: {len(plan['sources']) - done}.",
           f"Установлено содержательных потерь: {losses}. Содержание есть, но не найдено: {len(info['retrieval'])}.",
           f"Спорных случаев, исключённых из подсчёта: {info['disputed']}.",
           f"Недостающие сведения найдены в другом источнике: частично — {sum(c['found_in_other_source'] == 'найдено частично' for c in info['other_source'])}, полностью — {sum(c['found_in_other_source'] == 'найдено полностью' for c in info['other_source'])}. Это отдельный признак, не дополнительный промах.", "",
           "Результат описывает проверенные вопросы, а не все возможные потери. Качество конвертации не оценивалось."]
    if any(isinstance(c["found_in_other_source"], bool) for c in info["cases"]):
        out += ["", "Есть отметки другого источника по старому правилу. Их содержательное покрытие не установлено; в число частичных/полных находок они не включены."]
    if object_limits:
        out += ["", "Ограничения чтения исходных материалов:", *["- " + readable(lim) for lim in object_limits]]
    if any(b.get("incomplete") for b in batches):
        out += ["", "Некоторые порции остановлены до завершения. Они не являются полной проверкой пяти источников."]
    if not plan["discovery_complete"]:
        out += ["", "Охват неполон: некоторые страницы или связи с источниками не удалось разобрать. Это ограничивает выводы."]
    if info["changes"]:
        out += ["", "Есть изменившиеся источники или страницы. Старые результаты сохранены ниже, но не включены в актуальную таблицу; повторная проверка автоматически не выполнялась."]
    out += ["", "## Паттерны содержательных потерь", "", *table_lines(info["patterns"]), "", "### Конвертированные источники", ""]
    converted = []
    for row in info["patterns"]:
        reasons = Counter(c["reason"] for c in info["cases"] if c["converted"] and c["loss_type"] == row["loss_type"] and c["reason"] != "есть, но не найдено")
        converted.append({**row, "converted_reasons": dict(reasons)})
    converted.sort(key=lambda r: (-r["converted_sources"], -r["converted_cases"], r["loss_type"]))
    out += table_lines(converted, True)
    out += ["", "### Содержание есть, но не найдено", "", "Эти случаи не увеличивают число содержательных потерь."]
    found = Counter(c["loss_type"] for c in info["retrieval"])
    out += [f"- {readable(k)}: {v}." for k, v in sorted(found.items())] or ["Таких случаев нет."]
    out += ["", *expense_lines(store, batches)]
    by_source = {s["path"]: s for s in plan["sources"]}
    mappings = store.read("types.json")["mappings"]
    for batch in batches:
        out += ["", f"## Порция {batch['id']}", "", "Завершена." if batch["closed"] else "Выполнение ещё не завершено."]
        if "resumes" in batch:
            out += ["", f"Продолжение неполной порции {batch['resumes']}. Используются прежние проверки; новых платных запросов нет."]
        if batch.get("summary"):
            out += ["", readable(batch["summary"])]
        for path in batch["sources"]:
            source = by_source[path]
            # Исторический результат порции не подменяется более новым пересчётом.
            archived = "batch-results/" + str(batch["id"]) + "/" + store.key(path) + ".json"
            name = archived if store.exists(archived) else result_name(store, path)
            out += ["", f"### {readable(source['label'])}"]
            if not store.exists(name):
                out += ["", "Проверка не завершена."]
                continue
            result = store.read(name)
            if result["batch_id"] != batch["id"]:
                out += ["", f"В этой порции результат не сохранён. Результат относится к порции {result['batch_id']}."]
                continue
            out += ["", "Источник: конвертирован." if result["converted"] else "Подтверждённого происхождения из конвертации нет.", readable(result["coverage_note"])]
            if source["stale"]:
                out += ["Результат требует обновления и исключён из актуального подсчёта."]
            questions = {q["question_id"]: q for q in result["questions"]}
            answers = {a["question_id"]: a for a in result["answers"]}
            if not result["analyses"]:
                out += ["", "В проверенных вопросах промахов не выявлено."]
            for analysis in result["analyses"]:
                qid = analysis["question_id"]
                key = case_id(path, qid, result["batch_id"])
                q, a = questions[qid], answers[qid]
                out += ["", f"<!-- audit-case:{key} -->", "#### Промах", "",
                        "Вопрос: " + readable(q["question"]), "", "Ожидаемый ответ: " + readable(q["expected_answer"]), "",
                        "Ответ агента: " + readable(a["answer"]), "", "Причина: " + readable(analysis["reason"]),
                        "Тип потери: " + readable(mappings.get(key, analysis["loss_type"])),
                        "Основание: " + readable(analysis["explanation"])]
                evidence = analysis["evidence"] or a["evidence"]
                out.append("Страница и раздел: " + ("; ".join(readable(e["title"]) + " — " + readable(e["section"]) for e in evidence) if evidence else "в связанных страницах место не установлено"))
                found = analysis["found_in_other_source"]
                if isinstance(found, bool):
                    out.append("Отметка другого источника сделана по старому правилу; полнота найденных сведений не установлена.")
                else:
                    out.append("Недостающие сведения в другом источнике: " + found + ".")
                if analysis["loss_type"] == "другое":
                    out.append("Описание: " + readable(analysis.get("other_description")))
                out += ["Спорный: " + ("да" if marks.get(key) else "нет"), "<!-- /audit-case -->"]
    store.write_text("report.md", "\n".join(out) + "\n")
    store.write("patterns.json", {k: v for k, v in info.items() if k != "plan"})
    return {"report_path": str(store.path("report.md")), "done": done, "remaining": len(plan["sources"]) - done,
            "losses": losses, "retrieval": len(info["retrieval"])}


def close_batch(settings, store, summary, new_types=None, mappings=None, usage=None, stop_incomplete=False):
    read_disputed_marks(store)
    info = check_versions(settings, store)
    state = store.read("batches.json")
    batch = next((b for b in state["batches"] if not b["closed"]), None)
    require(batch is not None, "Нет открытой порции")
    sources = [s for s in info["plan"]["sources"] if s["path"] in batch["sources"]]
    require(stop_incomplete or all(s["status"] == "готов" and not s["stale"] for s in sources), "Порция ещё не завершена")
    type_state = store.read("types.json")
    for name in new_types or []:
        text(name, "new_type")
        if name not in type_state["types"]:
            type_state["types"].append(name)
    others = {case_id(s["path"], a["question_id"], r["batch_id"] ) for s, r in result_rows(store, info["plan"])
              for a in r["analyses"] if r["batch_id"] == batch["id"] and a["loss_type"] == "другое"}
    for key, kind in (mappings or {}).items():
        require(key in others and kind in type_state["types"], "Неверное объединение случаев другое")
        type_state["mappings"][key] = kind
    require(stop_incomplete or others <= set(type_state["mappings"]), "Случаи другое нужно содержательно объединить после порции")
    store.write("types.json", type_state)
    record = store.remember_usage(usage)
    events = set(batch.get("usage_events", []))
    if record.get("available"):
        events.add(record["event_id"])
    misses = 0
    for s, result in result_rows(store, info["plan"]):
        if result["batch_id"] != batch["id"]:
            continue
        misses += len(result["analyses"])
        for r in (result.get("usage"), store.read("checks/" + store.key(s["path"]) + ".json").get("usage")):
            if r and r.get("available"):
                events.add(r["event_id"])
        store.write("batch-results/" + str(batch["id"]) + "/" + store.key(s["path"]) + ".json", result)
    batch.update(closed=True, summary=text(summary, "summary"), usage_events=sorted(events), misses=misses,
                 incomplete=bool(stop_incomplete))
    store.write("batches.json", state)
    return render_report(settings, store)
