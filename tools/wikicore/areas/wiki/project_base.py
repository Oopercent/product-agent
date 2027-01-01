"""Общий контекст сервера проекта: хранилище, правила, блокировки, протокол записи wiki
и курсоры."""
from __future__ import annotations

import base64
import json
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_create, atomic_replace, canonical_json, file_lock, lock_path_for, \
    sha256_bytes
from wikicore.formats.journal import JOURNAL_NAME, parse_journal
from .wikilog import append_records
from wikicore.formats.ledger import dangling_intents, file_sha_or_none, parse_log, require_ok
from wikicore.formats.lintrules import Rules, is_wiki_page_name, load_rules
from wikicore.base.paths import Vault, filename_key

READ_LIMIT_CHARS = 32000
OK_VERDICTS = ("passed", "passed_with_notes")


def sha_arg(v, where: str) -> str:
    if not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
        raise OpError("invalid_argument", f"{where}: ожидался SHA-256 (64 строчные hex-цифры)")
    return v


class Ctx:
    def __init__(self, root: str | Path, rules_path: str | Path, *,
                 checker=None, calc: dict | None = None,
                 secret_envs: list[str] | None = None, checker_problem: str | None = None,
                 checker_limits: dict | None = None, conversion: dict | None = None):
        self.vault = Vault(root)
        self.rules: Rules = load_rules(Path(rules_path))
        self.checker = checker
        self.checker_problem = checker_problem
        self.calc = calc or {}
        self.conversion = dict(conversion or {})
        self.secret_envs = list(secret_envs or [])
        self.checker_limits = dict(checker_limits) if checker_limits is not None else {}

    # пути
    @property
    def wiki(self) -> Path:
        return self.vault.wiki

    @property
    def log_path(self) -> Path:
        return self.vault.wiki / "log.md"

    @property
    def sources_path(self) -> Path:
        return self.vault.wiki / "SOURCES.md"

    @property
    def journal_path(self) -> Path:
        return self.vault.verdicts / JOURNAL_NAME

    def wiki_lock(self):
        return file_lock(lock_path_for(self.vault.root, "wiki"))

    def task_lock(self, task_id: str):
        return file_lock(lock_path_for(self.vault.root, f"task-{task_id}"))

    def journal(self):
        st = parse_journal(self.journal_path)
        return st

    def need_checker(self):
        """Связь с проверками (checkerlink.LocalChecker или подставной checker тестов)."""
        if self.checker is None:
            raise OpError("dependency_unavailable",
                          "проверки checker не настроены"
                          + (f": {self.checker_problem}" if self.checker_problem else ""))
        return self.checker

    # страницы
    def page_name(self, page: str) -> str:
        if not isinstance(page, str) or not page.strip():
            raise OpError("invalid_argument", "page: ожидалось имя страницы")
        name = filename_key(page.strip())
        if name.startswith("wiki/"):
            name = name[5:]
        if not name.endswith(".md"):
            name += ".md"
        if not is_wiki_page_name(name, self.rules):
            raise OpError("invalid_argument",
                          "page: не имя страницы wiki (ПРЕФИКС-NNNN-слаг или overview)", page)
        return name

    def page_path(self, name: str, *, must_exist: bool = False) -> Path:
        return self.vault.resolve_in(self.wiki, name, must_exist=must_exist)

    def log_state(self):
        st = parse_log(self.log_path)
        require_ok(st)
        return st


# курсоры

def make_cursor(version: str, **pos) -> str:
    raw = canonical_json({"v": version, **pos}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def read_cursor(cursor: str | None, version: str) -> dict:
    if cursor is None or cursor == "":
        return {}
    try:
        pad = "=" * (-len(cursor) % 4)
        d = json.loads(base64.urlsafe_b64decode(cursor + pad).decode("utf-8"))
        if not isinstance(d, dict):
            raise ValueError
    except Exception:
        raise OpError("invalid_argument", "cursor не разбирается") from None
    if d.get("v") != version:
        raise OpError("version_conflict",
                      "данные изменились после выдачи курсора; начните чтение заново",
                      {"cursor_version": d.get("v"), "current_version": version})
    return d


def version_of(obj) -> str:
    return sha256_bytes(canonical_json(obj).encode("utf-8"))[:24]


# протокол записи wiki

def reconcile_dangling(ctx: Ctx, st, res, *, ingest_id=None, include_diverged=False) -> list[dict]:
    """Сверить намерения с файлами; не проигрывать автоматически (SERVERS 5.7.3)."""
    recs = []
    pending = {it["seq"]: it for it in dangling_intents(st)}
    if include_diverged:
        results = {r["intent_seq"]: r for r in st.records if r.get("type") == "write_result"}
        for it in st.records:
            if it.get("type") == "write_intent" and \
                    results.get(it["seq"], {}).get("status") == "diverged":
                pending[it["seq"]] = it
    for it in pending.values():
        if ingest_id is not None and it.get("ingest_id") != ingest_id:
            continue
        cur = file_sha_or_none(ctx.wiki / it["page"])
        if cur == it.get("target"):
            status, after = "recovered", cur
        elif cur == it.get("before"):
            status, after = "not_written", cur
        else:
            status, after = "diverged", None
        recs.append({"type": "write_result", "intent_seq": it["seq"], "status": status,
                     "sha256_after": after, "observed_sha256": cur, "reconciled": True})
    if recs:
        append_records(ctx.log_path, st, recs, heading="сверка незавершённых записей")
        for r in recs:
            res.warn(f"незавершённая прежняя запись seq {r['intent_seq']}: {r['status']}")
    return recs


def write_page(ctx: Ctx, res, st, name: str, before: str | None, data: bytes,
               context: dict) -> dict:
    """Записать страницу по протоколу намерение → атомарная запись → итог.

    Вызывающий держит блокировку wiki и уже сверил before с файлом.
    """
    path = ctx.page_path(name)
    target = sha256_bytes(data)
    iid = context.get("ingest_id")
    if iid and not any(r.get("ingest_id") == iid and "model_baseline" in r for r in st.records):
        from . import c4publish
        c4publish.recover(ctx.wiki)
        context = {**context, "model_baseline": c4publish.stored(ctx.wiki)}
    intent = append_records(ctx.log_path, st, [{"type": "write_intent", **context,
                                                "page": name, "before": before,
                                                "target": target}])[0]
    res.done(f"намерение записи {name}")
    try:
        if before is None:
            atomic_create(path, data)
        else:
            atomic_replace(path, data)
    except Exception as e:
        cur = file_sha_or_none(path)
        status = "written" if cur == target else ("not_written" if cur == before else "diverged")
        append_records(ctx.log_path, st, [{"type": "write_result", "intent_seq": intent["seq"],
                                           "status": status,
                                           "sha256_after": cur if status != "diverged" else None,
                                           "observed_sha256": cur}])
        if isinstance(e, OpError):
            raise
        raise OpError("operation_incomplete", f"запись {name} не выполнена: {type(e).__name__}",
                      {"page": name, "status": status}) from None
    append_records(ctx.log_path, st, [{"type": "write_result", "intent_seq": intent["seq"],
                                       "status": "written", "sha256_after": target}])
    res.done(f"запись {name}")
    text = data.decode("utf-8")
    nlines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    return {"page": f"wiki/{name}", "sha256": target, "lines": nlines}
