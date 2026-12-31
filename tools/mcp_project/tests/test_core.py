"""Проверки ядра wikicore. Запуск: python tests/test_core.py (временный корень в %TEMP%)."""
from __future__ import annotations
from testsupport.paths import vault_rules


import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent

from wikicore.base.errors import OpError, run_op  # noqa: E402
from wikicore.areas.wiki import wikilog
from wikicore.formats import lines as L  # noqa: E402
from wikicore.base import paths as P  # noqa: E402
from wikicore.base import fsutil as F  # noqa: E402

FAILS: list[str] = []
COUNT = 0


def check(name, cond, detail=""):
    global COUNT
    COUNT += 1
    if not cond:
        FAILS.append(f"{name}: {detail}")
        print("FAIL", name, detail)


def err_code(fn, *a, **k):
    try:
        fn(*a, **k)
    except OpError as e:
        return e.code
    return None


def rep(s, e, t):
    return {"start_line": s, "end_line": e, "new_text": t}


def test_lines():
    T = "a\nb\nc\nd\ne\nf\ng\n"
    ap = L.apply_replacements
    check("split empty", L.split_lines("") == [])
    check("split final LF", L.split_lines("a\nb\n") == ["a\n", "b\n"])
    check("split no final LF", L.split_lines("a\nb") == ["a\n", "b"])
    check("split lone LF", L.split_lines("\n") == ["\n"])
    # таблица SERVERS 5.1.1
    check("replace 5-7", ap(T, [rep(5, 8, "X\n")])[0] == "a\nb\nc\nd\nX\n")
    check("replace 2-3 no LF in text", ap(T, [rep(2, 4, "X")])[0] == "a\nX\nd\ne\nf\ng\n")
    check("delete 5-7", ap(T, [rep(5, 8, "")])[0] == "a\nb\nc\nd\n")
    check("insert before 5", ap(T, [rep(5, 5, "I\n")])[0] == "a\nb\nc\nd\nI\ne\nf\ng\n")
    check("insert before 5 w/o LF", ap(T, [rep(5, 5, "I")])[0] == "a\nb\nc\nd\nI\ne\nf\ng\n")
    check("insert at end", ap(T, [rep(8, 8, "Z\n")])[0] == T + "Z\n")
    check("insert at end w/o LF", ap(T, [rep(8, 8, "Z")])[0] == T + "Z")
    # без финального LF
    U = "a\nb"
    check("end insert after no-LF last", ap(U, [rep(3, 3, "c\n")])[0] == "a\nb\nc\n",
          repr(ap(U, [rep(3, 3, "c\n")])[0]))
    check("replace last no-LF", ap(U, [rep(2, 3, "B")])[0] == "a\nB")
    check("delete last no-LF", ap(U, [rep(2, 3, "")])[0] == "a\n")
    # пустой файл
    check("empty insert", ap("", [rep(1, 1, "x\n")])[0] == "x\n")
    check("empty bad range", err_code(ap, "", [rep(1, 2, "x")]) == "invalid_argument")
    # начало
    check("insert at start", ap(T, [rep(1, 1, "0\n")])[0] == "0\n" + T)
    check("delete first", ap(T, [rep(1, 2, "")])[0] == T[2:])
    # CRLF сохраняется в нетронутых строках
    C = "a\r\nb\r\nc\r\n"
    check("crlf preserved", ap(C, [rep(2, 3, "B\n")])[0] == "a\r\nB\nc\r\n")
    # соседние замены допустимы
    r, n = ap(T, [rep(2, 3, "B\n"), rep(3, 4, "C\n")])
    check("adjacent ok", r == "a\nB\nC\nd\ne\nf\ng\n" and n == 2)
    # несколько замен одной версии, применяются с конца
    r, n = ap(T, [rep(6, 7, "F\nF2\n"), rep(1, 2, "A\n")])
    check("multi", r == "A\nb\nc\nd\ne\nF\nF2\ng\n" and n == 2, repr(r))
    # отказы
    check("overlap", err_code(ap, T, [rep(2, 5, "x"), rep(4, 6, "y")]) == "invalid_argument")
    check("two inserts same pos", err_code(ap, T, [rep(3, 3, "x"), rep(3, 3, "y")]) ==
          "invalid_argument")
    check("insert at start of replace", err_code(ap, T, [rep(3, 3, "x"), rep(3, 5, "y")]) ==
          "invalid_argument")
    check("insert at end of replace", err_code(ap, T, [rep(3, 5, "y"), rep(5, 5, "x")]) ==
          "invalid_argument")
    check("empty op", err_code(ap, T, [rep(3, 3, "")]) == "invalid_argument")
    check("start 0", err_code(ap, T, [rep(0, 1, "x")]) == "invalid_argument")
    check("end beyond", err_code(ap, T, [rep(7, 9, "x")]) == "invalid_argument")
    check("reversed", err_code(ap, T, [rep(4, 3, "x")]) == "invalid_argument")
    check("bool bounds", err_code(ap, T, [rep(True, 2, "x")]) == "invalid_argument")
    check("extra field", err_code(ap, T, [{**rep(1, 2, "x"), "action": "r"}]) ==
          "invalid_argument")
    check("CR in new", err_code(ap, T, [rep(1, 2, "x\r\n")]) == "invalid_argument")
    check("too many", err_code(ap, T, [rep(1, 1, "x")] * 101) == "limit_exceeded")
    check("too big", err_code(ap, T, [rep(1, 2, "x" * (1024 * 1024 + 1))]) == "limit_exceeded")
    check("empty list", err_code(ap, T, []) == "invalid_argument")
    check("bom", err_code(L.decode_utf8, "\ufeffx".encode()) == "unsupported_format")
    check("non utf8", err_code(L.decode_utf8, b"\xff\xfe") == "unsupported_format")


