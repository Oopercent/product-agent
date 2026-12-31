"""Протокол wiki_ro и квитанции о доставке материалов модели."""
from __future__ import annotations

import json
from pathlib import Path

from wikicore.base.fsutil import sha256_bytes

OPERATIONS = ("wiki_page_list", "wiki_page_search", "wiki_graph_read", "wiki_page_read")
SERVER_NAME = "wiki_ro"
DESCRIPTIONS = {
    "wiki_page_list": "Список страниц wiki с заголовком, статусом, синонимами, sha256; "
                      "фильтры kind (DEF, CON, ENT, SUM, CMP, SYN, overview) и status. "
                      "Только чтение.",
    "wiki_page_read": "Возвращает status, superseded_by, open_comparisons и "
                      "approval_check полной версии. Для approved success=true при совпадении "
                      "с эталоном и отсутствии проблем со ссылками на решения. Прочитать "
                      "страницу wiki (или служебный файл index.md, log.md, "
                      "SOURCES.md, graph.json) с номерами строк и sha256 всего файла. range — "
                      "{start_line, end_line}, полуоткрытый, с 1. Длинный ответ продолжается по "
                      "continuation. С max_chars (1–32000) text — исходный фрагмент, span — "
                      "точные границы. Для продолжения передай continuation в cursor с "
                      "теми же параметрами.",
    "wiki_page_search": "Каждое совпадение содержит status, superseded_by и "
                        "open_comparisons. В approval_checks — сверки для выданных approved по "
                        "пути страницы. Буквальный поиск подстроки по страницам wiki без регулярных "
                        "выражений, без учёта регистра; до 50 совпадений на ответ с соседними "
                        "строками и sha256 страницы. max_chars (1–32000) ограничивает суммарный "
                        "текст с соседями. read_ref — аргументы wiki_page_read от совпадения. "
                        "Для следующих совпадений передай continuation в cursor.",
    "wiki_graph_read": "Граф wiki по текущим файлам: страницы, рёбра links, cites, "
                       "superseded_by; detail=sections — заголовки, detail=model — элементы и связи C4. query — "
                       "поиск по имени, заголовку, синонимам; page — от страницы; hops 0–3. "
                       "Только чтение.",
}


# квитанции для checker

def read_receipts(path, attempt_id: str) -> dict:
    """Квитанции попытки: {receipts, problems}. Чужая попытка и битые строки — проблемы."""
    p = Path(path)
    out = {"receipts": [], "problems": []}
    if not p.exists():
        return out
    try:
        text = p.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        out["problems"].append(f"файл квитанций не читается ({type(e).__name__})")
        return out
    seqs = set()
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError:
            out["problems"].append(f"строка {n}: не JSON (оборванная запись?)")
            continue
        if not isinstance(r, dict) or r.get("attempt_id") != attempt_id:
            out["problems"].append(f"строка {n}: квитанция чужой попытки")
            continue
        if r.get("op") not in OPERATIONS or r.get("seq") in seqs:
            out["problems"].append(f"строка {n}: неизвестная операция или повтор номера")
            continue
        seqs.add(r.get("seq"))
        out["receipts"].append(r)
    return out


def journal_view(receipts: list[dict]) -> list[dict]:
    """Квитанции для журнала проверок: версии и границы выдачи без текста фрагментов."""
    out = []
    for r in receipts:
        item = {k: r.get(k) for k in ("seq", "receipt_id", "op", "args", "status",
                                      "error_code", "served_chars", "delivered", "matched_by")
                if k in r}
        if r.get("op") == "wiki_graph_read":
            item["graph_sha256"] = r.get("graph_sha256")
            item["nodes"] = len(r.get("nodes") or [])
        elif r.get("op") == "wiki_page_list":
            item["pages"] = len(r.get("pages") or [])
        else:
            item["pages"] = [{k: p.get(k) for k in ("page", "sha256", "total_lines",
                                                     "start_line", "end_line", "line",
                                                     "fragment_sha256", "span") if k in p}
                             for p in r.get("pages") or []]
        out.append(item)
    return out


