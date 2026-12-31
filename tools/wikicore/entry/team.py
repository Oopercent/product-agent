"""Git transport. Only fast-forward pushes. A lease is a separate append-only ref."""
from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import time
import threading
import uuid
from urllib.parse import urlsplit

from wikicore.areas.wiki import removal
from wikicore.base.errors import OpError, Result, run_op
from wikicore.base.legacy import old_queue
from .operations import Properties, Queue, Sync
from wikicore.base.fsutil import atomic_replace, file_lock, sha256_bytes
from wikicore.formats.ledger import parse_sources

QUEUE = "refs/heads/product-agent-queue"
RAW = ("raw/", "workspace/decisions/", "workspace/web_search/")
WIKI = ("wiki/", "workspace/approved_copies/", "workspace/verdicts/")
WEB = "workspace/web_search/_ledger.jsonl"
PRIVATE = ("workspace/tasks", "workspace/learn", "workspace/dialog_memory",
           "workspace/audit", "workspace/ingest_audit", "workspace/verdicts_personal",
           "workspace/web_search_personal")
CONFIG = "workspace/config/team.json"


def personal(rel):
    return "/".join(part.rstrip(" .").casefold() for part in rel.split("/")[:2]) in PRIVATE


def stop(message, obj=None, code="operation_incomplete"):
    raise OpError(code, message, obj)


def configure(root, data):
    try:
        g = Repo(root, data)
        try:
            g.git("lfs", "version")
        except OpError:
            raise SystemExit("Установите Git LFS и выполните git lfs install") from None
        g.configuring = True
        g.fetch()
        g.git("config", "--local", "user.name", g.name)
    except OpError as exc:
        raise SystemExit(exc.message) from None


def stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def lines(data):
    return {p.decode() for p in data.split(b"\0") if p}


