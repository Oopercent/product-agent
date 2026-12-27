"""Parse the C4 tables in an already-read catalogue snapshot."""
from collections import defaultdict
from datetime import date
import re

from .markdown import FENCE_RE, WIKILINK_RE
from .errors import OpError

FIELDS = "Поля"
FLOW = "Потоки"
USE = "Пользуется"
PROOF = "Свидетельства"
HEADERS = {
    FIELDS: ["Поле", "Значение"],
    FLOW: ["Ключ", "Куда", "Что передаёт", "Назначение по источнику", "Способ", "Статус", "Описанность"],
    USE: ["Ключ", "Система", "Для чего", "Статус"],
    PROOF: ["Что подтверждает", "Дата состояния", "Цитата"],
}


def issue(page, line, problem, severity="error", check="c4"):
    return dict(page=page, line=line, problem=problem, severity=severity, check=check)


def cells(line):
    # A wikilink (including its optional alias) occupies one table cell.
    tokens = re.findall(r"\[\[.*?\]\]|\\\||[^|\\\[]+|.", line.strip()[1:-1])
    row = [""]
    for token in tokens:
        if token == "|":
            row.append("")
        else:
            row[-1] += token.replace(r"\|", "|")
    return [s.strip() for s in row]


def tables(name, lines, headings, errors):
    result = defaultdict(list)
    for section, start, end in headings:
        if section not in HEADERS or section in result:
            errors.append(issue(name, start, "неизвестная или повторная таблица: " + section))
            continue
        result[section] = data = []
        rows = []
        fence = None
        for line in range(start + 1, end):
            raw = lines[line - 1]
            mark = FENCE_RE.match(raw)
            if fence:
                if raw.strip() == (mark[1] if mark else None) and mark[1].startswith(fence):
                    fence = None
            elif mark:
                fence = mark[1]
            elif raw.strip() and not raw.startswith(("    ", "\t")):
                if not raw.strip().startswith("|") or not raw.strip().endswith("|"):
                    errors.append(issue(name, line, "ожидалась строка таблицы " + section))
                else:
                    rows.append((line, cells(raw)))
        header = HEADERS[section]
        if len(rows) < 2 or rows[0][1] != header or len(rows[1][1]) != len(header) or not all(
                re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1][1]):
            errors.append(issue(name, start, "неверный заголовок таблицы " + section))
            continue
        for line, row in rows[2:]:
            if len(row) != len(header):
                errors.append(issue(name, line, "неверное число ячеек: " + section))
            else:
                data.append((line, row))
    return result


def target(value):
    m = WIKILINK_RE.fullmatch(value)
    return m[1].removesuffix(".md") if m and not m[2] else None


def read_element(name, page, text, heading, cfg, errors):
    from .lintcheck import CITE_RE
    start = heading.position
    end = len(text.splitlines()) + 1
    sections = [(FIELDS, start)]
    for h in page.headings:
        if h.position <= start:
            continue
        if h.level <= 2:
            end = h.position
            break
        sections.append((h.text if h.level == 3 else "", h.position))
    tab = tables(name, text.splitlines(), [(s, line, next_line) for (s, line), next_line
                 in zip(sections, [n for _, n in sections[1:]] + [end])], errors)
    fields = {}
    for line, (field, val) in tab[FIELDS]:
        if field in fields:
            errors.append(issue(name, line, "повтор поля " + field))
            return
        fields[field] = val
    kind = fields.get("Тип")
    expected = {"Тип", "Статус", "Внешняя"}
    if kind == "контейнер":
        expected.update(("Родитель", "Технология"))
    if (set(fields) != expected or kind not in cfg["element_types"]
            or fields["Статус"] not in cfg["statuses"] or fields["Внешняя"] not in ("да", "нет")
            or kind == "контейнер" and not (target(fields["Родитель"]) and fields["Технология"])):
        errors.append(issue(name, start, "неверный набор полей или значение элемента"))
        return
    key = "e_" + name.split("-")[1]
    section = USE if kind == "роль" else FLOW
    for required in (PROOF, section):
        if required not in tab:
            errors.append(issue(name, start, "отсутствует таблица " + required))
    if (FLOW if kind == "роль" else USE) in tab:
        errors.append(issue(name, start, "таблица связей не соответствует типу элемента"))
    records = {}
    for line, row in tab[section]:
        rid, dest, label = row[:3]
        status = row[3] if section == USE else row[5]
        if (rid in records or not re.fullmatch(cfg["row_key_pattern"], rid) or not label
                or not target(dest) or status not in cfg["statuses"]
                or section == FLOW and (row[4] not in cfg["methods"] or row[6] not in cfg["described"])):
            errors.append(issue(name, line, "повтор ключа или неверное значение в строке связи"))
            continue
        edge = dict(key=f"{key}/{rid}", type="c4_uses" if section == USE else "c4_flow",
                    to=target(dest), label=label, status=status, line=line, evidence=[])
        edge["from"] = key
        if section == FLOW:
            edge.update(purpose=row[3], method=row[4], described=row[6])
        records[rid] = edge
    evidence = []
    prefix = "пользуется " if kind == "роль" else "поток "
    for line, (subject, when, citation) in tab[PROOF]:
        try:
            if when and date.fromisoformat(when).isoformat() != when:
                raise ValueError
        except ValueError:
            errors.append(issue(name, line, "неверная дата состояния"))
            continue
        match = CITE_RE.fullmatch(citation)
        if not match or not match[2].strip() or not match[3].strip():
            errors.append(issue(name, line, "ожидалась цитата со страницей-саммари, местом и выдержкой"))
            continue
        ev = dict(line=line, subject=subject, date=when, citation=citation)
        if subject in ("статус", "технология", "родитель") and subject.capitalize() in fields:
            evidence.append(ev)
            continue
        rid, sep, column = subject.removeprefix(prefix).partition(": ")
        if (not subject.startswith(prefix) or rid not in records
                or sep and (section != FLOW or column not in HEADERS[FLOW][1:])):
            errors.append(issue(name, line, "свидетельство указывает на неизвестное поле или связь"))
            continue
        records[rid]["evidence"].append(ev)
    if fields["Статус"] != cfg["unknown_value"] and not any(e["subject"] == "статус" for e in evidence):
        errors.append(issue(name, start, "нет свидетельства статуса элемента"))
        return
    edges = []
    for rid, edge in records.items():
        subjects = {ev["subject"] for ev in edge["evidence"]}
        if prefix + rid not in subjects or edge.get("purpose") and prefix + rid + ": Куда" not in subjects:
            errors.append(issue(name, edge["line"], "нет обязательного свидетельства связи " + rid))
        else:
            edges.append(edge)
    node = dict(key=key, page=name[:-3], name=page.title or name[:-3], type=kind,
                external=fields["Внешняя"] == "да", technology=fields.get("Технология"),
                status=fields["Статус"], evidence=evidence)
    return node, target(fields.get("Родитель", "")), start, edges


