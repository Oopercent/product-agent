# Форматы файлов базы

Здесь описано, как устроены файлы базы знаний, чтобы их могла прочитать любая программа. Назначение папок объясняет `README.md` в корне базы.

## Общие правила

- Все тексты — в UTF-8. Страницы, карточки и решения — Markdown, служебные данные — JSON или JSONL (одна запись JSON на строку).
- Пути в файлах записаны от корня базы через `/`, например `raw/Отчёты/спрос.md`.
- Поля с `sha256` в имени — SHA-256 в виде 64 строчных шестнадцатеричных символов. Если не сказано иное, сумма считается от байтов файла.
- **Сумма записи** стоит в поле `sha256` самой записи. Чтобы её проверить, убери это поле, запиши остальное в JSON с ключами по алфавиту, без пробелов между элементами и без замены кириллицы на `\u…`, затем посчитай SHA-256 от байтов UTF-8.
- **Цепочка записей** есть в `log.md` и журналах проверок. `seq` — номер записи с единицы, `prev` — `sha256` предыдущей записи, у первой `null`. Если запись изменить или удалить, цепочка не сойдётся, и программа остановит запись.
- Время записано по ISO 8601 с часовым поясом.
- Прежние версии форматов читаются, но не переписываются. В старых файлах служебные пометки начинаются с другого имени: оба перечислены в `NAMES` файла [legacy.py](../tools/wikicore/base/legacy.py).

Вид записи и её поля могут дополняться. Если программа встретила незнакомое поле, его нужно пропустить.

## Страница wiki

Путь: `wiki/<ВИД>-<NNNN>-<слаг>.md`. Вид — DEF, CON, ENT, SUM, CMP или SYN. Номер из четырёх цифр общий для всех видов и не повторяется. Слаг — строчная латиница и цифры через дефис. Обзор базы, если он есть, лежит в `wiki/overview.md`.

```markdown
---
status: draft
aliases: [Повторный заказ]
sources: [raw/Отчёты/спрос.md]
---
# Повторная покупка

Вторая и следующие покупки клиента ([[SUM-0001-spros]], раздел 2, «вторая и последующие покупки»).
```

Между строками `---` — метаданные в YAML:

| Поле | Тип | Смысл |
|---|---|---|
| `status` | строка | `draft` — рабочая, `approved` — утверждена (только DEF), `superseded` — заменена |
| `sources` | список строк | пути документов и записей решений, на которых держится страница |
| `aliases` | список строк | другие названия, необязательно |
| `superseded_by` | строка | имя новой страницы, только при `superseded` |

Название страницы — заголовок первого уровня. Ссылка — `[[имя-страницы]]` или `[[имя-страницы#Раздел]]`, имя без `.md`.

Цитата — `([[SUM-NNNN-слаг]], место, «дословная выдержка»)`. SUM — страница с кратким содержанием источника. Ссылка на веб-источник — `<номер записи>#<номер источника>`.

Менять вручную можно страницу `draft`, последствия описаны в `README.md` базы.

## Каталог: index.md и graph.json

Программа собирает оба файла из страниц. Вручную их не меняют: при следующей сборке правка пропадёт.

`wiki/index.md` — список страниц по видам: ссылка, название, статус, синонимы. В начале записана сумма `graph.json`.

`wiki/graph.json` — те же страницы и связи для программ:

| Поле | Смысл |
|---|---|
| `schema_version` | версия формата, сейчас 2 |
| `pages` | страницы: `name`, `number`, `title`, `aliases`, `status`, `sources`, `superseded_by`, `sha256` |
| `headings` | заголовки: `page`, `position` (номер строки), `level`, `text`, `parent` (строка старшего заголовка) |
| `edges` | связи: `type`, `from`, `to`, `location`, у `historical` ещё `former_page` |
| `model` | модель систем C4: `nodes` — системы, контейнеры и роли, `edges` — связи между ними, `views` — файлы схем в `wiki/c4` |