def test_paths(tmp: Path):
    sp = P.split_rel
    for bad in ["..\\x", "a/../b", "./a", "/abs", "\\abs", "\\\\srv\\s", "//srv/s", "C\x3a\\x",
                "c:x", "a:stream", "file.txt:ads", "CON", "con.txt", "a/NUL.md", "LPT1",
                "x.", "x ", "a//b", "a\x01b", "", "  ", "\\\\?\\C\x3a\\x", "COM¹"]:
        check(f"reject {bad!r}", err_code(sp, bad) in ("path_forbidden", "invalid_argument"))
    check("ok path", sp("a/b\\c.md") == ["a", "b", "c.md"])
    root = tmp / "vault"
    (root / "raw" / "sub").mkdir(parents=True)
    (root / "wiki").mkdir()
    (root / "raw" / "sub" / "f.md").write_text("x", encoding="utf-8")
    outside = tmp / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("s", encoding="utf-8")
    v = P.Vault(root)
    check("resolve ok", v.resolve_in(v.raw, "sub/f.md", must_exist=True).name == "f.md")
    check("resolve missing", err_code(v.resolve_in, v.raw, "sub/none.md", must_exist=True) ==
          "not_found")
    # junction внутрь raw, указывающий наружу
    j = root / "raw" / "jn"
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(j), str(outside)],
                           capture_output=True, text=True)
        if r.returncode == 0:
            check("junction rejected", err_code(v.resolve_in, v.raw, "jn/secret.md") ==
                  "path_forbidden")
            check("junction dir rejected", err_code(v.resolve_in, v.raw, "jn") == "path_forbidden")
        else:
            print("SKIP junction:", r.stdout.strip(), r.stderr.strip())
    else:
        print("SKIP junction: только Windows")
    try:
        os.symlink(outside / "secret.md", root / "raw" / "ln.md")
        check("symlink rejected", err_code(v.resolve_in, v.raw, "ln.md") == "path_forbidden")
    except OSError as e:
        print("SKIP symlink:", type(e).__name__, e.winerror if hasattr(e, "winerror") else "")
    check("vault_rel ok", v.resolve_vault_rel("raw/sub/f.md", [v.raw]).name == "f.md")
    check("vault_rel other area", err_code(v.resolve_vault_rel, "wiki/x.md", [v.raw]) ==
          "path_forbidden")
    check("vault_rel area itself", err_code(v.resolve_vault_rel, "raw", [v.raw]) ==
          "path_forbidden")
    return v


