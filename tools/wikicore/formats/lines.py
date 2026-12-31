"""Модель строк и точная правка.

Строка — участок до LF включительно; последняя строка может быть без LF.
Пустой файл — 0 строк; финальный LF не создаёт дополнительной строки.
CRLF сохраняется в существующих строках как есть; новые тексты должны быть LF.
Диапазоны [start, end), нумерация с 1; вставка в конец — [N+1, N+1).
"""
from __future__ import annotations

from wikicore.base.errors import OpError

MAX_REPLACEMENTS = 100
MAX_NEW_TEXT_BYTES = 1024 * 1024


def split_lines(text: str) -> list[str]:
    if text == "":
        return []
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    if parts[-1] != "":
        lines.append(parts[-1])
    return lines


def decode_utf8(data: bytes, what: str = "файл") -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise OpError("unsupported_format", f"{what}: не UTF-8")
    if text.startswith("﻿"):
        raise OpError("unsupported_format", f"{what}: UTF-8 с BOM не поддерживается")
    return text


def check_new_text(text: str, where: str) -> None:
    if not isinstance(text, str):
        raise OpError("invalid_argument", f"{where}: ожидалась строка")
    if "\r" in text:
        raise OpError("invalid_argument", f"{where}: новые тексты должны использовать LF без CR")
    if "\x00" in text:
        raise OpError("invalid_argument", f"{where}: нулевой символ недопустим")


def numbered(lines: list[str], start: int = 1) -> str:
    out = []
    for i, ln in enumerate(lines, start):
        out.append(f"{i}\t{ln.rstrip(chr(10)).rstrip(chr(13))}")
    return "\n".join(out)


def apply_replacements(text: str, replacements: list) -> tuple[str, int]:
    """Применить набор замен к одной исходной версии; всё или ничего."""
    if not isinstance(replacements, list) or not replacements:
        raise OpError("invalid_argument", "replacements: ожидался непустой список")
    if len(replacements) > MAX_REPLACEMENTS:
        raise OpError("limit_exceeded", f"не более {MAX_REPLACEMENTS} замен за вызов")
    lines = split_lines(text)
    n = len(lines)
    ops = []
    total = 0
    for i, r in enumerate(replacements):
        where = f"replacements[{i}]"
        if not isinstance(r, dict) or set(r) != {"start_line", "end_line", "new_text"}:
            raise OpError("invalid_argument", f"{where}: ровно поля start_line, end_line, new_text")
        s, e, t = r["start_line"], r["end_line"], r["new_text"]
        if not all(isinstance(x, int) and not isinstance(x, bool) for x in (s, e)):
            raise OpError("invalid_argument", f"{where}: границы должны быть целыми")
        check_new_text(t, where)
        total += len(t.encode("utf-8"))
        if s < 1 or e < s or e > n + 1:
            raise OpError("invalid_argument",
                          f"{where}: диапазон [{s},{e}) вне файла из {n} строк")
        if s == e and t == "":
            raise OpError("invalid_argument", f"{where}: пустая вставка не меняет файл")
        ops.append((s, e, t, i))
    if total > MAX_NEW_TEXT_BYTES:
        raise OpError("limit_exceeded", "суммарный новый текст больше 1 МиБ")
    ops.sort(key=lambda o: (o[0], o[1]))
    for a, b in zip(ops, ops[1:]):
        (s1, e1, _, i1), (s2, e2, _, i2) = a, b
        if s1 == e1 and s2 == e2 and s1 == s2:
            raise OpError("invalid_argument",
                          f"replacements[{i1}] и [{i2}]: несколько вставок в одну позицию")
        if s1 == e1 and s1 == s2:
            raise OpError("invalid_argument",
                          f"replacements[{i1}] и [{i2}]: вставка на границе замены")
        if s2 == e2 and s2 == e1 and s1 < e1:
            raise OpError("invalid_argument",
                          f"replacements[{i1}] и [{i2}]: вставка на границе замены")
        if s2 < e1:
            raise OpError("invalid_argument",
                          f"replacements[{i1}] и [{i2}]: диапазоны пересекаются")
    new_lines = list(lines)
    for s, e, t, _ in sorted(ops, key=lambda o: (o[0], o[1]), reverse=True):
        piece = t
        # вставляемый текст становится целыми строками: если за ним следуют строки
        # файла, а текст не оканчивается LF, LF добавляется (иначе склейка строк).
        if piece and not piece.endswith("\n") and e <= n:
            piece += "\n"
        new_lines[s - 1:e - 1] = [piece] if piece else []
    # прежняя последняя строка без LF, за которой теперь следует текст, получает LF
    fixed = []
    for idx, chunk in enumerate(new_lines):
        if idx < len(new_lines) - 1 and chunk and not chunk.endswith("\n"):
            chunk += "\n"
        fixed.append(chunk)
    return "".join(fixed), len(ops)
