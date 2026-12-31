"""Проверки загрузки страниц: адреса, редиректы, размер, типы, HTML/PDF, выдержка, сверка,
резерв через Firecrawl (подставной API), совместимость со страницами page-1.

Сеть подменяется httpx.MockTransport и подставным resolver; временный корень.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import httpx

from wikicore.areas.web import web_page as WP  # noqa: E402
from wikicore.areas.web import web_record_store as S  # noqa: E402
from wikicore.areas.web import web_search as W  # noqa: E402
from wikicore.base import fsutil  # noqa: E402
from mcp_web_search import web_search_server  # noqa: E402

FAILS: list[str] = []
COUNT = 0


def check(name, cond, detail=""):
    global COUNT
    COUNT += 1
    if not cond:
        FAILS.append(name)
        print(f"FAIL {name} {detail}"[:2500])


def make_pdf(pages: list) -> bytes:
    """Минимальный PDF с текстовым слоем (Helvetica, латиница)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None,
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
        objs.append(f"<< /Length {len(stream)} >>\nstream\n" + stream.decode("latin-1")
                    + "\nendstream")
        content_no = len(objs)
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_no} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n" \
        .encode()
    return bytes(out)


FILLER = " ".join(["Дополнительный текст абзаца для объёма страницы."] * 6)
HTML = ("<!doctype html><html><head><meta charset='utf-8'><title>Отчёт</title>"
        "<script>var secret='SCRIPT_TEXT';</script><style>.a{}</style></head><body>"
        "<h1>Итоги года</h1><!-- комментарий -->после комментария"
        "<p>Выручка составила 1 234,5 млн руб. — рост на 12 % к «прошлому» году.</p>"
        f"<div>{FILLER}</div><p>Повтор: Итоги года</p></body></html>").encode("utf-8")
PDF = make_pdf(["Revenue grew by 12 percent in 2025.", "Net income was 1,234.5 million."])
BIG = 10_000_001

ROUTES = {
    "https://pub.example/report": lambda r: httpx.Response(
        200, headers={"content-type": "text/html"}, content=HTML),
    "https://pub.example/doc.pdf": lambda r: httpx.Response(
        200, headers={"content-type": "application/pdf"}, content=PDF),
    "https://pub.example/octet": lambda r: httpx.Response(
        200, headers={"content-type": "application/octet-stream"}, content=PDF),
    "https://pub.example/old": lambda r: httpx.Response(302, headers={"location": "/report"}),
    "https://pub.example/to-internal": lambda r: httpx.Response(
        301, headers={"location": "http://10.0.0.5/admin"}),
    "https://pub.example/loop": lambda r: httpx.Response(302, headers={"location": "/loop"}),
    "https://pub.example/big-header": lambda r: httpx.Response(
        200, headers={"content-type": "text/html", "content-length": str(BIG)}, content=b"x"),
    "https://pub.example/big-stream": lambda r: httpx.Response(
        200, headers={"content-type": "text/html"},
        content=iter([b"x" * 1_000_000] * 11)),
    "https://pub.example/js": lambda r: httpx.Response(
        200, headers={"content-type": "text/html"},
        content=b"<html><body><div id='root'></div><script>render()</script></body></html>"),
    "https://pub.example/missing": lambda r: httpx.Response(404, content=b"nf"),
    "https://pub.example/forbidden": lambda r: httpx.Response(403, content=b"no"),
    "https://pub.example/image": lambda r: httpx.Response(
        200, headers={"content-type": "image/png"}, content=b"\x89PNG"),
    "https://pub.example/plain": lambda r: httpx.Response(
        200, headers={"content-type": "text/plain; charset=windows-1251"},
        content="Простой текст: доля 45,6 %.".encode("cp1251")),
    "https://pub.example/slow": lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow")),
}
CALLS: list[str] = []


def handler(request: httpx.Request):
    url = str(request.url)
    CALLS.append(url)
    if url not in ROUTES:
        return httpx.Response(404)
    return ROUTES[url](request)


def resolver(host, port):
    return ["10.0.0.9"] if host == "intranet.example" else ["93.184.216.34"]


