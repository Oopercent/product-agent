"""Регрессии обновления источников. Только временные базы и подставной checker.

Запуск согласуется отдельно. Не обращается к рабочему vault и платным API.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_project import RULES, SUM, FakeChecker, code, op
from wikicore.areas.wiki import (
    approval as A, sourceupdate as U, ingest, pageread, pagewrite, sources as source_ops,
)
from wikicore.areas.wiki.lintcheck import run_lint
from wikicore.base.fsutil import sha256_bytes, sha256_file
from wikicore.formats.ledger import ingest_states, parse_sources
from testsupport.checker_stub import CheckerClient
from wikicore.areas.wiki.project_base import Ctx


class SourceFixture(unittest.TestCase):
    source_path = "raw/report.md"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="product-agent-source-update-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for directory in ("raw", "wiki", "workspace/verdicts", "workspace/decisions"):
            (self.root / directory).mkdir(parents=True)
        self.fake = FakeChecker()
        self.ctx = Ctx(self.root, RULES,
                       checker=CheckerClient("http://127.0.0.1:1", 10, post=self.fake))
        self.old = self.source_path
        self.new = "raw/moved/report.md"
        self.put(self.old, "Прежняя версия\n")
        self.old_sha = sha256_file(self.root / self.old)
        self.original = self.begin([self.old])
        self.page = self.ok(op(pagewrite.wiki_page_create, self.ctx, self.original, "SUM", "report",
                               SUM.format(src=self.old)))["page"]
        self.ok(op(ingest.ingest_finish, self.ctx, self.original))
        self.registered = self.ctx.sources_path.read_bytes()

    def ok(self, result):
        self.assertEqual(result["outcome"], "completed", result)
        return result["data"]

    def put(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def sources(self, paths):
        return [{"path": path, "expected_sha256": sha256_file(self.root / path)} for path in paths]

    def begin(self, paths, **kwargs):
        return self.ok(op(ingest.ingest_begin, self.ctx, self.sources(paths), **kwargs))["ingest_id"]

    def move(self):
        (self.root / self.new).parent.mkdir(parents=True, exist_ok=True)
        (self.root / self.old).rename(self.root / self.new)
        self.put(self.new, "Новая версия\n")

    def links(self, **kwargs):
        return [{"previous_path": self.old, "previous_sha256": self.old_sha,
                 "path": self.new, **kwargs}]

    def moved_begin(self):
        return self.begin([self.new], source_links=self.links(),
                          source_links_owner_statement="Подтверждаю перенос этой версии")

    def review(self, iid, path=None, changed=True):
        target = self.root / self.page
        text = target.read_text(encoding="utf-8")
        if path:
            text = text.replace(self.old, path)
        if changed:
            text = text.replace("Текст.", "Обновлённый текст.")
        return op(pagewrite.wiki_page_replace, self.ctx, self.page, sha256_file(target), text,
                  {"ingest_id": iid})

    def definition(self, approve=True, name="DEF-0002-report.md"):
        self.name = name
        self.target = self.root / "wiki" / self.name
        self.base = self.root / "workspace/approved_copies" / self.name
        self.base.parent.mkdir(exist_ok=True)
        self.draft = (f"---\nstatus: draft\naliases: [Отчёт]\nsources: [{self.old}]\n---\n"
                      f"# Отчёт\n\nВерсия ([[{Path(self.page).stem}]], раздел, «Прежняя версия»).\n")
        self.target.write_bytes(self.draft.encode("utf-8"))
        if approve:
            self.approve()

    def approve(self):
        self.ok(op(A.wiki_page_approve, self.ctx, self.name, sha256_file(self.target),
                   self.draft, "Подтверждаю определение"))


class SourceUpdateTests(SourceFixture):
    def test_in_place_reuses_pages_and_registration(self):
        self.put(self.old, "Правка на месте\n")
        result = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.assertNotIn("approved_pages", result)
        iid = result["ingest_id"]
        self.assertEqual(result["previous_sum_pages"][0]["page"], self.page)
        duplicate = op(pagewrite.wiki_page_create, self.ctx, iid, "SUM", "duplicate",
                       SUM.format(src=self.old))
        self.assertEqual(code(duplicate), "already_exists")
        self.assertEqual(code(op(ingest.ingest_finish, self.ctx, iid)), "operation_incomplete")
        before = (self.root / self.page).read_bytes()
        self.ok(self.review(iid, changed=False))
        self.assertEqual((self.root / self.page).read_bytes(), before)
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        entries, problems = parse_sources(self.ctx.sources_path)
        self.assertFalse(problems)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[self.old]["sha256"], sha256_file(self.root / self.old))
        self.assertEqual(len(list((self.root / "wiki").glob("SUM-*.md"))), 1)

    def test_move_requires_owner_and_stale_hash_fails(self):
        self.move()
        self.assertEqual(code(op(ingest.ingest_begin, self.ctx, self.sources([self.new]),
                                 source_links=self.links())), "confirmation_required")
        self.assertEqual(code(op(ingest.ingest_begin, self.ctx, self.sources([self.new]),
                                 source_links=self.links(previous_sha256="0" * 64),
                                 source_links_owner_statement="Подтверждаю")), "version_conflict")
        self.assertEqual(self.ctx.sources_path.read_bytes(), self.registered)
        iid = self.moved_begin()
        self.ok(self.review(iid, self.new))
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        entries, _ = parse_sources(self.ctx.sources_path)
        self.assertNotIn(self.old, entries)
        self.assertIn(self.new, entries)
        commits = [r for r in self.ctx.log_state().records if r.get("type") == "sources_commit"
                   and r.get("ingest_id") == iid]
        self.assertEqual(commits[0]["previous_registrations"][0]["sha256"], self.old_sha)

    def test_clean_move_does_not_require_owner(self):
        (self.root / self.new).parent.mkdir(parents=True)
        (self.root / self.old).rename(self.root / self.new)
        self.ok(op(source_ops.source_relink, self.ctx, self.old, self.new, self.old_sha))
        entries, _ = parse_sources(self.ctx.sources_path)
        self.assertEqual(set(entries), {self.new})

    def test_repeat_and_conflicting_link(self):
        self.move()
        iid = self.moved_begin()
        repeat = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.new]),
                            source_links=self.links(),
                            source_links_owner_statement="Подтверждаю перенос этой версии"))
        self.assertTrue(repeat["resumed"])
        self.assertEqual(repeat["ingest_id"], iid)
        different = op(ingest.ingest_begin, self.ctx, self.sources([self.new]), source_links=self.links(),
                       source_links_owner_statement="Другая формулировка")
        self.assertEqual(code(different), "already_exists")
        self.put(self.old, "Чужая версия\n")
        self.assertEqual(code(op(ingest.ingest_begin, self.ctx, self.sources([self.old]))),
                         "already_exists")

    def test_failed_lint_cancel_and_continue(self):
        self.move()
        iid = self.moved_begin()
        self.ok(self.review(iid, self.new))
        self.fake.verdict = "failed"
        self.assertEqual(code(op(ingest.ingest_finish, self.ctx, iid)), "operation_incomplete")
        self.assertEqual(self.ctx.sources_path.read_bytes(), self.registered)
        self.ok(op(ingest.ingest_cancel, self.ctx, iid, "Отменяю"))
        self.assertEqual(self.ctx.sources_path.read_bytes(), self.registered)
        child = self.begin([self.new], continues=iid)
        self.assertEqual(self.ok(op(ingest.ingest_status, self.ctx, child))["previous_sum_pages"][0]["page"],
                         self.page)
        self.fake.verdict = "passed"
        self.ok(op(ingest.ingest_finish, self.ctx, child))

    def test_recover_after_registry_before_finished(self):
        self.move()
        iid = self.moved_begin()
        self.ok(self.review(iid, self.new))
        original_append = ingest.append_records

        def fail_finished(path, state, records, **kwargs):
            if any(r.get("stage") == "finished" for r in records):
                raise OSError("injected crash after SOURCES")
            return original_append(path, state, records, **kwargs)

        with patch.object(ingest, "append_records", side_effect=fail_finished):
            result = op(ingest.ingest_finish, self.ctx, iid)
        self.assertNotEqual(result["outcome"], "completed", result)
        self.assertFalse(ingest_states(self.ctx.log_state())[iid].finished)
        calls = len(self.fake.calls)
        self.ctx = Ctx(self.root, RULES,
                       checker=CheckerClient("http://127.0.0.1:1", 10, post=self.fake))
        self.assertEqual(self.moved_begin(), iid)
        self.assertEqual(code(op(ingest.ingest_cancel, self.ctx, iid, "Отменяю")),
                         "operation_incomplete")
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(set(parse_sources(self.ctx.sources_path)[0]), {self.new})

    def add_decision(self, text="Прежняя версия"):
        self.decision = "workspace/decisions/DR-2026-12-18-15.md"
        self.put(self.decision, text)
        iid = self.begin([self.decision])
        self.ok(self.review(iid, f"{self.old}, {self.decision}"))
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.definition()
        self.put(self.old, "Новая версия")

    def check_review(self, data, status, reason=None):
        info, = data["approved_pages"]
        citation, = info["citations"]
        self.assertEqual(citation["status"], status)
        self.assertEqual(citation["sources"], [self.old, self.decision])
        self.assertEqual(info["missing_citations"], [] if status == "found" else [citation])
        lint = run_lint(self.root, self.ctx.rules, ingest_id=data["ingest_id"])
        findings = [f for f in lint.findings if f["check"] == "excerpt"
                    and f["location"]["page"] == "wiki/" + self.name]
        if status == "found":
            self.assertFalse(findings)
            self.assertIn("Прежняя версия", [c.excerpt for c in lint.citations])
        else:
            finding, = findings
            self.assertEqual(finding["severity"], "error" if status == "not_found" else "note")
            if reason:
                self.assertIn(reason, citation["reason"])
                self.assertIn(reason, finding["reason"])

    def test_quote_in_registered_decision(self):
        self.add_decision()
        before = self.target.read_bytes()
        data = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.check_review(data, "found")
        self.ok(self.review(data["ingest_id"]))
        self.ok(op(ingest.ingest_finish, self.ctx, data["ingest_id"]))
        self.assertEqual(before, self.target.read_bytes())

    def test_quote_only_in_previous_version(self):
        self.add_decision("Иной текст")
        data = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.check_review(data, "not_found")
        self.ok(self.review(data["ingest_id"]))
        refused = op(ingest.ingest_finish, self.ctx, data["ingest_id"])
        self.assertEqual(code(refused), "operation_incomplete")
        self.assertEqual(refused["error"]["object"], data["approved_pages"])

    def test_changed_decision_cannot_supply_quote(self):
        self.add_decision()
        self.put(self.decision, "Прежняя версия с правкой")
        data = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.check_review(data, "unverifiable", "источник вне ingest изменился")
        self.ok(self.review(data["ingest_id"]))
        refused = op(ingest.ingest_finish, self.ctx, data["ingest_id"])
        self.assertEqual(refused["error"]["object"], data["approved_pages"])

    def test_valid_quote_wins_over_changed_decision(self):
        self.add_decision()
        self.put(self.decision, "Сторонняя правка")
        self.put(self.old, "Дополнение. Прежняя версия")
        data = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.check_review(data, "found")

    def test_decision_changed_after_begin(self):
        self.add_decision()
        iid = self.begin([self.old])
        self.ok(self.review(iid))
        self.put(self.decision, "Прежняя версия с правкой")
        data = self.ok(op(ingest.ingest_status, self.ctx, iid))
        self.check_review(data, "unverifiable", "источник вне ingest изменился")
        refused = op(ingest.ingest_finish, self.ctx, iid)
        self.assertEqual(refused["error"]["object"], data["approved_pages"])

    def test_unavailable_decision(self):
        self.add_decision()
        (self.root / self.decision).rename(self.root / "absent.md")
        data = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.check_review(data, "unverifiable", "источник вне ingest недоступен")

    def test_summary_drops_decision(self):
        self.add_decision()
        iid = self.begin([self.old])
        self.ok(op(pagewrite.wiki_page_replace, self.ctx, self.page, sha256_file(self.root / self.page),
                   SUM.format(src=self.old), {"ingest_id": iid}))
        self.check_review(self.ok(op(ingest.ingest_status, self.ctx, iid)), "found")
        self.ok(op(ingest.ingest_finish, self.ctx, iid))

    def test_cited_summary_without_updated_source(self):
        decision = "workspace/decisions/DR-2026-12-18-15.md"
        self.put(decision, "Текст решения")
        iid = self.begin([decision])
        other = self.ok(op(pagewrite.wiki_page_create, self.ctx, iid, "SUM", "decision",
                           SUM.format(src=decision)))["page"]
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.definition(False, "DEF-0003-report.md")
        self.draft = self.draft.replace(f"[{self.old}]", f"[{self.old}, {decision}]")
        self.draft += f"Решение ([[{Path(other).stem}]], раздел, «Текст решения»).\n"
        self.target.write_bytes(self.draft.encode("utf-8"))
        self.approve()
        self.put(self.old, "Прежняя версия с дополнением")
        iid = self.begin([self.old])
        self.ok(op(pagewrite.wiki_page_replace, self.ctx, other, sha256_file(self.root / other),
                   SUM.format(src=self.old), {"ingest_id": iid}))
        info, = self.ok(op(ingest.ingest_status, self.ctx, iid))["approved_pages"]
        self.assertEqual(info["citations"][1]["sources"], [decision])
        self.assertEqual(info["missing_citations"], [])
        lint = run_lint(self.root, self.ctx.rules, ingest_id=iid)
        self.assertIn("Текст решения", [c.excerpt for c in lint.citations])

    def test_approved_kept(self):
        self.definition()
        before = self.base.read_bytes()
        self.put(self.old, "Дополнение. Прежняя версия\n")
        data = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.assertEqual(data["approved_pages"][0]["missing_citations"], [])
        self.assertEqual([p["page"] for p in data["previous_pages"]], [self.page])
        iid = data["ingest_id"]
        self.ok(self.review(iid))
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.assertEqual(before, self.base.read_bytes())
        self.assertEqual(before, self.target.read_bytes())

    def test_approved_move_without_amend_and_next_update(self):
        self.definition()
        before = self.base.read_bytes()
        self.move()
        self.put(self.new, "Прежняя версия с дополнением\n")
        iid = self.moved_begin()
        data = self.ok(op(ingest.ingest_status, self.ctx, iid))
        self.assertEqual(data["approved_pages"][0]["citations"][0]["sources"], [self.new])
        self.ok(self.review(iid, self.new))
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.assertEqual(self.target.read_bytes(), before)
        lint = run_lint(self.root, self.ctx.rules, ingest_id=iid)
        self.assertFalse([f for f in lint.findings if f["severity"] == "error"])
        self.put(self.new, "Другая редакция\n")
        data = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.new])))
        self.assertEqual(data["approved_pages"][0]["missing_citations"][0]["excerpt"],
                         "Прежняя версия")

    def test_late_approval(self):
        self.definition(False)
        self.put(self.old, "Прежняя версия с дополнением\n")
        iid = self.begin([self.old])
        self.approve()
        self.ok(self.review(iid))
        self.ok(op(ingest.ingest_finish, self.ctx, iid))

    def test_late_approval_missing_quote(self):
        self.definition(False)
        self.put(self.old, "Новая версия\n")
        iid = self.begin([self.old])
        self.ok(self.review(iid))
        self.approve()
        resumed = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["approved_pages"][0]["missing_citations"][0]["excerpt"],
                         "Прежняя версия")
        refused = op(ingest.ingest_finish, self.ctx, iid)
        self.assertEqual(code(refused), "operation_incomplete")
        self.assertEqual(refused["error"]["object"], resumed["approved_pages"])

    def test_approved_amend(self):
        self.check_amend(False)

    def test_approved_move_amend(self):
        self.check_amend(True)

    def check_amend(self, moved):
        self.definition()
        if moved:
            self.move()
            iid = self.moved_begin()
        else:
            self.put(self.old, "Новая версия\n")
            iid = self.begin([self.old])
        info = self.ok(op(ingest.ingest_status, self.ctx, iid))["approved_pages"][0]
        sha = sha256_file(self.target)
        self.assertEqual(info["current_sha256"], sha)
        self.assertEqual(info["missing_citations"][0]["excerpt"], "Прежняя версия")
        summary = self.root / self.page
        updated = SUM.format(src=self.new if moved else self.old).replace("Текст.", "Новая версия.")
        self.ok(op(pagewrite.wiki_page_replace, self.ctx, self.page, sha256_file(summary), updated,
                   {"ingest_id": iid}))
        refused = op(ingest.ingest_finish, self.ctx, iid)
        self.assertEqual(code(refused), "operation_incomplete")
        self.assertIn(info, refused["error"]["object"])
        self.assertEqual(self.ctx.sources_path.read_bytes(), self.registered)
        old = self.target.read_text(encoding="utf-8")
        new = old.replace("Прежняя версия", "Новая версия")
        if moved:
            new = new.replace(self.old, self.new)
        for fn, body in [(pagewrite.wiki_page_replace, new), (pagewrite.wiki_page_patch, [
                {"old": "Прежняя версия", "new": "Новая версия"}])]:
            self.assertEqual(code(op(fn, self.ctx, self.name, sha, body, {"ingest_id": iid})),
                             "protected_object")
        args = (A.wiki_page_amend, self.ctx, self.name, sha, sha, new, "Обновление выдержки")
        self.assertEqual(code(op(*args, content=new + "лишнее")), "confirmation_required")
        self.assertEqual(sha256_file(self.base), sha)
        result = self.ok(op(*args, content=new))
        decision = self.root / "workspace/decisions" / (result["decision_id"] + ".md")
        for text in (old, new):
            self.assertIn(text.strip(), decision.read_text(encoding="utf-8"))
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        read = self.ok(op(pageread.wiki_page_read, self.ctx, self.name))
        self.assertTrue(read["approval_check"]["success"])
        lint = run_lint(self.root, self.ctx.rules, ingest_id=iid)
        self.assertIn(self.name, dict(lint.pages))
        self.assertFalse([f for f in lint.findings if f["severity"] == "error"])

    def test_candidates_do_not_apply_and_no_match_stops(self):
        self.move()
        result = self.ok(op(source_ops.source_scan, self.ctx))
        item = next(i for i in result["items"] if i["path"] == self.new)
        self.assertEqual(item["update_candidates"][0]["path"], self.old)
        self.assertEqual(code(op(ingest.ingest_begin, self.ctx, self.sources([self.new]))),
                         "confirmation_required")
        renamed = "raw/unknown.md"
        (self.root / self.new).rename(self.root / renamed)
        result = op(ingest.ingest_begin, self.ctx, self.sources([renamed]), source_links=[])
        self.assertEqual(code(result), "confirmation_required")

    def test_multi_source_ingest_does_not_inherit_unrelated_pages(self):
        self.put("raw/other.md", "Другой источник\n")
        iid = self.begin([self.old, "raw/other.md"])
        self.ok(self.review(iid, changed=False))
        unrelated = self.ok(op(pagewrite.wiki_page_create, self.ctx, iid, "SUM", "other",
                              SUM.format(src="raw/other.md")))["page"]
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.put(self.old, "Изменён только первый\n")
        result = self.ok(op(ingest.ingest_begin, self.ctx, self.sources([self.old])))
        self.assertEqual([p["page"] for p in result["previous_pages"]], [self.page])
        self.assertNotIn(unrelated, [p["page"] for p in result["pages"]])

    def test_in_place_updates_existing_page(self):
        self.put(self.old, "Изменённый источник\n")
        iid = self.begin([self.old])
        self.ok(self.review(iid))
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.assertIn("Обновлённый текст.", (self.root / self.page).read_text(encoding="utf-8"))
        self.assertEqual(len(list((self.root / "wiki").glob("SUM-*.md"))), 1)

    def test_unrelated_registration_and_page_preserved(self):
        other_path = "raw/unrelated.md"
        self.put(other_path, "Независимый источник\n")
        other = self.begin([other_path])
        other_page = self.ok(op(pagewrite.wiki_page_create, self.ctx, other, "SUM", "unrelated",
                                SUM.format(src=other_path)))["page"]
        self.ok(op(ingest.ingest_finish, self.ctx, other))
        prior = dict(parse_sources(self.ctx.sources_path)[0][other_path])
        prior_page = (self.root / other_page).read_bytes()
        self.move()
        iid = self.moved_begin()
        self.ok(self.review(iid, self.new))
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.assertEqual(parse_sources(self.ctx.sources_path)[0][other_path], prior)
        self.assertEqual((self.root / other_page).read_bytes(), prior_page)

    def test_recover_commit_intent_before_registry_write(self):
        self.move()
        iid = self.moved_begin()
        self.ok(self.review(iid, self.new))
        with patch.object(U, "write_sources", side_effect=OSError("injected before replace")):
            result = op(ingest.ingest_finish, self.ctx, iid)
        self.assertNotEqual(result["outcome"], "completed")
        self.assertEqual(self.ctx.sources_path.read_bytes(), self.registered)
        self.ok(op(ingest.ingest_finish, self.ctx, iid))
        self.assertEqual(set(parse_sources(self.ctx.sources_path)[0]), {self.new})

    def test_page_changes_after_review(self):
        self.put(self.old, "Изменённый источник\n")
        iid = self.begin([self.old])
        self.ok(self.review(iid))
        target = self.root / self.page
        target.write_text(target.read_text(encoding="utf-8") + "Внешняя правка\n", encoding="utf-8")
        self.assertEqual(code(op(ingest.ingest_finish, self.ctx, iid)), "operation_incomplete")
        self.assertEqual(self.ctx.sources_path.read_bytes(), self.registered)

    def test_approved_during_lint_blocks_finish(self):
        self.move()
        iid = self.moved_begin()
        self.ok(self.review(iid, self.new))
        fake = self.fake

        def race(*args, **kwargs):
            target = self.root / self.page
            target.write_text(target.read_text(encoding="utf-8").replace(
                "status: draft", "status: approved"), encoding="utf-8")
            return fake(*args, **kwargs)

        self.ctx.checker = CheckerClient("http://127.0.0.1:1", 10, post=race)
        result = op(ingest.ingest_finish, self.ctx, iid)
        self.assertIn(code(result), ("version_conflict", "protected_object"))
        self.assertEqual(self.ctx.sources_path.read_bytes(), self.registered)

    def test_multiple_candidates_stop(self):
        self.put("raw/second/report.md", "Второй источник\n")
        other = self.begin(["raw/second/report.md"])
        self.ok(op(pagewrite.wiki_page_create, self.ctx, other, "SUM", "second",
                   SUM.format(src="raw/second/report.md")))
        self.ok(op(ingest.ingest_finish, self.ctx, other))
        (self.root / "raw/second/report.md").unlink()
        self.move()
        entries, _ = parse_sources(self.ctx.sources_path)
        self.assertEqual(len(U.move_candidates(entries, self.new, self.root)), 2)
        self.assertEqual(code(op(ingest.ingest_begin, self.ctx, self.sources([self.new]))),
                         "confirmation_required")

    def test_active_new_path_conflicts_with_update(self):
        self.put(self.new, "Новая версия\n")
        active = self.begin([self.new])
        (self.root / self.old).unlink()
        result = op(ingest.ingest_begin, self.ctx, self.sources([self.new]), source_links=self.links(),
                    source_links_owner_statement="Подтверждаю перенос")
        self.assertEqual(code(result), "already_exists")
        self.assertNotEqual(result.get("data", {}).get("ingest_id"), active)

    def test_source_changes_during_lint(self):
        self.put(self.old, "Правка\n")
        iid = self.begin([self.old])
        self.ok(self.review(iid))
        fake = self.fake

        def race(*args, **kwargs):
            self.put(self.old, "Ещё одна версия\n")
            return fake(*args, **kwargs)

        self.ctx.checker = CheckerClient("http://127.0.0.1:1", 10, post=race)
        self.assertEqual(code(op(ingest.ingest_finish, self.ctx, iid)), "version_conflict")
        self.assertEqual(self.ctx.sources_path.read_bytes(), self.registered)

    def test_registry_race_during_lint(self):
        self.put(self.old, "Правка\n")
        iid = self.begin([self.old])
        self.ok(self.review(iid))
        from wikicore.areas.wiki.wikilog import write_sources
        fake = self.fake

        def race(*args, **kwargs):
            entries, _ = parse_sources(self.ctx.sources_path)
            entries[self.old]["sha256"] = "0" * 64
            write_sources(self.ctx.sources_path, entries)
            return fake(*args, **kwargs)

        self.ctx.checker = CheckerClient("http://127.0.0.1:1", 10, post=race)
        self.assertEqual(code(op(ingest.ingest_finish, self.ctx, iid)), "version_conflict")
        self.assertFalse(ingest_states(self.ctx.log_state())[iid].finished)


if __name__ == "__main__":
    unittest.main()