Виды связей: `links` — ссылка на странице, `contains` — вложенность заголовков, `cites` — источник страницы, `superseded_by` — замена, `historical` — ссылка утверждённой страницы на удалённую.

## SOURCES.md

Путь: `wiki/SOURCES.md`. Таблица обработанных документов: путь, SHA-256 обработанной версии и номер обработки вида `ING-ГГГГММДД-NNN`. Если сумма файла в `raw/` отличается от записанной, документ изменился после обработки. Вручную файл не меняют.

## log.md

Путь: `wiki/log.md`. Журнал изменений wiki. Заголовки читает человек, записи для программ лежат в комментариях, по одной на строку:

```markdown
## [2026-05-14] ingest ING-20260514-001

<!-- product-agent-record {"at":"…","ingest_id":"ING-20260514-001", … ,"prev":null,"seq":1,"sha256":"…","type":"ingest_begin"} -->
```

Общие поля: `type` — вид записи, `at` — время, `seq`, `prev`, `sha256` — цепочка. Вручную журнал не меняют.

| Вид | Когда появляется | Поля |
|---|---|---|
| `ingest_begin` | началась обработка документов | `ingest_id`; `sources` — документы с путём, суммой и форматом; `request_source_links`, `source_links` — связь с прежними путями; `source_links_owner_statement` — слова владельца о переносе; `continues` — отменённая обработка, которую продолжают; `related_pages` — страницы, связанные с прежней версией; `cited_sums` — страницы SUM, на которые они ссылаются; `task_id`; `primary_path` — главный документ |
| `write_intent` | программа собирается записать страницу | `page`; `before`, `target` — суммы до и после; причина: `ingest_id`, `review_correction` (`basis`, `change_sha256`), `approval` (`op`, `decision_id`), `source_remove` или `relink` (`old_path`, `new_path`); `model_baseline` — модель систем до обработки |
| `write_result` | запись страницы закончилась | `intent_seq` — номер намерения; `status` — `written`, `not_written`, `recovered` или `diverged`; `sha256_after`; `observed_sha256` — что нашлось на диске; `reconciled` — исход установлен позже |
| `page_reviewed` | страницу просмотрели и оставили без изменений | `ingest_id`, `page`, `sha256_after` |
| `ingest_stage` | обработка перешла на новый шаг | `ingest_id`; `stage` — `sources_prepared`, `lint_requested`, `lint_result`, `finished` или `cancelled`; остальное зависит от шага: `sources`, `pages`, `pages_sha256`, `graph_sha256`, `index_sha256`, `staged_catalog`, `verdict`, `review_id`, `from_journal`, `lint_revision`, `catalog_sha256`, `sources_sha256`, `model_changes`, `owner_statement`, `unknown_review_ids` |
| `sources_commit` | документы вносятся в `SOURCES.md` | `ingest_id`, `sources`, `previous_registrations`, `before_sha256`, `target_sha256` |
| `source_relink` | документ перенесли без изменений | `old_path`, `new_path`; сумма документа стоит в `SOURCES.md` |
| `source_remove` | удалены знания из документа | `original`, `path`, `source_sha256`, `removed_sources`, `files`, `deleted` и `updated` — страницы, `max_number` — наибольший выданный номер, `owner_statement` |
| `review_correction` | исправлена ошибка на странице | `page`, `sha256_before`, `sha256_after`, `basis` — основание, `change_sha256` |
| `approval` | определение утверждено или изменено | `op` — `approve` или `amend`, `page`, `decision_id`, `page_before_sha256`, `page_sha256`, `baseline_sha256` |
| `catalog` | каталог пересобран | `reason`, `graph_sha256`, `index_sha256`, `changed` — изменённые файлы, `publication` — номер публикации |

Страница записана, если у её `write_intent` есть `write_result` со статусом `written` или `recovered`. Намерение без итога означает, что работа оборвалась.