def client():
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def main():
    os.environ.pop(WP.FIRECRAWL_KEY_ENV, None)
    tmp = Path(tempfile.mkdtemp(prefix="product-agent-pages-"))
    try:
        run(tmp)
        firecrawl_run(tmp / "fc")
    finally:
        os.environ.pop(WP.FIRECRAWL_KEY_ENV, None)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"checks: {COUNT}, failed: {len(FAILS)}")
    sys.exit(1 if FAILS else 0)


def run(tmp: Path):
    root = tmp / "vault"
    tid = "T-20261113-003"
    (root / "workspace/tasks" / tid).mkdir(parents=True)
    (root / "workspace/tasks" / tid / "task_card.md").write_bytes(b"# T\n")
    store = S.RecordStore(root)
    urls = ["https://pub.example/report", "https://pub.example/doc.pdf",
            "https://pub.example/old", "https://pub.example/to-internal",
            "https://pub.example/big-header", "https://pub.example/big-stream",
            "https://pub.example/js", "https://pub.example/missing",
            "https://pub.example/forbidden", "https://pub.example/image",
            "http://127.0.0.1/x", "file:///etc/passwd", "https://intranet.example/x",
            "https://pub.example/plain", "https://pub.example/loop",
            "https://pub.example/octet", "https://pub.example/slow"]
    resp = {"choices": [{"message": {"content": "Ответ [1]"}, "finish_reason": "stop"}],
            "citations": urls}
    rid = store.save({"query": "страницы"}, resp, task_id=tid).record_id
    N = {u: i for i, u in enumerate(urls, 1)}
    cl = client()

    def fetch(url, task=tid, record=rid):
        return W.page_fetch(store, task, record, N[url], client=cl, resolver=resolver)

    # проверка адресов
    for bad, name in (("ftp://pub.example/x", "scheme"), ("https://pub.example:8080/x", "port"),
                      ("https://user:pw@pub.example/x", "userinfo"),
                      ("http://localhost/x", "localhost"), ("http://192.168.1.1/x", "private"),
                      ("http://[::1]/x", "ipv6 loopback"), ("https://intranet.example/x",
                                                            "resolves private")):
        try:
            WP.check_url(bad, resolver)
            check(f"url rejected {name}", False)
        except WP.PageUnavailable as e:
            check(f"url rejected {name}", e.code == "not_allowed_url", e.code)
    check("url ok", WP.check_url("https://pub.example/report", resolver) ==
          "https://pub.example/report")

    # HTML
    r = fetch("https://pub.example/report")
    d = r.get("data") or {}
    check("html ok", r["outcome"] == "completed" and d["status"] == "available" and
          d["kind"] == "html" and d["source_ref"] == f"{rid}#1", str(r)[:600])
    pid = d.get("page_id", "")
    meta, text, pr = WP.PageStore(store).load(pid)
    check("html stored", not pr and meta["bytes_sha256"] == fsutil.sha256_bytes(HTML) and
          meta["final_url"] == "https://pub.example/report" and meta["http_status"] == 200,
          str(pr))
    check("html text", "Итоги года" in text and "SCRIPT_TEXT" not in text and
          "комментарий" not in text and "после комментария" in text and
          "Выручка составила" in text, text[:400])
    led = store.ledger.read_text(encoding="utf-8")
    check("ledger page_saved", f'"page_id":"{pid}"' in led and '"status":"page_saved"' in led)

    # выдержка
    ex = WP.excerpt_check(WP.PageStore(store), pid,
                          'выручка составила 1234.5 млн руб. - рост на 12 % к "прошлому" году')
    ed = ex.get("data") or {}
    check("excerpt found normalized", ed.get("found") and ed["matches"] == 1 and
          ed["locations"][0]["matched_text"].startswith("Выручка составила 1"), str(ex)[:600])
    loc = ed["locations"][0] if ed.get("locations") else {}
    check("excerpt location", text[loc.get("start", 0):loc.get("end", 0)] ==
          loc.get("matched_text") and loc.get("line", 0) > 1, str(loc)[:300])
    ex = WP.excerpt_check(WP.PageStore(store), pid, "Выручка составила 2 000 млн руб.")
    check("excerpt not found", ex["outcome"] == "completed" and ex["data"]["status"] ==
          "not_found" and any("невозможен" in w for w in ex["warnings"]), str(ex)[:400])
    ex = WP.excerpt_check(WP.PageStore(store), pid, "Итоги года")
    check("excerpt ambiguous", ex["data"]["matches"] == 2 and
          any("2 раз" in w for w in ex["warnings"]), str(ex)[:400])
    ex = WP.excerpt_check(WP.PageStore(store), pid, "12 %")
    check("excerpt too short", ex["error"]["code"] == "invalid_argument", str(ex))
    check("excerpt bad id", WP.excerpt_check(WP.PageStore(store), "x", "текст выдержки")
          ["error"]["code"] == "invalid_argument")
    check("normalize thousands only 3 digits",
          WP.normalize("в 2023 2024 годах")[0] == "в 2023 2024 годах" and
          WP.normalize("1 234 567,8")[0] == "1234567.8" and
          WP.normalize("1,234,567.8")[0] == "1234567.8" and
          WP.normalize("1.234,5")[0] == "1234.5" and WP.normalize("2,5 и 3.75")[0] == "2.5 и 3.75")

    # чтение текста частями
    pr_ = WP.page_read(WP.PageStore(store), pid, 0, 20)
    check("page read slice", pr_["data"]["integrity_ok"] and len(pr_["data"]["text"]) == 20
          and pr_["data"]["next_offset"] == 20, str(pr_)[:300])
    check("page read bad args", WP.page_read(WP.PageStore(store), pid, -1)["error"]["code"]
          == "invalid_argument")

    # PDF (и по сигнатуре при octet-stream)
    r = fetch("https://pub.example/doc.pdf")
    d = r.get("data") or {}
    check("pdf ok", r["outcome"] == "completed" and d.get("kind") == "pdf" and
          d.get("pdf_pages") == 2, str(r)[:500])
    ex = WP.excerpt_check(WP.PageStore(store), d.get("page_id", ""), "Net income was 1234.5")
    check("pdf excerpt page", ex["data"]["found"] and
          ex["data"]["locations"][0]["pdf_page"] == 2, str(ex)[:500])
    r = fetch("https://pub.example/octet")
    check("pdf by signature", r["outcome"] == "completed" and r["data"]["kind"] == "pdf",
          str(r)[:300])

    # текст в windows-1251
    r = fetch("https://pub.example/plain")
    check("plain cp1251", r["outcome"] == "completed" and r["data"]["kind"] == "text", str(r))
    ex = WP.excerpt_check(WP.PageStore(store), r["data"]["page_id"], "доля 45.6 %")
    check("plain excerpt", ex["data"]["found"], str(ex)[:300])

    # редирект
    r = fetch("https://pub.example/old")
    check("redirect followed", r["outcome"] == "completed" and
          r["data"]["final_url"] == "https://pub.example/report" and
          r["data"]["redirects"] == ["https://pub.example/old"] and
          any("редирект" in w for w in r["warnings"]), str(r)[:500])

    # отказы: ничего не сохраняется, в журнале page_failed
    pages_before = sorted(p.name for p in (store.web_root / "pages").rglob("*") if p.is_file())
    CALLS.clear()
    cases = [("https://pub.example/to-internal", "not_allowed_url"),
             ("https://pub.example/loop", "too_many_redirects"),
             ("https://pub.example/big-header", "too_large"),
             ("https://pub.example/big-stream", "too_large"),
             ("https://pub.example/js", "no_text"),
             ("https://pub.example/missing", "http_error"),
             ("https://pub.example/forbidden", "blocked"),
             ("https://pub.example/image", "type_not_allowed"),
             ("http://127.0.0.1/x", "not_allowed_url"),
             ("file:///etc/passwd", "not_allowed_url"),
             ("https://intranet.example/x", "not_allowed_url"),
             ("https://pub.example/slow", "timeout")]
    for url, code in cases:
        r = fetch(url)
        d = r.get("data") or {}
        check(f"unavailable {code} {url}", r["outcome"] == "not_applied" and
              r["error"]["code"] == "page_unavailable" and d.get("status") == "unavailable"
              and d.get("reason_code") == code and "incoming" in d.get("hint", ""),
              str(r)[:400])
    check("internal never requested", not any(u.startswith(("http://127.", "http://10.",
                                                            "https://intranet"))
                                              for u in CALLS), str(CALLS))
    pages_after = sorted(p.name for p in (store.web_root / "pages").rglob("*") if p.is_file())
    check("failures not saved", pages_before == pages_after)
    led = [json.loads(x) for x in store.ledger.read_text(encoding="utf-8").splitlines()]
    failed = [e for e in led if e.get("status") == "page_failed"]
    check("failures logged", len(failed) == len(cases) and
          all(e["page_id"] is None and e["source"].startswith(rid) for e in failed),
          str(failed[:2]))

    # вход: только record_id#n существующей записи и задачи
    r = W.page_fetch(store, tid, rid, 99, client=cl, resolver=resolver)
    check("number missing", r["error"]["code"] == "not_found", str(r))
    r = W.page_fetch(store, tid, "20990101-000000-000000", 1, client=cl, resolver=resolver)
    check("record missing", r["error"]["code"] == "not_found", str(r))
    r = W.page_fetch(store, tid, "https://pub.example/report", 1, client=cl, resolver=resolver)
    check("url as record rejected", r["error"]["code"] == "invalid_argument", str(r))
    r = W.page_fetch(store, "T-20261113-999", rid, 1, client=cl, resolver=resolver)
    check("task missing", r["error"]["code"] == "not_found", str(r))
    r = W.page_fetch(store, tid, rid, 0, client=cl, resolver=resolver)
    check("number invalid", r["error"]["code"] == "invalid_argument", str(r))

    # чтение и сверка веб-записи со страницами
    rr = W.record_read(store, rid)
    pages = rr["data"]["pages"]
    check("record read pages", len(pages) == 5 and all(p["integrity_ok"] for p in pages) and
          {p["source_ref"] for p in pages} >= {f"{rid}#1", f"{rid}#2"}, str(pages)[:500])
    rc = W.record_check(store)
    check("check with pages ok", rc["data"]["all_ok"] and rc["data"]["pages"]["checked"] == 5
          and not rc["data"]["orphan_files"], str(rc)[:800])
    rc = W.record_check(store, [rid])
    check("check selected pages", rc["data"]["pages"]["checked"] == 5)

    # порча исходника
    meta, _, _ = WP.PageStore(store).load(pid)
    src = root / meta["source_path"]
    original = src.read_bytes()
    src.write_bytes(original + b"x")
    rc = W.record_check(store, [rid])
    bad = [p for p in rc["data"]["pages"]["pages"] if p["page_id"] == pid][0]
    check("tampered source", bad["state"] == "problem" and
          any("исходника" in x for x in bad["problems"]) and not rc["data"]["all_ok"], str(bad))
    ex = WP.excerpt_check(WP.PageStore(store), pid, "Выручка составила")
    check("tampered no excerpt check", ex["error"]["code"] == "integrity_failed", str(ex))
    check("tampered read warns", W.record_read(store, rid).get("warnings"))
    src.write_bytes(original)
    # порча текста
    txt = root / meta["text_path"]
    t0 = txt.read_bytes()
    txt.write_bytes(t0.replace("Выручка".encode(), "Прибыль".encode()))
    ex = WP.excerpt_check(WP.PageStore(store), pid, "Прибыль составила")
    check("tampered text", ex["error"]["code"] == "integrity_failed", str(ex))
    txt.write_bytes(t0)
    # осиротевший файл в каталоге страниц
    orphan = src.parent / "P-20990101-000000-abcdef.src"
    orphan.write_bytes(b"x")
    rc = W.record_check(store)
    check("page orphan", any(o.endswith("P-20990101-000000-abcdef.src")
                             for o in rc["data"]["pages"]["orphan_files"]) and
          not rc["data"]["orphan_files"] and not rc["data"]["all_ok"], str(rc["data"])[:600])
    orphan.unlink()
    check("record check unaffected by pages", W.record_check(store)["data"]["records_all_ok"])

    asyncio.run(mcp_checks(store, rid, tid))


