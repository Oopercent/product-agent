"""Структурные операции памяти. Вызываются под общей блокировкой learn."""
import json
import re

from . import learn_store as memory
from wikicore.base.errors import OpError
from wikicore.base.fsutil import atomic_create, atomic_replace, canonical_json, local_date, record_sha256, seal, sha256_bytes

HEADINGS = {"dialog-rules.md": "# Правила диалога",
            "dialog-rules-inactive.md": "# Правила диалога: гипотезы и архив"}
RULE = re.compile(r"^### (R-[0-9]{3}) · (do|avoid) · (active|hypothesis|archived)$", re.M)
EPISODE = re.compile(r"E-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}")
RELATIONS = ("Основания", "Конфликт", "Заменяет", "Архив")
FIELDS = {
    "episode_create": {"session_id", "stage_range", "verdict", "signals", "diagnosis", "request_id"},
    "episode_add_later": {"episode_id", "text", "expected_sha256"},
    "rule_add": {"polarity", "status", "text", "evidence", "conflicts", "supersedes",
                 "archive_reason", "request_id"},
    "rule_update": {"rule_id", "expected_sha256", "text", "add_evidence", "add_conflict"},
    "rule_set_status": {"rule_id", "status", "archive_reason", "expected_sha256"},
}


def invalid(message):
    raise OpError("invalid_content", message)


def line(value, field):
    memory.encode(value)
    if not value.strip() or value.splitlines() != [value]:
        invalid(f"{field}: нужна одна непустая строка")
    return value


def choice(value, options, field):
    if value not in options:
        invalid(f"{field}: допустимы " + ", ".join(options))
    return value


def read(ctx, rel):
    _, path = memory.resolve(ctx, rel)
    return memory.decode(path.read_bytes()) if path.exists() else None


def digest(text):
    return None if text is None else sha256_bytes(memory.encode(text))


def internal(ctx, name):
    return ctx.vault.resolve_in(memory.learn_dir(ctx), ".history/" + name)


def request_file(ctx, key):
    return internal(ctx, "requests/" + digest(key) + ".json")


def recover(ctx):
    pending = internal(ctx, "pending.json")
    if not pending.exists():
        return
    try:
        tx = json.loads(pending.read_bytes())
        if not isinstance(tx, dict) or tx.get("sha256") != record_sha256(tx):
            raise ValueError("контрольная сумма")
    except ValueError as err:
        raise OpError("operation_incomplete", "повреждена запись незавершённой операции") from err
    # Все версии проверяются перед любой записью, в том числе при восстановлении.
    changes = []
    for row in tx["files"]:
        current = digest(read(ctx, row["path"]))
        if current == row["after"]:
            continue
        if current != row["before"] or digest(row["text"]) != row["after"]:
            raise OpError("version_conflict", "для завершения записи требуется разбор версий",
                          dict(id=tx["id"], path=row["path"], current=current,
                               before=row["before"], after=row["after"]))
        changes.append(row)
    for row in changes:
        _, path = memory.resolve(ctx, row["path"])
        write = atomic_create if row["before"] is None else atomic_replace
        write(path, memory.encode(row["text"]))
    if tx["request_id"] is not None:
        path = request_file(ctx, tx["request_id"])
        data = canonical_json(dict(fingerprint=tx["fingerprint"], result=tx["result"])).encode()
        if path.exists():
            if path.read_bytes() != data:
                raise OpError("version_conflict", "расхождение квитанции запроса")
        else:
            atomic_create(path, data)
    pending.unlink()


def verify_version(content, expected):
    sha = digest(content)
    if not expected or sha != expected:
        raise OpError("version_conflict", "файл изменился", {"sha256": sha})


def episode_path(value):
    if not isinstance(value, str) or not EPISODE.fullmatch(value):
        invalid("ожидался ID эпизода E-ГГГГ-ММ-ДД-NN")
    return "episodes/" + value + ".md"


