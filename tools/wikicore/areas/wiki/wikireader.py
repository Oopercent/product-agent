"""Чтение wiki для второго мнения и консультации через Codex CLI.

Только четыре операции: wiki_page_list, wiki_page_search, wiki_graph_read, wiki_page_read.
Обработчики — те же функции pageread, что у сервера проекта. Реестр сервера строится из
этих четырёх имён и ничего другого не регистрирует. Записи в базу нет: ни wiki, ни журнала
проверок, ни log. Единственный файл, который пишет процесс, — файл квитанций попытки во
временной папке checker (путь передаёт checker аргументом запуска, модель его не выбирает).

Квитанция (одна строка JSONL на вызов):
  attempt_id, seq, op, args (короткая копия аргументов), status (ok | error | refused),
  error_code, served_chars, pages — что выдано:
    read   — page, sha256 версии, total_lines, start_line, end_line (полуоткрытый),
             fragment_sha256 и fragment (текст строк без номеров);
    search — по каждому совпадению page, sha256, line и fragment (строка с соседними);
    list   — page, sha256 (без текста);
    graph  — graph_sha256 и имена узлов (без текста).
Текст фрагментов нужен checker только для сверки цитат в пределах попытки; в журнал
проверок он не переносится. Версия и текст берутся из одного снимка файла.

receipt_id — уникальный номер квитанции. Сервер пишет его
в квитанцию и возвращает верхним полем receipt_id результата операции. checker находит его
в завершённом событии mcp_tool_call потока --json и сопоставляет доставку по номеру, а не
по порядку вызовов.

Бюджет выдачи: суммарный объём ответов попытки в символах (budget_chars). Вызов, который
превысил бы бюджет, получает отказ limit_exceeded без данных.
"""
from __future__ import annotations

import json
import secrets
import threading
from pathlib import Path

from wikicore.base.errors import OpError, run_op
from wikicore.base.fsutil import append_line, sha256_bytes
from wikicore.external.wikiro import OPERATIONS

MAX_ARG_CHARS = 300
DEFAULT_BUDGET_CHARS = 200_000


def _short(v):
    if isinstance(v, str):
        return v[:MAX_ARG_CHARS]
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    try:
        s = json.dumps(v, ensure_ascii=False)
    except (TypeError, ValueError):
        return type(v).__name__
    return json.loads(s) if len(s) <= MAX_ARG_CHARS else s[:MAX_ARG_CHARS]


def _unnumber(text: str) -> list[str]:
    out = []
    for ln in text.split("\n") if text else []:
        _, sep, rest = ln.partition("\t")
        out.append(rest if sep else ln)
    return out


class WikiReader:
    """Четыре операции чтения и учёт выданного для одной попытки."""

    def __init__(self, root, *, receipts_path=None, attempt_id: str = "local",
                 budget_chars: int = DEFAULT_BUDGET_CHARS, rules_path=None, persistent=False):
        self.persistent = persistent
        from .project_base import Ctx
        root = Path(root)
        self.ctx = Ctx(root, rules_path or root / "workspace" / "config" / "lint.yaml")
        self.receipts_path = Path(receipts_path) if receipts_path else None
        self.attempt_id = attempt_id
        self.budget_chars = int(budget_chars)
        self.used_chars = 0
        self.seq = 0
        self._lock = threading.Lock()

    # вызов
    def call(self, op: str, **args) -> dict:
        if op not in OPERATIONS:
            # Сервер такие имена не регистрирует; защита на случай прямого вызова ядра.
            raise OpError("unknown_operation", "операция не входит в wiki_ro", op)
        from . import pageread
        fn = getattr(pageread, op)
        with self._lock:
            self.seq += 1
            seq = self.seq
            if op == "wiki_page_read":
                out = run_op(fn, self.ctx, args.get("page"), args.get("range"),
                             args.get("max_chars"), args.get("cursor"))
            elif op == "wiki_page_search":
                out = run_op(fn, self.ctx, args.get("literal"), args.get("scope"),
                             args.get("cursor"), args.get("max_chars"))
            elif op == "wiki_page_list":
                out = run_op(fn, self.ctx, args.get("kind"), args.get("status"),
                             args.get("cursor"))
            else:
                out = run_op(fn, self.ctx, args.get("query"), args.get("page"),
                             args.get("detail", "pages"), args.get("hops", 1),
                             args.get("max_heading_level"), args.get("cursor"))
            receipt_id = f"R{seq}-{secrets.token_hex(6)}"
            size = len(json.dumps(out, ensure_ascii=False))
            if self.persistent:
                if size > 1_000_000:
                    return {"outcome": "not_applied", "error": {"code": "limit_exceeded",
                            "message": "ответ больше 1 000 000 символов, уточните запрос"}}
                return out
            receipt = {"attempt_id": self.attempt_id, "seq": seq, "receipt_id": receipt_id,
                       "op": op,
                       "args": {k: _short(v) for k, v in args.items() if v is not None}}
            if out.get("error"):
                receipt.update(status="error", error_code=out["error"].get("code"),
                               served_chars=size, pages=[])
            elif self.used_chars + size > self.budget_chars:
                out = {"outcome": "not_applied",
                       "error": {"code": "limit_exceeded",
                                 "message": "исчерпан объём чтения wiki для этой проверки "
                                            f"({self.used_chars} из {self.budget_chars} "
                                            "символов); данные не выданы"}}
                size = len(json.dumps(out, ensure_ascii=False))
                receipt.update(status="refused", error_code="limit_exceeded",
                               served_chars=size, pages=[])
            else:
                receipt.update(status="ok", served_chars=size,
                               **self._served(op, out.get("data") or {}))
            self.used_chars += size
            self._write(receipt)
            return {**out, "receipt_id": receipt_id}

    def _served(self, op: str, data: dict) -> dict:
        if op == "wiki_page_read":
            frag = data["text"] if "span" in data else "\n".join(_unnumber(data["text"]))
            return {"pages": [{"page": data.get("page"), "sha256": data.get("sha256"),
                               "total_lines": data.get("total_lines"),
                               "start_line": data.get("start_line"),
                               "end_line": data.get("end_line"),
                               **({"span": data["span"]} if "span" in data else {}),
                               "fragment_sha256": sha256_bytes(frag.encode("utf-8")),
                               "fragment": frag}]}
        if op == "wiki_page_search":
            pages = []
            for m in data.get("matches") or []:
                if "span" in m:
                    span = m["span"]
                    bounds = {"span": span, "start_line": span["start_line"],
                              "end_line": span["last_line"] + 1}
                    frag = m["text"]
                else:
                    bounds = {"start_line": m["line"] - int(m["before"] is not None),
                              "end_line": m["line"] + 1 + int(m["after"] is not None)}
                    frag = "\n".join(x for x in (m["before"], m["text"], m["after"])
                                     if x is not None)
                pages.append({"page": m.get("page"), "sha256": m.get("sha256"),
                              "line": m.get("line"), **bounds,
                              "fragment_sha256": sha256_bytes(frag.encode("utf-8")),
                              "fragment": frag})
            return {"pages": pages}
        if op == "wiki_page_list":
            return {"pages": [{"page": p.get("page"), "sha256": p.get("sha256")}
                              for p in data.get("pages") or []]}
        return {"graph_sha256": data.get("graph_sha256"),
                "nodes": [n.get("name") for n in data.get("nodes") or []], "pages": []}

    def _write(self, receipt: dict) -> None:
        if self.receipts_path is None:
            return
        line = json.dumps(receipt, ensure_ascii=False) + "\n"
        append_line(self.receipts_path, line)