## Запись решения

Путь: `workspace/decisions/<номер>.md`. Номер — `DR-ГГММДД-NN`, в общей базе с кодом участника в конце. В старых записях дата полная: `DR-ГГГГ-ММ-ДД-NN`.

Поля метаданных: `id`, `title`, `kind` (`definition`, `formula`, `methodology`, `finding`, `conflict`), `status` (`accepted`, `superseded`, `rejected`), `date`, `decision_maker`, `scope`, `task`, `artifact`, `affected_pages`, `sources`, `supersedes`, `superseded_by`, `review_trigger`.

Разделы: «Контекст», «Решение и обоснование», «Последствия», по желанию «Варианты». Вручную записи не меняют: новое решение заменяет прежнее отдельной записью.

## Копия утверждённой страницы

Путь: `workspace/approved_copies/<имя страницы>.md`. Это точная копия утверждённой страницы. Если байты копии и страницы различаются, страницу меняли в обход утверждения или правка оборвалась. Агент такую страницу не использует. Вручную копии не меняют.

## Карточка задачи

Путь: `workspace/tasks/<номер>/task_card.md`. Номер — `T-ГГММДД-NNN`, в общей базе с кодом участника в конце. В старых задачах дата из восьми цифр.

Это Markdown с разделами второго уровня: цель, метод, критерии готовности и другие. Служебные разделы ведёт программа. В каждом после пометки стоит одна строка JSON:

````markdown
## Статус задачи (product-agent)

<!-- product-agent:server -->
```json
[{"explanation":{"next_step":"Собрать данные"},"recorded_on":"2026-05-14","status":"В работе","status_since":"2026-05-14"}]
```
````

| Раздел | Что в JSON |
|---|---|
| Статус задачи (product-agent) | список, последняя запись действует: `status`, `explanation`, `recorded_on`, `status_since`, `owner_statement` |
| Подтверждения и принятие | список согласий: `kind` (`plan` или `result`), `scope`, `level`, `owner_statement`, `recorded_at`; для плана `plan_sha256` и `plan_hash_schema`, для результата `content_sha256` |
| Состав результата | `files` (`role`, `relative_name`, `sha256`), `content_sha256`, `basis_references` — основания, `recorded_at`; после публикации `placements`, `placement_sha256`, `published_at` |
| Архив задачи (product-agent) | `schema`, `decisions` — номер решения и имя записи в архиве, `journal` — последняя запись журнала, `journal_count` |

`plan_sha256` считается от текста карточки без служебных разделов и без разделов о ходе работы. Точный порядок задаёт `plan_text` в [taskmodel.py](../tools/wikicore/formats/taskmodel.py). `content_sha256` — сумма списка `files`, упорядоченного по `relative_name`. Список записывают в JSON по правилу для суммы записи.

Рядом могут лежать `handoff.md` — передача работы в новый сеанс, с такой же служебной строкой в начале, и рабочие файлы задачи. Карточку и `handoff.md` вручную не меняют: подтверждения относятся к точному тексту.

## Архив задачи

Путь: `workspace/task_archives/<номер задачи>/<сумма>.json`. Имя файла — SHA-256 его байтов, поэтому файлы не меняют. Ссылки на них хранит карточка.

| Запись | Поля |
|---|---|
| решение | `number`, `date`, `formulation`, `owner_quote` — слова владельца, `reason`, `rejected_options`, `history` — прежние формулировки |
| запись журнала задачи | `at`, `text` — прежнее состояние работы, `previous` — имя предыдущей записи или `null` |

## Запись расчёта

Путь: `workspace/tasks/<номер>/calc_records/C-NNN/record.json`. Рядом лежат копии: `script.py`, `inputs/`, `outputs/`, `stdout.txt`, `stderr.txt`. Файлы не меняют.