async def mcp_checks(store, rid, tid):
    from fastmcp import Client
    st = W.WebSettings("https://gw.example/api/v1", "m", "AGENT_TEST_KEY_PAGES",
                       {"max_tokens": 10}, 5, [])
    srv = web_search_server.build_server(store, st, page_client=client(), resolver=resolver)
    async with Client(srv) as c:
        tools = {t.name: t for t in await c.list_tools()}
        check("mcp page tools", {"web_page_fetch", "web_page_read",
                                 "web_page_excerpt_check"} <= set(tools), str(sorted(tools)))
        check("mcp fetch hints", tools["web_page_fetch"].annotations.open_world_hint and
              tools["web_page_read"].annotations.read_only_hint)
        res = await c.call_tool("web_page_fetch", {"task_id": tid, "record_id": rid,
                                                   "citation_number": 1},
                                raise_on_error=False)
        sc = res.structured_content
        check("mcp fetch", sc and sc["outcome"] == "completed", str(sc)[:300])
        res = await c.call_tool("web_page_excerpt_check",
                                {"page_id": sc["data"]["page_id"],
                                 "excerpt": "Выручка составила 1 234,5 млн руб."},
                                raise_on_error=False)
        check("mcp excerpt", res.structured_content["data"]["found"])


# ---------------------------------------------------------------- Firecrawl

