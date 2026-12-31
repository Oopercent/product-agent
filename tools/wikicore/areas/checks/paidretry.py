"""Допуск к повторной отправке. Журнал читается под блокировкой журнала."""
from wikicore.base.errors import OpError
from wikicore.base.fsutil import file_lock, lock_path_for
from wikicore.formats.journal import unknown_outcomes


def response_id(st, rid, wiki_record):
    """Resolve the private send again under the journal lock after a model call."""
    current = st.personal_aliases.get(rid, rid)
    if wiki_record:
        wiki_record["review_id"] = current
    return current


def live_attempt(ctx, rid):
    return file_lock(lock_path_for(ctx.root, f"paid-{rid}"), timeout=0)


def is_live(ctx, rid, st):
    rid = next((key for key, alias in st.personal_aliases.items() if alias == rid), rid)
    # Вызывается под замком журнала. Держатель захватил замок попытки до
    # записи model_send. После аварийного завершения процесса ОС освободит замок.
    try:
        with live_attempt(ctx, rid):
            return False
    except OpError as err:
        if err.code != "dependency_unavailable":
            raise
        return True


def require_idle(ctx, unknown, st):
    for row in unknown:
        if row["status"] == "no_outcome_recorded" and is_live(ctx, row["review_id"], st):
            raise OpError("dependency_unavailable", "модельный запрос выполняется",
                          dict(status="in_progress", review_id=row["review_id"]))


def receipt(st, scope, target, rid):
    if not st.ok:
        raise OpError("operation_incomplete", "журнал проверок повреждён")
    if not any(row["review_id"] == rid for row in unknown_outcomes(st, scope, target)):
        return None
    state = next(r for r in reversed(st.records) if r.get("review_id") == rid
                 and r.get("event") in ("model_outcome", "model_send"))
    return dict(scope=scope, target_id=target, review_id=rid, state_version=state["sha256"])


def direct_retry(ctx, st, scope, task_id, presented, permission):
    unknown = unknown_outcomes(st, scope, task_id)
    require_idle(ctx, unknown, st)
    if not unknown and presented is None and permission is None:
        return {}
    if not isinstance(presented, dict) or not isinstance(permission, str) or not permission.strip():
        raise OpError("outcome_unknown", "нужны квитанция review_status и новое разрешение "
                      "владельца на эту попытку", unknown)
    rid = presented.get("review_id")
    if receipt(st, scope, task_id, rid) != presented:
        raise OpError("version_conflict", "квитанция повтора не соответствует состоянию", unknown)
    return dict(retry_of=[rid], retry_receipt=presented, retry_owner_statement=permission)