class Repo:
    def __init__(self, root, env=os.environ):
        self.root = Path(root).resolve()
        self.url = env["KNOWLEDGE_GIT_URL"]
        self.name = env["KNOWLEDGE_GIT_NAME"].strip()
        if (not self.name or re.search(r"[\r\n<>]", self.name) or
                self.url.startswith("-") or re.search(r"[\r\n?#]", self.url)
                or ("::" in self.url and "://" not in self.url)):
            stop("Проверьте имя и адрес Git без параметров и данных доступа")
        if "://" in self.url:
            u = urlsplit(self.url)
            if u.scheme not in ("https", "ssh", "file") or u.password or (u.username and u.scheme != "ssh"):
                stop("Используйте HTTPS или SSH без встроенных данных доступа")
        if not ("://" in self.url or Path(self.url).is_absolute() or
                re.fullmatch(r"(?:[\w.-]+@)?[\w.-]+:[^@\s]+", self.url)):
            stop("Укажите URL Git или абсолютный путь к локальному репозиторию")
        self.dir = self.root / ".git/product-agent"
        if not self.dir.parent.is_dir() or self.dir.resolve() != self.dir.absolute():
            stop("Сначала скачайте базу через git clone")
        self.dir.mkdir(exist_ok=True)
        self.file = self.dir / "state.json"
        self.reload()
        self.branch = self.git("symbolic-ref", "HEAD")
        if self.branch == QUEUE or not self.branch.startswith("refs/heads/"):
            stop("Откройте рабочую ветку базы")
        self.lock = self.dir / "sync.lock"

    def reload(self):
        self.state = json.loads(self.file.read_bytes()) if self.file.exists() else {}
        work = self.state.get("work")
        if work and "queue" not in work:
            work["queue"] = old_queue(work)

    def save(self):
        atomic_replace(self.file, json.dumps(self.state, ensure_ascii=False).encode())

    def git(self, *args, data=b"", binary=False, index=None, ok=(0,)):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never",
                   GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=5",
                   GIT_ASKPASS="false", GIT_LITERAL_PATHSPECS="1",
                   GIT_AUTHOR_NAME=self.name, GIT_COMMITTER_NAME=self.name,
                   GIT_AUTHOR_EMAIL="agent@localhost", GIT_COMMITTER_EMAIL="agent@localhost")
        if args[0] == "check-ignore":
            env.pop("GIT_LITERAL_PATHSPECS")
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        try:
            from wikicore.external import gitprocess
            if args[0] in ("fetch", "push"):
                args = (args[0], "--progress", *args[1:])
            proc = gitprocess.run(["git", "-c", "credential.interactive=false", "-c",
                                   "core.quotepath=false", *args], self.root, env, data, args, index)
        except (OSError, subprocess.TimeoutExpired):
            stop(f"Git {args[0]} недоступен или истекло время ожидания. Проверьте Git и связь.",
                 code="dependency_unavailable")
        if proc.returncode not in ok:
            stop(f"Git {args[0]} не выполнен. Проверьте адрес, доступ без ввода пароля "
                 "и соединение. Повторите обмен.", code="dependency_unavailable")
        return proc.stdout if binary else proc.stdout.decode().strip()

    def fetch(self):
        self.reload()
        advance = self.state.get("advance")
        if advance:
            old, target = advance
            current = self.git("rev-parse", "HEAD")
            index = self.git("write-tree")
            if current == old and index == self.git("rev-parse", target + "^{tree}"):
                self.git("update-ref", "HEAD", target, old)
            elif current not in (old, target):
                stop("Ветка изменена во время восстановления. Локальные файлы сохранены.")
            self.state.pop("advance")
            self.save()
        # FETCH_HEAD and the private tracking refs never change the user's index.
        self.git("fetch", "--no-tags", "--no-recurse-submodules", self.url,
                 "refs/heads/*:refs/product-agent/*")
        self.tip = self.git("rev-parse", "refs/product-agent/" + self.branch[11:])
        if self.git("config", "--local", "--get", "user.name", ok=(0, 1)) != self.name:
            if not getattr(self, "configuring", False):
                stop("Имя Git этой базы изменилось. Повторите setup.")
        self.qtip = self.git("rev-parse", "--verify", "--quiet",
                             "refs/product-agent/product-agent-queue", ok=(0, 1))
        self.lease = json.loads(self.git("show", self.qtip + ":lease")) if self.qtip else {}
        self.head = self.git("rev-parse", "HEAD")
        if self.git("merge-base", self.head, self.tip) != self.head:
            stop("В копии есть отдельные коммиты. Сохранены обе истории, обмен остановлен.")
        if self.git("diff", "--cached", "--name-only", "-z", binary=True):
            stop("В индексе Git есть подготовленные изменения. Они оставлены без изменений.")

    def setting(self):
        if not self.git("ls-tree", self.tip, "--", CONFIG):
            return 60
        minutes = json.loads(self.git("show", self.tip + ":" + CONFIG))["lease_minutes"]
        if type(minutes) is not int or minutes < 1:
            stop("В team.json задайте положительное целое lease_minutes")
        return minutes

    def marker(self, token, work):
        obj = dict(token=token, work=work, name=self.name, at=stamp(), epoch=time.time())
        blob = self.git("hash-object", "-w", "--stdin", data=json.dumps(obj).encode())
        tree = self.git("mktree", data=f"100644 blob {blob}\tlease\n".encode())
        parents = ("-p", self.qtip) if self.qtip else ()
        return self.git("commit-tree", tree, *parents, "-m", "Update wiki queue")

    def acquire(self, token, work, resume=False):
        old = self.lease
        if resume and old.get("token") != token:
            self.recover()
        if (old.get("token") and old["token"] != token and
                time.time() - old["epoch"] <= self.setting() * 60 + 30):
            self.busy()
        q = self.marker(token, work)
        try:
            self.git("push", "--atomic", self.url, q + ":" + QUEUE)
        except OpError:
            self.fetch()
            if self.lease.get("token") != token:
                if self.lease.get("token"):
                    self.busy()
                raise
        self.qtip = q
        self.lease = json.loads(self.git("show", q + ":lease"))

    def busy(self):
        stop("Очередь занята. Повторите позже.", {k: self.lease.get(k) for k in ("name", "at", "work")})

    def push(self, commit=None, release=False):
        refs = [commit + ":" + self.branch] if commit else []
        if release:
            refs.append(self.marker(None, None) + ":" + QUEUE)
        if refs:
            self.git("push", "--atomic", self.url, *refs)

    def changes(self, areas):
        args = ("--", *areas)
        return (lines(self.git("diff", "--no-renames", "--name-only", "-z", "HEAD", *args, binary=True))
                | lines(self.git("ls-files", "-o", "--exclude-standard", "-z", *args, binary=True)))

    def path(self, rel, *, incoming=False):
        p = self.root / rel
        if ((not incoming and not rel.startswith(RAW + WIKI)) or personal(rel) or
                "\\" in rel or ":" in rel or any(
                    part.rstrip(" .").casefold() in ("", ".git") for part in rel.split("/")) or
                p.resolve() != p.absolute() or not p.resolve().is_relative_to(self.root)
                or p.is_symlink() or p.is_junction()):
            stop("Недопустимый путь обмена", rel)
        return p

    def blob(self, rev, path):
        entry = self.git("ls-tree", rev, "--", path)
        if not entry:
            return None
        if not entry.startswith(("100644 ", "100755 ")):
            stop("Обмен поддерживает только обычные файлы", path)
        return self.git("cat-file", "--filters", rev + ":" + path, binary=True)

    def put(self, rel, data, *, incoming=False):
        p = self.path(rel, incoming=incoming)
        if data is None:
            p.unlink(missing_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_replace(p, data)

    def advance(self, tip):
        if tip != self.head:
            if self.git("diff", "--cached", "--name-only", "-z", binary=True):
                stop("Индекс изменился во время обмена. Проверьте подготовленные файлы.")
            self.state["advance"] = [self.head, tip]
            self.save()
            self.git("read-tree", tip)
            self.git("update-ref", "HEAD", tip, self.head)
            self.head = tip
            self.state.pop("advance")
            self.save()

    def pull(self, choices=None, keep_wiki=False):
        choices = choices or {}
        dirty = lines(self.git("diff", "--no-renames", "--name-only", "-z", "HEAD", binary=True))
        tree = self.git("ls-tree", "-r", "-z", self.tip, binary=True)
        tracked = {}
        for entry in tree.split(b"\0"):
            if entry:
                meta, name = entry.split(b"\t", 1)
                tracked[name.decode()] = meta.startswith(b"100755 ")
        incoming = lines(self.git("diff", "--no-renames", "--name-only", "-z",
                                  self.head, self.tip, binary=True))
        self.state["skipped_personal"] = sorted(p for p in tracked.keys() | incoming if personal(p))
        conflicts = self.state.setdefault("conflicts", {})
        for path in sorted(incoming):
            if personal(path):
                continue
            p = self.path(path, incoming=True)
            remote = self.blob(self.tip, path)
            local = p.read_bytes() if p.is_file() else None
            executable = tracked.get(path, False)
            if local == remote:
                if (os.name != "nt" and local is not None and path not in dirty
                        and bool(p.stat().st_mode & 0o100) != executable):
                    mode = p.stat().st_mode
                    p.chmod(mode | 0o100 if executable else mode & ~0o111)
                conflicts.pop(path, None)
                continue
            if path.startswith(WIKI) and keep_wiki:
                stop("Общая wiki изменилась во время работы. Сохраните локальную версию.")
            if path in dirty or local != self.blob(self.head, path):
                if not path.startswith(RAW + WIKI):
                    self.state.setdefault("retained", {})[path] = self.tip
                    continue
                if path == WEB:
                    previous = self.blob(self.head, path) or b""
                    if (local or b"").startswith(previous) and (remote or b"").startswith(previous):
                        rows = list(dict.fromkeys((remote or b"").splitlines() + (local or b"").splitlines()))
                        for row in rows:
                            json.loads(row)
                        self.put(path, b"".join(row + b"\n" for row in rows))
                        continue
                if not path.startswith(RAW):
                    stop("Локальная и общая версии различаются. Сохранены обе.", path)
                conflicts[path] = self.tip
                self.save()
                continue
            if (p.read_bytes() if p.is_file() else None) != local:
                stop("Файл изменился во время получения. Повторите обмен.", path)
            self.put(path, remote, incoming=True)
            if os.name != "nt" and executable:
                p.chmod(p.stat().st_mode | 0o100)
        self.advance(self.tip)
        retained = self.state.get("retained", {})
        if retained:
            changed = lines(self.git("diff", "--name-only", "--no-renames", "-z", "HEAD", binary=True))
            self.state["retained"] = {
                p: rev for p, rev in retained.items()
                if p in changed or (p not in tracked and self.path(p, incoming=True).exists())}
        self.state["updated"] = stamp()
        self.save()
        return self.select(choices)

    def snapshot(self) -> removal.Snapshot:
        def paths(prefix: str) -> set[str]:
            return lines(self.git("ls-tree", "-r", "-z", "--name-only",
                                  self.tip, "--", prefix, binary=True))

        return removal.Snapshot(paths, lambda rel: self.blob(self.tip, rel))

    def select(self, choices):
        conflicts = self.state["conflicts"]
        registered, problems = parse_sources(self.root / "wiki/SOURCES.md")
        allowed, pending = set(), []
        changed = self.changes(RAW)
        for path in set(conflicts) - changed:
            conflicts.pop(path)
        for path in sorted(changed):
            p = self.path(path)
            local = p.read_bytes() if p.is_file() else None
            remote = self.blob(self.tip, path)
            author = self.git("log", "-1", "--format=%an", self.tip, "--", path)
            change = "удаление" if local is None else "замена" if remote is not None else "добавление"
            if path not in conflicts and (not author or author == self.name or not path.startswith("raw/")):
                allowed.add(path)
                continue
            tag = sha256_bytes(json.dumps([path, author, sha256_bytes(remote) if remote is not None else None,
                                          sha256_bytes(local) if local is not None else None]).encode())
            choice = choices.get(path, {})
            if choice.get("version") == tag and choice.get("use") in ("local", "remote"):
                conflicts.pop(path, None)
                if choice["use"] == "remote":
                    self.backup(path, local)
                    self.put(path, remote)
                else:
                    allowed.add(path)
                continue
            item = dict(path=path, author=author, change=change, version=tag)
            if path in conflicts:
                item.update(local=self.backup(path, local), remote=self.backup(path, remote))
            pending.append(item)
        self.save()
        deleted = {p for p in changed if not (self.root / p).exists()}
        self.missing = removal.missing(self.root, registered, deleted, self.snapshot())
        held = set(self.missing) | (deleted if problems else set())
        for original in self.missing:
            if original.lower().endswith((".pdf", ".epub")):
                files = removal.members(self.root, original, registered, self.snapshot())
                held.update(set(files) & changed)
        return allowed, pending, held

    def backup(self, path, data):
        if data is None:
            return None
        dest = self.dir / "copies" / sha256_bytes(data) / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            atomic_replace(dest, data)
        return str(dest.relative_to(self.root))

    def commit(self, paths):
        if not paths:
            return None
        for p in paths:
            if not p.startswith(RAW + WIKI):
                stop("Файл вне области отправки", p)
            self.path(p)
        payload = b"".join(p.encode() + b"\0" for p in sorted(paths))
        ignored = lines(self.git("check-ignore", "--no-index", "-z", "--stdin", data=payload,
                                 binary=True, ok=(0, 1)))
        if ignored:
            stop("Правила .gitignore запрещают отправку", sorted(ignored))
        index = self.dir / "index"
        self.git("read-tree", self.tip, index=index)
        self.git("add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul", data=payload, index=index)
        staged = lines(self.git("diff", "--cached", "--name-only", "--no-renames", "-z",
                                self.tip, index=index, binary=True))
        if staged != paths:
            stop("Состав изменений изменился. Повторите обмен.")
        tree = self.git("write-tree", index=index)
        return self.git("commit-tree", tree, "-p", self.tip, "-m", "Update shared knowledge")

    def recover(self, cancelled=False):
        saved = {}
        for path in sorted(self.changes(WIKI)):
            p = self.path(path)
            saved[path] = self.backup(path, p.read_bytes() if p.is_file() else None)
            self.put(path, self.blob(self.head, path))
        work = self.state.pop("work", {})
        for path in work.get("private", []):
            p = self.path(path)
            saved[path] = self.backup(path, p.read_bytes() if p.is_file() else None)
            self.put(path, self.blob(self.head, path))
        self.state.pop("flight", None)
        self.state["recovered"] = saved
        self.save()
        self.pull()
        if cancelled:
            return saved
        if work.get("name") and work["queue"] != Queue.BEGIN:
            stop(f"Общая версия восстановлена. Проверьте копии и состояние {work['name']} перед повтором.",
                 dict(saved=saved, restored=sorted(saved)))
        stop("Работа отменена. Общая wiki восстановлена, raw оставлен. "
             "Начните ingest заново с сохранёнными страницами.", saved)


    def refresh(self):
        self.fetch()
        flight = self.state.get("flight")
        if flight and self.git("merge-base", flight["commit"], self.tip) == flight["commit"]:
            self.advance(flight["commit"])
            if flight["release"]:
                self.state.pop("work", None)
            self.state.pop("flight")
            self.save()
            return flight
        return None

    def send(self, paths, work=None):
        commit = self.commit(paths)
        if work and self.lease.get("token") != work["token"]:
            self.recover()
        if work and commit:
            for path, digest in work["sources"].items():
                data = self.blob(commit, path)
                if (sha256_bytes(data) if data is not None else None) != digest:
                    stop("В подготовленном коммите другая версия источника. Проверьте raw.", path)
        if commit:
            self.state["flight"] = dict(commit=commit, release=bool(work))
            self.save()
        try:
            self.push(commit, release=bool(work))
        except OpError as exc:
            if work:
                stop("Не удалось подтвердить отправку. Изменения сохранены в локальной копии. "
                     "Сначала вызовите raw_sync для сверки с общей базой.",
                     dict(operation=work["name"], files=sorted(paths)), "outcome_unknown")
            raise
        if commit:
            self.advance(commit)
            self.state.pop("flight")
        if work:
            self.state.pop("work", None)
        self.save()

    def sync(self, choices=None):
        for attempt in range(3):
            self.refresh()
            work = self.state.get("work")
            if work and "amend_before" in work:
                self.capture_decision(work)
            if work and not work.get("complete") and not work.get("iid"):
                from wikicore.formats.ledger import ingest_states, parse_log
                log = parse_log(self.root / "wiki/log.md")
                active = [i.ingest_id for i in ingest_states(log).values()
                          if not i.finished and not i.cancelled and
                          {s["path"] for s in i.sources} == set(work["sources"])]
                if work["queue"] == Queue.BEGIN and len(active) == 1:
                    work["iid"] = active[0]
                    self.save()
                else:
                    if "before" in work:
                        work["private"] = sorted(self.changes(("workspace/decisions/",)) - set(work["before"]))
                    if self.lease.get("token") == work["token"]:
                        self.push(release=True)
                    self.recover()
            if work and work.get("complete") and choices:
                work["choices"].update(choices)
                self.save()
            if work and self.lease.get("token") != work["token"]:
                self.recover()
            if work and work.get("complete"):
                self.finish(work)
                self.refresh()
                work = None
            paths, pending, held = self.pull(choices, keep_wiki=bool(work))
            if work:
                held.update(work["sources"])
                held.update(work.get("private", []))
            paths -= held
            try:
                if paths:
                    self.send(paths)
                return dict(updated=self.state["updated"], pending=pending, deferred=sorted(held),
                            retained=sorted(self.state.get("retained", {})), missing=self.missing,
                            skipped_personal=self.state["skipped_personal"])
            except OpError as e:
                if e.code != "dependency_unavailable" or attempt == 2:
                    raise

    def finish(self, work):
        self.refresh()
        if not self.state.get("work"):
            return
        if self.lease.get("token") != work["token"]:
            self.recover()
        allowed, pending, held = self.pull(work.get("choices"), keep_wiki=True)
        for path, digest in work["sources"].items():
            p = self.path(path)
            if (sha256_bytes(p.read_bytes()) if p.is_file() else None) != digest:
                stop("Источник изменился. Страницы сохранены локально. Проверьте raw.", path)
        if work["queue"] == Queue.REMOVE:
            for item in pending[:]:
                if (item["path"] in work["sources"] and item["change"] == "удаление"
                        and item["path"] not in self.state["conflicts"]
                        and work.get("authors", {}).get(item["path"]) == item["author"]):
                    allowed.add(item["path"])
                    pending.remove(item)
        if any(i["path"] in work["sources"] for i in pending):
            stop("Нужен выбор версии источника", pending, "confirmation_required")
        paths = self.changes(WIKI) | (allowed & (set(work["sources"]) | set(work["private"])))
        self.send(paths, work)

    def capture_decision(self, work):
        added = self.changes(("workspace/decisions/",)) - set(work.pop("amend_before"))
        work["private"] = sorted(set(work["private"]) | added)
        self.save()

    def perform(self, name, queue, params, invoke, ctx):
        plan = None
        recovered = self.refresh()
        if recovered and recovered["release"]:
            stop("Предыдущая отправка подтверждена. Сверьте состояние перед новым действием.")
        work = self.state.get("work")
        iid = None
        if queue in (Queue.PAGE, Queue.FINISH, Queue.CANCEL, Queue.BUDGET):
            iid = params.get("ingest_id") or (params.get("context") or {}).get("ingest_id")
        if queue == Queue.EXTEND:
            iid = params.get("target_id")
        if queue == Queue.MARK and work:
            from wikicore.formats.journal import parse_single
            if any(r.get("review_id") == params["review_id"] and r.get("target_id") == work.get("iid")
                   for r in parse_single(self.root / "workspace/verdicts/journal.jsonl").records):
                iid = work.get("iid")
        if work:
            if "amend_before" in work:
                self.capture_decision(work)
            if self.lease.get("token") != work["token"]:
                self.recover()
            if work.get("complete"):
                self.finish(work)
                stop("Предыдущая отправка завершена. Перечитайте состояние операции.")
            active = work.get("iid")
            if active and queue == Queue.AMEND:
                from wikicore.formats.ledger import ingest_states
                from wikicore.areas.wiki.sourceupdate import related_pages
                ing = ingest_states(ctx.log_state()).get(active)
                if ing and not ing.finished and not ing.cancelled:
                    pages = ing.begin.get("related_pages", []) + related_pages(ctx, ing.sources)
                    if any(p["page"] == "wiki/" + ctx.page_name(params["page"]) for p in pages):
                        iid = active
            if active and queue == Queue.BEGIN:
                requested = {s["path"]: s["expected_sha256"] for s in params["sources"]}
                if requested == work["sources"]:
                    iid = active
            if not iid or active != iid:
                self.busy()
            if (queue in (Queue.BEGIN, Queue.FINISH, Queue.CANCEL, Queue.PAGE, Queue.AMEND)
                    and work.get("pid") != os.getpid()):
                if alive(work.get("pid")):
                    self.busy()
                work["pid"] = os.getpid()
                self.save()
            self.acquire(work["token"], iid, resume=True)
            self.pull(keep_wiki=True)
        else:
            if not self.lease.get("token") and iid and queue == Queue.PAGE:
                stop("Нет активной очереди этой работы. Начните ingest заново.")
            if self.changes(WIKI):
                stop("Есть локальные изменения wiki вне очереди. Они сохранены, отправка остановлена.")
            token = uuid.uuid4().hex
            self.acquire(token, name)
            try:
                self.fetch()
                if self.lease.get("token") != token:
                    self.busy()
                choices = params.get("choices") or {}
                allowed, pending, held = self.pull(choices)
                sources = {i["path"] for i in params.get("sources", [])}
                if queue == Queue.REMOVE:
                    original = ctx.vault.rel(ctx.vault.resolve_vault_rel(params["path"], [ctx.vault.raw]))
                    entries, _ = parse_sources(ctx.sources_path)
                    files = removal.members(self.root, original, entries, self.snapshot())
                    sources.update(files)
                    authors = {}
                    dirty = self.changes(("raw/",))
                    for rel in sources:
                        self.path(rel)
                        author = self.git("log", "-1", "--format=%an", self.tip, "--", rel)
                        if author and author != self.name:
                            authors[rel] = author
                        if rel != original and (self.root / rel).is_file() and rel in dirty:
                            stop("У файла пары есть локальные изменения. Сверьте версии.", rel)
                    plan = files, authors
                    pending = [i for i in pending if i["path"] in self.state["conflicts"]]
                if queue == Queue.RELINK:
                    sources.update([params["old_path"], params["new_path"]])
                if any(i["path"] in sources for i in pending):
                    stop("Подтвердите изменения или выберите версию", pending, "confirmation_required")
                work = dict(token=token, name=name, queue=queue, choices=choices,
                            private=[], sources={}, pid=os.getpid())
                for path in sources:
                    p = self.path(path)
                    work["sources"][path] = sha256_bytes(p.read_bytes()) if p.is_file() else None
                if plan:
                    work["authors"] = authors
                self.state["work"] = work
                self.save()
            except Exception:
                self.push(release=True)
                raise
        if not work.get("iid") or queue == Queue.AMEND:
            work["amend_before"] = sorted(self.changes(("workspace/decisions/",)))
            self.save()
        token = removal.current.set(plan)
        try:
            result = invoke()
        finally:
            removal.current.reset(token)
        if plan and result.get("data", {}).get("preview") is False:
            work["sources"] = dict.fromkeys(work["sources"])
        if "amend_before" in work:
            self.capture_decision(work)
        if queue == Queue.BEGIN and result.get("data", {}).get("ingest_id"):
            work["iid"] = result["data"]["ingest_id"]
        self.save()
        if queue == Queue.CANCEL and work.get("iid") and result["outcome"] == "completed":
            self.push(release=True)
            result.setdefault("data", {})["saved"] = self.recover(cancelled=True)
            return result
        if work.get("iid") and (queue != Queue.FINISH or result["outcome"] != "completed"):
            return result
        if result["outcome"] != "completed" or (plan and result.get("data", {}).get("preview")):
            if self.changes(WIKI) or work["private"]:
                try:
                    self.push(release=True)
                    saved = self.recover(cancelled=True)
                except OpError as exc:
                    result.setdefault("warnings", []).append(
                        f"Восстановление после {name} не подтверждено. Вызовите raw_sync. {exc.message}")
                    return result
                result.setdefault("data", {}).update(restored=sorted(saved), saved=saved)
                result.setdefault("warnings", []).append(
                    f"Восстановлены общие версии файлов из restored. Копии указаны в saved. "
                    f"Сверьте состояние и версии перед повтором {name}.")
                return result
            self.push(release=True)
            self.state.pop("work")
            self.save()
            return result
        work["complete"] = True
        self.save()
        try:
            self.finish(work)
        except OpError as exc:
            result["outcome"] = "unknown" if exc.code == "outcome_unknown" else "partial"
            result["error"] = exc.as_dict()
            result.setdefault("pending_steps", []).append("Сверить отправку через raw_sync")
            result.setdefault("warnings", []).append("Операция выполнена локально. Не повторяйте её до сверки.")
        return result


def alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, pid)
        if handle:
            kernel.CloseHandle(ctypes.c_void_p(handle))
            return True
        return ctypes.get_last_error() == 5
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def enabled():
    return bool(os.getenv("KNOWLEDGE_GIT_URL"))