def test_fs(tmp: Path):
    d = tmp / "fs"
    d.mkdir()
    t = d / "a.txt"
    F.atomic_create(t, b"1")
    check("create", t.read_bytes() == b"1")
    check("create exists", err_code(F.atomic_create, t, b"2") == "already_exists")
    check("create unchanged", t.read_bytes() == b"1")
    F.atomic_replace(t, b"3")
    check("replace", t.read_bytes() == b"3")
    check("no tmp left", not [p for p in d.iterdir() if p.name.startswith(F.TMP_PREFIX)])
    rec = F.seal({"b": 1, "a": "я"})
    check("seal", rec["sha256"] == F.record_sha256(rec))
    check("pages sha order", F.pages_set_sha256([("b", "2"), ("a", "1")]) ==
          F.pages_set_sha256([("a", "1"), ("b", "2")]))
    # блокировка: поток и отдельный процесс
    lk = F.lock_path_for(tmp, "test")
    order = []

    def worker(i):
        with F.file_lock(lk, timeout=10):
            order.append(("in", i))
            import time
            time.sleep(0.05)
            order.append(("out", i))
    ths = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    [x.start() for x in ths]
    [x.join() for x in ths]
    ok = all(order[k][0] == "in" and order[k + 1] == ("out", order[k][1])
             for k in range(0, len(order), 2))
    check("thread lock serial", ok and len(order) == 8, str(order))
    code = ("from wikicore.base import fsutil as F; "
            "from wikicore.base.errors import OpError\n"
            "from pathlib import Path\n"
            "try:\n"
            "    with F.file_lock(Path(r'%s'), timeout=0.5): print('GOT')\n"
            "except OpError as e: print(e.code)") % (lk,)
    with F.file_lock(lk, timeout=5):
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           timeout=30)
    check("process lock blocks", r.stdout.strip() == "dependency_unavailable",
          r.stdout + r.stderr)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    check("process lock free", r.stdout.strip() == "GOT", r.stdout + r.stderr)


def test_run_op():
    def ok(res):
        res.done("a")
        res.data["x"] = 1
    check("run_op ok", run_op(ok) == {"outcome": "completed", "data": {"x": 1},
                                      "completed_steps": ["a"]})

    def bad(res):
        res.done("a")
        raise OpError("version_conflict", "m")
    out = run_op(bad)
    check("run_op partial", out["outcome"] == "partial" and out["error"]["code"] ==
          "version_conflict")

    def crash(res):
        raise RuntimeError("boom")
    check("run_op crash", run_op(crash)["outcome"] == "not_applied")