def build(parsed, texts, cfg, diagnostics):
    elements = {}
    for name, page in parsed.items():
        if not page:
            continue
        heads = [h for h in page.headings if h.level == 2 and h.text == cfg.get("section_heading", "Модель C4")]
        if not heads:
            continue
        if not cfg:
            raise OpError("dependency_unavailable", "нужна версия lint.yaml с разделом c4", "lint.yaml")
        if not name.startswith("ENT-") or len(heads) != 1:
            diagnostics.append(issue(name, heads[0].position, "раздел допустим один раз и только у ENT"))
            continue
        if page.meta.get("status") not in ("draft", "approved"):
            continue
        element = read_element(name, page, texts[name], heads[0], cfg, diagnostics)
        if element:
            elements[name[:-3]] = element
    valid = {}
    edges = []
    for page, (node, parent, line, _) in elements.items():
        if parent:
            dest = elements.get(parent)
            if not dest or dest[0]["type"] != "система" or (
                    node["status"] == "работает" and dest[0]["status"] == "прекращена"):
                diagnostics.append(issue(page + ".md", line, "недопустимый родитель или статус контейнера"))
                continue
            edges.append({"key": node["key"] + "/@parent", "from": node["key"], "to": dest[0]["key"],
                          "type": "c4_parent", "evidence": [e for e in node["evidence"] if e["subject"] == "родитель"]})
        valid[page] = node
    connected = set()
    for page, node in valid.items():
        for edge in elements[page][3]:
            dest = valid.get(edge["to"])
            if not dest or dest["type"] == "роль" or edge["type"] == "c4_uses" and dest["type"] != "система":
                diagnostics.append(issue(page + ".md", edge["line"], "недействительный конец связи: " + edge["to"]))
                continue
            edge["to"] = dest["key"]
            error = False
            for end in (node, dest):
                if edge["status"] != "работает" or end["status"] not in ("планируется", "прекращена"):
                    continue
                dates = {ev["date"] for ev in end["evidence"] if ev["subject"] == "статус" and ev["date"]}
                flow_dates = {ev["date"] for ev in edge["evidence"] if ": " not in ev["subject"] or ev["subject"].endswith(": Статус")}
                same = bool(dates and flow_dates and max(dates) == max(flow_dates))
                diagnostics.append(issue(page + ".md", edge["line"], "противоречие статусов связи и элемента",
                                         "error" if same else "note"))
                error |= same
            if not error:
                edges.append(edge)
                connected.update((node["key"], dest["key"]))
    for page, node in valid.items():
        if node["key"] not in connected:
            diagnostics.append(issue(page + ".md", elements[page][2], "изолированный элемент", "note"))
    return {"nodes": sorted(valid.values(), key=lambda n: n["key"]),
            "edges": sorted(edges, key=lambda e: e["key"])}

