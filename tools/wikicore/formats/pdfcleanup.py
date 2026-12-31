"""Консервативная очистка Markdown PDF: колонтитулы и продолжения абзацев."""
from __future__ import annotations

import re
from collections import Counter


def normalized_line(line):
    return re.sub(r"\s+", " ", line.strip())


def repeating_margins(document, min_fraction=0.5, min_pages=3):
    """Только повторяющиеся короткие строки в верхних/нижних 8% страницы."""
    if not 0 < min_fraction <= 1 or not isinstance(min_pages, int) or min_pages < 3:
        raise ValueError("порог повторяемости: доля (0, 1], минимум не менее 3 страниц")
    counts = Counter()
    for page in document:
        lines = set()
        for block in page.get_text("dict")["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                y0, y1 = line["bbox"][1], line["bbox"][3]
                if y1 <= page.rect.height * 0.08 or y0 >= page.rect.height * 0.92:
                    text = normalized_line("".join(s["text"] for s in line["spans"]))
                    if text and len(text) <= 120 and not text.isdigit():
                        lines.add(text)
        counts.update(lines)
    threshold = max(min_pages, int(len(document) * min_fraction + 0.999))
    return {line for line, count in counts.items() if count >= threshold}


def page_numbers(page):
    numbers = set()
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            y0, y1 = line["bbox"][1], line["bbox"][3]
            if y1 <= page.rect.height * 0.08 or y0 >= page.rect.height * 0.92:
                value = normalized_line("".join(s["text"] for s in line["spans"]))
                if re.fullmatch(r"\d{1,5}", value):
                    numbers.add(value)
    return numbers


def prose(line):
    return (len(line) >= 35 and not line.startswith(("#", "|", ">", "- ", "* ", "!", "<"))
            and not re.match(r"\d+[.)] ", line))


def protected_paragraph(paragraph):
    lines = paragraph.splitlines()
    for line in lines:
        stripped = line.lstrip()
        if not stripped:
            continue
        if (stripped.startswith(("#", "|", ">", "!", "<", "```", "~~~"))
                or re.match(r"(?:[-+*•] |\d+[.)] |[-*_]{3,}$)", stripped)
                or line.startswith(("    ", "\t"))
                or re.match(r"(?i)(?:figure|fig\.|table|source|note|рис(?:унок|\.)?|"
                            r"таблица|источник|примечание|caption)\b", stripped)
                or re.fullmatch(r"(?:\*\*|__|\*|_).+(?:\*\*|__|\*|_)", stripped)):
            return True
    return False


def clean_markdown(text, repeated, numbers=None, *, enabled=True, page=None,
                   protected_texts=(), section_boundaries=()):
    if not enabled:
        return text, {"enabled": False, "removed_lines": [], "paragraph_joins": []}
    # Меняющиеся номера страниц не удовлетворяют повторяемости; numbers оставлен
    # совместимым аргументом, но не используется для удаления.
    protected = {normalized_line(t) for t in (*protected_texts, *section_boundaries)}
    lines = text.splitlines()
    filtered = []
    removed = []
    in_code = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_code = not in_code
        value = normalized_line(line)
        if (not in_code and value in repeated and value not in protected
                and not protected_paragraph(line)):
            removed.append(value)
        else:
            filtered.append(line)
    result = "\n".join(filtered)
    joins = []
    # Только два прозаических абзаца: первый явно незавершён, второй начинается
    # со строчной буквы. Таблицы/заголовки/списки и законченные предложения не трогаем.
    paragraphs = re.split(r"\n\s*\n", result)
    output = []
    for paragraph in paragraphs:
        if output and paragraph:
            previous = output[-1]
            last = previous.splitlines()[-1].rstrip() if previous else ""
            first = paragraph.splitlines()[0].lstrip()
            structural = (protected_paragraph(previous) or protected_paragraph(paragraph)
                          or any(value and value in normalized_line(previous + "\n" + paragraph)
                                 for value in protected))
            if (not structural and prose(last) and prose(first) and first[0].islower()
                    and re.search(r"[A-Za-zА-Яа-яЁё]$", last)):
                after = previous.rstrip() + " " + paragraph.lstrip()
                joins.append({"page": page, "before": [previous, paragraph], "after": after})
                output[-1] = after
                continue
        output.append(paragraph)
    return "\n\n".join(output).strip() + "\n", {"removed_lines": removed, "paragraph_joins": joins}
