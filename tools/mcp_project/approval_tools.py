"""Утверждение страниц и записи решений."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from wikicore.areas.wiki import approval
from wikicore.base.errors import run_op
from wikicore.entry.operations import READ, WIKI, WRITE, Queue, Sync
from wikicore.areas.wiki.project_base import Ctx


def register(tool: Callable, ctx: Ctx) -> None:
    @tool('wiki_approval_check', 'Сверка утверждённых страниц с эталонами только чтением: '
          'для каждой approved-страницы совпадение с workspace/approved_copies, наличие записи '
          'решения в sources; также эталоны без утверждённой страницы. pages - имена страниц '
          'или не задавать (все). Ничего не меняет.', READ)
    def wiki_approval_check_tool(pages: list[str] | None = None) -> dict:
        return run_op(approval.wiki_approval_check, ctx, pages)

    @tool('wiki_page_approve', 'Утвердить страницу вида DEF в статусе draft. approved_content - '
          'точный подтверждённый владельцем текст; он может отличаться от текущей страницы '
          'только статусом и строкой sources с записью решения (их сервер ставит сам). Без '
          'decision_id создаётся короткая запись решения; при наличии подходящей записи '
          'вторая не создаётся и нужен её decision_id. Шаги: запись решения, эталон, страница, '
          'log и каталог; двухфайловой атомарности нет, сбой виден по outcome и шагам.', WIKI)
    def wiki_page_approve_tool(page: str, expected_sha256: str, approved_content: str,
                               reason: str, decision_id: str | None = None) -> dict:
        return run_op(approval.wiki_page_approve, ctx, page, expected_sha256,
                      approved_content, reason,
                      decision_id)

    @tool('wiki_page_amend', 'Точная подтверждённая правка утверждённой страницы. Требует '
          'expected_sha256 страницы и expected_baseline_sha256 эталона; страница должна '
          'совпадать с эталоном, остальные утверждённые страницы - со своими эталонами. '
          'approved_content - полный подтверждённый новый текст со status: approved; сервер '
          'добавляет только ссылку на запись решения в sources. Без decision_id создаётся '
          'запись решения со старым и новым текстом. Шаги: решение, эталон, страница, '
          'каталог, log. Если передан content, он должен дословно совпадать с approved_content. '
          'В ответе diff подтверждённой правки. В командном ingest связанную страницу, '
          'решение и эталон сервер отправит при ingest_finish.', replace(WIKI, queue=Queue.AMEND))
    def wiki_page_amend_tool(page: str, expected_sha256: str, expected_baseline_sha256: str,
                             approved_content: str, reason: str,
                             decision_id: str | None = None, content: str | None = None) -> dict:
        return run_op(approval.wiki_page_amend, ctx, page, expected_sha256,
                      expected_baseline_sha256,
                      approved_content, reason, decision_id, content)

    @tool('decision_read', 'Прочитать запись решения по id (DR-ГГММДД-NN[-код] '
          'или прежний номер): текст и '
          'sha256.', READ)
    def decision_read_tool(decision_id: str) -> dict:
        return run_op(approval.decision_read, ctx, decision_id)

    @tool('decision_create', 'Создать запись решения из точного подтверждённого текста по '
          'шаблону config/templates/decision-record.md (правила — навык decision, '
          'раздел «Записи решений»). Сервер присваивает id, дату и путь. Обязательны title, '
          'kind, status (accepted или rejected), decision_maker, scope, связь (affected_pages '
          'или sources) и разделы Контекст, Решение и обоснование, Последствия.',
          replace(WRITE, sync=Sync.AFTER_WRITE))
    def decision_create_tool(content: str) -> dict:
        return run_op(approval.decision_create, ctx, content)

    @tool('decision_supersede', 'Заменить запись решения новой: decision_id и expected_sha256 '
          'прежней записи, content - новый подтверждённый текст. У прежней записи меняются '
          'только status (superseded) и superseded_by; у новой ставится supersedes.',
          replace(WRITE, sync=Sync.AFTER_WRITE))
    def decision_supersede_tool(decision_id: str, expected_sha256: str, content: str) -> dict:
        return run_op(approval.decision_supersede, ctx, decision_id, expected_sha256, content)
