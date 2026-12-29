"""Канонизация и проверка путей внутри корня хранилища.

Принимаются только относительные пути с прямыми или обратными разделителями.
Отклоняются: абсолютные пути, диски, UNC и \\\\?\\, компоненты '.'/'..',
альтернативные потоки (':'), зарезервированные имена Windows, завершающие
точки/пробелы, управляющие символы, символические ссылки и junction на любом
уровне от корня до цели.
"""
from __future__ import annotations

import os
import re
import stat
import sys
import unicodedata
from pathlib import Path, PurePosixPath

from .errors import OpError

_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
             *(f"COM{i}" for i in range(0, 10)), *(f"LPT{i}" for i in range(0, 10)),
             "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³"}
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
MAX_REL_LEN = 400


def mac_metadata(name):
    return name == ".DS_Store" or name.startswith("._")


def filename_key(name):
    # Compare directory entries with Git names without changing stored records.
    return unicodedata.normalize("NFC", name) if sys.platform == "darwin" else name


def _is_link_or_junction(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT (junction, symlink, прочее)
        return True
    if hasattr(os.path, "isjunction") and os.path.isjunction(p):
        return True
    return False


def split_rel(rel: str) -> list[str]:
    """Разобрать относительный путь в компоненты с проверками формы."""
    if not isinstance(rel, str) or not rel.strip():
        raise OpError("invalid_argument", "пустой путь")
    if len(rel) > MAX_REL_LEN:
        raise OpError("invalid_argument", "слишком длинный путь")
    if rel.startswith(("\\\\", "//")) or rel.startswith(("\\", "/")):
        raise OpError("path_forbidden", "абсолютный или сетевой путь запрещён", rel)
    if re.match(r"^[A-Za-z]:", rel):
        raise OpError("path_forbidden", "путь с диском запрещён", rel)
    parts = re.split(r"[\\/]", rel)
    out = []
    for part in parts:
        if part == "":
            raise OpError("path_forbidden", "пустой компонент пути", rel)
        if part in (".", ".."):
            raise OpError("path_forbidden", "компоненты '.' и '..' запрещены", rel)
        if _BAD_CHARS.search(part):
            raise OpError("path_forbidden", "недопустимый символ в пути (в т.ч. ':' потоков)", rel)
        if part[-1] in " .":
            raise OpError("path_forbidden", "компонент оканчивается точкой или пробелом", rel)
        base = part.split(".")[0].upper().rstrip()
        if base in _RESERVED:
            raise OpError("path_forbidden", "зарезервированное имя Windows", rel)
        out.append(part)
    return out


class Vault:
    """Корень хранилища и разрешённые области."""

    def __init__(self, root: str | Path):
        r = Path(root)
        if not r.is_absolute():
            raise OpError("invalid_argument", "storage.root должен быть абсолютным")
        if not r.exists() or not r.is_dir():
            raise OpError("not_found", "корень хранилища не найден", str(r))
        self.root = Path(os.path.realpath(r))

    # области
    @property
    def raw(self) -> Path: return self.root / "raw"
    @property
    def wiki(self) -> Path: return self.root / "wiki"
    @property
    def workspace(self) -> Path: return self.root / "workspace"
    @property
    def tasks(self) -> Path: return self.workspace / "tasks"
    @property
    def decisions(self) -> Path: return self.workspace / "decisions"
    @property
    def approved_copies(self) -> Path: return self.workspace / "approved_copies"
    @property
    def verdicts(self) -> Path: return self.workspace / "verdicts"
    @property
    def web_search(self) -> Path: return self.workspace / "web_search"
    @property
    def incoming(self) -> Path: return self.workspace / "incoming"
    @property
    def config(self) -> Path: return self.workspace / "config"

    def resolve_in(self, area: Path, rel: str, *, must_exist: bool = False) -> Path:
        """Путь внутри области area; проверка ссылок на каждом существующем уровне."""
        parts = split_rel(rel)
        area_abs = Path(os.path.realpath(area)) if area.exists() else area
        if area.exists() and os.path.normcase(str(area_abs)) != os.path.normcase(str(area)):
            raise OpError("path_forbidden", "область хранилища является ссылкой", str(area.name))
        # корень и путь до области тоже не должны быть ссылками
        cur = self.root
        for comp in area.relative_to(self.root).parts:
            cur = cur / comp
            if _is_link_or_junction(cur):
                raise OpError("path_forbidden", "область хранилища является ссылкой", comp)
        cur = area
        for comp in parts:
            cur = cur / comp
            if _is_link_or_junction(cur):
                raise OpError("path_forbidden", "символическая ссылка или junction в пути", rel)
        if cur.exists():
            real = Path(os.path.realpath(cur))
            try:
                real.relative_to(Path(os.path.realpath(area)))
            except ValueError:
                raise OpError("path_forbidden", "путь выходит за пределы области", rel)
        if must_exist and not cur.exists():
            raise OpError("not_found", "файл не найден", rel)
        return cur

    def rel(self, p: Path) -> str:
        """Путь относительно корня, с прямыми разделителями."""
        return filename_key(Path(p).relative_to(self.root).as_posix())

    def resolve_vault_rel(self, rel: str, allowed: list[Path], *, must_exist=False) -> Path:
        """Путь относительно корня, который должен попасть в одну из областей."""
        parts = split_rel(rel)
        for area in allowed:
            arel = area.relative_to(self.root).parts
            if tuple(parts[:len(arel)]) == tuple(arel) or \
               tuple(p.lower() for p in parts[:len(arel)]) == tuple(a.lower() for a in arel):
                inner = "/".join(parts[len(arel):])
                if not inner:
                    raise OpError("path_forbidden", "путь указывает на область, а не на файл", rel)
                return self.resolve_in(area, inner, must_exist=must_exist)
        raise OpError("path_forbidden", "путь вне разрешённой области",
                      {"path": rel, "allowed": [self.rel(a) for a in allowed]})
