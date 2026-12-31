"""Проверки active ingest/approved до изменения учтённой пары. Вызывать под wiki-lock."""
from wikicore.base.errors import OpError
from wikicore.formats.ledger import ingest_states
from wikicore.formats import catalog
from wikicore.formats.markdown import as_list


def guard_pair(ctx, relative, previous, outputs=()):
    previous = previous or {}
    protected = {relative, *previous.get('outputs', []), *outputs,
                 *previous.get('removed_outputs', [])}
    for ing in ingest_states(ctx.log_state()).values():
        if not ing.finished and not ing.cancelled and any(s['path'] in protected for s in ing.sources):
            raise OpError('version_conflict','источник/пара входит в активный ingest',{'ingest_id':ing.ingest_id})
    built=catalog.build(ctx.wiki,ctx.rules)
    approved = []
    for name,page in sorted(built.parsed.items()):
        if page is None:
            raise OpError('operation_incomplete','нельзя проверить approved: страница не разобрана',name)
        if page.meta.get('status')=='approved' and protected.intersection(str(x) for x in as_list(page.meta.get('sources'))):
            approved.append({'page': 'wiki/' + name, 'current_sha256': built.page_sha[name]})
    return approved
