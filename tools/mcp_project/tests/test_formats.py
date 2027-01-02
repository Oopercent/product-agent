"""docs/formats.md называет каждый вид записи и каждое поле, которые пишет программа."""
import ast
import json
from pathlib import Path
import re
import unittest

from test_base_readme import AGENT, DirectEdit
from wikicore.areas.tasks import results, taskcard, taskfiles
from wikicore.areas.web import web_page, web_record_store
from wikicore.areas.wiki import approval
from wikicore.areas.wiki.lintcheck import run_lint
from wikicore.base.errors import run_op
from wikicore.base.fsutil import sha256_bytes
from wikicore.formats.ledger import parse_log
from wikicore.formats.lintrules import load_rules
from wikicore.formats.taskmodel import Card, SERVER_SECTIONS

# В примерах есть свои заголовки, поэтому блоки кода убираем.
DOC = re.sub(r"^(`{3,}).*?^\1$", "", (AGENT / "docs/formats.md").read_text(encoding="utf-8"),
             flags=re.M | re.S)
CORE = AGENT / "tools/wikicore"
SCHEMA_TYPES = {"object", "array", "string", "integer", "function"}
CHAIN = {"type", "at", "seq", "prev", "sha256"}
CARD = """## Цель

Проверить формат.

## Уровень

L1

## Оставшаяся работа, блокеры и следующий шаг

Начать.
"""


def section(title: str) -> str:
    return DOC.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def names(text: str) -> set[str]:
    return set(re.findall(r"`(\w+)`", text))


def rows(text: str) -> dict[str, set[str]]:
    """Имена в строке таблицы по имени из первой ячейки."""
    return {m[1]: names(m[0]) for m in re.finditer(r"^\| `(\w+)` \|.*$", text, re.M)}


def literal(node: ast.Dict) -> set[str]:
    """Ключи словаря, включая условные вставки вида **({...} if ... else {})."""
    keys = set()
    for key, value in zip(node.keys, node.values):
        if isinstance(key, ast.Constant):
            keys.add(key.value)
        elif key is None:
            parts = (value.body, value.orelse) if isinstance(value, ast.IfExp) else (value,)
            for part in parts:
                if isinstance(part, ast.Dict):
                    keys |= literal(part)
    return keys


def kind(pairs: dict[str, ast.expr], name: str) -> str | None:
    value = pairs.get(name)
    if isinstance(value, ast.Name) and value.id == "SCOPE":
        return "consult"
    return value.value if isinstance(value, ast.Constant) else None


