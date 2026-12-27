"""Сервер проверок product-agent (MCP stdio).

Инструменты: wiki_lint_run, result_verify, second_opinion, codex_consult, review_read,
review_status, review_mark, review_extend, ingest_budget_link.
Lint при ingest_finish (только скрипты) и после review_correction выполняет тот же код
checkops внутри процесса project (wikicore/checkerlink.py); агенту ingest_lint_run не
публикуется.

Журнал workspace/verdicts/journal.jsonl и workspace/verdicts_personal/journal.jsonl пишет только код checkops под межпроцессной
блокировкой. Wiki не меняется.

Запуск: python checker_server.py. Конфигурация — AGENT_CONFIG:
<agent>/config/servers.yaml. Модель Codex задаёт провайдер, HTTP — AGENT_CHECK_MODEL или services.checker.api_model.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from wikicore import checkops
from wikicore import config as wconfig
from wikicore.errors import run_op
from wikicore.mcpheartbeat import run_with_heartbeat

INSTRUCTIONS = (
    "Сервер проверок product-agent. Скриптовые проверки, совещательная модельная проверка "
    "результата и второе мнение; wiki не исправляет. Lint после ingest — только скрипты, "
    "вердикт passed или failed. Вердикт result_verify: failed при провале скриптов (модель "
    "тогда не вызывается), passed_with_notes при замечаниях модели или непроверенной "
    "модельной части, иначе passed. passed не гарантирует истинности. Ошибка обязательной "
    "проверки — не вердикт. Модельные замечания оценивает владелец (review_mark). При "
    "outcome unknown сначала review_status; платную попытку автоматически не повторять. "
    "second_opinion вызывается только по прямому слову владельца на каждый вызов, всегда в "
    "рамках задачи; оно совещательное: вердикта нет, план не подтверждает, результат не "
    "принимает, правок не разрешает. Для Codex CLI модель задаёт провайдер в servers.yaml, "
    "для HTTP — переменная AGENT_CHECK_MODEL или services.checker.api_model.")

RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
      "openWorldHint": False}
WR = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
      "openWorldHint": False}
PAID = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
        "openWorldHint": True}


def make_ctx(cfg_path: Path | None = None, *, post=None) -> checkops.CheckerCtx:
    cfg = wconfig.load("checker", cfg_path)
    root = Path(cfg.root)
    return checkops.CheckerCtx(root, root / "workspace" / "config" / "lint.yaml",
                               model=cfg.checker, model_problem=cfg.checker_problem,
                               limits=cfg.project["limits"], post=post)


def build_server(ctx: checkops.CheckerCtx):
    from fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    m = FastMCP("product-agent-checker", instructions=INSTRUCTIONS)

    def tool(name, desc, ann):
        return m.tool(name=name, description=desc, annotations=ToolAnnotations(**ann))

    @tool("wiki_lint_run", "Ручной lint всей wiki по команде владельца: только скрипты "
          "(форма страниц, ссылки, статусы, каталог, SOURCES, эталоны approved, журнал, "
          "цитаты, дословность выдержек, модель C4 и локальные схемы PlantUML). Модель не вызывается. Записывает вердикт в журнал "
          "проверок; wiki не меняет. Локальные схемы: sequence, state, er, class. "
          "Кроме разрешённых !include допустима одна !pragma layout elk только в class после заголовка.", WR)
    def wiki_lint_run(scope: str = "all") -> dict:
        return run_op(checkops.wiki_lint_run, ctx, scope)

    @tool("second_opinion", "Второе мнение модели по вопросу владельца — только по его прямому "
          "слову на этот вызов; платный вызов, лимита попыток нет. task_id обязателен. "
          "question — аспект для оценки (формулировка владельца или согласованная с ним). "
          "materials — [{kind, ref, expected_sha256}]: plan (ref=task_id, plan_sha256), "
          "task_file (путь в папке задачи, sha256 файла), wiki_page (имя страницы, sha256 "
          "файла), raw_source (путь в raw, sha256 файла), web_record (record_id или "
          "record_id#n, record_sha256), result (ref=task_id, content_sha256), "
          "code (только ref=.claude/skills, sha256 манифеста папки). Пакет собирает "
          "сервер; plan, task_file, result размечаются как проверяемый материал, остальное — "
          "как исходные материалы. Несовпадение версии — version_conflict без вызова модели; "
          "пакет больше лимита — отказ с размером, без усечения; неподтверждённая веб-запись "
          "блокирует отправку. owner_statement — дословный запрос владельца, не независимое "
          "доказательство согласия. Ответ — замечания (тип, суть, материал и выдержка, что "
          "изменило бы вывод); выдержка сверяется скриптом, ненайденная помечается. Вердикта "
          "нет; статус received, incomplete, unknown. Совещательно: план не подтверждает, "
          "результат не принимает, правок не разрешает. После unknown — review_status, "
          "для повтора нужны retry_receipt и новое слово владельца retry_owner_statement.", PAID)
    async def second_opinion(task_id: str, question: str, materials: list[dict],
                             owner_statement: str, retry_receipt: dict | None = None,
                             retry_owner_statement: str | None = None) -> dict:
        from wikicore import secondopinion
        # Ожидание модели может превысить порог тишины клиента: уведомления о ходе работы.
        return await run_with_heartbeat(run_op, secondopinion.second_opinion, ctx, task_id,
                                        question, materials, owner_statement, retry_receipt,
                                        retry_owner_statement)

    @tool("codex_consult", "Консультация Claude с проверяющей моделью — только по прямому слову владельца "
          "на этот вызов; агент может предложить консультацию владельцу. task_id обязателен. "
          "question — вопрос Claude (до 20 000 символов). materials — 0–20 [{kind, ref, "
          "expected_sha256}]: виды второго мнения (plan, task_file, result, wiki_page, "
          "raw_source, web_record) и code — файл или папка кода базы (tools, "
          "config, AGENTS.md, CLAUDE.md, .claude/skills; папка уходит целиком, "
          "expected_sha256 для code можно не указывать — берётся текущая версия). В вопросе "
          "назови файл, на который смотреть. follow_up_of — review_id прежней консультации "
          "этой задачи: сервер подставит прежние вопросы и ответы. Модель сама читает wiki "
          "четырьмя операциями чтения; оболочки, записи и веба у него нет. owner_statement — "
          "дословное слово владельца. Ответ — answer (Markdown), claims (утверждение, "
          "основание, материал, выдержка; выдержка сверяется скриптом), open_questions, "
          "limitations; полный ответ хранится в журнале и читается review_read. Статус "
          "received, incomplete, not_sent (в т.ч. «Codex занят»), unknown; после unknown — "
          "review_status, retry_receipt и новое слово владельца retry_owner_statement. План не "
          "подтверждает, результат не принимает, правок не разрешает.", PAID)
    async def codex_consult(task_id: str, question: str, owner_statement: str,
                            materials: list[dict] | None = None,
                            follow_up_of: str | None = None, retry_receipt: dict | None = None,
                            retry_owner_statement: str | None = None) -> dict:
        from wikicore import consult
        return await run_with_heartbeat(run_op, consult.codex_consult, ctx, task_id,
                                        question, materials, owner_statement, follow_up_of,
                                        retry_receipt, retry_owner_statement)

    @tool("result_verify", "Проверка результата задачи только по запросу владельца. "
          "Локальные схемы PlantUML: sequence, state, er, class. Кроме разрешённых !include "
          "допустима одна !pragma layout elk только в class после заголовка. "
          "expected_content_sha256 — версия комплекта из task_status/result_update. "
          "mode standard: полный итог, основания, допущения и метод без кода и строк данных; "
          "script_review: вопрос question и script_references [{path, expected_sha256}] из "
          "папки задачи, скрипт не исполняется. Сначала скрипты; при их провале модель не "
          "вызывается. Модельный вызов платный, расходует попытку (лимит на задачу). Пакет "
          "больше лимита не дробится: модельная часть «не проверено».", PAID)
    async def result_verify(task_id: str, expected_content_sha256: str, mode: str = "standard",
                            question: str | None = None,
                            script_references: list[dict] | None = None) -> dict:
        return await run_with_heartbeat(run_op, checkops.result_verify, ctx, task_id,
                                        expected_content_sha256, mode, question,
                                        script_references)

    @tool("review_read", "Прочитать проверку: вердикт, версии, охват (script_checks, "
          "model_check, calculation_reexecuted), ограничения, непроверенные части, замечания "
          "и отметки владельца; для прежних plan_review plan_current и current_plan_sha256 "
          "показывают актуальность при чтении. Для второго мнения — вопрос, owner_statement, "
          "статус, материалы с актуальностью каждой версии (current), замечания с пометкой "
          "проверки выдержки. Для консультации — ответ, claims и открытые вопросы. "
          "finding_id оставляет в findings одно сохранённое замечание с отметкой, если она "
          "есть. Применяется к проверкам и второму мнению. diagnostics выбирает "
          "model_diagnostics и wiki_reads; [] убирает обе подробности. Без аргументов отбора "
          "выдача полная. Для неизвестного исхода после потери ответа используй review_status. "
          "Чтение журнала без нового обращения к провайдеру. Полный модельный пакет не хранится.", RO)
    def review_read(
        review_id: str, finding_id: str | None = None,
        diagnostics: list[Literal["model_diagnostics", "wiki_reads"]] | None = None,
    ) -> dict:
        return run_op(checkops.review_read, ctx, review_id, finding_id, diagnostics)

    @tool("review_status", "Статус проверки после потери ответа: verdict_recorded, "
          "no_verdict или unknown (исход модельного запроса неизвестен), а также счётчик "
          "попыток; для прежних plan_review — plan_current и current_plan_sha256; для второго "
          "мнения и консультации — status (received, incomplete, unknown, not_sent) и актуальность "
          "материалов. Для живого вызова in_progress, для неизвестной попытки retry_receipt, "
          "для записанного ответа review_read. Попытку не расходует.", RO)
    def review_status(review_id: str) -> dict:
        return run_op(checkops.review_status, ctx, review_id)

    @tool("review_mark", "Записать отметку владельца по замечанию: mark «верно» или «ложно», "
          "owner_statement — дословная формулировка владельца. Только по явному решению "
          "владельца; агент сам отметок не ставит.", WR)
    def review_mark(review_id: str, finding_id: str, mark: str, owner_statement: str) -> dict:
        return run_op(checkops.review_mark, ctx, review_id, finding_id, mark, owner_statement)

    @tool("ingest_budget_link", "По явному запросу владельца связать бюджет версий источников "
          "активного ingest с завершённой обработкой. Только до записи страниц и начала проверок. "
          "source_links: [{path, expected_sha256, previous_ingest_id, previous_path, previous_sha256}]. "
          "Сохраняет расход, продления и связанные неизвестные исходы; не переносит вердикты. "
          "owner_statement — дословное разрешение связи, не независимое доказательство согласия. "
          "Не запускает проверки, не добавляет попытку, не меняет wiki. Повтор безопасен; "
          "связь видна в ingest_status. Дополнительная попытка — отдельно через review_extend.", WR)
    def ingest_budget_link(ingest_id: str, source_links: list[dict], owner_statement: str) -> dict:
        return run_op(checkops.ingest_budget_link, ctx, ingest_id, source_links, owner_statement)

    @tool("review_extend", "Записать разрешение владельца на дополнительную попытку: scope "
          "verify (target_id = task_id, лимит result_verify) или ingest (target_id = "
          "ingest_id, лимит скриптового lint). Продление добавляет одну попытку. "
          "Для неизвестного verify нужны review_id и retry_receipt из review_status. Для second_opinion "
          "разрешение на повтор передаётся самой операции.", WR)
    def review_extend(scope: str, target_id: str, owner_statement: str,
                      retry_receipt: dict | None = None, review_id: str | None = None) -> dict:
        return run_op(checkops.review_extend, ctx, scope, target_id, owner_statement,
                      retry_receipt, review_id)

    return m


def main() -> None:
    build_server(make_ctx()).run()


if __name__ == "__main__":
    from wikicore.config import runtime
    runtime()
    main()
