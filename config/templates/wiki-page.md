# Шаблон страницы wiki

Файл задаёт метаданные страницы wiki. Виды, статусы, правило допуска поля и порядок частей тела — .claude/skills/ingest/references/wiki-format.md.

```
---
status: draft | approved | superseded            # approved только у вида «определение»
aliases: [ ... ]            # необязательное: синонимы и близкие слова
sources: [ ... ]            # пути к источникам и записям решений
superseded_by: <страница>   # только при status: superseded
---
# Название страницы
```