| Поле | Смысл |
|---|---|
| `calculation_id`, `task_id` | номера расчёта и задачи |
| `started_at`, `finished_at`, `duration_seconds` | время |
| `status`, `exit_code` | исход; успешный — `succeeded` |
| `script` | `original_path`, `sha256` и место копии `stored` |
| `inputs` | входные файлы: `original_path`, `sha256`, `local_name`, `bytes`, `stored` |
| `parameters` | параметры расчёта |
| `output_names_expected`, `outputs`, `missing_outputs` | ожидаемые, полученные и недостающие файлы |
| `streams` | сохранённый вывод программы: `stored`, `bytes`, `truncated` |
| `environment`, `limits` | версия Python, библиотеки, ограничения |
| `plan_sha256` | план, по которому выполнен расчёт |
| `from_record` | прежний расчёт, если этот его повторяет |
| `sha256` | сумма записи |

## Журналы проверок

`workspace/verdicts/journal.jsonl` — проверки wiki. `workspace/verdicts_personal/journal.jsonl` — второе мнение и консультации, на другие компьютеры он не уходит. У каждого журнала своя цепочка. Вручную их не меняют.

Общие поля: `type`, `at`, `seq`, `prev`, `sha256`. Поле `review_id` вида `RV-ГГММДД-NNN` связывает записи одной проверки. `scope` — что проверяли: `wiki`, `ingest`, `second_opinion`, `consult`, в старых записях `verify`. `target_id` — номер обработки, задачи или `all`.

| Вид | Что это | Поля |
|---|---|---|
| `attempt` | попытка или событие | `event` и поля из следующей таблицы |
| `finding` | замечание | `review_id`, `finding_id`, `origin` (`script` или `model`), `location`; у программной проверки `severity`, `category`, `check`, `claim_or_fragment`, `basis`, `reason`, `consequence`; у второго мнения `finding_type`, `summary`, `would_change`, `excerpt_check`, `excerpt_note` |
| `verdict` | итог проверки wiki | `review_id`, `scope`, `target_id`, `versions` — что проверено, `verdict` — `passed`, `passed_with_notes` или `failed`, `coverage`, `limitations`, `unverified_parts`, `findings_count`, `model` |
| `opinion` | итог второго мнения | `review_id`, `scope`, `target_id`, `kind`, `status`, `request`, `question`, `materials`, `model`, `template_version`, `limitations`, `findings_count`, `wiki_reads` |
| `consult` | итог консультации | `review_id`, `scope`, `target_id`, `kind`, `status`, `request`, `question`, `follow_up_of`, `materials`, `model`, `template_version`, `answer`, `answer_sha256`, `claims`, `claims_count`, `open_questions`, `limitations`, `wiki_reads` |
| `mark` | оценка замечания владельцем | `review_id`, `finding_id`, `mark` — `correct` или `false`, `owner_statement` |
| `ingest_budget_link` | версии документа считаются одной обработкой | `scope`, `target_id`, `source_links`, `owner_statement` |

События `attempt`, у каждого есть `scope` и `target_id`:

| Поле `event` | Что произошло | Поля |
|---|---|---|
| `script_run` | проверка программой | `review_id`, `versions`, `result` |
| `model_send` | запрос отправляется модели | `review_id`, `kind`, `question`, `owner_statement`, `materials`, `model`, `template_version`, `package_sha256`, `context_estimate`, `wiki_tools`, `follow_up_of`, `history`; при повторе `retry_of`, `retry_receipt`, `retry_owner_statement` |
| `model_outcome` | исход запроса | `review_id`, `status` — `received`, `not_sent`, `error` или `unknown`, `detail`, `usage`, `diagnostics`, `parse` |
| `wiki_reads` | что модель прочитала в wiki | `review_id`, `attempt_id`, `receipts`, `receipt_problems`, `client_calls`, `pages_read` |
| `extension` | владелец разрешил ещё одну проверку | `owner_statement`, `unknown_outcomes_acknowledged` |

`model_send` без `model_outcome` означает, что исход платного запроса неизвестен.