def test_ledger(tmp: Path):
    from wikicore.formats import ledger as G
    d = tmp / 'led'
    d.mkdir()
    log = d / 'log.md'
    st = G.parse_log(log)
    check('log absent ok', st.ok and st.next_seq == 1 and st.last_sha is None)
    src = [{'path': 'raw/a.md', 'sha256': '0' * 64}]
    recs = wikilog.append_records(log, st, [{'type': 'ingest_begin', 'ingest_id': 'I1', 'sources': src}], heading='ingest тест')
    check('append seq1', recs[0]['seq'] == 1 and recs[0]['prev'] is None)
    wikilog.append_records(log, st, [{'type': 'write_intent', 'ingest_id': 'I1', 'page': 'SUM-0001-a.md', 'before': None, 'target': 'x'}])
    st2 = G.parse_log(log)
    check('chain ok', st2.ok and len(st2.records) == 2 and st2.records[1]['prev'] == st2.records[0]['sha256'], str(st2.problems))
    check('state matches file', st2.last_sha == st.last_sha and st2.next_seq == 3)
    ing = G.ingest_states(st2)
    check('dangling intent', len(ing['I1'].dangling) == 1 and not ing['I1'].pages)
    wikilog.append_records(log, st2, [{'type': 'write_result', 'intent_seq': 2, 'status': 'written', 'sha256_after': 'a' * 64}])
    st3 = G.parse_log(log)
    ing = G.ingest_states(st3)
    check('page accounted', 'SUM-0001-a.md' in ing['I1'].pages and not ing['I1'].dangling and not G.dangling_intents(st3))
    check('last_page_sha', G.last_page_sha(st3) == {'SUM-0001-a.md': 'a' * 64})
    raw = log.read_bytes()
    check('header once', raw.count('# Журнал wiki'.encode()) == 1)
    bad = d / 'bad.md'
    bad.write_bytes(raw.replace(b'"page":"SUM-0001-a.md"', b'"page":"SUM-0001-b.md"'))
    sb = G.parse_log(bad)
    check('tamper detected', not sb.ok, str(sb.problems))
    check('tamper stops writes', err_code(wikilog.append_records, bad, sb, [{'type': 'x'}]) == 'operation_incomplete')
    gap = d / 'gap.md'
    gap.write_bytes(b'\n'.join(l for l in raw.split(b'\n') if b'"seq":2,' not in l))
    sg = G.parse_log(gap)
    check('gap detected', not sg.ok, str(sg.problems))
    cut = d / 'cut.md'
    cut.write_bytes(raw.rstrip(b'\n')[:-10] + b'\n')
    check('truncated record detected', not G.parse_log(cut).ok)
    sp = d / 'SOURCES.md'
    entries = {'raw/b c.md': {'path': 'raw/b c.md', 'sha256': 'b' * 64, 'ingest_id': 'I1'}, 'raw/a.md': {'path': 'raw/a.md', 'sha256': 'c' * 64, 'ingest_id': 'I1'}}
    wikilog.write_sources(sp, entries)
    got, probs = G.parse_sources(sp)
    check('sources roundtrip', got == entries and not probs, str(probs))
    stext = sp.read_text(encoding='utf-8')
    check('sources sorted', stext.index('raw/a.md') < stext.index('raw/b c.md'))
    check('sources absent', G.parse_sources(d / 'none.md') == ({}, []))
    wiki = d / 'wiki'
    wiki.mkdir()
    (wiki / 'SUM-0001-a.md').write_bytes(b'x')
    pairs, h = G.ingest_page_set(wiki, ing['I1'])
    check('page set', pairs == [['SUM-0001-a.md', F.sha256_bytes(b'x')]] and h == F.pages_set_sha256(pairs))


