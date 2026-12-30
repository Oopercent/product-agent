"""MCP-сервер проекта product-agent.

Запуск: python project_server.py  (stdio). Конфигурация — servers.yaml по пути
из переменной AGENT_CONFIG: <agent>/config/servers.yaml.
Правила формы — <root>/workspace/config/lint.yaml. Lint при ingest_finish и после
review_correction — только скрипты; модель проверки серверу проекта не нужна.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

from wikicore import checkops
from wikicore import config as wconfig
from wikicore import wikiops
from wikicore.checkerlink import LocalChecker
from wikicore.errors import run_op
from wikicore.project_base import Ctx

INSTRUCTIONS = (
    "Сервер проекта product-agent: источники raw, ingest, страницы wiki, каталог, утверждение, "
    "решения, задачи, расчёты, результаты и handoff. Каждый ответ содержит outcome "
    "(completed | partial | not_applied | unknown), completed_steps, pending_steps, warnings "
    "и error{code, message, object}. При unknown сначала прочитайте статус, не повторяйте "
    "запись вслепую. Запись страниц требует expected_sha256 текущей версии."
)

RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
      "openWorldHint": False}
WR = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
      "openWorldHint": False}


def make_ctx(cfg_path: Path | None = None, *, post=None) -> Ctx:
    """Создать контекст проекта с локальным обработчиком lint."""
    cfg = wconfig.load("project", cfg_path)
    root = Path(cfg.root)
    rules = root / "workspace" / "config" / "lint.yaml"
    # Lint работает внутри project без модели и использует общие с checker лимиты.
    checker, problem = None, None
    try:
        checker = LocalChecker(checkops.CheckerCtx(
            root, rules, model=None, model_problem="lint ingest — только скрипты",
            limits=cfg.project["limits"], post=post))
    except (wconfig.ConfigError, OSError, ValueError) as e:
        problem = str(e)
    return Ctx(root, rules, checker=checker, checker_problem=problem,
               calc=cfg.project["calculation"], secret_envs=wconfig.secret_env_names(cfg.raw),
               checker_limits=cfg.project["limits"],
               conversion=cfg.project.get("conversion"))


def build_server(ctx: Ctx):
    from fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    m = FastMCP("product-agent-project", instructions=INSTRUCTIONS)

    def tool(name: str, desc: str, ann: dict):
        return m.tool(name=name, description=desc, annotations=ToolAnnotations(**ann))

    from wikicore import team

    @tool("raw_sync", "Обмен raw и решений. Для pending передайте choices={путь: "
          "{version: полученная версия, use: local или remote}} после выбора владельца.", WR)
    def raw_sync(choices: dict[str, dict[str, str]] | None = None) -> dict:
        return run_op(team.raw_sync, ctx, choices)

    @tool("source_remove", "Убрать знания удалённого raw. Без owner_statement показать план. "
          "Для исполнения передайте слова владельца, changes=[{page,expected_sha256,content}] "
          "для смешанных страниц и входящих ссылок, choices как в raw_sync.", WR)
    def source_remove(path: str, changes: list[dict[str, str]] | None = None,
                      owner_statement: str | None = None,
                      choices: dict[str, dict[str, str]] | None = None) -> dict:
        return run_op(wikiops.source_remove, ctx, path, changes, owner_statement, choices)

    # источники
    @tool("source_scan", "Обойти raw (или указанные пути внутри raw) по команде владельца и "
          "сопоставить файлы с SOURCES.md: категории new, changed, unchanged, moved, duplicate, "
          "missing, unsupported. Возвращает path, format, size, sha256, category, issues, "
          "complete и summary. Ничего не меняет.", RO)
    def source_scan(paths: list[str] | None = None, recursive: bool = True) -> dict:
        return run_op(wikiops.source_scan, ctx, paths, recursive)

    @tool("convert", "Подготовить PDF/EPUB к ingest: детерминированный конвертер текста, "
          "модельное описание графики (mode auto/all/off) и публикация md-пары рядом с "
          "оригиналом в raw. Прогресс и пачки — в workspace/conversion; повтор с теми же "
          "аргументами продолжает работу, пока status=continue. Зарегистрированные оригиналы "
          "блокируются. action=redescribe — переописание графики готовой пары. "
          "Оба действия возвращают связанные утверждённые страницы в approved_pages "
          "(page, current_sha256) и пояснение approved_message. Страницы и эталоны "
          "не меняются. Согласуйте их при ingest новых md, включая ссылки на выбывшие главы EPUB. "
          "Пачка графики с исходом unknown (запрос мог быть исполнен и оплачен) или "
          "not_processed повторно не отправляется (картинки unknown — и в пачке другого "
          "состава); manual_retry=true — только по явному разрешению владельца на каждый вызов — "
          "отправляет её ещё один раз (запись manual-N, прежние сохраняются; возможна "
          "двойная оплата), не более graphics.max_manual_retries повторов; остаток — "
          "graphics_error.manual_retries_left. "
          "call_budget_seconds — срок одного вызова; без аргумента берётся из конфигурации "
          "(conversion.call_budget_seconds). При описании графики через Codex пачка "
          "начинается, только если её тайм-аут умещается в остаток срока, иначе status=continue. "
          "При отсутствии настроек возвращает dependency_unavailable.",
          {**WR, "openWorldHint": True})
    def convert(path: str, expected_sha256: str, max_batches: int = 100,
                mode: Literal["auto", "all", "off"] | None = None,
                page_range: list[int] | None = None, manual_retry: bool = False,
                action: Literal["convert", "redescribe"] = "convert",
                confirmed_blocks: list[str] | None = None,
                call_budget_seconds: int | None = None, retry_failed: bool = False,
                allow_large: bool = False) -> dict:
        from wikicore.convertresponse import compact_convert
        return compact_convert(ctx, path, expected_sha256,
                      max_batches=max_batches, mode=mode, call_budget_seconds=call_budget_seconds,
                      page_range=page_range, manual_retry=manual_retry,
                      action=action, confirmed_blocks=confirmed_blocks, retry_failed=retry_failed,
                      allow_large=allow_large)

    @tool("source_read", "Прочитать извлечённый текст источника из raw, workspace/decisions "
          "или workspace/incoming при совпадении expected_sha256. Таблицы — сначала структура "
          "и предпросмотр. location — фильтр по месту (страница, лист, абзац). Ответ ограничен "
          "по размеру; продолжение — cursor из continuation. coverage показывает полноту "
          "извлечения и ограничения (графики PDF, объекты DOCX).", RO)
    def source_read(path: str, expected_sha256: str, location: str | None = None,
                    cursor: str | None = None) -> dict:
        return run_op(wikiops.source_read, ctx, path, expected_sha256, location, cursor)

    @tool("source_relink", "Зарегистрировать перенос источника внутри raw без изменения "
          "содержимого: старого пути нет, новый файл совпадает с зарегистрированной версией. "
          "Обновляет SOURCES.md, ссылки sources неутверждённых страниц, log и каталог; "
          "approved не переписывается и возвращается в pending.", WR)
    def source_relink(old_path: str, new_path: str, expected_sha256: str,
                      choices: dict[str, dict[str, str]] | None = None) -> dict:
        return run_op(wikiops.source_relink, ctx, old_path, new_path, expected_sha256, choices)

    # ingest
    @tool("ingest_begin", "Начать ingest конкретного комплекта источников из raw или "
          "workspace/decisions. sources — список {path, expected_sha256}. При незавершённом "
          "ingest с теми же версиями возвращает его (resumed=true); при пересечении с другой "
          "версией источника — остановка. После отмены обязателен continues=ingest_id; "
          "С continues связи source_links=[{previous_path,path}]. Без continues обновление "
          "регистрации: source_links=[{previous_path,previous_sha256,path}]; перенос с правкой "
          "требует дословное подтверждение владельца source_links_owner_statement. Правка "
          "на месте связывается по регистрации. Связанные approved возвращаются отдельно "
          "в approved_pages с current_sha256, citations (sources всех входов SUM, status "
          "found/not_found/unverifiable, для unverifiable — reason) и missing_citations. "
          "Возвращает прежние SUM/страницы; автоматически не создаёт дублей. "
          "Та же версия сохраняет использованные попытки.", WR)
    def ingest_begin(sources: list[dict[str, str]], task_id: str | None = None,
                     primary_path: str | None = None, continues: str | None = None,
                     source_links: list[dict[str, str]] | None = None,
                     source_links_owner_statement: str | None = None,
                     choices: dict[str, dict[str, str]] | None = None) -> dict:
        return run_op(wikiops.ingest_begin, ctx, sources, task_id, primary_path, continues,
                      source_links, source_links_owner_statement, choices)

    @tool("ingest_cancel", "По явному подтверждению владельца прекратить незавершённый ingest. "
          "owner_statement — точная формулировка владельца, не доказательство согласия. "
          "Сверяет незакрытые/неопределённые намерения, фиксирует cancelled в log. "
          "Страницы и история сохраняются, rollback и закрепления SOURCES нет; это не "
          "успешное завершение ingest. Unknown платного запроса сохраняется, новой отправки "
          "отмена не разрешает. Уже отправленный запрос у провайдера не отменяется.", WR)
    def ingest_cancel(ingest_id: str, owner_statement: str) -> dict:
        return run_op(wikiops.ingest_cancel, ctx, ingest_id, owner_statement)

    @tool("ingest_status", "Состояние ingest: версии источников и их актуальность, записанные "
          "страницы, незавершённые записи, этапы, lint и попытки, оставшиеся шаги.", RO)
    def ingest_status(ingest_id: str) -> dict:
        return run_op(wikiops.ingest_status, ctx, ingest_id)

    @tool("ingest_finish", "Завершить ingest. Разрешение этого вызова охватывает служебные "
          "обновления и автоматический lint: сверку входов и страниц, сверку незавершённых "
          "записей, пересборку graph.json и index.md, записи log, скриптовый lint (без модели "
          "и платных вызовов; вердикт passed или failed) и при passed — запись SOURCES.md и "
          "закрытие. Для связанных approved без правки wiki_page_amend возвращает страницы "
          "и не найденные в новой версии цитаты, если они есть. "
          "Скриптовый failed, исчерпанный лимит lint или недоступный checker ingest "
          "не закрывают; неизменный повтор использует прежний вердикт (прежний "
          "passed_with_notes сохраняет силу). Локальные схемы PlantUML: sequence, state, er, class. "
          "Кроме разрешённых !include допустима одна !pragma layout elk только в class после заголовка.", WR)
    def ingest_finish(ingest_id: str) -> dict:
        return run_op(wikiops.ingest_finish, ctx, ingest_id)

    # чтение wiki
    @tool("wiki_page_list", "Список страниц wiki с заголовком, статусом, синонимами, sha256; "
          "фильтры kind (DEF, CON, ENT, SUM, CMP, SYN, overview) и status.", RO)
    def wiki_page_list(kind: str | None = None, status: str | None = None,
                       cursor: str | None = None) -> dict:
        return run_op(wikiops.wiki_page_list, ctx, kind, status, cursor)

    @tool("wiki_page_read", "Возвращает status, superseded_by, open_comparisons и "
          "approval_check полной версии. Для approved success=true при совпадении "
          "с эталоном и отсутствии проблем со ссылками на решения. Прочитать "
          "страницу wiki (или служебный файл index.md, log.md, "
          "SOURCES.md, graph.json) с номерами строк и sha256 всего файла. range — "
          "{start_line, end_line}, полуоткрытый, с 1. Длинный ответ продолжается по "
          "continuation. С max_chars (1–32000) text содержит исходный фрагмент без номеров, "
          "span — его границы. Передай continuation в cursor с прежними параметрами.", RO)
    def wiki_page_read(page: str, range: dict[str, int] | None = None,
                       max_chars: int | None = None, cursor: str | None = None) -> dict:
        return run_op(wikiops.wiki_page_read, ctx, page, range, max_chars, cursor)

    @tool("wiki_page_search", "Каждое совпадение содержит status, superseded_by и "
          "open_comparisons. В approval_checks — сверки для выданных approved по "
          "пути страницы. Буквальный поиск подстроки по страницам wiki без регулярных "
          "выражений, без учёта регистра; до 50 совпадений на ответ с соседними строками и "
          "sha256 страницы. scope — вид страниц или имена. max_chars (1–32000) ограничивает "
          "суммарный текст совпадений с окружением. read_ref — аргументы wiki_page_read "
          "от начала совпадения. Следующие совпадения — по continuation в cursor.", RO)
    def wiki_page_search(literal: str, scope: list[str] | None = None,
                         cursor: str | None = None, max_chars: int | None = None) -> dict:
        return run_op(wikiops.wiki_page_search, ctx, literal, scope, cursor, max_chars)

    @tool("wiki_graph_read", "Граф wiki по текущим файлам: страницы, рёбра links, cites, "
          "superseded_by; detail=sections — заголовки, detail=model — элементы и связи C4. query — поиск по "
          "имени, заголовку, синонимам; page — от страницы; hops 0–3.", RO)
    def wiki_graph_read(query: str | None = None, page: str | None = None,
                        detail: Literal["pages", "sections", "model"] = "pages", hops: int = 1,
                        max_heading_level: int | None = None, cursor: str | None = None) -> dict:
        return run_op(wikiops.wiki_graph_read, ctx, query, page, detail, hops,
                      max_heading_level, cursor)

    # запись wiki
    @tool("wiki_page_create", "Создать страницу в рамках незавершённого ingest. Номер "
          "назначает сервер (максимальный + 1); проверяется форма; статус approved обычной "
          "записью не ставится. Квитанция: путь, sha256, число строк.", WR)
    def wiki_page_create(ingest_id: str, kind: str, slug: str, content: str) -> dict:
        return run_op(wikiops.wiki_page_create, ctx, ingest_id, kind, slug, content)

    @tool("wiki_page_replace", "Заменить текст неутверждённой страницы целиком при совпадении "
          "expected_sha256. context — ровно одно из {ingest_id} или {review_correction: "
          "{basis, change: {page, expected_sha256, replacements} либо "
          "{page, expected_sha256, content}}}; change задаёт точный разрешённый итог, "
          "который сервер сопоставляет с применяемым. Только исправление, не новое знание. "
          "review_correction дополнительно пишет log, пересобирает каталог "
          "и запускает только скриптовый lint (без модели).", WR)
    def wiki_page_replace(page: str, expected_sha256: str, content: str,
                          context: dict[str, Any]) -> dict:
        return run_op(wikiops.wiki_page_replace, ctx, page, expected_sha256, content, context)

    @tool("wiki_page_patch", "Пакет замен диапазонов строк одной неутверждённой страницы при "
          "совпадении expected_sha256. replacements — [{start_line, end_line, new_text}], "
          "полуоткрытые диапазоны по исходной версии, не пересекаются; всё или ничего. "
          "context — как в wiki_page_replace.", WR)
    def wiki_page_patch(page: str, expected_sha256: str, replacements: list[dict[str, Any]],
                        context: dict[str, Any]) -> dict:
        return run_op(wikiops.wiki_page_patch, ctx, page, expected_sha256, replacements, context)

    @tool("wiki_page_correct_batch", "review_correction одной ошибки на одной или нескольких "
          "неутверждённых страницах (до 100). Владелец подтверждает в клиенте страницы, "
          "их версии и точные правки. basis — формулировка подтверждения или RV-...#finding_id; "
          "changes — [{page, expected_sha256, replacements} либо {page, expected_sha256, "
          "content}]. Для одной страницы передайте ровно один элемент changes. "
          "Сначала проверяются все страницы; при ошибке проверки "
          "ничего не записывается. Затем log по каждой странице, одна пересборка каталога и "
          "один скриптовый lint (без модели). Sources не меняются; только исправление, "
          "не новое знание.", WR)
    def wiki_page_correct_batch(basis: str, changes: list[dict[str, Any]]) -> dict:
        return run_op(wikiops.wiki_page_correct_batch, ctx, basis, changes)

    @tool("wiki_catalog_rebuild", "Пересобрать graph.json, index.md и виды wiki/c4 по текущим страницам; "
          "все виды C4 используют !pragma layout elk. Запись в log только при изменении.", WR)
    def wiki_catalog_rebuild() -> dict:
        return run_op(wikiops.wiki_catalog_rebuild, ctx)

    try:
        from wikicore import approval, taskops  # noqa: F401
    except ImportError:
        logging.getLogger(__name__).exception(
            "Не удалось загрузить обязательные модули approval/taskops; запуск сервера отменён")
        raise SystemExit(1) from None
    approval.register(m, ctx, tool, RO, WR)
    taskops.register(m, ctx, tool, RO, WR)
    from wikicore import dialogmemory
    dialogmemory.register(m, ctx, tool, RO, WR)
    return m


def main() -> None:
    ctx = make_ctx()
    from wikicore import team
    if team.enabled():
        reply = run_op(team.raw_sync, ctx)
        if reply.get("error"):
            ctx.team_notice = getattr(ctx, "team_notice", None) or reply["error"]["message"]
        elif reply["data"].get("pending"):
            ctx.team_notice = "Есть изменения raw, требующие выбора. Вызовите raw_sync."
    build_server(ctx).run()


if __name__ == "__main__":
    from wikicore.config import runtime
    runtime()
    main()
