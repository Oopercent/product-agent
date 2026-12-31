"""Общий ответ поставщика и оценка объёма текста."""
from dataclasses import dataclass, field


@dataclass
class ModelReply:
    status: str
    text: str | None = None
    detail: str | None = None
    usage: dict = field(default_factory=dict)
    http_status: int | None = None
    diagnostics: dict = field(default_factory=dict)
    # Для обоих поставщиков с wiki_ro: квитанции выдачи (с текстом фрагментов) для
    # сверки цитат в пределах попытки; в журнал текст фрагментов не переносится.
    tool_receipts: dict | None = None


def estimate_tokens(text: str) -> int:
    """Приближение по символам, не токенизатор модели и не верхняя граница."""
    return len(text) // 2 + 1
