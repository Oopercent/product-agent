"""Скриптовая часть lint (.claude/skills/ingest/references/wiki-format.md, «Цитирование»).

Используется сервером проверок. Только чтение хранилища. Возвращает
нормализованные замечания: severity error (провал скриптов, D=failed) или
note (предупреждение, N). Модельная часть — в checkops.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from wikicore.formats import catalog
from wikicore.formats.attachments import ATTACHMENT_LIMITATION
from wikicore.formats.extract import extract, fmt_of, normalize_ws
from wikicore.base.fsutil import sha256_bytes
from wikicore.formats.journal import parse_single
from wikicore.formats.ledger import (approved_source_moves, file_sha_or_none, ingest_page_set, ingest_states,
                     parse_log, parse_sources)
from wikicore.formats.lintrules import Rules
from wikicore.formats.markdown import CITE_RE, as_list, page_kind

DIGIT_RE = re.compile(r"\d")


@dataclass
class Citation:
    page: str
    line: int
    sum_page: str
    place: str
    excerpt: str
    claim: str
    page_kind: str | None


@dataclass
class LintOutput:
    findings: list[dict] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)   # проверенные дословно
    checked: dict = field(default_factory=dict)
    limitations: list[str] = field(default_factory=list)
    unverified_parts: list[str] = field(default_factory=list)
    pages_sha256: str | None = None
    wiki_pages_sha256: str | None = None
    pages: list = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return any(f["severity"] == "error" for f in self.findings)

    def add(self, severity, category, check, page, line, fragment, reason, consequence,
            basis=None):
        self.findings.append({
            "finding_id": f"S{len(self.findings) + 1}", "origin": "script",
            "severity": severity, "category": category, "check": check,
            "location": {"page": page, **({"line": line} if line else {})},
            "claim_or_fragment": fragment or "", "basis": basis,
            "reason": reason, "consequence": consequence})


def _claim_text(lines: list[str], idx: int, start: int) -> str:
    before = lines[idx][:start].strip()
    if len(before) < 15 and idx > 0:
        before = (lines[idx - 1].strip() + " " + before).strip()
    return before[-600:]


def find_citations(name: str, text: str, body_start: int) -> list[Citation]:
    out = []
    lines = text.split("\n")
    in_fence = False
    for i in range(body_start - 1, len(lines)):
        ln = lines[i].rstrip("\r")
        if ln.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in CITE_RE.finditer(ln):
            out.append(Citation(name, i + 1, m.group(1), m.group(2).strip(), m.group(3),
                                _claim_text(lines, i, m.start()), page_kind(name)))
    return out


class SourceTexts:
    def __init__(self, root: Path):
        self.root = root
        self.cache: dict[str, tuple[str | None, str | None, list[str]]] = {}

    def get(self, rel: str):
        """(sha, нормализованный текст или None, ограничения)."""
        if rel in self.cache:
            return self.cache[rel]
        p = self.root / rel
        if not rel.startswith(("raw/", "workspace/decisions/")) or not p.is_file():
            v = (None, None, ["файл источника не найден"])
        elif fmt_of(p) is None:
            v = (file_sha_or_none(p), None, ["формат не поддерживается"])
        else:
            data = p.read_bytes()
            from wikicore.base.fsutil import sha256_bytes
            ex = extract(p, data)
            lim = list(ex.issues) + list(ex.limitations)
            if not ex.complete:
                lim.append("извлечение неполное")
            v = (sha256_bytes(data), normalize_ws(ex.search_text()), lim)
        self.cache[rel] = v
        return v


class ReviewSources:
    """Источники SUM на начало ingest и версии для сверки approved."""
    def __init__(self, ing, entries):
        self.entries = entries
        self.moves = {s["previous_registration"]["path"]: s["path"] for s in ing.sources
                      if "previous_registration" in s}
        self.pinned = {s["path"]: s["sha256"] for s in ing.sources}
        self.removed = {path for s in ing.sources for path in s.get("removed_outputs", [])}
        self.original = dict(ing.begin.get("cited_sums", {}))
        self.related = set()
        for p in ing.begin.get("related_pages", []):
            self.related.add(p["page"])
            if p["kind"] == "SUM":
                self.original[p["page"].removeprefix("wiki/").removesuffix(".md")] = p["source_paths"]

    def applies_to(self, name, page, moves):
        if page.meta.get("status") != "approved":
            return False
        if f"wiki/{name}" in self.related:
            return True
        # Страница могла стать связанной уже после начала ingest.
        paths = (str(s) for s in as_list(page.meta.get("sources")))
        return any(s in self.moves or moves.get(s) in self.moves for s in paths)

    def targets(self, name, summary):
        if summary is None:
            return []
        refs = self.original.get(name, as_list(summary.meta.get("sources")))
        return list(dict.fromkeys(self.moves.get(str(s), str(s)) for s in refs
                                  if str(s) not in self.removed))


def excerpt_status(sum_srcs: list[str], excerpt: str, texts: SourceTexts,
                   pinned: dict[str, str] | None = None, *, entries=None) -> tuple[str, list[str]]:
    """found | not_found | unverifiable и ограничения извлечения.

    pinned — зафиксированные версии источников (ingest): другая текущая версия
    делает сверку невозможной, а не отрицательной. При переданном реестре
    проверяем все файлы SUM. Совпадение важнее недоступности другого файла.
    """
    pinned = pinned or {}
    srcs = [s for s in sum_srcs if s.startswith(("raw/", "workspace/decisions/"))]
    reasons, lim = [], []
    needle = normalize_ws(excerpt)
    found = False
    for s in srcs:
        outside = entries is not None and s not in pinned
        if outside and s not in entries:
            reasons.append(f"{s}: источник вне ingest не зарегистрирован в SOURCES.md")
            continue
        try:
            sha, txt, l = texts.get(s)
        except (OSError, ValueError):
            sha, txt, l = None, None, ["ошибка чтения"]
        if sha is None:
            reasons.append(f"{s}: источник " + ("вне ingest " if outside else "") + "недоступен")
            continue
        if outside and sha != entries[s]["sha256"]:
            reasons.append(f"{s}: источник вне ingest изменился после регистрации")
            continue
        if s in pinned and sha != pinned[s]:
            reasons.append(f"{s}: текущая версия отличается от версии ingest")
            continue
        lim += l
        if txt is None:
            reasons.append(f"{s}: текст источника недоступен")
            continue
        if needle in txt:
            if entries is None:
                return "found", lim
            found = True
        elif outside and "извлечение неполное" in l:
            reasons.append(f"{s}: текст источника вне ingest извлечён не полностью")
    if found:
        return "found", lim
    if not srcs:
        return "unverifiable", ["нет файловых источников саммари"]
    if reasons and (entries is not None or len(reasons) == len(srcs)):
        return "unverifiable", reasons + lim
    return "not_found", lim


def check_citation(out: "LintOutput", c: Citation, sum_srcs, texts, pinned, where: str,
                   *, entries=None):
    st, lim = excerpt_status(sum_srcs, c.excerpt, texts, pinned, entries=entries)
    if st == "found":
        out.citations.append(c)
    elif st == "unverifiable":
        out.unverified_parts.append(f"{where}:{c.line}: выдержка не сверена — "
                                    + ("; ".join(lim)[:300] or "источник недоступен для чтения"))
        out.add("note", "grounding", "excerpt", where, c.line, c.excerpt,
                "выдержку не удалось сверить с источником" +
                (": " + "; ".join(lim)[:300] if lim else ""), "дословность не подтверждена")
    else:
        sev = "error" if (c.page_kind == "DEF" or DIGIT_RE.search(c.excerpt + c.claim)) \
            else "note"
        out.add(sev, "grounding", "excerpt", where, c.line, c.excerpt,
                "выдержка не найдена дословно в источнике " + ", ".join(sum_srcs)
                + (("; ограничения извлечения: " + "; ".join(lim)[:200]) if lim else ""),
                "определение или число не подтверждено источником")


def check_web_citations(out: LintOutput, root: Path, where: str, text: str,
                        pages=None) -> int:
    """Веб-ссылки record_id#n и цитаты загруженных страниц (wikicore.areas.web.webpages).

    Ссылка, входящая в цитату страницы, получает сверку выдержки по сохранённому тексту
    страницы; остальные — только сверку записи (дословность не проверяется).
    """
    from wikicore.areas.web.web_record_store import RecordStore, WEB_CITE_RE
    from wikicore.areas.web.webpages import PageSet, check_page_citations
    if where.startswith("wiki/"):
        from wikicore.areas.web.web_record_store import RECORD_REF_RE
        for match in RECORD_REF_RE.finditer(text):
            ref = match.group()
            if text[match.end():].startswith("#") and not ref.startswith("P-"):
                continue  # full citations below
            try:
                if ref.startswith("P-"):
                    meta, _, issues = (pages or PageSet(root, shared_only=True)).load(ref)
                    if issues or not meta:
                        raise ValueError(ref)
                    ref = meta["source_ref"].split("#")[0]
                if not RecordStore(root, read_only=True, shared_only=True).read(ref)["integrity_ok"]:
                    raise ValueError(ref)
            except Exception:
                out.add("error", "script", "web_citation", where,
                        text.count("\n", 0, match.start()) + 1, match.group(),
                        f"{ref}: нет целого веб-основания в командной папке",
                        "веб-основание не подтверждено")
    if not WEB_CITE_RE.search(text):
        return 0
    rows = RecordStore(root, read_only=True, shared_only=where.startswith("wiki/")).check_citation_references(text)
    page_cits = check_page_citations(out, pages or PageSet(root), where, text)
    with_page = {(c["line"], c["reference"]) for c in page_cits}
    for row in rows:
        if not row["integrity_ok"]:
            out.add("error", "script", "web_citation", where, row["line"], row["reference"],
                    "; ".join(row["problems"]), "веб-основание не подтверждено")
        elif (row["line"], row["reference"]) not in with_page:
            out.unverified_parts.append(f"{where}:{row['line']}: {row['reference']}: ссылка "
                                        "сверена; текст оригинальной страницы не сохранён, "
                                        "дословность выдержки не проверена")
    if any(c.get("verified") for c in page_cits):
        lim = ("выдержки цитат загруженных страниц сверены скриптом с извлечённым текстом "
               "страницы (found — наличие выдержки, не подтверждение утверждения)")
        if lim not in out.limitations:
            out.limitations.append(lim)
    out.checked["web_page_citations"] = out.checked.get("web_page_citations", 0) + len(page_cits)
    return len(rows)


def _lint_log(out: LintOutput, st):
    for p in st.problems:
        out.add("error", "script", "journal", "wiki/log.md", None, p,
                "серверный учёт log.md повреждён", "состояние ingest и записей недостоверно")


def _lint_ingest_set(out: LintOutput, root: Path, wiki: Path, ing, expected_pages_sha256):
    """Полнота набора страниц ingest и версии его источников; возвращает {путь: sha256}."""
    pairs, psha = ingest_page_set(wiki, ing)
    out.pages, out.pages_sha256 = pairs, psha
    if expected_pages_sha256 is not None and psha != expected_pages_sha256:
        out.add("error", "script", "ingest_set", "wiki/log.md", None, psha,
                "серверный набор страниц отличается от ожидаемого",
                "вердикт не относится к переданной версии")
    for name, sha in pairs:
        if sha is None:
            out.add("error", "script", "ingest_set", f"wiki/{name}", None, name,
                    "страница из серверного набора ingest отсутствует",
                    "набор неполон")
    for d in ing.dangling:
        out.add("error", "script", "ingest_set", f"wiki/{d['page']}", None, d["page"],
                "незавершённая запись без итога", "фактическое состояние страницы не учтено")
    ing_sources = {}
    for s in ing.sources:
        ing_sources[s["path"]] = s["sha256"]
        cur = file_sha_or_none(root / s["path"]) if (root / s["path"]).is_file() else None
        if cur != s["sha256"]:
            out.add("error", "grounding", "sources", s["path"], None, s["path"],
                    "источник изменился или отсутствует после начала ingest",
                    "страницы могут не соответствовать текущей версии")
    return ing_sources


def _lint_structure(out: LintOutput, b, rules: Rules):
    """1. Структура, ссылки, статусы (диагностики каталога)."""
    for d in b.diagnostics:
        out.add(d.get("severity", "error"), "script", d.get("check", "structure"), f"wiki/{d['page']}", d.get("line"),
                d["problem"], d["problem"], "страница не соответствует принятой форме")
    for name, page in sorted(b.parsed.items()):
        if not page:
            continue
        st_ = page.meta.get("status")
        if st_ == "approved" and (page_kind(name) or "overview") not in rules.approvable:
            out.add("error", "script", "status", f"wiki/{name}", None, st_,
                    "approved допустим только для видов " + ", ".join(sorted(rules.approvable)),
                    "статус недостоверен")


def _lint_catalog(out: LintOutput, wiki: Path, b):
    """2. Сохранённые graph.json и index.md соответствуют страницам."""
    if not (b.page_sha or (wiki / "graph.json").exists()):
        return
    from wikicore.base.fsutil import sha256_bytes
    for fn, data in [("graph.json", b.graph_bytes), ("index.md", b.index_bytes), *b.views.items()]:
        if file_sha_or_none(wiki / fn) != sha256_bytes(data):
            out.add("error", "script", "catalog", f"wiki/{fn}", None, fn,
                    "сохранённый файл каталога не соответствует страницам",
                    "навигация по wiki неточна; нужна пересборка каталога")


def _lint_sources(out: LintOutput, root: Path, wiki: Path, b, ing_sources):
    """3. Учёт источников: SOURCES.md и источники страниц-саммари."""
    entries, sprob = parse_sources(wiki / "SOURCES.md")
    for p in sprob:
        out.add("error", "script", "sources", "wiki/SOURCES.md", None, p,
                "реестр источников не разбирается", "учёт версий недостоверен")
    for path, e in sorted(entries.items()):
        f = root / path
        try:
            cur = file_sha_or_none(f) if f.is_file() else None
        except OSError:
            cur = None
        if cur is None:
            out.add("note", "grounding", "sources", path, None, path,
                    "зарегистрированный источник не найден (перемещён или удалён)",
                    "ссылки страниц на источник требуют source_relink или оценки")
        elif cur != e["sha256"]:
            out.add("note", "grounding", "sources", path, None, path,
                    "текущая версия источника отличается от зарегистрированной",
                    "требуется оценка применимости; ошибка не доказана")
    for name, page in sorted(b.parsed.items()):
        if not page or page_kind(name) != "SUM":
            continue
        for s in [str(x) for x in as_list(page.meta.get("sources"))]:
            if s.startswith(("raw/", "workspace/decisions/")):
                if not (root / s).is_file():
                    out.add("error", "grounding", "sources", f"wiki/{name}", None, s,
                            "источник страницы-саммари не найден", "основание недоступно")
                elif s not in entries and s not in ing_sources:
                    out.add("note", "grounding", "sources", f"wiki/{name}", None, s,
                            "источник не зарегистрирован в SOURCES.md",
                            "возможно, его ingest ещё не завершён")
    return entries


def decision_pins_path(root: Path, sources, path: str) -> bool:
    """Путь упомянут в записи решения из sources страницы: исторический факт, не ссылка."""
    for s in sources:
        s = str(s)
        if not s.startswith("workspace/decisions/"):
            continue
        p = root / s
        try:
            if p.is_file() and path in p.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            continue
    return False


def body_lines_with(text: str, needle: str) -> list[int]:
    """Номера строк тела страницы (с 1), где встречается needle."""
    from wikicore.formats.markdown import PageFormatError, split_frontmatter
    try:
        _, body_start = split_frontmatter(text)
    except PageFormatError:
        body_start = 1
    lines = text.split("\n")
    return [i + 1 for i in range(body_start - 1, len(lines)) if needle in lines[i]]


def _lint_relinked_paths(out: LintOutput, root: Path, b, st, entries):
    """Старый путь перенесённого источника (source_relink в log.md) остался в теле страницы."""
    moved = {}
    for r in st.records:
        if r.get("type") == "source_relink" and r.get("old_path") and r.get("new_path"):
            moved[r["old_path"]] = r["new_path"]
    for old in list(moved):
        if old in entries or (root / old).exists():
            moved.pop(old)   # путь снова действителен
    if not moved:
        return
    for name, page in sorted(b.parsed.items()):
        if not page:
            continue
        text = b.texts.get(name, "")
        srcs = as_list(page.meta.get("sources"))
        for old, new in sorted(moved.items()):
            if old not in text:
                continue
            lines = body_lines_with(text, old)
            if not lines or decision_pins_path(root, srcs, old):
                continue
            for ln in lines:
                out.add("note", "grounding", "relinked_path", f"wiki/{name}", ln, old,
                        f"в тексте остался прежний путь перенесённого источника; текущий: {new}",
                        "читатель не найдёт источник по указанному пути")


def _lint_approved(out: LintOutput, root: Path, b):
    """4. Утверждённые страницы совпадают со своими эталонами."""
    for name, page in sorted(b.parsed.items()):
        if page and page.meta.get("status") == "approved":
            cp = root / "workspace" / "approved_copies" / name
            if not cp.is_file():
                out.add("error", "script", "approved", f"wiki/{name}", None, name,
                        "у утверждённой страницы нет эталона", "утверждение не подтверждается")
            elif file_sha_or_none(cp) != b.page_sha[name]:
                out.add("error", "script", "approved", f"wiki/{name}", None, name,
                        "утверждённая страница отличается от эталона",
                        "используемое значение не совпадает с утверждённым")


def _lint_journal(out: LintOutput, root: Path):
    """5. Журнал проверок разбирается."""
    js = parse_single(root / "workspace" / "verdicts" / "journal.jsonl")
    for p in js.problems:
        out.add("error", "script", "journal", "workspace/verdicts/journal.jsonl", None, p,
                "журнал проверок повреждён", "попытки и вердикты недостоверны")


def _lint_page_citations(out: LintOutput, name, page, b, sums, texts, ing_sources,
                         in_scope, moves, review, archived=()) -> tuple[int, int]:
    """Цитаты одной страницы; выдержки сверяются только для страниц в охвате."""
    n_cit = n_checked = 0
    cits = find_citations(name, b.texts[name], page.body_start)
    srcs = [str(x) for x in as_list(page.meta.get("sources"))]
    if page.meta.get("status") == "approved":
        srcs += [moves[s] for s in srcs if s in moves]
    for c in cits:
        n_cit += 1
        sp = sums.get(c.sum_page)
        if sp is None and page.meta.get("status") == "approved" and c.sum_page in archived:
            continue
        if sp is None:
            out.add("error", "grounding", "citation", f"wiki/{name}", c.line, c.sum_page,
                    "цитируемая страница-саммари не найдена", "основание не установлено")
            continue
        sum_srcs = [str(x) for x in as_list(sp.meta.get("sources"))]
        if c.sum_page not in [s[:-3] if s.endswith(".md") else s for s in srcs] and \
                not (set(sum_srcs) & set(srcs)):
            out.add("error", "grounding", "citation_sources", f"wiki/{name}", c.line,
                    c.sum_page, "источник цитируемой страницы-саммари не указан в sources "
                    "цитирующей страницы", "основание не учтено в метаданных")
        if not in_scope:
            continue
        if review:
            sum_srcs = review.targets(c.sum_page, sp)
        check_citation(out, c, sum_srcs, texts, ing_sources, f"wiki/{name}",
                       entries=review.entries if review else None)
        if out.citations and out.citations[-1] is c:
            n_checked += 1
    if in_scope and page_kind(name) == "DEF" and not cits and \
            page.meta.get("status") != "superseded":
        out.add("note", "grounding", "excerpt", f"wiki/{name}", None, name,
                "страница определения без цитаты с выдержкой",
                "основание определения не указано в принятом формате")
    return n_cit, n_checked


def _lint_citations(out: LintOutput, root: Path, b, set_names, ing_sources, moves,
                    ing, entries) -> tuple[int, int, int]:
    """6. Веб-ссылки и цитаты всех страниц; возвращает (цитат, сверено выдержек, веб-ссылок)."""
    from wikicore.areas.web.webpages import PageSet
    texts = SourceTexts(root)
    web_pages = PageSet(root, shared_only=True)
    sums = {n[:-3]: p for n, p in b.parsed.items() if p and page_kind(n) == "SUM"}
    review = ReviewSources(ing, entries) if ing else None
    log = parse_log(root / "wiki/log.md")
    archived = {n.removesuffix(".md") for r in log.records if r.get("type") == "source_remove"
                for n in r["deleted"]} if log.ok else set()
    n_cit = n_checked = n_web = 0
    for name in sorted(b.parsed):
        page = b.parsed[name]
        if not page:
            continue
        n_web += check_web_citations(out, root, f"wiki/{name}", b.texts[name], web_pages)
        use_review = review is not None and review.applies_to(name, page, moves)
        if use_review:
            set_names.add(name)
        cit, checked = _lint_page_citations(out, name, page, b, sums, texts, ing_sources,
                                            name in set_names, moves, review if use_review else None, archived)
        n_cit += cit
        n_checked += checked
    return n_cit, n_checked, n_web


def _lint_model_evidence(out, root, build, pinned):
    model = build.graph["model"]
    pages = {n["key"]: n["page"] for n in model["nodes"]}
    texts = SourceTexts(root)
    for item in [*model["nodes"], *model["edges"]]:
        if item["type"] == "c4_parent":
            continue
        name = pages[item.get("from", item["key"])] + ".md"
        sources = as_list(build.parsed[name].meta.get("sources"))
        for evidence in item["evidence"]:
            match = CITE_RE.fullmatch(evidence["citation"])
            summary = build.parsed.get(match[1] + ".md")
            paths = [s for s in as_list(summary.meta.get("sources")) if s in sources
                     and isinstance(s, str) and ".." not in Path(s).parts] if summary else []
            if excerpt_status(paths, match[3], texts, pinned)[0] != "found":
                out.add("error", "grounding", "c4_evidence", "wiki/" + name, evidence["line"],
                        match[3], "выдержка не подтверждена источником из sources страницы",
                        "свидетельство модели не подтверждено")


def run_lint(root: Path, rules: Rules, *, ingest_id: str | None = None,
             expected_pages_sha256: str | None = None) -> LintOutput:
    """Скриптовый lint всей wiki; при ingest_id — с проверками полноты набора ingest.

    Цитаты проверяются на всех страницах. Для ingest сверяем выдержки страниц
    его набора и связанных утверждённых страниц, включая оставленные без правок.
    """
    out = LintOutput()
    wiki = root / "wiki"
    st = parse_log(wiki / "log.md")
    if not st.ok:
        _lint_log(out, st)
    ing = None
    ing_sources: dict[str, str] = {}
    if ingest_id is not None:
        ing = ingest_states(st).get(ingest_id)
        if ing is None:
            out.add("error", "script", "ingest_set", "wiki/log.md", None, ingest_id,
                    "ingest не найден в log.md", "набор страниц не установлен")
            return out
        ing_sources = _lint_ingest_set(out, root, wiki, ing, expected_pages_sha256)
    b = catalog.build(wiki, rules)
    out.wiki_pages_sha256 = sha256_bytes(json.dumps(sorted(b.page_sha.items())).encode("utf-8"))
    from . import plantuml
    b.diagnostics.extend(plantuml.validate(b.diagram_jobs, rules, b.diagnostics))
    _lint_model_evidence(out, root, b, ing_sources)
    set_names = {n for n, _ in out.pages} if ing else set(b.page_sha)
    _lint_structure(out, b, rules)
    prepared = (ing.prepared or {}) if ing else {}
    if prepared.get("staged_catalog"):
        if sha256_bytes(b.graph_bytes) != prepared.get("graph_sha256"):
            from wikicore.base.errors import OpError
            raise OpError("version_conflict", "подготовленное поколение изменилось до проверки")
    else:
        _lint_catalog(out, wiki, b)
    entries = _lint_sources(out, root, wiki, b, ing_sources)
    if st.ok:
        _lint_relinked_paths(out, root, b, st, entries)
    _lint_approved(out, root, b)
    _lint_journal(out, root)
    moves = approved_source_moves(root, ingest_states(st)) if st.ok else {}
    n_cit, n_checked, n_web = _lint_citations(out, root, b, set_names, ing_sources, moves,
                                             ing, entries)
    n_att = sum(len(p.attachments) for p in b.parsed.values() if p)
    if n_att:
        out.limitations.append(ATTACHMENT_LIMITATION)
    out.checked = {"attachments": n_att, "pages": len(b.page_sha), "pages_in_scope": len(set_names),
                   "citations": n_cit, "excerpts_verified": n_checked, "web_citations": n_web,
                   "web_page_citations": out.checked.get("web_page_citations", 0),
                   "checks": ["structure", "links", "attachments", "statuses", "ingest_set", "catalog",
                              "sources", "relinked_paths", "approved_copies", "journal", "citations",
                              "citation_sources", "excerpts", "web_citations",
                              "web_page_excerpts", "c4", "plantuml"]}
    out.limitations.append("выдержки без формы ([[SUM-…]], место, «выдержка») не распознаются")
    return out