def pull_warnings(data):
    if data.get("retained"):
        yield "Сохранены местные правки. Сравните с общей версией: " + ", ".join(sorted(data["retained"]))
    if data.get("skipped_personal"):
        yield "Обмен пропустил личные пути из общей ветки: " + ", ".join(data["skipped_personal"])


def notices(res):
    data = res.data
    if data.get("missing"):
        res.warn("Из raw удалены источники со знаниями в wiki. Проверьте source_remove: "
                 + ", ".join(data["missing"]))
    for warning in pull_warnings(data):
        res.warn(warning)
    if data.get("pending"):
        res.warn("Есть изменения raw, требующие выбора. Вызовите raw_sync.")


def startup(ctx):
    """Connect immediately. Never read a half-updated vault during initial sync."""
    ctx.initial_sync = threading.Event()

    def sync():
        try:
            reply = run_op(raw_sync, ctx)
            warnings = reply.get("warnings", [])
            if reply.get("error") and not warnings:
                warnings = [reply["error"]["message"]]
            ctx.team_notice = " ".join(warnings)
        finally:
            ctx.initial_sync.set()

    ctx.initial_thread = threading.Thread(target=sync, daemon=True, name="initial-sync")
    ctx.initial_thread.start()


def wait_initial(ctx):
    event = getattr(ctx, "initial_sync", None)
    if event and ctx.initial_thread is not threading.current_thread() and not event.wait(2):
        state = ctx.vault.root / ".git/product-agent/state.json"
        last = "успешного обмена ещё не было"
        if enabled() and state.exists():
            last = json.loads(state.read_bytes()).get("updated", last)
        stop(f"Обмен продолжается. Последнее обновление: {last}. Повторите запрос позже.",
             code="dependency_unavailable")


