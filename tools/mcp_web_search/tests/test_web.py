"""Проверки веб-сервера: запись до ответа, тип материала, фильтры, чтение, сверка.

Подставной post; реальный шлюз не вызывается. Временный корень.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent

import httpx  # noqa: E402

from wikicore.areas.web import web_record_store as S  # noqa: E402
from wikicore.areas.web import web_search as W  # noqa: E402
from wikicore.base.errors import OpError  # noqa: E402
from wikicore.base import fsutil  # noqa: E402
from mcp_web_search.web_search_server import build_server, TOOL_DOC  # noqa: E402

FAILS: list[str] = []
COUNT = 0
KEY_ENV = "AGENT_TEST_WEB_KEY"
KEY = "sk-test-SECRET-1234567890"


def check(name, cond, detail=""):
    global COUNT
    COUNT += 1
    if not cond:
        FAILS.append(name)
        print(f"FAIL {name} {detail}"[:2500])


class Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._b = body

    def json(self):
        if isinstance(self._b, Exception):
            raise self._b
        return self._b


CONTENT = """Рынок вырос на 12% [1], по данным регулятора [2].

```product-agent-sources
[{"n": 1, "material_type": "профильное издание"}, {"n": 2, "material_type": "официальная статистика"}]
```
"""


def api_body(content=CONTENT, citations=("https://a.example/x", "https://b.example/y", "https://c.example/z")):
    return {"id": "r1", "model": "m",
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "citations": list(citations),
            "search_results": [{"url": "https://a.example/x", "title": "A", "date": "2026-10-01"}]}


class Poster:
    def __init__(self, resp=None, exc=None):
        self.calls = []
        self.resp = resp if resp is not None else Resp(200, api_body())
        self.exc = exc
        self.lock = threading.Lock()

    def __call__(self, url, json=None, headers=None, timeout=None):
        with self.lock:
            self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        if self.exc:
            raise self.exc
        return self.resp


def settings(filters=("search_recency_filter",)):
    return W.WebSettings("https://gw.example/api/v1", "vendor/search-model", KEY_ENV,
                         {"max_tokens": 4000}, 30, list(filters))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="product-agent-test-"))
    try:
        run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"checks: {COUNT}, failed: {len(FAILS)}")
    sys.exit(1 if FAILS else 0)


def all_text(root: Path) -> str:
    out = []
    for f in (root / "workspace/web_search_personal").rglob("*"):
        if f.is_file():
            out.append(f.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(out)


def run(tmp: Path):
    root = tmp / "vault"
    (root / "workspace/tasks/T-20261031-001").mkdir(parents=True)
    (root / "workspace/tasks/T-20261031-001/task_card.md").write_bytes("# T\n".encode())
    os.environ[KEY_ENV] = KEY
    store = S.RecordStore(root)
    check("default dir", store.web_root == (root / "workspace/web_search_personal").resolve())
    st = settings()
    tid = "T-20261031-001"

    # разбор типа материала
    types, prob = S.parse_material_types(CONTENT)
    check("parse types", types == {1: "профильное издание", 2: "официальная статистика"}
          and prob is None, str(types))
    check("parse no block", S.parse_material_types("текст")[1] is not None)
    check("parse bad json", S.parse_material_types("```product-agent-sources\n[{\n```")[0] == {})
    check("strip block", "product-agent-sources" not in S.strip_sources_block(CONTENT))

    # обычный вызов
    p = Poster()
    r = W.search_and_record(tid, "Рост рынка облачных услуг в России 2026", None,
                            store=store, settings=st, post=p)
    check("run ok", r["outcome"] == "completed", str(r))
    d = r["data"]
    srcs = d["sources"]
    check("sources three", [s["n"] for s in srcs] == [1, 2, 3], str(srcs))
    check("material types", srcs[0]["material_type"] == "профильное издание" and
          srcs[1]["material_type"] == "официальная статистика" and
          srcs[2]["material_type"] == S.UNDETERMINED and
          srcs[2]["material_type_origin"] == "not_provided", str(srcs))
    check("warn undetermined", any("не определён" in w for w in r["warnings"]))
    check("answer stripped", "product-agent-sources" not in d["answer"] and "12%" in d["answer"])
    check("receipt has type", "тип: профильное издание" in d["receipt"])
    rec_path = root / d["path"]
    check("record path", d["path"].startswith("workspace/web_search_personal/2") and rec_path.is_file(),
          d["path"])
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    check("record task and sources", rec["task_id"] == tid and rec["schema_version"] == 3
          and rec["sources"] == srcs and rec["citation_link"] == S.LINK_NATIVE
          and rec["truncated"] is False)
    check("record sha", fsutil.record_sha256(rec) == rec["sha256"] == d["sha256"])
    body = p.calls[0]["json"]
    check("request body", body["model"] == "vendor/search-model" and body["max_tokens"] == 4000
          and "product-agent-sources" in body["messages"][0]["content"]
          and p.calls[0]["url"] == "https://gw.example/api/v1/chat/completions", str(body)[:300])
    check("key only in header", KEY in p.calls[0]["headers"]["Authorization"]
          and KEY not in json.dumps(body))
    led = (root / "workspace/web_search_personal/_ledger.jsonl").read_text(encoding="utf-8")
    check("ledger ok entry", f'"record_id":"{d["record_id"]}"' in led and '"task_id":"' + tid
          in led)

    # фильтры
    p2 = Poster()
    r = W.search_and_record(tid, "Запрос с фильтром давности", {"search_recency_filter": "week"},
                            store=store, settings=st, post=p2)
    check("verified filter passed", r["outcome"] == "completed" and
          p2.calls[0]["json"].get("search_recency_filter") == "week", str(r)[:300])
    p3 = Poster()
    r = W.search_and_record(tid, "Запрос с доменом", {"search_domain_filter": ["a.example"]},
                            store=store, settings=st, post=p3)
    check("unverified filter rejected", r["error"]["code"] == "invalid_argument" and not p3.calls,
          str(r))
    r = W.search_and_record(tid, "Запрос", {"unknown": 1}, store=store, settings=st, post=p3)
    check("unknown filter rejected", r["error"]["code"] == "invalid_argument" and not p3.calls)
    r = W.search_and_record(tid, "Запрос", {"search_recency_filter": "century"}, store=store,
                            settings=st, post=p3)
    check("bad filter value", r["error"]["code"] == "invalid_argument" and not p3.calls)

    # web_search_options: только search_type, только если отмечен проверенным
    r = W.search_and_record(tid, "Запрос pro", {"web_search_options": {"search_type": "pro"}},
                            store=store, settings=st, post=p3)
    check("search options unverified", r["error"]["code"] == "invalid_argument" and not p3.calls)
    st_wso = settings(("web_search_options",))
    for bad in ({"search_type": "deep"}, {"search_type": "pro", "x": 1}, "pro"):
        r = W.search_and_record(tid, "Запрос pro", {"web_search_options": bad}, store=store,
                                settings=st_wso, post=p3)
        check(f"search options bad {bad!r}", r["error"]["code"] == "invalid_argument"
              and not p3.calls, str(r))
    p5 = Poster()
    r = W.search_and_record(tid, "Запрос pro", {"web_search_options": {"search_type": "pro"}},
                            store=store, settings=st_wso, post=p5)
    check("search options sent", r["outcome"] == "completed" and
          p5.calls[0]["json"].get("web_search_options") == {"search_type": "pro"}, str(r)[:300])
    rec5 = json.loads((root / r["data"]["path"]).read_text(encoding="utf-8"))
    check("search options recorded", rec5["request"]["filters"] ==
          {"web_search_options": {"search_type": "pro"}}, str(rec5["request"]))
    rr5 = W.record_read(store, r["data"]["record_id"])
    check("read shows filters", rr5["data"]["filters"] ==
          {"web_search_options": {"search_type": "pro"}}, str(rr5["data"].get("filters")))
    check("tool doc search_type", "search_type" in TOOL_DOC and "usage" in TOOL_DOC)

    # usage: токены и стоимость в ответе поиска и при чтении
    ub = api_body()
    ub["usage"] = {"prompt_tokens": 314, "completion_tokens": 2660, "total_tokens": 2974,
                   "cost": 6.35, "prompt_tokens_details": {"cached_tokens": 0}}
    r = W.search_and_record(tid, "Запрос с usage", None, store=store, settings=st,
                            post=Poster(Resp(200, ub)))
    want = {"prompt_tokens": 314, "completion_tokens": 2660, "total_tokens": 2974, "cost": 6.35}
    check("usage in run", r["data"]["usage"] == want, str(r["data"].get("usage")))
    check("usage in read", W.record_read(store, r["data"]["record_id"])["data"]["usage"] == want)
    check("usage absent", d["usage"] is None if "usage" in d else False, str(d.get("usage")))

    # отклонённые запросы: не уходят и не пишутся
    before = (root / "workspace/web_search_personal/_ledger.jsonl").read_text(encoding="utf-8")
    for q, name in (("Напиши ivan@example.com", "email"), ("x" * 1001, "too long"),
                    ("  ", "empty"), ("+7 912 345 67 89", "phone")):
        r = W.search_and_record(tid, q, None, store=store, settings=st, post=p3)
        check(f"rejected {name}", r["error"]["code"] == "invalid_argument", str(r)[:200])
    check("rejected not sent", not p3.calls)
    check("rejected not logged", (root / "workspace/web_search_personal/_ledger.jsonl").read_text(
        encoding="utf-8") == before)
    r = W.search_and_record("T-20261031-999", "Запрос", None, store=store, settings=st, post=p3)
    check("task missing", r["error"]["code"] == "not_found" and not p3.calls)
    r = W.search_and_record("x", "Запрос", None, store=store, settings=st, post=p3)
    check("task bad id", r["error"]["code"] == "invalid_argument")

    # символы пути в запросе
    r = W.search_and_record(tid, "..\\..\\etc/passwd и C\x3a\\Windows", None, store=store,
                            settings=st, post=Poster())
    check("path chars ok", r["outcome"] == "completed" and
          (root / r["data"]["path"]).resolve().parent.parent == store.web_root, str(r)[:300])

    # ошибки API: без текста ответа, с журналом
    n_led = len((root / "workspace/web_search_personal/_ledger.jsonl").read_text(
        encoding="utf-8").splitlines())
    cases = [
        ("http 500", Poster(Resp(500, {"error": {"message": f"bad key {KEY}"}})),
         "dependency_unavailable", "not_applied"),
        ("not json", Poster(Resp(200, ValueError("x"))), "dependency_unavailable", "not_applied"),
        ("no content", Poster(Resp(200, {"choices": []})), "dependency_unavailable",
         "not_applied"),
        ("connect", Poster(exc=httpx.ConnectError("refused")), "dependency_unavailable",
         "not_applied"),
        ("timeout", Poster(exc=httpx.ReadTimeout("slow")), "outcome_unknown", "unknown"),
    ]
    for name, poster, ecode, outc in cases:
        r = W.search_and_record(tid, f"Запрос {name}", None, store=store, settings=st,
                                post=poster)
        check(f"api {name}", r["outcome"] == outc and r["error"]["code"] == ecode and
              "data" not in r, str(r))
    r = W.search_and_record(tid, "Запрос тайм-аут", None, store=store, settings=st,
                            post=Poster(exc=httpx.ReadTimeout("slow")))
    check("timeout paid warning", any("не повторять" in w for w in r.get("warnings", [])))
    lines = (root / "workspace/web_search_personal/_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    check("api failures logged", len(lines) == n_led + len(cases) + 1 and
          all(json.loads(x)["status"] == "failed" for x in lines[n_led:]))

    # нет ключа
    del os.environ[KEY_ENV]
    p4 = Poster()
    r = W.search_and_record(tid, "Без ключа", None, store=store, settings=st, post=p4)
    check("no key", r["error"]["code"] == "dependency_unavailable" and KEY_ENV in
          r["error"]["message"] and not p4.calls, str(r))
    os.environ[KEY_ENV] = KEY

    # сбой сохранения: ответ не выдаётся
    orig = store.save

    def broken(*a, **k):
        raise OpError("operation_incomplete", "Каталог записи недоступен")
    store.save = broken
    r = W.search_and_record(tid, "Сбой записи", None, store=store, settings=st, post=Poster())
    check("store failure no answer", r["error"]["code"] == "operation_incomplete" and
          "data" not in r and "12%" not in json.dumps(r, ensure_ascii=False), str(r))
    store.save = orig

    # два одинаковых и параллельные
    ids = []
    for _ in range(2):
        ids.append(W.search_and_record(tid, "Одинаковый запрос", None, store=store,
                                       settings=st, post=Poster())["data"]["record_id"])
    check("identical queries distinct", ids[0] != ids[1])
    res = []

    def worker(i):
        res.append(W.search_and_record(tid, f"Параллельный {i}", None, store=store, settings=st,
                                       post=Poster()))
    th = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in th:
        t.start()
    for t in th:
        t.join()
    check("parallel all ok", len(res) == 8 and all(x["outcome"] == "completed" for x in res))
    check("parallel distinct", len({x["data"]["record_id"] for x in res}) == 8)

    # ключ нигде не сохранён
    check("key absent in store", KEY not in all_text(root))

    # чтение
    rid = d["record_id"]
    r = W.record_read(store, rid)
    check("read ok", r["outcome"] == "completed" and r["data"]["integrity_ok"] and
          r["data"]["sources"][1]["material_type"] == "официальная статистика" and
          "product-agent-sources" not in r["data"]["answer"], str(r)[:500])
    r = W.record_read(store, rid, 2)
    check("read citation", r["data"]["reference"] == f"{rid}#2" and
          r["data"]["citation"]["url"] == "https://b.example/y", str(r))
    r = W.record_read(store, rid, 9)
    check("read citation missing", r["error"]["code"] == "not_found")
    r = W.record_read(store, rid, 0)
    check("read citation invalid", r["error"]["code"] == "invalid_argument")
    r = W.record_read(store, "20260101-000000-abcdef")
    check("read unknown", r["error"]["code"] == "not_found")
    r = W.record_read(store, "../x")
    check("read bad id", r["error"]["code"] == "invalid_argument")

    # запись схемы 1 (старый формат) читается, тип не определён
    old_id = "20250101-120000-a1b2c3"
    old = {"schema_version": 1, "server_version": "0.2.0", "record_id": old_id,
           "retrieved_at": "2025-01-01T12:00:00+03:00", "request": {"query": "старый"},
           "response": api_body("Старый ответ [1].")}
    old["sha256"] = fsutil.record_sha256(old)
    od = root / "workspace/web_search_personal/2025-01-01"
    od.mkdir(parents=True)
    (od / f"{old_id}.json").write_bytes(json.dumps(old, ensure_ascii=False).encode())
    with open(root / "workspace/web_search_personal/_ledger.jsonl", "a", encoding="utf-8",
              newline="\n") as fh:
        fh.write(fsutil.canonical_json({"record_id": old_id, "path":
                                   f"workspace/web_search_personal/2025-01-01/{old_id}.json",
                                   "sha256": old["sha256"], "status": "ok",
                                   "query": "старый"}) + "\n")
    r = W.record_read(store, old_id, 1)
    check("read schema 1", r["outcome"] == "completed" and r["data"]["citation"][
        "material_type"] == S.UNDETERMINED and r["data"]["citation"]["material_type_origin"] ==
        "schema_v1", str(r))

    # сверка
    r = W.record_check(store)
    check("check all ok", r["data"]["all_ok"] and r["data"]["checked"] >= 13, str(r)[:800])
    r = W.record_check(store, [rid, "20990101-000000-000000"])
    check("check selected", r["data"]["records"][0]["state"] == "ok" and
          r["data"]["records"][1]["state"] == "not_in_ledger" and not r["data"]["all_ok"])
    r = W.record_check(store, "x")
    check("check bad arg", r["error"]["code"] == "invalid_argument")
    # порча записи
    raw = rec_path.read_text(encoding="utf-8").replace("профильное издание", "документация")
    rec_path.write_bytes(raw.encode("utf-8"))
    r = W.record_check(store, [rid])
    check("check tampered", r["data"]["records"][0]["state"] == "problem", str(r))
    r = W.record_read(store, rid)
    check("read tampered warns", not r["data"]["integrity_ok"] and r.get("warnings"))
    (od / "20250101-130000-ffffff.json").write_bytes(b"{}")
    r = W.record_check(store)
    check("check orphan", "workspace/web_search_personal/2025-01-01/20250101-130000-ffffff.json" in
          r["data"]["orphan_files"])

    linkage_checks(root, store, st, tid)
    asyncio.run(mcp_checks(store, st))


def ann_body(content, urls, finish="stop"):
    """Ответ в форме шлюза: источники только в annotations, без позиций и citations."""
    return {"id": "r2", "model": "m",
            "choices": [{"finish_reason": finish, "native_finish_reason": finish,
                         "message": {"role": "assistant", "content": content,
                                     "annotations": [
                                         {"type": "url_citation",
                                          "url_citation": {"url": u, "title": "T " + u[-1],
                                                           "start_index": 0, "end_index": 0}}
                                         for u in urls]}}]}


def block(entries):
    return "```product-agent-sources\n" + json.dumps(entries, ensure_ascii=False) + "\n```\n"


def write_record(root, store, rec):
    rec["sha256"] = fsutil.record_sha256(rec)
    day = root / "workspace/web_search_personal/2025-02-02"
    day.mkdir(parents=True, exist_ok=True)
    rel = f"workspace/web_search_personal/2025-02-02/{rec['record_id']}.json"
    (root / rel).write_bytes(json.dumps(rec, ensure_ascii=False).encode())
    with open(store.ledger, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(fsutil.canonical_json({"record_id": rec["record_id"], "path": rel,
                                   "sha256": rec["sha256"], "status": "ok"}) + "\n")


def linkage_checks(root, store, st, tid):
    A, B, C = "https://a.example/x", "https://b.example/y", "https://c.example/z"
    check("prompt asks url first", '"url"' in W.SYSTEM and "Начни ответ" in W.SYSTEM)

    # 1. порядок annotations не совпадает с нумерацией модели: привязка по URL
    content = block([{"n": 1, "url": "https://A.example/x/", "material_type": "блог"},
                     {"n": 2, "url": C, "material_type": "документация"}]) + \
        "Первый факт [1], второй факт [2]."
    r = W.search_and_record(tid, "Несовпадение порядка", None, store=store, settings=st,
                            post=Poster(Resp(200, ann_body(content, [B, A, C]))))
    d = r.get("data") or {}
    check("url match outcome", r["outcome"] == "completed" and
          d.get("citation_link") == S.LINK_URL, str(r)[:600])
    check("url match sources", [(s["n"], s["url"], s["material_type"]) for s in
                                d.get("sources", [])] ==
          [(1, A, "блог"), (2, C, "документация")], str(d.get("sources")))
    check("url match unlinked", d.get("unlinked_urls") == [B], str(d.get("unlinked_urls")))
    check("url match no order warning", not any("не связана" in w for w in r["warnings"]),
          str(r["warnings"]))
    check("url match answer strip", d.get("answer", "").startswith("Первый факт"),
          repr(d.get("answer", ""))[:100])
    rid1 = d.get("record_id")
    rr = W.record_read(store, rid1, 2)
    check("url match read", rr["data"]["citation"]["url"] == C and
          rr["data"]["citation_link"] == S.LINK_URL, str(rr)[:400])
    row = W.record_check(store, [rid1])["data"]["records"][0]
    check("url match check ok", row["state"] == "ok" and not row["warnings"], str(row))

    # 2. URL вне annotations отклоняется
    content = block([{"n": 1, "url": A, "material_type": "блог"},
                     {"n": 2, "url": "https://evil.example/p", "material_type": "форум"}]) + \
        "Факт [1] и выдумка [2]."
    r = W.search_and_record(tid, "URL вне annotations", None, store=store, settings=st,
                            post=Poster(Resp(200, ann_body(content, [A, B]))))
    d = r["data"]
    check("foreign url rejected", [s["url"] for s in d["sources"]] == [A] and
          any("отклонены" in w for w in r["warnings"]) and
          any("без источника" in w and "[2]" in w for w in r["warnings"]), str(r)[:800])
    rec = json.loads((root / d["path"]).read_text(encoding="utf-8"))
    check("foreign url stored", rec["rejected_citations"] ==
          [{"n": 2, "url": "https://evil.example/p"}] and rec["unlinked_urls"] == [B], str(rec)[:400])
    rr = W.record_read(store, d["record_id"], 2)
    check("foreign url not citable", rr["error"]["code"] == "not_found", str(rr))
    row = W.record_check(store, [d["record_id"]])["data"]["records"][0]
    check("foreign url check", row["state"] == "ok" and row["missing_numbers"] == [2] and
          any("отклонены" in w for w in row["warnings"]), str(row))

    # 3. обрезка и отсутствие привязки: нумерация по порядку, предупреждения
    r = W.search_and_record(tid, "Обрезанный ответ", None, store=store, settings=st,
                            post=Poster(Resp(200, ann_body("Текст [1] [2] обрыв", [B, A],
                                                           finish="length"))))
    d = r["data"]
    check("truncated flags", d["truncated"] is True and d["citation_link"] == S.LINK_ORDER,
          str(d)[:300])
    check("truncated warnings", any("обрезан" in w for w in r["warnings"]) and
          any("не связана с текстом" in w for w in r["warnings"]), str(r["warnings"]))
    rec = json.loads((root / d["path"]).read_text(encoding="utf-8"))
    check("truncated stored", rec["truncated"] is True and rec["finish_reason"] == "length"
          and any("обрезан" in n for n in rec["notes"]), str(rec["notes"]))
    row = W.record_check(store, [d["record_id"]])["data"]["records"][0]
    check("truncated check", row["state"] == "ok" and row["truncated"] is True and
          any("обрезан" in w for w in row["warnings"]), str(row))
    rr = W.record_read(store, d["record_id"])
    check("truncated read warns", rr["data"]["truncated"] is True and
          any("обрезан" in w for w in rr.get("warnings", [])), str(rr)[:300])

    # 4. номера в тексте больше списка источников
    r = W.search_and_record(tid, "Номера больше списка", None, store=store, settings=st,
                            post=Poster(Resp(200, api_body("Факт [1], ещё [3], и [2, 5].",
                                                           citations=(A, B)))))
    d = r["data"]
    check("beyond list warn", any("без источника" in w and "[3, 5]" in w
                                  for w in r["warnings"]), str(r["warnings"]))
    row = W.record_check(store, [d["record_id"]])["data"]["records"][0]
    check("beyond list check", row["state"] == "ok" and row["max_cited_number"] == 5 and
          row["missing_numbers"] == [3, 5] and row["citation_link"] == S.LINK_NATIVE, str(row))

    # 5. старая запись схемы 2 только с annotations: целостность ok, предупреждение
    old2 = {"schema_version": 2, "server_version": "0.3.0",
            "record_id": "20250202-100000-0a0b0c", "retrieved_at": "2025-02-02T10:00:00+03:00",
            "task_id": tid, "request": {"query": "старая схема 2"},
            "response": ann_body("Ответ [1] [2] [9]", [B, A]), "notes": []}
    old2["sources"] = [dict(c, material_type=S.UNDETERMINED, material_type_origin="not_provided")
                       for c in S.extract_citations(old2["response"])]
    write_record(root, store, old2)
    row = W.record_check(store, [old2["record_id"]])["data"]["records"][0]
    check("schema 2 still ok", row["state"] == "ok" and row["citation_link"] == S.LINK_ORDER
          and row["missing_numbers"] == [9] and
          any("не связана с текстом" in w for w in row["warnings"]), str(row))
    rr = W.record_read(store, old2["record_id"], 1)
    check("schema 2 read keeps numbering", rr["data"]["citation"]["url"] == B and
          any("не связана" in w for w in rr.get("warnings", [])), str(rr)[:400])

    # 6. схема 3 с подменённой отметкой привязки при верном хэше — проблема
    resp = ann_body("Ответ [1]", [A, B])
    a = S.analyze_response(resp)
    bad = {"schema_version": 3, "server_version": "0.4.0",
           "record_id": "20250202-110000-0d0e0f", "retrieved_at": "2025-02-02T11:00:00+03:00",
           "task_id": tid, "request": {"query": "подмена"}, "response": resp,
           "sources": a["sources"], "notes": [], "citation_link": S.LINK_URL,
           "truncated": False, "finish_reason": "stop", "unlinked_urls": [],
           "rejected_citations": []}
    write_record(root, store, bad)
    row = W.record_check(store, [bad["record_id"]])["data"]["records"][0]
    check("schema 3 flag mismatch", row["state"] == "problem" and
          any("отметки" in p for p in row["problems"]), str(row))

    # 7. разбор текста и блока
    check("text numbers", S.text_citation_numbers("a [1] b [2, 10] [x] " +
                                                  block([{"n": 7, "url": A}])) == [1, 2, 10])
    check("url key", S.url_key("HTTPS://A.Example/x/#frag") == S.url_key(A))
    check("compat build_sources", S.build_sources(api_body())[0][0]["material_type"] ==
          "профильное издание")


async def mcp_checks(store, st):
    from fastmcp import Client
    post = Poster()
    srv = build_server(store, st, post=post)
    async with Client(srv) as c:
        tools = {t.name: t for t in await c.list_tools()}
        check("mcp tools", set(tools) == {"web_search_run", "web_record_read",
                                          "web_record_check", "web_page_fetch",
                                          "web_page_read", "web_page_excerpt_check"},
              str(sorted(tools)))
        check("mcp hints", tools["web_record_read"].annotations.read_only_hint and
              not tools["web_search_run"].annotations.read_only_hint and
              tools["web_search_run"].annotations.open_world_hint)
        res = await c.call_tool("web_search_run", {"task_id": "T-20261031-001",
                                                   "query": "MCP запрос"},
                                raise_on_error=False)
        sc = res.structured_content
        check("mcp run", sc and sc["outcome"] == "completed" and sc["data"]["sources"],
              str(sc)[:300])
        first = sc["data"]["sources"][0]
        check("mcp default retains full receipt", f"  1 = {first['url']}" in sc["data"]["receipt"]
              and "integrity_ok" not in sc["data"])
        res = await c.call_tool("web_record_read", {"record_id": sc["data"]["record_id"],
                                                    "citation_number": 1},
                                raise_on_error=False)
        check("mcp read", res.structured_content["data"]["citation"]["n"] == 1)

        a, b, c_url = "https://a.example/x", "https://b.example/y", "https://c.example/z"
        content = block([{"n": 3, "url": a, "material_type": "блог"},
                         {"n": 7, "url": c_url, "material_type": "документация"},
                         {"n": 9, "url": "https://invalid.example", "material_type": "форум"}])
        post.resp = Resp(200, ann_body(content + "Факты [3], [7] и [9].", [c_url, a, b],
                                       finish="length"))
        args = {"task_id": "T-20261031-001", "query": "Квитанция MCP"}
        full = (await c.call_tool("web_search_run", args)).structured_content
        compact = (await c.call_tool("web_search_run", {**args, "receipt_mode": "compact"}
                                     )).structured_content
        d = compact["data"]
        check("mcp compact saves and verifies integrity",
              compact["outcome"] == "completed" and d["saved"] and d["integrity_ok"] and
              d["problems"] == [] and len(d["sha256"]) == 64)
        check("mcp compact keeps sources and answer", d["sources"] == full["data"]["sources"] and
              d["answer"] == full["data"]["answer"] and
              [(s["n"], s["url"]) for s in d["sources"]] == [(3, a), (7, c_url)])
        check("mcp compact removes duplicate URLs",
              all(url not in d["receipt"] for url in (a, b, c_url)) and
              all(url in full["data"]["receipt"] for url in (a, c_url)) and
              "<record_id>#<n>" in d["receipt"])
        check("mcp compact keeps link warnings", compact["warnings"] == full["warnings"] and
              all(any(piece in w for w in compact["warnings"]) for piece in
                  ("отклонены", "[9]", "обрезан")) and
              d["truncated"] and d["citation_link"] == S.LINK_URL and d["unlinked_urls"] == [b])
        calls = len(post.calls)
        res = await c.call_tool("web_record_read", {"record_id": d["record_id"], "citation_number": 7})
        citation = res.structured_content["data"]
        check("mcp compact citation resolves without provider",
              citation["reference"] == d["record_id"] + "#7" and citation["citation"] == d["sources"][1]
              and citation["integrity_ok"] and citation["sha256"] == d["sha256"] and
              len(post.calls) == calls)
        post.resp = Resp(200, ann_body("Неподтверждённая привязка [1].", [a, b]))
        order_only = (await c.call_tool("web_search_run",
                                        {**args, "receipt_mode": "compact"})).structured_content
        check("mcp compact order-only warning", order_only["data"]["citation_link"] == S.LINK_ORDER
              and any("не связана с текстом" in w for w in order_only["warnings"]))


if __name__ == "__main__":
    main()
