"""Извлечение текста и файлов кода для пакета проверки."""
import os
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.formats.extract import extract, fmt_of
from wikicore.base.fsutil import sha256_bytes

CODE_ROOTS = ("tools", "config", "AGENTS.md", "CLAUDE.md",
              ".claude/skills")
CODE_SUFFIXES = (".py", ".md", ".yaml", ".yml", ".json", ".toml", ".txt")
CODE_MAX_FILE_BYTES = 1_000_000
CODE_MAX_FILES = 400
CODE_SKIP_DIRS = ("__pycache__", ".pytest_cache", ".mypy_cache", ".git", "node_modules")

TEXT_LIMIT = 400_000


def read_text(p: Path) -> tuple[str | None, list[str], bool]:
    if fmt_of(p) is None:
        return None, ["формат не поддерживается для пакета"], False
    ex = extract(p, p.read_bytes(), full_tables=True)
    lim = list(ex.issues) + list(ex.limitations)
    if not ex.complete:
        lim.append("извлечение неполное")
    complete = ex.complete and not ex.limitations
    if ex.format in ("md", "txt", "csv"):
        # Проверки и модель видят один исходный текст, без заголовков сегментов
        # и повторной нумерации. Это сохраняет строки, в том числе после 200-й.
        return ex.search_text(), lim, complete
    return "\n\n".join(f"[{s.location}]\n{s.text}" for s in ex.segments), lim, complete


def _code_roots(root: Path) -> list[Path]:
    return [root / r for r in CODE_ROOTS if (root / r).resolve() == root / r]


def _within(p: Path, roots: list[Path]) -> bool:
    return any(p == r or r in p.parents for r in roots)


def _allowed_file(p: Path) -> bool:
    return p.suffix.lower() in CODE_SUFFIXES


def _skip_dir(name: str) -> bool:
    return name in CODE_SKIP_DIRS or name.startswith(".venv") or (
        name.startswith(".") and name not in (".claude", "skills"))


def resolve_code(root: Path, ref: str, *, text: bool = True) -> dict:
    """Файл или папка кода из белого списка: {sha256, text, limitations, complete, files}.

    Путь проверяется по фактическому расположению (ссылки и точки повторной обработки
    Windows раскрываются resolve): вне белого списка — path_forbidden."""
    from wikicore.base.config import required_path
    root = required_path("AGENT_ROOT", directory=True)
    if not isinstance(ref, str) or not ref.strip():
        raise OpError("invalid_argument", "code: ref — относительный путь", ref)
    if Path(ref.strip()).anchor or ":" in ref:
        raise OpError("path_forbidden", "code: требуется относительный путь", ref)
    rel = ref.strip().replace("\\", "/").strip("/")
    if Path(rel).is_absolute() or rel.startswith("..") or "/../" in f"/{rel}/":
        raise OpError("invalid_argument", "code: ref — относительный путь внутри папки агента", ref)
    roots = _code_roots(root)
    p = (root / rel).resolve()
    if not _within(p, roots):
        raise OpError("path_forbidden", "code: путь вне разрешённого кода базы ("
                      + ", ".join(CODE_ROOTS) + ")", ref)
    if any(_skip_dir(part) for part in Path(rel).parts if part not in (".claude",)):
        raise OpError("path_forbidden", "code: служебная папка (окружение, кэш)", ref)
    base_r = root.resolve()
    if p.is_file():
        if not _allowed_file(p):
            raise OpError("path_forbidden", "code: допустимы файлы "
                          + ", ".join(CODE_SUFFIXES), ref)
        data = p.read_bytes()
        if len(data) > CODE_MAX_FILE_BYTES:
            raise OpError("limit_exceeded", f"code: файл больше {CODE_MAX_FILE_BYTES} байт", ref)
        out = {"sha256": sha256_bytes(data), "text": None, "limitations": [], "complete": True,
               "files": [{"path": rel, "sha256": sha256_bytes(data)}]}
        if text:
            try:
                out["text"] = data.decode("utf-8")
            except UnicodeDecodeError:
                out.update(complete=False, limitations=["файл не в UTF-8"])
        return out
    if not p.is_dir():
        raise OpError("not_found", "code: файл или папка не найдены", ref)
    files, skipped, parts = [], 0, []
    for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
        d = Path(dirpath)
        dirnames[:] = sorted(n for n in dirnames if not _skip_dir(n)
                             and _within((d / n).resolve(), roots))
        for name in sorted(filenames):
            f = d / name
            fr = f.resolve()
            if not _allowed_file(f) or not _within(fr, roots):
                skipped += 1
                continue
            try:
                size = f.stat().st_size
            except OSError:
                skipped += 1
                continue
            if size > CODE_MAX_FILE_BYTES:
                skipped += 1
                continue
            files.append(f)
            if len(files) > CODE_MAX_FILES:
                raise OpError("limit_exceeded", f"code: в папке больше {CODE_MAX_FILES} файлов; "
                              "укажите папку уже", ref)
    if not files:
        raise OpError("not_found", "code: в папке нет допустимых файлов", ref)
    out = {"text": None, "limitations": [], "complete": True, "files": []}
    for f in files:
        data = f.read_bytes()
        frel = f.resolve().relative_to(base_r).as_posix() if _within(
            f.resolve(), [base_r]) else f.name
        sha = sha256_bytes(data)
        out["files"].append({"path": frel, "sha256": sha})
        if text:
            try:
                parts.append(f"=== {frel} ===\n{data.decode('utf-8')}")
            except UnicodeDecodeError:
                out["limitations"].append(f"{frel}: файл не в UTF-8, не включён")
    manifest = "".join(f"{x['path']}\t{x['sha256']}\n" for x in out["files"])
    out["sha256"] = sha256_bytes(manifest.encode("utf-8"))
    if skipped:
        out["limitations"].append(f"пропущено файлов вне белого списка или больше "
                                  f"{CODE_MAX_FILE_BYTES} байт: {skipped}")
    if text:
        out["text"] = "\n\n".join(parts)
    return out