def raw_sync(res, ctx, choices=None):
    if not enabled():
        entries, _ = parse_sources(ctx.sources_path)
        res.data.update(mode="local", missing=removal.missing(ctx.vault.root, entries))
        notices(res)
        ctx.team_notice = " ".join(res.warnings)
        return
    repo = Repo(ctx.vault.root)
    with file_lock(repo.lock):
        try:
            res.data.update(repo.sync(choices))
            notices(res)
            ctx.team_notice = " ".join(res.warnings)
        except OpError as exc:
            last = repo.state.get("updated", "в этой копии ещё не было успешного обмена")
            res.warn(f"Используется локальная копия. Последнее обновление: {last}. {exc.message}")
            entries, _ = parse_sources(ctx.sources_path)
            res.data.update(missing=removal.missing(ctx.vault.root, entries))
            notices(res)
            ctx.team_notice = " ".join(res.warnings)
            raise


_nested = ContextVar("team_operation", default=False)


def execute(name: str, props: Properties, ctx: object, params: dict,
            invoke: Callable[[], dict]) -> dict:
    if _nested.get():
        return invoke()
    token = _nested.set(True)
    try:
        try:
            wait_initial(ctx)
        except OpError as exc:
            return Result().fail(exc)
        if enabled():
            try:
                reply = dispatch(name, props, ctx, params, invoke)
            except OpError as exc:
                reply = Result().fail(exc)
            except Exception as exc:
                reply = Result().fail(OpError(
                    "operation_incomplete", f"Обмен прерван ({type(exc).__name__}). "
                    "Проверьте локальную копию и повторите raw_sync."))
        else:
            reply = invoke()
        if props.queue == Queue.REMOVE and reply.get("data", {}).get("preview") is False:
            ctx.team_notice = None
        notice = getattr(ctx, "team_notice", None)
        if isinstance(notice, str) and notice and props.sync != Sync.MANUAL:
            reply.setdefault("warnings", []).append(notice)
        return reply
    finally:
        _nested.reset(token)