FC_KEY = "fc-test-SECRET-123"
JS_HTML = b"<html><body><div id='root'></div><script>render()</script></body></html>"
FC_RAW = ("<html><body><div id='root'><h1>Итоги квартала</h1><p>Выручка выросла на "
          "<b>12,5 %</b> по данным <a href='/r'>отчёта</a>.</p></div></body></html>")
FC_MD = ("# Итоги квартала\n\nВыручка выросла на **12,5 %** по данным "
         "[отчёта](https://spa.example/r \"Отчёт\").\n\n"
         "| Показатель | Значение |\n|---|---:|\n| Маржа | 34\\_5 |\n\n"
         "- пункт *первый* списка\n- `код` и ~~старое~~ новое\n\n"
         "![логотип](https://spa.example/logo.png)\n\n> цитата _важная_\n\n"
         + " ".join(["Длинный текст страницы, отрисованной скриптом."] * 5))
FC_MODE: dict = {}
FC_CALLS: list = []


def fc_handler(request: httpx.Request):
    url = str(request.url)
    if url == WP.FIRECRAWL_URL:
        body = json.loads(request.content)
        FC_CALLS.append({"auth": request.headers.get("authorization"), **body})
        mode = FC_MODE.get(body["url"], "ok")
        if mode == "limit":
            return httpx.Response(402, json={"success": False, "error": "Insufficient credits"})
        if mode == "error_echo":
            return httpx.Response(500, json={"success": False,
                                             "error": f"bad token {FC_KEY} rejected"})
        if mode == "site404":
            return httpx.Response(200, json={"success": True, "data": {
                "markdown": "Not found", "rawHtml": "<p>Not found</p>",
                "metadata": {"statusCode": 404, "url": body["url"]}}})
        if mode == "empty":
            return httpx.Response(200, json={"success": True, "data": {
                "markdown": "", "rawHtml": "<div></div>", "metadata": {"statusCode": 200}}})
        return httpx.Response(200, json={"success": True, "data": {
            "markdown": FC_MD, "rawHtml": FC_RAW,
            "metadata": {"statusCode": 200, "url": body["url"], "sourceURL": body["url"],
                         "contentType": "text/html; charset=utf-8", "scrapeId": "s-1",
                         "creditsUsed": 1, "cacheState": "miss"}}})
    CALLS.append(url)
    if url.startswith("https://spa.example/"):
        return httpx.Response(200, headers={"content-type": "text/html"}, content=JS_HTML)
    if url == "https://spa.example.org/forbidden":
        return httpx.Response(403, content=b"no")
    return handler(request)


