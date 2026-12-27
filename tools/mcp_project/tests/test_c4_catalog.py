
from testsupport.paths import vault_rules
"""Acceptance scenarios for the shared C4 catalogue and installed PlantUML."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wikicore import approval, c4model, c4publish, catalog, checkops, plantuml, wikiops
from wikicore.checkerlink import LocalChecker
from wikicore.errors import run_op
from wikicore.fsutil import sha256_file
from wikicore.lintcheck import run_lint
from wikicore.project_base import Ctx
from wikicore.taskmodel import Card, SEC_RESULT, content_sha256

HERE = Path(__file__).resolve().parent
RULES = vault_rules()
UNKNOWN = "не описано"
SUM = "SUM-0001-source"
RAW = "raw/source.md"
DATE = "2026-10-22"
CITE = f"([[{SUM}]], строка 1, «пример»)"


def document(title, body="", status="draft"):
    return f"---\nstatus: {status}\nsources: [{RAW}]\n---\n# {title}\n\n{body}"


def table(heading, rows):
    fields = c4model.HEADERS[heading]
    return "\n".join("| " + " | ".join(row) + " |" for row in
                     [fields, ["---"] * len(fields), *rows]) + "\n"


def element(title, status=UNKNOWN, kind="система", parent=None, flows=(), uses=(),
            extra_evidence=(), when=DATE):
    fields = [["Тип", kind], ["Внешняя", "нет"], ["Статус", status]]
    if kind == "контейнер":
        fields.append(["Технология", "Python"])
        if parent:
            fields.append(["Родитель", "[[" + parent + "]]"])
    proof = [["статус", when, CITE]] if status != UNKNOWN else []
    rows = []
    for key, dest, label, state, described in flows:
        rows.append([key, "[[" + dest + "]]", label, "", UNKNOWN, state, described])
        proof.append(["поток " + key, when, CITE])
    if kind == "роль":
        rel = "Пользуется"
        rows = [[key, "[[" + dest + "]]", label, state] for key, dest, label, state in uses]
        proof.extend(["пользуется " + key, when, CITE] for key, *_ in uses)
    else:
        rel = "Потоки"
    body = ("## Модель C4\n\n" + table("Поля", fields) + "\n### " + rel + "\n\n"
            + table(rel, rows) + "\n### Свидетельства\n\n" + table("Свидетельства", proof + list(extra_evidence)))
    return document(title, body)


class Acceptance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for sub in ("wiki", "raw", "workspace/verdicts", "workspace/decisions", "workspace/tasks"):
            (self.root / sub).mkdir(parents=True)
        self.checker = checkops.CheckerCtx(self.root, RULES, model=None)
        self.ctx = Ctx(self.root, RULES, checker=LocalChecker(self.checker))
        if self._testMethodName not in ("test_plain_pages_no_java", "test_hierarchy_and_flows",
                                        "test_missing_programs") and plantuml.missing(self.ctx.rules):
            self.skipTest("Для проверки реального синтаксиса нужны Java, PlantUML, Graphviz")
        self.wiki = self.ctx.wiki
        (self.root / RAW).write_bytes("пример\n".encode())
        self.put(SUM, document("Источник"))

    def put(self, name, text):
        (self.wiki / (name + ".md")).write_bytes(text.encode())

    def ok(self, func, *args):
        r = run_op(func, self.ctx, *args)
        self.assertEqual(r["outcome"], "completed", r.get("error"))
        return r["data"]

    def build(self):
        return catalog.build(self.wiki, self.ctx.rules)

    def test_reporting(self):
        names = ["Питомник", "Склад растений", "Ботанический справочник", "Касса магазина",
                 "Теплица", "Витрина магазина растений"]
        labels = ["Поставки саженцев", "Остатки растений", "Карточки сортов",
                  "Цены на горшки", "Даты цветения"]
        keys = ["seedlings", "stock", "varieties", "pot-prices", "bloom-dates"]
        for i, title in enumerate(names):
            flows = [(keys[i], "ENT-0102-s" if not i else "ENT-0106-s", labels[i],
                      "планируется" if i == 4 else UNKNOWN, "описан" if i else "подразумевается")] if i < 5 else []
            self.put(f"ENT-010{i+1}-s", element(title, "работает" if i in (1, 2) else UNKNOWN, flows=flows))
        built = self.build()
        self.assertFalse(built.diagnostics, built.diagnostics)
        self.assertEqual(built.views["c4/landscape.puml"], (HERE / "fixtures/c4-reporting.puml").read_bytes())
        asis = built.views["c4/landscape-asis.puml"].decode().splitlines()
        for path, view in built.views.items():
            self.assertEqual(view.splitlines()[1], b"!pragma layout elk", path)
            self.assertEqual(view.count(b"!pragma"), 1, path)
        self.assertEqual(len(asis), 4)
        self.assertIn("нет элементов", asis[2])
        self.assertEqual((len(built.graph["model"]["nodes"]), len(built.graph["model"]["edges"])), (6, 5))
        self.assertEqual(len(built.views), 8)
        self.ok(wikiops.wiki_catalog_rebuild)
        self.assertIn("## Модель систем", (self.wiki / "index.md").read_text("utf-8"))
        self.assertEqual(len(self.ok(wikiops.wiki_graph_read, "Склад растений", None, "model", 1)["nodes"]), 3)

    def test_hierarchy_and_flows(self):
        a, b, c = "ENT-0002-a", "ENT-0003-b", "ENT-0004-c"
        self.put(a, element("A"))
        flow = ("one", b, "Данные", "работает", "описан")
        self.put(c, element("C", kind="контейнер", parent=a, flows=[flow, ("two", *flow[1:])],
                            extra_evidence=[["поток one", DATE, CITE]]))
        self.put(b, element("B", flows=[("back", c, "Ответ", "работает", "описан")]))
        built = self.build()
        self.assertIn('System_Boundary(e_0002', built.views["c4/cnt-e_0002.puml"].decode())
        view = built.views["c4/landscape-asis.puml"].decode()
        self.assertIn('Rel(e_0002, e_0003, "Данные; Данные"', view)
        self.assertIn('Rel(e_0003, e_0002, "Ответ"', view)
        self.assertEqual(len(built.graph["model"]["edges"]), 4)
        self.put(c, element("C", kind="контейнер", parent=a, flows=[flow, ("two", *flow[1:])]))
        self.assertEqual(self.build().views, built.views)
        planned = ("later", b, "План", "планируется", "описан")
        self.put(c, element("C", kind="контейнер", parent=a, flows=[flow, planned]))
        landscape = self.build().views["c4/landscape.puml"].decode()
        self.assertIn('Rel(e_0002, e_0003, "План", $tags="planned")', landscape)
        self.assertIn('Rel(e_0002, e_0003, "Данные")', landscape)
        self.put(b, element("B", "планируется", when="2026-10-23"))
        built = self.build()
        self.assertTrue(any("противоречие" in d["problem"] and d["severity"] == "note" for d in built.diagnostics))
        self.assertNotIn("Rel(", built.views["c4/landscape-asis.puml"].decode())
        self.put(b, element("B", "планируется"))
        self.assertTrue(any("противоречие" in d["problem"] and d["severity"] == "error" for d in self.build().diagnostics))
        self.put(c, element("C", kind="контейнер"))
        self.assertTrue(any(d["severity"] == "error" for d in self.build().diagnostics))
        self.put(a, element("A", "прекращена"))
        self.put(c, element("C", "работает", kind="контейнер", parent=a))
        self.assertTrue(any("статус контейнера" in d["problem"] for d in self.build().diagnostics))

    def test_markup_and_stable_names(self):
        a, b = "ENT-0002-alpha", "ENT-0003-beta"
        self.put(b, element("B"))
        self.put(a, element("A", flows=[("x", b, r'Тест "А" \| [[ENT-0003-beta|Б]]<br>[[ENT-0003-beta]]', UNKNOWN, "описан")]))
        original = self.build()
        self.assertIn('Тест <U+0022>А<U+0022> | Б B', original.views["c4/landscape.puml"].decode())
        self.assertFalse(plantuml.validate(original.diagram_jobs, self.ctx.rules))
        self.put("ENT-0004-no-model", document("Обычная ENT", "~~~markdown\n" + element("Ignored") + "\n~~~\n"))
        (self.wiki / (a + ".md")).rename(self.wiki / "ENT-0002-renamed.md")
        self.put("ENT-0002-renamed", element("Новое имя", flows=[("x", b, "X", UNKNOWN, "описан")]))
        self.assertEqual(set(self.build().views), set(original.views))
        self.assertEqual(len(self.build().graph["model"]["nodes"]), 2)
        self.put("CON-0005-view", document("Вставка", "![[c4/landscape.puml]]\n![[c4/missing.puml]]"))
        built = self.build()
        self.assertFalse(built.parsed["CON-0005-view.md"].attachments)
        self.assertEqual(sum("нет вида" in d["problem"] for d in built.diagnostics), 1)

    def test_missing_programs(self):
        def files():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

        with patch.dict(self.ctx.rules.raw["plantuml"], java="", jar="", dot=""):
            sources = [{"path": RAW, "expected_sha256": sha256_file(self.root / RAW)}]
            iid = self.ok(wikiops.ingest_begin, sources)["ingest_id"]
            for text in (element("Сайт"), document("Сайт", "~~~plantuml\n@startuml\n@enduml\n~~~\n")):
                before = files()
                result = run_op(wikiops.wiki_page_create, self.ctx, iid, "ENT", "shop", text)
                self.assertEqual(result["error"]["code"], "dependency_unavailable")
                for key in ("AGENT_JAVA", "AGENT_PLANTUML_JAR", "AGENT_GRAPHVIZ_DOT", "текстом"):
                    self.assertIn(key, result["error"]["message"])
                self.assertEqual(before, files())
            self.put("ENT-0002-shop", element("Сайт"))
            before = files()
            for fn, args in [(wikiops.ingest_begin, (sources,)), (wikiops.wiki_catalog_rebuild, ())]:
                self.assertEqual(run_op(fn, self.ctx, *args)["error"]["code"], "dependency_unavailable")
                self.assertEqual(before, files())
            self.ok(wikiops.wiki_page_read, "ENT-0002-shop")
            self.ok(wikiops.wiki_page_search, "Сайт")

    def test_plain_pages_no_java(self):
        self.put("ENT-0002-ent", document("Сущность"))
        with patch("subprocess.run", side_effect=AssertionError("unexpected Java")):
            self.ok(wikiops.wiki_catalog_rebuild)
            self.assertTrue(self.ok(wikiops.wiki_graph_read)["stored_graph_current"])
            self.ok(wikiops.wiki_page_search, "Сущность")
            self.assertEqual(self.ok(wikiops.wiki_graph_read, None, None, "model")["nodes"], [])
            self.assertNotIn("## Модель систем", self.build().index_bytes.decode())
            self.assertFalse(run_lint(self.root, self.ctx.rules).failed)
            iid = self.ok(wikiops.ingest_begin, [{"path": RAW, "expected_sha256": sha256_file(self.root / RAW)}])["ingest_id"]
            self.ok(wikiops.wiki_page_replace, SUM, sha256_file(self.wiki / (SUM + ".md")),
                    document("Источник", "пример"), {"ingest_id": iid})
            self.assertTrue(self.ok(wikiops.ingest_finish, iid)["finished"])

    def test_publish_recovery_concurrent_and_pruning(self):
        self.put("ENT-0002-a", element("A"))
        self.put("ENT-0003-c", element("C", kind="контейнер", parent="ENT-0002-a"))
        self.ok(wikiops.wiki_catalog_rebuild)
        before = {p: p.read_bytes() for p in (self.wiki / "c4").iterdir()}
        before.update({p: p.read_bytes() for p in [self.wiki / "graph.json", self.wiki / "index.md", self.wiki / "log.md"]})
        self.assertFalse(self.ok(wikiops.wiki_catalog_rebuild)["changed"])
        self.assertTrue(all(p.read_bytes() == v for p, v in before.items()))
        self.put("ENT-0002-a", element("Б"))
        replace = c4publish.atomic_replace
        interrupted = False
        def fail_once(path, data):
            nonlocal interrupted
            if path.name == "index.md" and not interrupted:
                interrupted = True
                raise OSError("test interrupted publication")
            return replace(path, data)
        with patch.object(c4publish, "atomic_replace", fail_once):
            error = run_op(wikiops.wiki_catalog_rebuild, self.ctx)["error"]
        self.assertEqual(error["code"], "operation_incomplete")
        self.assertTrue(all(p.read_bytes() == v for p, v in before.items()))
        self.put("ENT-0003-c", document("C"))
        class Shutdown(BaseException):
            pass
        def stop_before_index(path, data):
            if path.name == "index.md":
                raise Shutdown()
            return replace(path, data)
        with patch.object(c4publish, "atomic_replace", stop_before_index), self.assertRaises(Shutdown):
            run_op(wikiops.wiki_catalog_rebuild, self.ctx)
        self.assertTrue(c4publish.journal(self.wiki).is_file())
        extra = self.wiki / "c4/user.puml"
        extra.write_bytes(b"untouched")
        with ThreadPoolExecutor(2) as pool:
            changes = list(pool.map(lambda _: self.ok(wikiops.wiki_catalog_rebuild)["changed"], range(2)))
        self.assertEqual(sum(bool(c) for c in changes), 1)
        self.assertFalse((self.wiki / "c4/cnt-e_0002.puml").exists())
        self.assertFalse(c4publish.journal(self.wiki).exists())
        self.assertEqual(extra.read_bytes(), b"untouched")
        self.assertTrue(self.ok(wikiops.wiki_graph_read)["stored_graph_current"])

    def test_ingest_baseline_dependencies_and_entry_points(self):
        source = self.root / RAW
        sha = sha256_file(source)
        iid = self.ok(wikiops.ingest_begin, [{"path": RAW, "expected_sha256": sha}])["ingest_id"]
        # Register an existing summary with this ingest through its normal write path.
        summary = self.wiki / (SUM + ".md")
        self.ok(wikiops.wiki_page_replace, SUM, sha256_file(summary), document("Источник", "пример\n"),
                {"ingest_id": iid})
        a = self.ok(wikiops.wiki_page_create, iid, "ENT", "first", element("A"))
        name = Path(a["page"]).stem
        self.ok(wikiops.wiki_catalog_rebuild)
        old = {p: p.read_bytes() for p in (self.wiki / "c4").iterdir()}
        old.update({p: p.read_bytes() for p in (self.wiki / "graph.json", self.wiki / "index.md")})
        self.ok(wikiops.wiki_page_replace, name, a["sha256"], element("B"), {"ingest_id": iid})
        absent = str(self.root / "absent.jar")
        for rules, config in [(self.ctx.rules, {"jar": absent}), (self.ctx.rules, {"timeout_seconds": 0.001}),
                              (self.checker.rules, {"jar": absent})]:
            with patch.dict(rules.raw["plantuml"], config):
                result = run_op(wikiops.ingest_finish, self.ctx, iid)
            self.assertEqual(result["error"]["code"], "dependency_unavailable", result)
            self.assertTrue(all(path.read_bytes() == data for path, data in old.items()))
            self.assertFalse(self.ctx.sources_path.exists())
            self.assertFalse(self.ok(wikiops.ingest_status, iid)["finished"])
        with patch("wikicore.c4views.generate", side_effect=OSError("interrupted generation")):
            result = run_op(wikiops.ingest_finish, self.ctx, iid)
        self.assertEqual(result["error"]["code"], "operation_incomplete")
        self.assertEqual(result["error"]["object"]["available_generation"], sha256_file(self.wiki / "graph.json"))
        self.assertTrue(all(path.read_bytes() == data for path, data in old.items()))
        self.assertFalse(self.ctx.sources_path.exists())
        finished = self.ok(wikiops.ingest_finish, iid)
        self.assertEqual([x["name"] for x in finished["model_changes"]["nodes"]["added"]], ["B"])
        self.assertTrue(self.ctx.sources_path.is_file())
        self.assertEqual(self.ok(wikiops.ingest_finish, iid)["model_changes"], finished["model_changes"])

        # Start each entry point with a stale view and verify that it repairs the whole generation.
        view = self.wiki / "c4/landscape.puml"
        def verify_view(title):
            self.assertIn(f'"{title}"', view.read_text("utf-8"))
            self.assertTrue(self.ok(wikiops.wiki_graph_read, None, None, "model")["stored_graph_current"])
        view.write_bytes(b"stale")
        new_raw = "raw/moved.md"
        source.rename(self.root / new_raw)
        self.ok(wikiops.source_relink, RAW, new_raw, sha)
        verify_view("B")
        ent = self.wiki / (name + ".md")
        self.ok(wikiops.wiki_page_correct_batch, "владелец: уточнить имя", [
            {"page": name, "expected_sha256": sha256_file(ent), "content": ent.read_text("utf-8").replace("# B\n", "# C\n")}])
        verify_view("C")
        self.put("DEF-0010-word", document("Термин").replace(RAW, new_raw))
        definition = self.wiki / "DEF-0010-word.md"
        view.write_bytes(b"stale")
        self.ok(approval.wiki_page_approve, definition.stem, sha256_file(definition),
                definition.read_text("utf-8"), "утверждаю термин")
        verify_view("C")

    def test_replacement_and_evidence_lint(self):
        a, b = "ENT-0002-a", "ENT-0003-b"
        flow = ("data", b, "Данные", UNKNOWN, "описан")
        self.put(a, element("A", flows=[flow]))
        self.put(b, element("B"))
        self.ok(wikiops.wiki_catalog_rebuild)
        iid = self.ok(wikiops.ingest_begin, [{"path": RAW, "expected_sha256": sha256_file(self.root / RAW)}])["ingest_id"]
        replacement = self.ok(wikiops.wiki_page_create, iid, "ENT", "successor", element("Преемник"))
        dest = Path(replacement["page"]).stem
        def edit(name, text):
            return self.ok(wikiops.wiki_page_replace, name, sha256_file(self.wiki / (name + ".md")),
                           text, {"ingest_id": iid})
        edit(SUM, document("Источник", "пример"))
        edit(b, document("B").replace("status: draft", "status: superseded\nsuperseded_by: " + dest))
        failed = run_op(wikiops.ingest_finish, self.ctx, iid)
        self.assertEqual(failed["data"]["lint"]["verdict"], "failed", failed)
        self.assertFalse(self.ctx.sources_path.exists())
        edit(a, element("A", flows=[("data", dest, *flow[2:])]))
        report = self.ok(wikiops.ingest_finish, iid)["model_changes"]
        self.assertEqual(report["replacements"], [{"before": b, "after": dest}])
        diff = report["edges"]["changed"][0]["fields"]
        self.assertIn({"field": "to", "before": "e_0003", "after": "e_0004"}, diff)
        self.put(a, element("A", flows=[("data", dest, *flow[2:])]).replace("«пример»", "«нет в источнике»"))
        self.assertTrue(any(f["check"] == "c4_evidence" and f["severity"] == "error"
                            for f in run_lint(self.root, self.ctx.rules).findings))

    def check_diagram_entries(self, cases):
        source = ""
        expected = []
        for header, body, problem in cases:
            if problem:
                severity = "note" if problem.startswith("превышен") else "error"
                expected.append((severity, problem))
            source += f"~~~plantuml\n@startuml\n{header}\n{body}\n@enduml\n~~~\n\n"
        iid = self.ok(wikiops.ingest_begin, [
            {"path": RAW, "expected_sha256": sha256_file(self.root / RAW)}])["ingest_id"]
        self.ok(wikiops.wiki_page_replace, SUM, sha256_file(self.wiki / (SUM + ".md")),
                document("Источник", source), {"ingest_id": iid})
        self.ok(wikiops.wiki_page_create, iid, "ENT", "first", element("A"))
        finish = run_op(wikiops.ingest_finish, self.ctx, iid)
        manual = run_op(checkops.wiki_lint_run, self.checker)
        def compare(findings):
            self.assertCountEqual([(f["severity"], f["reason"]) for f in findings
                                   if f["check"] == "plantuml"], expected)
        for review in (finish["data"]["lint"], manual["data"]):
            compare(run_op(checkops.review_read, self.checker, review["review_id"])["data"]["findings"])
        scripts = checkops._verify_scripts(self.checker, self.root / "workspace/tasks",
                                           [{"role": "primary"}], {"result.md": source})
        compare(scripts.findings)

    def test_class_diagrams(self):
        header = "' diagram: class"
        syntax = "PlantUML: синтаксис или тип не соответствует class"
        self.check_diagram_entries([
            (header + "; c4: e_0002", "class A\nclass B\nclass C\nA -- B\nB <|-- C", None),
            (header, "class A", None),
            (header + "; c4: e_9999", "class A", "отсутствует привязка к элементу модели"),
            (header, "\n".join(f"class C{i}" for i in range(11)), "превышен рекомендуемый размер: classes = 11"),
            (header, "class A\n??? invalid syntax", syntax),
            (header, "participant A\nA -> B: hello", syntax),
            (header, "class A <<навык>> {\n-- Сервер проекта --\nrun()\n}", None),
            (header, "!pragma layout elk\nabstract A\ninterface B\nenum C\nA ..|> B", None),
            ("!pragma layout elk\n" + header, "class A", "ожидались @startuml, служебная строка типа и @enduml"),
        ])

    def test_forbidden_pragmas(self):
        # A forbidden directive suppresses Java for the entire batch.
        error = "директива вне разрешённого набора PlantUML"
        elk = "!pragma layout elk\n"
        self.check_diagram_entries([
            ("' diagram: class", "!define X\nclass A", error),
            ("' diagram: state", elk + "[*] --> A", error),
            ("' diagram: sequence; c4: e_0002", elk + "A -> B", error),
            ("' diagram: er; c4: e_0002", elk + "entity A", error),
            ("' diagram: class", "!pragma layout smetana\nclass A", error),
            ("' diagram: class", elk * 2 + "class A", error),
        ])

    def test_local_and_result(self):
        def diagram(header, body):
            return "~~~plantuml\n@startuml\n" + header + "\n" + body + "\n@enduml\n~~~\n"
        model = {"nodes": [{"key": "e_0002", "name": "A"}]}
        seq = "' diagram: sequence; c4: e_0002"
        cases = [(diagram(seq, '!include https://invalid.example/file'), False),
                 (diagram(seq, 'participant "B" as e_0002'), False), (diagram("", "[*] --> A"), False),
                 (diagram(seq, 'participant "A" as e_0002\nparticipant Queue\ne_0002 -> Queue'), True),
                 (diagram("' diagram: state", "[*] --> A"), True),
                 (diagram("' diagram: er; c4: e_0002", "entity Item {\n id : int\n}"), True),
                 (diagram("' diagram: state", "participant A"), False)]
        for source, valid in cases:
            jobs, diags = plantuml.inspect({"r.md": source}, model, self.ctx.rules)
            self.assertEqual(not (diags or plantuml.validate(jobs, self.ctx.rules)), valid, source)
            if "https:" in source:
                self.assertEqual(jobs, [])
        self.put("ENT-0002-a", element("A") + "\n" + cases[0][0])
        with patch("subprocess.run", side_effect=AssertionError("unexpected Java")):
            result = run_op(wikiops.wiki_catalog_rebuild, self.ctx)
            self.assertTrue(result["error"]["object"]["diagnostics"][0]["forbidden_directive"])
            self.assertTrue(run_lint(self.root, self.ctx.rules).failed)
            manual = run_op(checkops.wiki_lint_run, self.checker)
            self.assertEqual(manual["data"]["verdict"], "failed")
            findings = run_op(checkops.review_read, self.checker, manual["data"]["review_id"])["data"]["findings"]
            self.assertTrue(any(f.get("check") == "plantuml" for f in findings))
        tid = "T-20261205-001"
        folder = self.root / "workspace/tasks" / tid
        folder.mkdir()
        (folder / "result.md").write_bytes(cases[2][0].encode())
        files = [{"role": "primary", "relative_name": "result.md", "sha256": sha256_file(folder / "result.md")}]
        sha = content_sha256(files)
        card = Card("# " + tid + "\n\n## Цель\n\nПроверить.\n\n## Уровень\n\nL1\n")
        (folder / "task_card.md").write_bytes(card.with_server(SEC_RESULT, {
            "files": files, "content_sha256": sha, "basis_references": []}).encode())
        r = run_op(checkops.result_verify, self.checker, tid, sha)
        self.assertEqual(r["data"]["verdict"], "failed", r)
        findings = run_op(checkops.review_read, self.checker, r["data"]["review_id"])["data"]["findings"]
        self.assertIn("plantuml", [f.get("check") for f in findings])


if __name__ == "__main__":
    unittest.main(verbosity=2)

