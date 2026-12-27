"""Допуск к повторной отправке. Журнал читается под блокировкой журнала."""
from .errors import OpError
from .fsutil import file_lock, lock_path_for
from .journal import unknown_outcomes


def live_attempt(ctx, rid):
    return file_lock(lock_path_for(ctx.root, f"paid-{rid}"), timeout=0)


def is_live(ctx, rid):
    # Вызывается под замком журнала. Держатель захватил замок попытки до
    # записи model_send. После аварийного завершения процесса ОС освободит замок.
    try:
        with live_attempt(ctx, rid):
            return False
    except OpError as err:
        if err.code != "dependency_unavailable":
            raise
        return True


def require_idle(ctx, unknown):
    for row in unknown:
        if row["status"] == "no_outcome_recorded" and is_live(ctx, row["review_id"]):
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
    require_idle(ctx, unknown)
    if not unknown and presented is None and permission is None:
        return {}
    if not isinstance(presented, dict) or not isinstance(permission, str) or not permission.strip():
        raise OpError("outcome_unknown", "нужны квитанция review_status и новое разрешение "
                      "владельца на эту попытку", unknown)
    rid = presented.get("review_id")
    if receipt(st, scope, task_id, rid) != presented:
        raise OpError("version_conflict", "квитанция повтора не соответствует состоянию", unknown)
    return dict(retry_of=[rid], retry_receipt=presented, retry_owner_statement=permission)


def verify_grants(ctx, st, task_id):
    unknown = unknown_outcomes(st, "verify", task_id)
    require_idle(ctx, unknown)
    ids = {u["review_id"] for u in unknown}
    grants = {r["retry_receipt"]["review_id"]: r["sha256"] for r in st.records
              if r.get("event") == "extension" and r.get("scope") == "verify"
              and r.get("target_id") == task_id and r.get("retry_receipt")
              and r["retry_receipt"]["review_id"] in ids
              and receipt(st, "verify", task_id, r["retry_receipt"]["review_id"]) == r["retry_receipt"]}
    if ids - grants.keys():
        raise OpError("outcome_unknown", "нужны review_status и review_extend для неизвестной "
                      "попытки", [u for u in unknown if u["review_id"] not in grants])
    return dict(retry_of=list(grants), retry_extensions=list(grants.values())) if grants else {}