def dispatch(name: str, props: Properties, ctx: object, params: dict,
             invoke: Callable[[], dict]) -> dict:
    ready = props.sync == Sync.BEFORE_TRANSFER and params.get("status") == "Готова к передаче"
    if props.queue == Queue.MARK:
        from wikicore.formats.journal import PERSONAL
        if any(r.get("review_id") == params["review_id"] and r.get("scope") in PERSONAL
               for r in ctx.journal().records):
            return invoke()
    if props.queue == Queue.NONE and not ready and props.sync != Sync.AFTER_WRITE:
        return invoke()
    repo = Repo(ctx.vault.root if hasattr(ctx, "vault") else ctx.root)
    with file_lock(repo.lock):
        if ready:
            repo.refresh()
            if repo.state.get("work") or repo.changes(WIKI):
                stop("Сначала завершите и отправьте изменения wiki")
            repo.pull()
            reply = invoke()
        elif props.queue != Queue.NONE:
            reply = repo.perform(name, props.queue, params, invoke, ctx)
        else:
            reply = invoke()
            if reply["outcome"] == "completed":
                try:
                    reply.setdefault("data", {})["sync"] = repo.sync()
                except OpError as exc:
                    reply.setdefault("warnings", []).append(
                        "Сохранено локально. Повторите raw_sync. " + exc.message)
        for warning in pull_warnings(repo.state):
            reply.setdefault("warnings", []).append(warning)
        return reply