def fragments(receipts: list[dict]) -> list[dict]:
    """Выданные фрагменты текста (чтение строк и совпадения поиска) успешных вызовов,
    доставку которых клиент не опроверг."""
    out = []
    for r in receipts:
        if r.get("status") != "ok" or r.get("delivered") is False:
            continue
        if r.get("op") not in ("wiki_page_read", "wiki_page_search"):
            continue
        for p in r.get("pages") or []:
            if "span" in p and (r.get("delivered") is not True or not p.get("fragment")):
                # The receipt still documents what the server sent in journal_view.
                continue
            frag = p.get("fragment")
            if not isinstance(frag, str) or not isinstance(p.get("page"), str):
                continue
            if sha256_bytes(frag.encode("utf-8")) != p.get("fragment_sha256"):
                continue
            if "start_line" in p and "end_line" in p:
                lines = [p.get("start_line"), p.get("end_line")]
            else:
                line = p.get("line") or 0
                lines = [max(1, line - 1), line + 2]
            out.append({"page": p["page"], "sha256": p.get("sha256"), "lines": lines,
                        "receipt_seq": r.get("seq"), "receipt_id": r.get("receipt_id"),
                        "op": r["op"], **({"span": p["span"]} if "span" in p else {}),
                        "delivered": r.get("delivered"), "text": frag})
    return out


def read_location(read):
    keys = ("page", "sha256", "lines", "receipt_seq", "receipt_id", "op", "delivered", "span")
    return {key: read[key] for key in keys if key in read}


def review_reads(reply, scope, target_id, review_id):
    """Текст фрагментов остаётся в памяти, квитанции пишутся вместе с исходом попытки."""
    tr = reply.tool_receipts or {"receipts": [], "problems": ["квитанции не получены"],
                                 "client_calls": [], "attempt_id": None}
    reads = fragments(tr["receipts"])
    pages = sorted({(f["page"], f["sha256"]) for f in reads})
    record = {"type": "attempt", "event": "wiki_reads", "scope": scope,
              "target_id": target_id, "review_id": review_id, "attempt_id": tr.get("attempt_id"),
              "receipts": journal_view(tr["receipts"]), "receipt_problems": tr["problems"][:20],
              "client_calls": len(tr["client_calls"]),
              "pages_read": [{"page": p, "sha256": h} for p, h in pages]}
    return reads, record


def page_key(name) -> str | None:
    """Имя страницы в форме wiki/<имя>.md для сопоставления ссылки замечания с выдачей."""
    if not isinstance(name, str) or not name.strip():
        return None
    n = name.strip().replace("\\", "/")
    if n.startswith("wiki/"):
        n = n[5:]
    if "/" in n or n.startswith("."):
        return None
    if not n.endswith((".md", ".json")):
        n += ".md"
    return "wiki/" + n


def match_delivery(receipts: list[dict], calls: list[dict]) -> None:
    """Отметить delivered у квитанций по событиям mcp_tool_call потока --json.

    calls — [{server, tool, status, receipt_id}] в порядке потока. Сначала квитанция
    сопоставляется с событием по receipt_id (той же операции; номер, встреченный в событиях
    дважды, не используется) — matched_by="receipt_id". Квитанции без такого события
    сопоставляются по порядку только с событиями, где номера нет вовсе (k-я квитанция
    операции X ↔ k-й вызов X без номера) — matched_by="order"; при параллельных
    одноимённых вызовах такой порядок может ошибаться. delivered=True при статусе
    completed, False — если клиент отметил ошибку, None — если события или статуса нет.
    """
    mine = [c for c in calls if c.get("server") == SERVER_NAME]
    counts: dict[str, int] = {}
    for c in mine:
        if c.get("receipt_id"):
            counts[c["receipt_id"]] = counts.get(c["receipt_id"], 0) + 1
    by_id = {c["receipt_id"]: c for c in mine
             if c.get("receipt_id") and counts[c["receipt_id"]] == 1}
    no_id: dict[str, list[dict]] = {}
    for c in mine:
        if not c.get("receipt_id"):
            no_id.setdefault(c.get("tool"), []).append(c)
    used: dict[str, int] = {}

    def mark(r, status, how):
        r["delivered"] = True if status == "completed" else (
            None if status is None else False)
        r["matched_by"] = how

    for r in sorted(receipts, key=lambda x: x.get("seq") or 0):
        c = by_id.get(r.get("receipt_id")) if r.get("receipt_id") else None
        if c is not None and c.get("tool") == r.get("op"):
            mark(r, c.get("status"), "receipt_id")
            continue
        k = used.get(r["op"], 0)
        lst = no_id.get(r["op"]) or []
        if k < len(lst):
            used[r["op"]] = k + 1
            mark(r, lst[k].get("status"), "order")
        else:
            mark(r, None, None)