def record_at(node: ast.AST) -> tuple[str, str | None, set[str]] | None:
    """Вид, событие и поля, если узел создаёт запись журнала."""
    if isinstance(node, ast.Dict):
        pairs = {k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
        keys = literal(node)
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        pairs = {k.arg: k.value for k in node.keywords}
        keys = {k for k in pairs if k}
    else:
        return None
    name = kind(pairs, "type")
    return (name, kind(pairs, "event"), keys) if name and name not in SCHEMA_TYPES else None


def added(fn: ast.FunctionDef, variable: str) -> set[str]:
    """Поля, которые функция дописывает: запись["имя"] = ... и запись.update(имя=...)."""
    keys = set()
    for node in ast.walk(fn):
        owner = getattr(node, "value", None) if isinstance(node, ast.Subscript) else \
            getattr(getattr(node, "func", None), "value", None)
        if not isinstance(owner, ast.Name) or owner.id != variable:
            continue
        if isinstance(node, ast.Call) and node.func.attr == "update":
            keys |= {k.arg for k in node.keywords}
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            keys.add(node.slice.value)
    return keys


def written(*paths: str) -> list[tuple[str, str | None, set[str]]]:
    """Все записи журналов, которые создаёт код в указанных местах."""
    found = []
    for path in paths:
        target = CORE / path
        for file in sorted(target.glob("*.py")) if target.is_dir() else [target]:
            for fn in ast.parse(file.read_text(encoding="utf-8")).body:
                if not isinstance(fn, ast.FunctionDef):
                    continue
                for node in ast.walk(fn):
                    record = record_at(node)
                    if record:
                        found.append(record)
                    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                        record = record_at(node.value)
                        if record:
                            found.append((*record[:2], added(fn, node.targets[0].id)))
    return found


class Formats(DirectEdit):
    # Из родителя нужна только временная база.
    test_edit_is_used = test_broken_link_stops_other_documents = None

    def check(self, fields, documented: set[str], where: str) -> None:
        self.assertFalse(set(fields) - documented, where)

    def done(self, reply: dict) -> dict:
        self.assertEqual(reply["outcome"], "completed", reply)
        return reply["data"]

    def test_wiki_log(self) -> None:
        table = rows(section("log.md"))
        records = written("areas/wiki")
        self.assertEqual({name for name, _, _ in records}, set(table))
        for name, _, fields in records:
            self.check(fields, table[name] | CHAIN, name)
        text = self.page.read_text(encoding="utf-8").replace("Понятие", "Термин")
        source = self.root / "wiki/DEF-0003-term.md"
        source.write_text(text, encoding="utf-8", newline="")
        self.done(run_op(approval.wiki_page_approve, self.ctx, source.name,
                         sha256_bytes(source.read_bytes()), text, "Согласован"))
        for record in parse_log(self.ctx.log_path).records:
            self.check(record, table[record["type"]] | CHAIN, record["type"])
        self.assertEqual(source.read_bytes(),
                         (self.root / "workspace/approved_copies" / source.name).read_bytes())
        decision = next((self.root / "workspace/decisions").iterdir())
        meta = approval._meta(decision.read_text(encoding="utf-8"), decision.name)
        self.check(meta, names(section("Запись решения")), decision.name)
        self.check(approval.FIELDS, names(section("Запись решения")), "поля решения")

    def test_catalog(self) -> None:
        graph = json.loads((self.root / "wiki/graph.json").read_bytes())
        text = section("Каталог: index.md и graph.json")
        table = rows(text)
        self.assertEqual(set(graph), set(table))
        for part in ("pages", "headings", "edges"):
            for item in graph[part]:
                self.check(item, table[part], part)
        self.check(graph["model"], table["model"], "model")
        self.check({e["type"] for e in graph["edges"]}, names(text), "виды связей")

    def test_journals(self) -> None:
        text = section("Журналы проверок")
        table = rows(text)
        records = written("areas/checks", "external/wikiro.py")
        for name, event, fields in records:
            with self.subTest(kind=name, event=event):
                if event:
                    fields = fields - {"event", "scope", "target_id"}
                self.check(fields, table[event or name] | CHAIN, event or name)
        events = {event for _, event, _ in records if event}
        kinds = {name for name, _, _ in records}
        self.assertEqual(events | kinds, set(table))
        self.edit("[[SUM-0001-first]]", "[[SUM-0001-missing]]")
        rules = load_rules(self.root / "workspace/config/lint.yaml")
        findings = run_lint(self.root, rules).findings
        self.assertTrue(findings)
        for finding in findings:
            self.check(finding, table["finding"], "замечание")

    def test_task(self) -> None:
        tid = self.done(run_op(taskcard.task_create, self.ctx, "Задача", CARD, "Начать"))["task_id"]
        path = self.root / "workspace/tasks" / tid / "task_card.md"

        def card() -> Card:
            return Card(path.read_text(encoding="utf-8"))

        self.done(run_op(taskcard.task_decision_add, self.ctx, tid, card().sha256, "Делаем",
                         "Да", "Так проще", ["Не делаем"]))
        self.done(run_op(taskcard.task_decision_change, self.ctx, tid, card().sha256, "Р1",
                         "Делаем позже", "Позже", "Нет данных"))
        self.done(run_op(taskcard.task_update, self.ctx, tid, card().sha256, [
            {"section": "Оставшаяся работа, блокеры и следующий шаг", "content": "Продолжить."}]))
        self.done(run_op(taskcard.task_confirm, self.ctx, tid, "план", card().plan_sha256, "Да"))
        self.done(run_op(taskfiles.task_file_create, self.ctx, tid, "result.md", "# Итог\n"))
        content = self.done(run_op(results.result_update, self.ctx, tid, card().sha256,
                                   "result.md", [], []))
        self.done(run_op(results.result_accept, self.ctx, tid, content["content_sha256"],
                         "результат", "Принимаю"))
        text = section("Карточка задачи")
        for title in SERVER_SECTIONS:
            self.assertIn(f"| {title} |", text)
            value = card().server(title)
            self.assertTrue(value, title)
            row = names(re.search(rf"^\| {re.escape(title)} \|.*$", text, re.M)[0])
            for item in value if isinstance(value, list) else [value]:
                self.check(item, row, title)
        archive = names(section("Архив задачи"))
        for file in (self.root / "workspace/task_archives" / tid).iterdir():
            self.check(json.loads(file.read_bytes()), archive, "архив")

    def test_calculation(self) -> None:
        tree = ast.parse((CORE / "areas/tasks/calculations.py").read_text(encoding="utf-8"))
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "_calc_record")
        fields = literal(next(n.value for n in fn.body if isinstance(n, ast.Return)))
        self.assertIn("calculation_id", fields)
        self.check(fields, names(section("Запись расчёта")), "расчёт")

    def test_web(self) -> None:
        store = web_record_store.RecordStore(self.root)
        store.save({"query": "спрос"}, {"choices": []}, task_id="T-260514-001")
        store.log_failure({"query": "спрос"}, "сбой")
        pages = web_page.PageStore(store)
        fetched = dict(body=b"source", final_url="https://example.com/", redirects=[],
                       http_status=200, kind="html", content_type="text/html")
        pages.save(task_id="T-260514-001", source_ref="WEB-old#1",
                   source_url="https://example.com/", fetched=fetched,
                   extracted=dict(text="text", markdown="**text**", extractor={}))
        folder = self.root / "workspace/web_search_personal"
        for file in folder.rglob("*.json"):
            title = "Загруженная веб-страница" if "pages" in file.parts else "Веб-запись"
            self.check(json.loads(file.read_bytes()), names(section(title)), title)
        ledger = section("Журнал поиска")
        statuses = set()
        for line in (folder / "_ledger.jsonl").read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            statuses.add(entry["status"])
            self.check(entry, names(ledger), entry["status"])
        self.assertEqual(statuses | {"page_failed"}, set(rows(ledger)))


if __name__ == "__main__":
    unittest.main()