def fc_client():
    return httpx.Client(transport=httpx.MockTransport(fc_handler), follow_redirects=False)


def write_page1(pages: WP.PageStore, source_ref: str, url: str) -> str:
    """Страница в прежней схеме page-1 (как писал сервер v0.5.0)."""
    page_id = "P-20261101-120000-abc123"
    day = pages.root / "2026-11-01"
    day.mkdir(parents=True, exist_ok=True)
    body = HTML
    text = WP.html_text(body, "text/html")
    (day / f"{page_id}.src").write_bytes(body)
    (day / f"{page_id}.txt").write_bytes(text.encode("utf-8"))
    meta = {"schema": "page-1", "server_version": "0.5.0", "page_id": page_id,
            "task_id": "T-20261113-003", "source_ref": source_ref, "source_url": url,
            "final_url": url, "redirects": [], "http_status": 200,
            "content_type": "text/html", "kind": "html",
            "fetched_at": "2026-11-01T12:00:00+03:00", "bytes_len": len(body),
            "bytes_sha256": fsutil.sha256_bytes(body),
            "source_path": pages._rel(day / f"{page_id}.src"),
            "text_path": pages._rel(day / f"{page_id}.txt"),
            "text_sha256": fsutil.sha256_bytes(text.encode("utf-8")), "text_chars": len(text),
            "extractor": {"name": "lxml", "version": "x"}, "pdf_page_starts": None}
    meta["sha256"] = fsutil.record_sha256(meta)
    (day / f"{page_id}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2,
                                                    sort_keys=True), encoding="utf-8")
    pages.store.append_ledger({
        "status": "page_saved", "page_id": page_id, "path": pages._rel(day / f"{page_id}.json"),
        "sha256": meta["sha256"], "retrieved_at": meta["fetched_at"], "task_id": meta["task_id"],
        "source": source_ref, "url": url})
    return page_id