def test_catalog(tmp: Path):
    from wikicore.formats import catalog as K
    from wikicore.formats import lintrules as R
    rules = R.load_rules(vault_rules())
    w = tmp / 'cat' / 'wiki'
    w.mkdir(parents=True)

    def wp(name, text):
        (w / name).write_bytes(text.encode('utf-8'))
    check('catalog empty', K.max_number(w) == 0 and not K.build(w, rules).diagnostics)
    wp('DEF-0001-klient.md', '''---
status: draft
aliases: [Клиент]
sources: [SUM-0002-spec.md]
---
# Клиент

См. [[SUM-0002-spec#Раздел]] и `[[not-a-link]]`.

~~~
[[ignored]]
# not heading
~~~
''')
    wp('SUM-0002-spec.md', '''---
status: draft
sources: [raw/spec.md]
---
# Спецификация

## Раздел

Текст.
''')
    b1 = K.build(w, rules)
    check('catalog clean', b1.diagnostics == [] and b1.foreign == [], str(b1.diagnostics))
    g = b1.graph
    check('graph pages', [p['name'] for p in g['pages']] == ['DEF-0001-klient', 'SUM-0002-spec'])
    check('graph headings', len([h for h in g['headings'] if h['page'] == 'DEF-0001-klient']) == 1 and len([h for h in g['headings'] if h['page'] == 'SUM-0002-spec']) == 2)
    by = {}
    for e in g['edges']:
        by.setdefault(e['type'], []).append(e)
    check('graph edge counts', len(by.get('links', [])) == 1 and len(by.get('cites', [])) == 2 and len(by.get('contains', [])) == 3, str({k: len(v) for k, v in by.items()}))
    check('graph link location', by['links'][0]['to'] == 'SUM-0002-spec' and by['links'][0]['location']['line'] == 8 and by['links'][0]['location']['section'] == 'Раздел', str(by['links']))
    b2 = K.build(w, rules)
    check('catalog deterministic', b1.graph_bytes == b2.graph_bytes and b1.index_bytes == b2.index_bytes)
    check('index content', '[[DEF-0001-klient]]' in b1.index_bytes.decode('utf-8') and 'sha256' in b1.index_bytes.decode('utf-8'))
    wp('CON-0002-dup.md', '---\nstatus: draft\nsources: []\n---\n# Дубль номера\n')
    wp('CON-0003-bad.md', '---\nstatus: draft\nsources: []\n---\n# Плохие ссылки\n\n[[SUM-0099-x]] и [[DEF-0001-klient#Нет такого]]\n')
    wp('ENT-0004-a.md', '---\nstatus: superseded\nsources: []\nsuperseded_by: ENT-0005-b\n---\n# A\n')
    wp('ENT-0005-b.md', '---\nstatus: superseded\nsources: []\nsuperseded_by: ENT-0004-a\n---\n# B\n')
    wp('notes.txt', 'посторонний')
    wp('.tmp-product-agent-ab12', 'tmp')
    b3 = K.build(w, rules)
    probs = [x['problem'] for x in b3.diagnostics]

    def has(sub):
        return any(sub in t for t in probs)
    check('diag unresolved link', has('неразрешённая ссылка'), str(probs))
    check('diag missing section', has('не найден в DEF-0001-klient'), str(probs))
    check('diag duplicate number', has('повтор номера 0002'), str(probs))
    check('diag supersede cycle', has('цикл superseded_by'), str(probs))
    check('diag foreign file', has('посторонний файл') and b3.foreign == ['notes.txt'], str(b3.foreign))
    check('tmp file ignored', '.tmp-product-agent-ab12' not in b3.foreign)
    check('max number', K.max_number(w) == 5)
    check('graph pages after', len(b3.graph['pages']) == 6)


CFG = '''schema_version: 1
storage:
  root: '@ROOT@'
providers:
  routerai:
    protocol: openai_chat_completions
    url: https://example.invalid/v1
    api_key_env: ROUTERAI_API_KEY
services:
  web_search:
    provider: routerai
    model: test/model
    generation: {max_tokens: 1000}
    response_reserve_tokens: 2000
    timeout_seconds: 180
    verified_filters: []
  checker:
    limits: {lint_script_runs_per_ingest: 3}
  project:
    calculation: {timeout_seconds: 300, output_limit_bytes: 65536}
'''


def test_config(tmp: Path):
    from unittest.mock import patch
    with patch.dict(os.environ, {"CHECKER_MODEL": "test/checker"}):
        _test_config(tmp)


