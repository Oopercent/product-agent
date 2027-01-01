"""Задачи, расчёты, результаты и передача работы."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import json
from pathlib import Path
from typing import Literal

from fastmcp.tools import ToolResult
from mcp.types import TextContent

from wikicore.areas.tasks import (
    calculations, handoff, publishing, results, taskcard, taskfiles, taskstate,
)
from wikicore.base.errors import run_op
from wikicore.entry.operations import EXTERNAL, READ, WRITE, Sync
from wikicore.areas.wiki.project_base import Ctx


def register(tool: Callable, ctx: Ctx) -> None:
    @tool("task_list", "Список задач, по умолчанию открытых. Один из фильтров: statuses "
          "(список названий: В работе, Ожидание, Отложена, Готова к передаче, "
          "Завершена, Отменена), all_statuses "
          "(включая без статуса), without_status (только без статуса). title — все слова "
          "в названии без учёта регистра, due_only — наступила дата возврата. counts и "
          "without_status_count по всей базе, unreadable отдельно. Для продолжения передайте "
          "offset=next_offset с теми же фильтрами.", READ)
    def task_list_tool(statuses: list[str] | None = None, all_statuses: bool = False,
                       without_status: bool = False, title: str | None = None,
                       due_only: bool = False, offset: int = 0) -> dict:
        return run_op(taskcard.task_list, ctx, statuses, all_statuses, without_status,
                      title, due_only, offset)

    @tool("task_set_status", "Сменить статус или заменить пояснение по card_sha256. "
          "explanation — объект, поля по одной строке до 500 знаков. В работе: next_step. "
          "Ожидание: waiting_for (кого), waiting_on (чего). Отложена: return_date (ГГГГ-ММ-ДД) "
          "и/или return_event. Готова к передаче: deliverable, отдельно spec и events "
          "{path,sha256}, pages [{page,sha256}]. Отменённые ingest не мешают "
          "передаче. Завершена: outcome. Отменена: reason. owner_statement — "
          "дословные слова владельца, обязательны для отсрочки и её изменения, отмены, "
          "выхода из закрытого статуса, завершения без уровня или L2 без принятого текущего "
          "комплекта. Остальные правки пояснения свободны. Запись не является независимым "
          "доказательством согласия. При unknown сначала прочитайте task_status.",
          replace(WRITE, sync=Sync.BEFORE_TRANSFER))
    def task_set_status_tool(task_id: str, expected_card_sha256: str, status: str,
                             explanation: dict[str, str], owner_statement: str | None = None,
                             spec: dict[str, str] | None = None,
                             events: dict[str, str] | None = None,
                             pages: list[dict[str, str]] | None = None) -> dict:
        return run_op(taskcard.task_set_status, ctx, task_id, expected_card_sha256, status,
                      explanation, owner_statement, spec, events, pages)

    @tool("task_create", "Обязательный next_step — одна строка до 500 знаков для начального "
          "статуса «В работе». Новые карточки создаются по схеме 2. Ответ содержит card_schema=2. "
          "Раздел «Существенные принятые решения» в card не передавайте. Записывайте решения "
          "через task_decision_add. Сервер выдаёт task_id T-ГГММДД-NNN[-код] и пишет "
          "карточку workspace/tasks/<id>/task_card.md. card — рабочие разделы «## …» "
          "(цель, тип результата, данные, уровень L0–L2, критерии и т. п.); разделы «Состав "
          "результата» и «Подтверждения и принятие» заполняет только сервер. Предупреждает "
          "об отсутствующих, повторяющихся и пустых разделах.", WRITE)
    def task_create_tool(title: str, card: str, next_step: str) -> dict:
        return run_op(taskcard.task_create, ctx, title, card, next_step)

    @tool("task_read", "Во всех режимах status, explanation, status_since (null без статуса). "
          "Ответ содержит card_schema. Для схемы 2 во всех режимах также есть "
          "decision_count (решения), archive_count (решения с архивной записью) и journal_count "
          "(записи журнала задачи). В схеме 2 mode=resume показывает решения строками "
          "«Р<n> · формулировка» и весь раздел «Оставшаяся работа, блокеры и следующий шаг». "
          "До первого решения раздел решений необязателен. Цитаты, прежние формулировки и "
          "журнал задачи в resume не входят. Для их чтения используйте task_archive_read. "
          "Без дополнительных аргументов возвращает текст карточки, card_sha256, "
          "plan_sha256 (схема 2), уровень и полный список reviews из журнала. "
          "sections — список точных заголовков второго уровня без ##, в порядке запроса. "
          "Возвращает только эти разделы и missing_sections. Для продолжения передайте "
          "один заголовок, section_offset=next_offset и expected_card_sha256=card_sha256 "
          "из исходного ответа. Смещения в символах от начала раздела с заголовком. "
          "mode=resume без sections: цель, границы, решения, критерии, план проекта и "
          "прогресс; версии, действующие области согласия, актуальность подтверждения и "
          "принятия, неизвестные исходы, идентификаторы проверок с неотмеченными замечаниями. "
          "start_char > 0 в resume означает пропущенное начало, next_offset — остаток. "
          "Дочитайте через sections с expected_card_sha256; полный статус — task_status, "
          "замечания — review_read, неизвестный исход проверки — review_status. "
          "При недоступности журнала причина указана в reviews_problem.", READ)
    def task_read_tool(task_id: str, sections: list[str] | None = None,
                       mode: Literal["resume"] | None = None,
                       section_offset: int | None = None,
                       expected_card_sha256: str | None = None) -> dict:
        return run_op(taskstate.task_read, ctx, task_id, sections, mode, section_offset,
                      expected_card_sha256)

    @tool("task_decision_add", "Схема 2. Записать решение по текущей версии карточки. "
          "formulation — одна строка, при длине более 300 знаков предупреждение. "
          "owner_quote — дословная цитата владельца, reason — причина или «причина не названа», "
          "rejected_options — список отвергнутых вариантов. Возвращает номер Р<n> и версии "
          "карточки и плана. При unknown сначала прочитайте task_status.", WRITE)
    def task_decision_add_tool(task_id: str, expected_card_sha256: str, formulation: str,
                               owner_quote: str, reason: str,
                               rejected_options: list[str] | None = None) -> dict:
        return run_op(taskcard.task_decision_add, ctx, task_id, expected_card_sha256, formulation,
                      owner_quote, reason, rejected_options)

    @tool("task_decision_change", "Схема 2. Изменить или отменить решение по номеру Р<n>. "
          "Передайте новую формулировку одной строкой, цитату владельца об изменении и причину. "
          "Номер сохраняется, прежняя версия уходит в архив. Изменение формулировки меняет "
          "хэш плана. При unknown сначала прочитайте task_status.", WRITE)
    def task_decision_change_tool(task_id: str, expected_card_sha256: str, number: str,
                                  formulation: str, owner_quote: str, reason: str) -> dict:
        return run_op(taskcard.task_decision_change, ctx, task_id, expected_card_sha256, number,
                      formulation, owner_quote, reason)

    @tool("task_archive_read", "Схема 2. numbers — список номеров решений (Р1, Р2, …) "
          "для чтения записей с историей. journal_limit — последние N состояний по времени "
          "от старых к новым, null — весь журнал, по умолчанию 0. Возвращает decisions, "
          "journal и card_sha256.", READ)
    def task_archive_read_tool(task_id: str, numbers: list[str] | None = None,
                               journal_limit: int | None = 0) -> dict:
        return run_op(taskcard.task_archive_read, ctx, task_id, numbers, journal_limit)


    @tool("task_update", "Изменить рабочие разделы карточки по expected_card_sha256. changes — "
          "список {section, content} (текст раздела или null для удаления) или {section, append} "
          "(дописать через пустую строку, при отсутствии раздела создать его). "
          "Схема 1. append разрешён для разделов «Оставшаяся работа, блокеры и следующий шаг», "
          "«Прогресс», «Выполнено», «Блокеры», «Следующий шаг», «Оставшаяся работа». "
          "Схема 2. Раздел «Существенные принятые решения» через task_update менять нельзя. "
          "Используйте task_decision_add и task_decision_change. Для раздела «Оставшаяся работа, "
          "блокеры и следующий шаг» разрешён только content. Он заменяет текст целиком. "
          "Сервер переносит прежний текст в журнал задачи с датой и временем. Журнал читает "
          "task_archive_read. Для этого раздела append отклоняется, замена состояния не меняет "
          "plan_sha256. Для остальных разделов append действует как в схеме 1. "
          "В обеих схемах пакет с append должен сохранить "
          "хэш плана. Серверные разделы защищены. Статус меняет task_set_status. "
          "Изменение плана через content требует "
          "повторного подтверждения ранее подтверждённого плана. Разделы итоговой карточки "
          "проверяются по тем же правилам, что при создании.", WRITE)
    def task_update_tool(task_id: str, expected_card_sha256: str,
                         changes: list[dict]) -> dict:
        return run_op(taskcard.task_update, ctx, task_id, expected_card_sha256, changes)

    @tool("task_confirm", "Записать подтверждение плана владельцем: scope — область "
          "подтверждения, expected_plan_sha256 из task_read/task_status, owner_statement — "
          "дословная формулировка владельца. Только по явному подтверждению; запись не "
          "является независимым доказательством согласия.", WRITE)
    def task_confirm_tool(task_id: str, scope: str, expected_plan_sha256: str,
                          owner_statement: str) -> dict:
        return run_op(taskcard.task_confirm, ctx, task_id, scope, expected_plan_sha256,
                      owner_statement)

    @tool("task_status", "Текущие status, explanation, status_since и история status_history. "
          "Факты по задаче включают схему карточки card_schema, число решений "
          "decision_count (null для схемы 1), число решений с архивной записью archive_count, "
          "число записей журнала задачи journal_count, карточку "
          "и актуальность подтверждений, комплект и "
          "размещения, calc_records, рабочие файлы, handoff, журнал проверок (неизвестные "
          "платные исходы второго мнения и консультаций), reviews — список проверок "
          "задачи как в task_read, ingest с этим task_id. Ничего не пишет.", READ)
    def task_status_tool(task_id: str) -> dict:
        return run_op(taskstate.task_status, ctx, task_id)

    @tool("task_file_read", "Прочитать файл своей задачи (текст; PDF/DOCX/XLSX — извлечённый "
          "текст). range: {start_line, end_line}, обе границы включены. Возвращает sha256 "
          "и line_count: пустой текст содержит 0 строк, конечный LF не добавляет строку. "
          "В task_file_patch диапазоны полуоткрытые [start_line, end_line). "
          "max_chars (1–32000) ограничивает текст по символам Unicode. При truncated "
          "повтори запрос с тем же диапазоном и бюджетом, передав continuation в cursor.", READ)
    def task_file_read_tool(task_id: str, relative_path: str,
                            range: dict | None = None, max_chars: int | None = None,
                            cursor: str | None = None) -> dict:
        return run_op(taskfiles.task_file_read, ctx, task_id, relative_path, range, max_chars, cursor)

    @tool("task_file_create", "Создать новый рабочий текстовый файл в папке задачи (UTF-8, "
          "LF). Существующий файл не перезаписывается; карточка, handoff и calc_records "
          "защищены.", WRITE)
    def task_file_create_tool(task_id: str, relative_path: str, content: str) -> dict:
        return run_op(taskfiles.task_file_create, ctx, task_id, relative_path, content)

    @tool("task_file_replace", "Заменить рабочий файл задачи по expected_sha256. calc_records, "
          "карточка и handoff не меняются. Замена файла комплекта меняет его версию.", WRITE)
    def task_file_replace_tool(task_id: str, relative_path: str, expected_sha256: str,
                               content: str) -> dict:
        return run_op(taskfiles.task_file_replace, ctx, task_id, relative_path,
                      expected_sha256, content)

    @tool("task_file_patch", "Изменить рабочий текстовый файл при совпадении expected_sha256. "
          "replacements: [{start_line, end_line, new_text}], полуоткрытые непересекающиеся "
          "диапазоны [start_line, end_line) по исходной версии. Пакет применяется целиком. "
          "task_file_read включает end_line; номера строк начинаются с 1. Для вставки в конец "
          "обе границы равны line_count + 1. Карточка, handoff и calc_records защищены. "
          "Нужен UTF-8 без BOM; PDF/DOCX/XLSX не поддерживаются. Правка файла комплекта "
          "меняет его версию. Ответ содержит sha256, previous_sha256, replacements_applied "
          "и line_count.", WRITE)
    def task_file_patch_tool(task_id: str, relative_path: str, expected_sha256: str,
                             replacements: list[dict]) -> dict:
        return run_op(taskfiles.task_file_patch, ctx, task_id, relative_path,
                      expected_sha256, replacements)

    @tool("calculation_run", "Исполнить сохранённый скрипт .py задачи отдельным процессом "
          "(без ключей, временная папка, таймаут и лимит вывода из servers.yaml). inputs: "
          "явно переданный список (допустим []), parameters — явный JSON-объект (допустим {}). "
          "inputs: [{path от корня базы в raw/, workspace/tasks/<task_id>/ или "
          "workspace/incoming/, "
          "expected_sha256}]. Скрипт получает пути через AGENT_CALC_INPUTS (inputs.json), "
          "AGENT_CALC_PARAMS (params.json), AGENT_CALC_OUT (папка выходных файлов). "
          "Для L2 нужно актуальное подтверждение плана схемы 2; scope не классифицируется. "
          "Каждый разрешённый запуск сохраняет plan_sha256 и новую запись calc_records/C-NNN "
          "с копиями скрипта, входов, "
          "выходов, параметрами, окружением и итогом. from_record=C-NNN — отдельно "
          "запрошенный повтор по сохранённым копиям, без других параметров. Процесс работает "
          "с правами пользователя; сеть и ФС ему не закрыты.", EXTERNAL)
    def calculation_run_tool(task_id: str, script_path: str | None = None,
                             expected_script_sha256: str | None = None,
                             inputs: list[dict] | None = None, parameters: dict | None = None,
                             output_names: list[str] | None = None,
                             from_record: str | None = None) -> dict:
        return run_op(calculations.calculation_run, ctx, task_id, script_path, expected_script_sha256,
                      inputs, parameters, output_names, from_record)

    @tool("calculation_read", "Прочитать запись расчёта calc_records/<calculation_id>: "
          "скрипт и хэш, входы, параметры, выходы, статус, окружение, начало stdout/stderr, "
          "сверка печати и копий.", READ)
    def calculation_read_tool(task_id: str, calculation_id: str) -> dict:
        return run_op(calculations.calculation_read, ctx, task_id, calculation_id)

    @tool("result_update", "Зафиксировать комплект результата в карточке: один primary_file "
          "и обязательные attachments (пути в папке задачи; [] допустим), обязательные "
          "basis_references ([] допустим) [{kind: calc|source|wiki|web|"
          "decision|assumption|task_file, ref, ...}]. Загруженная страница: kind=web, "
          "ref=record_id#n, record_sha256, page_id, page_sha256 (bytes_sha256 исходника); "
          "сервер сверяет страницу, хэши и связь с record_id#n. Сервер считает "
          "content_sha256; новая "
          "версия не наследует прежнее принятие. Для kind=wiki в карточке сохраняется "
          "approval_check. Сервер предупреждает при объёме текстового primary свыше 15 000 "
          "знаков или при невозможности подсчёта.", WRITE)
    def result_update_tool(task_id: str, expected_card_sha256: str, primary_file: str,
                           attachments: list[str], basis_references: list[dict]) -> dict:
        return run_op(results.result_update, ctx, task_id, expected_card_sha256, primary_file,
                      attachments, basis_references)

    @tool("result_add_attachment", "Добавить один файл задачи к зарегистрированному комплекту. "
          "Передайте версию карточки и путь attachment. Сервер сверяет прежние файлы и основания, "
          "сохраняет их реквизиты и возвращает версию нового состава. При конфликте запись "
          "отклоняется. Принятие прежнего состава остаётся при своей версии.", WRITE)
    def result_add_attachment_tool(task_id: str, expected_card_sha256: str,
                                   attachment: str) -> dict:
        return run_op(results.result_add_attachment, ctx, task_id, expected_card_sha256, attachment)

    @tool("result_accept", "Записать принятие владельцем конкретного комплекта "
          "(expected_content_sha256) в области scope; owner_statement — дословно. Только по "
          "явному решению владельца; запись не является независимым доказательством "
          "согласия.", WRITE)
    def result_accept_tool(task_id: str, expected_content_sha256: str, scope: str,
                           owner_statement: str) -> dict:
        return run_op(results.result_accept, ctx, task_id, expected_content_sha256, scope,
                      owner_statement)

    @tool("result_publish", "Разместить весь комплект в raw: destinations [{result_file, "
          "raw_path (raw/…), expected_target_sha256 — только для согласованной замены}]. Для "
          "L2 нужно принятие этой версии; отсутствующий/неверный уровень — ошибка карточки. "
          "Новый файл — только при "
          "отсутствии цели. Каждый файл сверяется после записи; partial возможен, отката нет. "
          "Рабочие копии удаляются только при remove_working_copies=true и после сверки raw. "
          "Ingest не запускается: при полном размещении возвращается ingest_pending для "
          "ingest_begin.", replace(WRITE, sync=Sync.AFTER_WRITE, destructive=True))
    def result_publish_tool(task_id: str, expected_content_sha256: str,
                            destinations: list[dict],
                            remove_working_copies: bool = False) -> dict:
        return run_op(publishing.result_publish, ctx, task_id, expected_content_sha256, destinations,
                      remove_working_copies)

    @tool("result_export", "Подготовить файлы комплекта (expected_content_sha256) для передачи "
          "в чат: файлы возвращаются вложениями ответа. raw и ingest не меняются; подготовка "
          "не доказывает доставку пользователю.", READ, custom_response=True)
    def result_export_tool(run: Callable, task_id: str, expected_content_sha256: str) -> ToolResult:
        from fastmcp.utilities.types import File
        out = run(results.result_export, ctx, task_id, expected_content_sha256)
        files = (out.get("data") or {}).get("files") or []
        blocks = []
        for f in files:
            b = f.pop("_data", None)
            if b is None:
                continue
            blocks.append(File(data=b, name=Path(f["relative_name"]).name)
                          .to_resource_content(mime_type=f["mime_type"]))
        summary = TextContent(type="text", text=json.dumps(out, ensure_ascii=False))
        return ToolResult(content=[summary] + blocks, structured_content=out)

    @tool("handoff_read", "Прочитать handoff задачи: текст, хэш, серверный заголовок версий и "
          "что изменилось после сохранения.", READ)
    def handoff_read_tool(task_id: str) -> dict:
        return run_op(handoff.handoff_read, ctx, task_id)

    @tool("handoff_save", "Сохранить handoff для продолжения работы. "
          "Передайте content для полного сохранения либо section (точный текст "
          "уникального заголовка уровня 2–6 без разметки уровня) и new_text (текст до "
          "следующего заголовка, без самого заголовка). При замене обязателен "
          "expected_handoff_sha256 из чтения. Сервер формирует заголовок версий.", WRITE)
    def handoff_save_tool(task_id: str, expected_card_sha256: str, content: str | None = None,
                          expected_result_sha256: str | None = None,
                          expected_handoff_sha256: str | None = None,
                          section: str | None = None, new_text: str | None = None) -> dict:
        return run_op(handoff.handoff_save, ctx, task_id, expected_card_sha256, content,
                      expected_result_sha256, expected_handoff_sha256, section, new_text)
