# Инструменты базы

[Установка, подключения и тесты](../README.md)

| Сервер | Назначение |
|---|---|
| [project](mcp_project/README.md) | Источники, wiki, утверждение, задачи и их статусы (`task_list`, `task_set_status`), расчёты и результаты |
| [checker](mcp_checker/README.md) | Проверки, замечания, консультации и учёт попыток |
| [web_search](mcp_web_search/README.md) | Веб-записи и страницы источников |
| [ingest_audit](mcp_ingest_audit/README.md) | Сверка источников с wiki |
| [wiki_ro](mcp_wiki_ro/wiki_ro_server.py) | Четыре операции чтения для проверки или постоянного подключения |

Общие реализации операций находятся в wikicore. Из папки агента запусти полный комплект командой `py -3.13 -B launch.py machine.json tests --samples`.

На Mac из папки агента выполни `.venv/bin/python -B launch.py machine.json tests --samples`. На Mac с Intel чтение PDF недоступно. Для проверок на Mac пока выбери внешний API.

## Личная настройка

Запускай серверы через launch.py. Обязательные поля и команды приведены в [инструкции](../README.md). setup создаёт локальный .mcp.json из config/connections.json. Перед повторной настройкой перенеси собственные изменения этого файла в настройки подключения.

Для подключения внешнего сервера задай AGENT_EXTENSION_ROOT в machine.json. В корне этой папки создай agent-extension.json, например

```json
{"name":"orders","command":"py","args":["-3.13","-B","server.py"],"skills":["orders"],"allow":["get_order"],"ask":["save_order"]}
```

На Mac в `command` укажи полный путь к интерпретатору расширения, а в `args` оставь `["-B","server.py"]`. Если setup сообщает, что команда не найдена, проверь путь в `agent-extension.json`.

Последний аргумент задаёт файл сервера относительно внешней папки. Навык лежит в .claude/skills/orders/SKILL.md этой папки. В allow перечисли операции чтения, в ask все операции записи. Подключай только доверенные папки. Для отключения удали поле и повтори setup.

AGENT_CHECKS выбирает codex, api или off. В режиме api задавай AGENT_CHECK_MODEL либо используй services.checker.api_model. Секреты поступают из окружения. При off доступны скриптовые проверки. Для запуска тестов с реальной проверкой синтаксиса укажи пути ко всем трём программам для схем.