В старых журналах есть записи проверки `verify` с дополнительными полями `items`, `mode`, `versions` и `context_estimate`. Новых таких записей программа не создаёт.

## Веб-запись

Путь: `<папка>/ГГГГ-ММ-ДД/<номер>.json`. Папка — `workspace/web_search_personal`. Записи, на которые опирается опубликованный результат, программа переносит в `workspace/web_search`. Номер — `ГГГГММДД-ЧЧММСС-` и шесть символов. Файлы не меняют.

| Поле | Смысл |
|---|---|
| `schema_version`, `server_version` | версия формата, сейчас 3, и версия программы |
| `record_id`, `task_id`, `retrieved_at` | номер записи, задача, время |
| `request` | запрос: `query`, `filters`, `model` и другие параметры |
| `response` | полный ответ сервиса |
| `sources` | источники: `n`, `url`, `title`, `date`, `material_type`, `material_type_origin` |
| `citation_link` | как номера в тексте связаны с источниками; при `order_only` связь не подтверждена |
| `truncated`, `finish_reason` | обрезан ли ответ и почему |
| `unlinked_urls`, `rejected_citations` | источники без номера и отклонённые ссылки |
| `notes` | замечания программы |
| `sha256` | сумма записи |

## Загруженная веб-страница

Путь: `<папка>/pages/ГГГГ-ММ-ДД/P-<номер>` с расширениями: `.json` — описание, `.src` — исходные байты, `.txt` — текст, `.md` — разметка, если она есть. Файлы не меняют.

| Поле описания | Смысл |
|---|---|
| `schema`, `server_version` | версия формата, сейчас `page-2`, и версия программы |
| `page_id`, `task_id` | номера страницы и задачи |
| `source_ref`, `source_url` | веб-запись с номером источника и исходный адрес |
| `final_url`, `redirects`, `http_status`, `content_type`, `kind` | итоговый адрес, переходы, ответ сайта и вид файла |
| `fetched_at` | время загрузки |
| `source_path`, `bytes_len`, `bytes_sha256` | исходник, его размер и сумма |
| `text_path`, `text_chars`, `text_sha256` | текст, его длина и сумма |
| `markdown_path`, `markdown_chars`, `markdown_sha256` | то же для разметки или `null` |
| `extractor`, `retrieval` | чем извлечён текст и как загружена страница |
| `pdf_page_starts` | начала страниц PDF в тексте |
| `sha256` | сумма записи |

## Журнал поиска

Путь: `<папка>/_ledger.jsonl`. Одна строка на поиск или загрузку. Записи только добавляются, сумму файла хранит поле `sha256`.

| Поле `status` | Что произошло | Поля |
|---|---|---|
| `ok` | поиск сохранён | `record_id`, `path`, `sha256`, `retrieved_at`, `task_id`, `query` |
| `failed` | поиск не удался | те же поля, номер, путь и сумма равны `null`, и `error` |
| `page_saved` | страница загружена | `page_id`, `path`, `sha256`, `retrieved_at`, `task_id`, `source`, `url` |
| `page_failed` | страница не загрузилась | те же поля, номер, путь и сумма равны `null`, и `reason_code`, `error`, `http_status` |

## Остальные файлы

- `workspace/config/lint.yaml` — правила формы страниц, `workspace/config/team.json` — срок очереди в общей базе. Это настройки, их меняет владелец.
- `workspace/learn/` — правила и эпизоды общения с агентом в Markdown, [описание формата](../.claude/skills/learn/references/format.md).
- `workspace/audit/` — планы, состояние и отчёты аудита, [описание](../tools/mcp_audit/README.md).
- `workspace/conversion/` — промежуточные файлы конвертации PDF и EPUB. Готовый текст лежит в `raw/` рядом с исходником.
- `*.lock` и `workspace/product-agent-locks/` — блокировки на время записи. Знаний в них нет.