def episode(ctx, action, args):
    if action == "episode_add_later":
        eid = args.get("episode_id")
        rel = episode_path(eid)
        prev = read(ctx, rel)
        if prev is None:
            raise OpError("not_found", "эпизод не найден", eid)
        verify_version(prev, args.get("expected_sha256"))
        headings = re.findall(r"^#{1,6} .+$", prev, re.M)
        if headings.count("## Диагноз") != 1 or headings[-1] != "## Диагноз":
            invalid("не удалось выделить заключительный раздел «Диагноз»")
        suffix = line(args.get("text"), "text")
        text = prev + ("" if prev.endswith("\n") else "\n") + "Позже: " + suffix + "\n"
        return eid, rel, {rel: (prev, text)}
    folder = ctx.vault.resolve_in(memory.learn_dir(ctx), "episodes")
    day = local_date()
    names = (p.name for p in folder.iterdir()) if folder.exists() else ()
    numbers = [int(n[-5:-3]) for n in names if n.startswith("E-" + day + "-")
               and memory.EPISODE_RE.fullmatch("episodes/" + n)]
    number = max(numbers, default=0) + 1
    if number > 99:
        raise OpError("limit_exceeded", "исчерпаны номера эпизодов за день")
    eid = f"E-{day}-{number:02}"
    rel = episode_path(eid)
    signals = args.get("signals")
    if not isinstance(signals, list) or not signals:
        invalid("signals: нужны реплики владельца")
    quoted = []
    for signal in signals:
        value = line(signal, "signals")
        quoted.append("- " + (value if value.startswith("«") and value.endswith("»") else
                              "«" + value + "»"))
    meta = [key + ": " + json.dumps(line(args.get(key), key), ensure_ascii=False)
            for key in ("session_id", "stage_range")]
    verdict = choice(args.get("verdict"), ("positive", "negative", "mixed"), "verdict")
    diagnosis = args.get("diagnosis")
    memory.encode(diagnosis)
    if not diagnosis.strip() or re.search(r"^\s*#{1,6}\s", diagnosis, re.M):
        invalid("diagnosis: нужен текст диагноза без новых разделов")
    text = "\n".join(["---", *meta, "verdict: " + verdict, "---", "## Сигналы владельца",
                      *quoted, "## Диагноз", diagnosis.rstrip("\n"), ""])
    return eid, rel, {rel: (None, text)}


def rules(ctx):
    originals, groups, locations = {}, {}, {}
    for rel, heading in HEADINGS.items():
        prev = originals[rel] = read(ctx, rel)
        blocks = groups[rel] = {}
        if prev is None:
            continue
        matches = list(RULE.finditer(prev))
        preamble = prev[:matches[0].start()] if matches else prev
        if preamble.rstrip("\n") != heading:
            invalid(f"{rel}: неверный заголовок файла")
        for i, match in enumerate(matches):
            rid, polarity, status = match.groups()
            if rid in locations:
                invalid(f"неоднозначный ID правила {rid}")
            if (rel == "dialog-rules.md") != (status == "active"):
                invalid(f"{rid}: статус не соответствует файлу")
            end = matches[i + 1].start() if i + 1 < len(matches) else len(prev)
            block = prev[match.start():end].rstrip("\n")
            if re.search(r"\n#{1,6}\s", block):
                invalid(f"{rid}: неожиданный заголовок внутри правила")
            blocks[rid] = block
            locations[rid] = rel
    return originals, groups, locations


def links(ctx, field, values):
    if not isinstance(values, list):
        invalid(f"{field}: нужен список ID")
    out = []
    for item in values:
        if field == "Основания":
            if read(ctx, episode_path(item)) is None:
                raise OpError("not_found", "эпизод основания отсутствует", item)
            value = "[[" + item + "]]"
        else:
            if not isinstance(item, str) or not re.fullmatch(r"R-[0-9]{3}", item):
                invalid(f"{field}: нужен ID правила R-NNN")
            value = item
        if value not in out:
            out.append(value)
    return ", ".join(out)


def rule_text(text):
    line(text, "text")
    if len(text) > 300 or text.lstrip().startswith("#"):
        invalid("текст правила: до 300 символов, без заголовков")
    return text


