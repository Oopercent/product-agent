"""Versioned windows on LF-delimited text. Lines are 1-based, character offsets 0-based."""
from wikicore.base.errors import OpError
from .project_base import READ_LIMIT_CHARS, make_cursor, read_cursor, version_of


def check_budget(max_chars):
    if type(max_chars) is not int or not 1 <= max_chars <= READ_LIMIT_CHARS:
        raise OpError("invalid_argument", f"max_chars: целое от 1 до {READ_LIMIT_CHARS}")


def read_version(operation, identity, sha, requested_range, budget):
    return version_of([operation, identity, sha, requested_range, budget])


def window(lines, first, stop, budget, version, cursor=None):
    """Read from [first, stop); each line includes its original selected terminator."""
    check_budget(budget)
    pos = read_cursor(cursor, version)
    line, offset = pos.get("line", first), pos.get("char", 0)
    if pos and (set(pos) != {"v", "line", "char"} or type(line) is not int
                or type(offset) is not int or not first <= line < stop
                or not 0 <= offset < max(1, len(lines[line - 1]))):
        raise OpError("invalid_argument", "позиция курсора вне диапазона")
    start, start_char = line, offset
    parts = []
    left = budget
    last, end_char = start - 1, 0
    while line < stop and (left or not lines[line - 1]):
        source = lines[line - 1]
        part = source[offset:offset + left]
        parts.append(part)
        if part:
            last, end_char = line, offset + len(part)
        left -= len(part)
        if part and end_char < len(source):
            offset = end_char
            break
        line, offset = line + 1, 0
    nxt = make_cursor(version, line=line, char=offset) if line < stop else None
    return {"text": "".join(parts), "span": {"start_line": start, "start_char": start_char,
            "last_line": last, "end_char": end_char}, "truncated": nxt is not None,
            "continuation": nxt}
