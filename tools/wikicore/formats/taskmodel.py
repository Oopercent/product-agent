"""Карточка задачи и комплект результата (.claude/skills/plan/references/task-card.md; .claude/skills/execute/SKILL.md, «Результат»).

Карточка — workspace/tasks/<task_id>/task_card.md. Рабочие разделы второго уровня
пишет агент (task_create, task_update). Серверные разделы содержат одну JSON-строку
в fenced-блоке после маркера и меняются только серверными операциями:

  ## Статус задачи (product-agent)   task_create / task_set_status
  ## Состав результата          result_update / result_add_attachment / result_publish
  ## Подтверждения и принятие   task_confirm / result_accept

Хэш плана считается отдельно от рабочего текста: серверные и точно перечисленные
операционные разделы не входят в подтверждаемую содержательную область.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import canonical_json, sha256_bytes

TASK_ID_RE = re.compile(r"^T-(?:\d{8}-\d{3}|\d{6}-\d{3}(?:-[a-z0-9]{4})?)$")
CARD_NAME = "task_card.md"
HANDOFF_NAME = "handoff.md"
CALC_DIR = "calc_records"
from wikicore.base.legacy import ARCHIVES, MARKS
MARK_PATTERN = "(?:" + "|".join(map(re.escape, MARKS)) + ")"
SERVER_MARK = "<!-- product-agent:server -->"
SEC_RESULT = "Состав результата"
SEC_CONFIRM = "Подтверждения и принятие"
SEC_ARCHIVE = "Архив задачи (product-agent)"
SEC_STATUS = "Статус задачи (product-agent)"
SERVER_SECTIONS = (SEC_RESULT, SEC_CONFIRM, SEC_ARCHIVE, SEC_STATUS)
PLAN_HASH_SCHEMA = 2
PLAN_EXCLUDED_SECTIONS = frozenset((*SERVER_SECTIONS,
    "Оставшаяся работа", "Оставшаяся работа, блокеры и следующий шаг",
    "Прогресс", "Выполнено", "Блокеры", "Следующий шаг"))
LEVEL_SECTION = "Уровень"


def check_task_id(task_id) -> str:
    if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
        raise OpError("invalid_argument", "task_id: ожидалось T-ГГММДД-NNN[-код] или прежний номер", task_id)
    return task_id


def task_dir(root: Path, task_id: str) -> Path:
    return Path(root) / "workspace" / "tasks" / check_task_id(task_id)


def split_sections(text: str) -> tuple[str, list[tuple[str, str]]]:
    """(преамбула, [(заголовок второго уровня, тело с заголовком)]) вне fenced-блоков."""
    lines = text.split("\n")
    pre, secs, cur, fence = [], [], None, False
    for ln in lines:
        if ln.lstrip().startswith(("```", "~~~")):
            fence = not fence
        if not fence and ln.startswith("## "):
            cur = [ln[3:].strip(), [ln]]
            secs.append(cur)
            continue
        (cur[1] if cur else pre).append(ln)
    return "\n".join(pre), [(SEC_ARCHIVE if h in ARCHIVES else h, "\n".join(b)) for h, b in secs]


def server_value(body: str):
    m = re.search(MARK_PATTERN + r"\s*\r?\n```json\r?\n(.*?)\r?\n```", body, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        raise OpError("operation_incomplete", "серверный раздел карточки не разбирается") from None


def render_server_section(heading: str, value) -> str:
    return f"## {heading}\n\n{SERVER_MARK}\n```json\n{canonical_json(value)}\n```\n"


class Card:
    def __init__(self, text: str):
        self.text = text
        self.preamble, self.sections = split_sections(text)
        self.sha256 = sha256_bytes(text.encode("utf-8"))

    def section(self, heading: str) -> str | None:
        for h, b in self.sections:
            if h == heading:
                return b
        return None

    def server(self, heading: str, default=None):
        b = self.section(heading)
        if b is None:
            return default
        v = server_value(b)
        return default if v is None else v

    @property
    def result(self) -> dict:
        return self.server(SEC_RESULT, {}) or {}

    @property
    def confirmations(self) -> list:
        return self.server(SEC_CONFIRM, []) or []

    def working_text(self) -> str:
        parts = [self.preamble.rstrip("\n")]
        for h, b in self.sections:
            if h not in SERVER_SECTIONS:
                parts.append(b.rstrip("\n"))
        return "\n\n".join(p for p in parts if p).strip("\n") + "\n"

    def plan_text(self) -> str:
        parts = [self.preamble.rstrip("\n")]
        for h, b in self.sections:
            if h not in PLAN_EXCLUDED_SECTIONS:
                parts.append(b.rstrip("\n"))
        return "\n\n".join(p for p in parts if p).strip("\n") + "\n"

    @property
    def plan_sha256(self) -> str:
        return sha256_bytes(self.plan_text().encode("utf-8"))

    def plan_confirmed(self, confirmation: dict) -> bool:
        stmt = confirmation.get("owner_statement")
        return (confirmation.get("kind") == "plan"
                and type(confirmation.get("plan_hash_schema")) is int
                and confirmation["plan_hash_schema"] == PLAN_HASH_SCHEMA
                and confirmation.get("plan_sha256") == self.plan_sha256
                and isinstance(stmt, str) and bool(stmt.strip()))

    @property
    def level(self) -> str | None:
        sections = [b for h, b in self.sections if h == LEVEL_SECTION]
        if len(sections) > 1:
            return None
        if not sections:
            levels = re.findall(r"(?m)^Уровень:[ \t]*(L[0-2])[ \t]*$", self.working_text())
            return levels[0] if len(levels) == 1 else None
        value = sections[0].partition("\n")[2].strip()
        return value if value in ("L0", "L1", "L2") else None

    def require_level(self) -> str:
        level = self.level
        if level is None:
            raise OpError("invalid_argument", "ошибка карточки: нужен один корректный уровень "
                          "L0, L1 или L2; уровень по умолчанию не устанавливается")
        return level

    def with_server(self, heading: str, value) -> str:
        """Текст карточки с заменённым (или добавленным в конец) серверным разделом."""
        new_sec = render_server_section(heading, value)
        out = [self.preamble.rstrip("\n") + "\n"]
        found = False
        for h, b in self.sections:
            if h == heading:
                if MARKS[1] in b:
                    new_sec = new_sec.replace(SERVER_MARK, MARKS[1], 1)
                if b.startswith("## " + ARCHIVES[1]):
                    new_sec = new_sec.replace(SEC_ARCHIVE, ARCHIVES[1], 1)
                out.append("\n" + new_sec)
                found = True
            else:
                out.append("\n" + b.rstrip("\n") + "\n")
        if not found:
            out.append("\n" + new_sec)
        return "".join(out).lstrip("\n")


def load_card(root: Path, task_id: str) -> Card:
    p = task_dir(root, task_id) / CARD_NAME
    if not p.is_file():
        raise OpError("not_found", "карточка задачи не найдена", task_id)
    try:
        return Card(p.read_bytes().decode("utf-8"))
    except UnicodeDecodeError:
        raise OpError("operation_incomplete", "карточка не в UTF-8", task_id) from None


def content_sha256(files: list[dict]) -> str:
    lst = sorted([{"role": f["role"], "relative_name": f["relative_name"],
                   "sha256": f["sha256"]} for f in files],
                 key=lambda x: (x["relative_name"], x["role"]))
    return sha256_bytes(canonical_json(lst).encode("utf-8"))


def placement_sha256(items: list[dict]) -> str:
    lst = sorted([{"role": f["role"], "path": f["path"], "sha256": f["sha256"]}
                  for f in items], key=lambda x: (x["path"], x["role"]))
    return sha256_bytes(canonical_json(lst).encode("utf-8"))


def current_result(root: Path, task_id: str, card: Card | None = None) -> dict:
    """Зафиксированный комплект и фактические хэши файлов.

    Возвращает {files[{role, relative_name, sha256, actual_sha256}], content_sha256,
    actual_content_sha256, basis_references}.
    """
    card = card or load_card(root, task_id)
    r = card.result
    files = r.get("files") or []
    if not files:
        raise OpError("not_found", "комплект результата не зафиксирован (result_update)", task_id)
    d = task_dir(root, task_id)
    out = []
    for f in files:
        p = d / f["relative_name"]
        act = sha256_bytes(p.read_bytes()) if p.is_file() else None
        out.append({**f, "actual_sha256": act})
    actual = [dict(f, sha256=f["actual_sha256"]) for f in out if f["actual_sha256"]]
    return {"files": out, "content_sha256": r.get("content_sha256"),
            "actual_content_sha256": content_sha256(actual) if len(actual) == len(out) else None,
            "basis_references": r.get("basis_references") or [],
            "placements": r.get("placements") or []}