def rule_change(ctx, action, a):
    originals, groups, locations = rules(ctx)
    if action == "rule_add":
        number = max((int(key[2:]) for key in locations), default=0) + 1
        if number > 999:
            raise OpError("limit_exceeded", "исчерпаны номера правил")
        rid = f"R-{number:03}"
        polarity = choice(a.get("polarity"), ("do", "avoid"), "polarity")
        text = rule_text(a.get("text"))
        relations = {label: links(ctx, label, a.get(key, []))
                     for label, key in zip(RELATIONS, ("evidence", "conflicts", "supersedes"))}
        if not relations["Основания"]:
            invalid("нужно хотя бы одно основание")
        source = None
    else:
        rid = a.get("rule_id")
        if rid not in locations:
            raise OpError("not_found", "правило не найдено", rid)
        source = locations[rid]
        verify_version(originals[source], a.get("expected_sha256"))
        lines = groups[source][rid].splitlines()
        _, polarity, status = RULE.fullmatch(lines[0]).groups()
        if len(lines) < 3:
            invalid(f"{rid}: неполный блок правила")
        text, relations = lines[1], {}
        for entry in lines[2:]:
            label, sep, value = entry.partition(": ")
            if not sep or label not in RELATIONS or label in relations:
                invalid(f"{rid}: неожиданная строка связи")
            relations[label] = value
        if action == "rule_update":
            changes = set(a) & {"text", "add_evidence", "add_conflict"}
            if len(changes) != 1:
                invalid("rule_update: нужно ровно одно изменение")
            key = changes.pop()
            if key == "text":
                text = rule_text(a[key])
            else:
                label = "Основания" if key == "add_evidence" else "Конфликт"
                value = links(ctx, label, [a[key]])
                items = relations[label].split(", ") if relations.get(label) else []
                relations[label] = ", ".join(dict.fromkeys([*items, value]))
    if action != "rule_update":
        status = choice(a.get("status"), ("active", "hypothesis", "archived"), "status")
        if status == "archived":
            relations["Архив"] = line(a.get("archive_reason"), "archive_reason")
        else:
            if "archive_reason" in a:
                invalid("archive_reason допустим только для archived")
            relations.pop("Архив", None)
    if not relations.get("Основания"):
        invalid("нужно хотя бы одно основание")
    rule_text(text)
    for ref in relations["Основания"].split(", "):
        if not ref.startswith("[[") or not ref.endswith("]]"):
            invalid("неверная ссылка на основание")
        links(ctx, "Основания", [ref[2:-2]])
    target = "dialog-rules.md" if status == "active" else "dialog-rules-inactive.md"
    if source and source != target:
        del groups[source][rid]
    groups[target][rid] = "\n".join([f"### {rid} · {polarity} · {status}", text,
                                     *(k + ": " + relations[k] for k in RELATIONS if relations.get(k))])
    files = {}
    for rel in dict.fromkeys([target, source]):
        if rel:
            new = "\n\n".join([HEADINGS[rel], *groups[rel].values()]) + "\n"
            files[rel] = originals[rel], new
    return rid, target, files


def write_locked(res, ctx, action, args):
    unexpected = set(args) - FIELDS[action]
    if unexpected:
        invalid("лишние аргументы: " + ", ".join(sorted(unexpected)))
    key = args.get("request_id")
    fingerprint = None
    if action in ("episode_create", "rule_add"):
        line(key, "request_id")
        fingerprint = digest(canonical_json([action, args]))
        path = request_file(ctx, key)
        if path.exists():
            saved = json.loads(path.read_bytes())
            if saved["fingerprint"] != fingerprint:
                raise OpError("version_conflict", "request_id уже использован для других данных")
            res.data.update(saved["result"])
            return
    build = episode if action.startswith("episode_") else rule_change
    rid, target, files = build(ctx, action, args)
    rows = []
    for rel, (prev, new) in files.items():
        if prev is None:
            _, target_path = memory.resolve(ctx, rel)
            if target_path.exists():
                raise OpError("already_exists", "файл уже существует", rel)
        data = memory.encode(new)
        limit = memory.RULE_LIMIT_BYTES if rel in HEADINGS else memory.EPISODE_LIMIT_BYTES
        if len(data) > limit:
            raise OpError("too_large", f"{rel}: итоговый файл больше {limit} байт")
        rows.append(dict(path=rel, before=digest(prev), after=sha256_bytes(data), text=new))
    for rel, (prev, _) in files.items():
        if rel in HEADINGS and prev is not None:
            memory.snapshot(ctx, rel, memory.encode(prev), digest(prev))
    prev, new = files[target]
    result = dict(path=target, sha256=digest(new), previous_sha256=digest(prev),
                  bytes=len(memory.encode(new)))
    result["episode_id" if build is episode else "rule_id"] = rid
    tx = dict(id=rid, request_id=key, fingerprint=fingerprint, files=rows, result=result)
    try:
        atomic_create(internal(ctx, "pending.json"), canonical_json(seal(tx)).encode())
        recover(ctx)
    except OSError as exc:
        raise OpError("outcome_unknown", "сбой записи памяти диалога: " + str(exc), rid) from exc
    res.data.update(result)
    res.done("запись памяти диалога")