def firecrawl_run(root: Path):
    # markdown → текст
    t = WP.markdown_text(FC_MD)
    check("md text strips markup", "Итоги квартала" in t and "#" not in t and "**" not in t
          and "](" not in t and "отчёта." in t and "Маржа 34_5" in t and "|" not in t and
          "---" not in t and "пункт первый списка" in t and "код и старое новое" in t and
          "логотип" in t and "logo.png" not in t and "цитата важная" in t, t[:600])
    check("md text keeps numbers", WP.markdown_text("Рост 2*3 = 6, a_b_c, 5 * 4") ==
          "Рост 2*3 = 6, a_b_c, 5 * 4", WP.markdown_text("Рост 2*3 = 6, a_b_c, 5 * 4"))
    check("md nested link", WP.markdown_text("[![img](a.png)](https://x.example/(y))") == "img",
          WP.markdown_text("[![img](a.png)](https://x.example/(y))"))

    tid = "T-20261113-003"
    (root / "workspace/tasks" / tid).mkdir(parents=True)
    (root / "workspace/tasks" / tid / "task_card.md").write_bytes(b"# T\n")
    store = S.RecordStore(root)
    pages = WP.PageStore(store)
    urls = ["https://spa.example/app", "https://spa.example/limit",
            "https://spa.example/echo", "https://spa.example/gone",
            "https://spa.example/empty", "https://spa.example.org/forbidden",
            "https://pub.example/report", "https://spa.example/nokey"]
    FC_MODE.update({"https://spa.example/limit": "limit", "https://spa.example/echo": "error_echo",
                    "https://spa.example/gone": "site404", "https://spa.example/empty": "empty"})
    resp = {"choices": [{"message": {"content": "Ответ [1]"}, "finish_reason": "stop"}],
            "citations": urls}
    rid = store.save({"query": "spa"}, resp, task_id=tid).record_id
    N = {u: i for i, u in enumerate(urls, 1)}
    cl = fc_client()

    def fetch(url):
        return W.page_fetch(store, tid, rid, N[url], client=cl, resolver=resolver)

    # совместимость: страница page-1 читается и проверяется
    old = write_page1(pages, f"{rid}#7", "https://pub.example/report")
    meta, text, pr = pages.load(old)
    check("page-1 load", not pr and meta["schema"] == "page-1" and "Выручка" in text, str(pr))
    r = WP.page_read(pages, old, 0, 100)
    check("page-1 read", r["outcome"] == "completed" and r["data"]["integrity_ok"] and
          r["data"]["via"] == "direct" and r["data"]["markdown_path"] is None, str(r)[:500])
    check("page-1 markdown view refused",
          WP.page_read(pages, old, view="markdown")["error"]["code"] == "invalid_argument")
    ex = WP.excerpt_check(pages, old, "Выручка составила 1 234,5 млн руб.")
    check("page-1 excerpt", ex["outcome"] == "completed" and ex["data"]["found"], str(ex)[:400])

    # без ключа: прежнее поведение, Firecrawl не вызывается
    FC_CALLS.clear()
    r = fetch("https://spa.example/nokey")
    check("no key unavailable", r["outcome"] == "not_applied" and
          r["error"]["code"] == "page_unavailable" and r["data"]["reason_code"] == "no_text" and
          r["data"]["firecrawl"] == "not_configured" and "incoming" in r["data"]["hint"] and
          any(WP.FIRECRAWL_KEY_ENV in w for w in r["warnings"]) and not FC_CALLS, str(r)[:500])

    os.environ[WP.FIRECRAWL_KEY_ENV] = FC_KEY

    # успех
    FC_CALLS.clear()
    r = fetch("https://spa.example/app")
    d = r.get("data") or {}
    check("fc ok", r["outcome"] == "completed" and d.get("via") == "firecrawl" and
          d.get("markdown_path", "").endswith(".md") and
          any("Firecrawl" in w and "JavaScript" in w for w in r["warnings"]), str(r)[:800])
    call = FC_CALLS[0] if FC_CALLS else {}
    check("fc request", len(FC_CALLS) == 1 and call.get("auth") == f"Bearer {FC_KEY}" and
          call.get("url") == "https://spa.example/app" and
          set(call.get("formats", [])) == {"markdown", "rawHtml"}, str(FC_CALLS)[:400])
    fpid = d.get("page_id", "")
    meta, text, pr = pages.load(fpid)
    _, md, _ = pages.load(fpid, view="markdown")
    check("fc stored", not pr and meta["schema"] == "page-2" and
          meta["extractor"]["name"] == "firecrawl" and
          meta["retrieval"]["via"] == "firecrawl" and meta["retrieval"]["third_party"] and
          meta["retrieval"]["js_rendered"] and
          meta["retrieval"]["direct_attempt"]["reason_code"] == "no_text" and
          meta["retrieval"]["direct_attempt"]["bytes_sha256"] == fsutil.sha256_bytes(JS_HTML) and
          meta["retrieval"]["scrape_id"] == "s-1" and
          meta["bytes_sha256"] == fsutil.sha256_bytes(FC_RAW.encode("utf-8")) and
          (root / meta["source_path"]).read_bytes() == FC_RAW.encode("utf-8") and
          md == FC_MD and meta["markdown_sha256"] == fsutil.sha256_bytes(FC_MD.encode("utf-8")) and
          "**" not in text, str(pr) + str(meta)[:600])
    check("fc key not stored", FC_KEY not in json.dumps(meta, ensure_ascii=False) and
          FC_KEY not in store.ledger.read_text(encoding="utf-8"))
    led = [json.loads(x) for x in store.ledger.read_text(encoding="utf-8").splitlines()]
    check("fc ledger saved", any(e.get("status") == "page_saved" and e.get("page_id") == fpid
                                 for e in led))
    ex = WP.excerpt_check(pages, fpid, "Выручка выросла на 12,5 % по данным отчёта")
    check("fc excerpt over markup", ex["outcome"] == "completed" and ex["data"]["found"] and
          ex["data"]["via"] == "firecrawl" and
          any("Firecrawl" in w for w in ex["warnings"]), str(ex)[:600])
    ex = WP.excerpt_check(pages, fpid, "Маржа 34_5")
    check("fc excerpt table", ex["data"]["found"], str(ex)[:300])
    rm = WP.page_read(pages, fpid, 0, 50000, view="markdown")
    check("fc read markdown", rm["outcome"] == "completed" and rm["data"]["text"] == FC_MD and
          rm["data"]["view"] == "markdown", str(rm)[:300])
    rt = WP.page_read(pages, fpid, 0, 50000)
    check("fc read text", rt["data"]["text"] == text and rt["data"]["via"] == "firecrawl")
    check("read bad view", WP.page_read(pages, fpid, view="html")["error"]["code"] ==
          "invalid_argument")

    # ошибки Firecrawl: page_unavailable, page_failed, ничего не сохранено
    files_before = sorted(p.name for p in pages.root.rglob("*") if p.is_file())
    n_failed = sum(1 for e in led if e.get("status") == "page_failed")
    for url, code in (("https://spa.example/limit", "firecrawl_limit"),
                      ("https://spa.example/echo", "firecrawl_error"),
                      ("https://spa.example/gone", "http_error"),
                      ("https://spa.example/empty", "no_text")):
        r = fetch(url)
        d = r.get("data") or {}
        check(f"fc fail {code}", r["outcome"] == "not_applied" and
              r["error"]["code"] == "page_unavailable" and d.get("reason_code") == code and
              d.get("direct_reason_code") == "no_text" and d.get("firecrawl") == "failed" and
              "incoming" in d.get("hint", "") and any("кредит" in w for w in r["warnings"]) and
              FC_KEY not in json.dumps(r, ensure_ascii=False), str(r)[:600])
    led = [json.loads(x) for x in store.ledger.read_text(encoding="utf-8").splitlines()]
    failed = [e for e in led if e.get("status") == "page_failed"]
    check("fc failures logged", len(failed) == n_failed + 4 and
          all(e.get("via") == "firecrawl" for e in failed[-4:]) and
          failed[-4]["reason_code"] == "firecrawl_limit" and
          FC_KEY not in store.ledger.read_text(encoding="utf-8"), str(failed[-4:])[:600])
    check("fc failures not saved",
          files_before == sorted(p.name for p in pages.root.rglob("*") if p.is_file()))

    # blocked и обычный HTML не идут в Firecrawl
    FC_CALLS.clear()
    r = fetch("https://spa.example.org/forbidden")
    check("blocked no fc", r["data"]["reason_code"] == "blocked" and
          r["data"]["firecrawl"] == "not_needed" and not FC_CALLS, str(r)[:400])
    r = fetch("https://pub.example/report")
    check("direct html no fc", r["outcome"] == "completed" and r["data"]["via"] == "direct"
          and not FC_CALLS, str(r)[:400])
    meta2, _, _ = pages.load(r["data"]["page_id"])
    check("direct page-2", meta2["schema"] == "page-2" and meta2["markdown_path"] is None and
          meta2["retrieval"]["via"] == "direct")

    # адрес проверяется до отправки в Firecrawl
    try:
        WP.firecrawl_scrape("https://intranet.example/x", FC_KEY, client=cl, resolver=resolver)
        check("fc url check", False)
    except WP.PageUnavailable as e:
        check("fc url check", e.code == "not_allowed_url" and not FC_CALLS, e.code)

    # сверка: страницы page-1 и page-2, .md не сиротa
    rc = W.record_check(store)
    check("fc record check", rc["data"]["pages"]["all_ok"] and
          rc["data"]["pages"]["checked"] == 3 and not rc["data"]["pages"]["orphan_files"],
          str(rc["data"]["pages"])[:800])
    rr = W.record_read(store, rid)
    check("fc record read via", {p["page_id"]: p["via"] for p in rr["data"]["pages"]}.get(fpid)
          == "firecrawl" and {p["page_id"]: p["via"] for p in rr["data"]["pages"]}.get(old)
          == "direct", str(rr["data"]["pages"])[:500])

    # порча markdown
    mdp = root / meta["markdown_path"]
    m0 = mdp.read_bytes()
    mdp.write_bytes(m0 + b"x")
    _, _, pr = pages.load(fpid)
    check("fc tampered md", any("markdown" in p for p in pr), str(pr))
    check("fc tampered md no excerpt", WP.excerpt_check(pages, fpid, "Выручка выросла")
          ["error"]["code"] == "integrity_failed")
    mdp.write_bytes(m0)

    asyncio.run(fc_mcp_checks(store, fpid))
    os.environ.pop(WP.FIRECRAWL_KEY_ENV, None)


async def fc_mcp_checks(store, fpid):
    from fastmcp import Client
    st = W.WebSettings("https://gw.example/api/v1", "m", "AGENT_TEST_KEY_PAGES",
                       {"max_tokens": 10}, 5, [])
    srv = web_search_server.build_server(store, st, page_client=fc_client(), resolver=resolver)
    async with Client(srv) as c:
        res = await c.call_tool("web_page_read", {"page_id": fpid, "view": "markdown"},
                                raise_on_error=False)
        sc = res.structured_content
        check("mcp read markdown", sc and sc["outcome"] == "completed" and
              sc["data"]["text"].startswith("# Итоги"), str(sc)[:300])


if __name__ == "__main__":
    main()