def _test_config(tmp: Path):
    from wikicore.base import config as C
    p = tmp / 'servers.yaml'
    base = CFG.replace('@ROOT@', str(tmp))
    p.write_text(base, encoding='utf-8')
    w = C.load('web_search', p)
    check('cfg web model', w.web_search.model == 'test/model' and w.web_search.generation == {'max_tokens': 1000})
    check('cfg root', w.root == tmp)
    c = C.load('checker', p)
    check('cfg checker no profile', c.checker is None and c.checker_problem is not None)
    check('cfg checker limits', c.project['limits'] == {'lint_script_runs_per_ingest': 3})
    pr = C.load('project', p)
    check('cfg project', pr.project['calculation']['timeout_seconds'] == 300)
    check('calculation uses server Python', pr.project['calculation']['python'] == sys.executable)
    try:
        p.write_text(base.replace('  checker:\n', '  checker:\n    listen: {host: 127.0.0.1, port: 8765}\n'), encoding='utf-8')
        C.load('checker', p)
        check('cfg rejects removed listen', False)
    except C.ConfigError as e:
        check('cfg rejects removed listen', 'неподдерживаемые' in str(e) or 'listen' in str(e))
    p.write_text(base, encoding='utf-8')
    check('cfg secret names', C.secret_env_names(pr.raw) == ['ROUTERAI_API_KEY'])

    profile = '''    provider: routerai
    generation: {max_tokens: 1000}
    context_tokens: 32000
    response_reserve_tokens: 2000
    timeout_seconds: 180
'''
    full = base.replace('  checker:\n', '  checker:\n' + profile)
    p.write_text(full, encoding='utf-8')
    c = C.load('checker', p)
    check('cfg model from env', c.checker.model == 'test/checker' and
          set(c.checker.extra) == {'limits'})
    from unittest.mock import patch
    for value in (None, '', '   '):
        with patch.dict(os.environ):
            if value is None:
                os.environ.pop('CHECKER_MODEL', None)
            else:
                os.environ['CHECKER_MODEL'] = value
            try:
                C.load('checker', p)
                check('cfg missing/empty env ' + repr(value), False)
            except C.ConfigError as e:
                check('cfg missing/empty env ' + repr(value), 'модель не настроена' in str(e))
    with patch.dict(os.environ, {'CHECKER_MODEL': 'owner/another-model'}):
        check('cfg new load reads env', C.load('checker', p).checker.model == 'owner/another-model')
        check('cfg loaded model unchanged', c.checker.model == 'test/checker')
    for field in ('model', 'family', 'executor_family', 'profile'):
        p.write_text(full.replace('  checker:\n', '  checker:\n    ' + field + ': old\n'), encoding='utf-8')
        try:
            C.load('checker', p)
            check('cfg rejects removed ' + field, False)
        except C.ConfigError as e:
            check('cfg rejects removed ' + field, 'неподдерживаемые' in str(e))

    def bad(text, service='web_search'):
        q = tmp / 'bad.yaml'
        q.write_text(text, encoding='utf-8')
        try:
            C.load(service, q)
        except C.ConfigError as e:
            return str(e)
        return None
    check('cfg anchor', 'якор' in (bad(base.replace('generation: {max_tokens: 1000}', 'generation: &g {max_tokens: 1000}')) or ''))
    check('cfg unknown top field', 'неподдерживаемые' in (bad(base + 'extra: 1\n') or ''))
    check('cfg key value instead of env name', 'имя переменной' in (bad(base.replace('api_key_env: ROUTERAI_API_KEY', 'api_key_env: sk-abc123')) or ''))
    check('cfg http url', 'https://' in (bad(base.replace('https://example.invalid', 'http://example.invalid')) or ''))
    check('cfg missing model', bad(base.replace('    model: test/model\n', '')) is not None)
    check('cfg schema version', 'schema_version' in (bad(base.replace('schema_version: 1', 'schema_version: 2')) or ''))
    check('cfg relative root', 'абсолютный' in (bad(CFG.replace('@ROOT@', 'rel/x')) or ''))
    try:
        C.load('web_search', tmp / 'nope.yaml')
        check('cfg missing file', False)
    except C.ConfigError:
        check('cfg missing file', True)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="product-agent-test-"))
    try:
        test_lines()
        test_paths(tmp)
        test_fs(tmp)
        test_run_op()
        test_ledger(tmp)
        test_catalog(tmp)
        test_config(tmp)
    finally:
        j = tmp / "vault" / "raw" / "jn"
        if j.exists() or os.path.lexists(j):
            os.rmdir(j)  # удаляет только junction, не цель
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"checks: {COUNT}, failed: {len(FAILS)}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
