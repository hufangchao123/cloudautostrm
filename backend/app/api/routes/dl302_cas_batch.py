"""CAS 多选批量删除独立路由模块（挂载在 `/api/dl302`，路由层零直查 DB）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions_scoped
from app.core.errors import bad_request
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_WRITE
from app.db.session import get_db, session_scope
from app.services import audit, core_client

router = APIRouter()


class DL302CasAssetBatchDeleteIn(BaseModel):
    store_rel_paths: list[str] = Field(default_factory=list, max_length=200)
    delete_remote_replicas: bool = False
    dry_run: bool = True


def _run_with_optional_override_db(request: Request, fn):
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_get_db = overrides.get(get_db)
    if callable(override_get_db):
        gen = override_get_db()
        db = next(gen)
        try:
            return fn(db)
        finally:
            next(gen, None)
    return fn(None)


@router.post("/cas/assets/batch-delete", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_dl302_cas_assets_batch_delete(
    request: Request,
    payload: DL302CasAssetBatchDeleteIn,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, object]:
    """多选批量预演或删除指定 `.cas` 清单与备源台账（空数组严格返回 0 条、上限 200 条、绝不碰主盘原片）。"""
    try:
        res = _run_with_optional_override_db(
            request,
            lambda db: core_client.batch_delete_cas_assets(
                db,
                store_rel_paths=payload.store_rel_paths,
                delete_remote_replicas=bool(payload.delete_remote_replicas),
                dry_run=bool(payload.dry_run),
            ),
        )
    except ValueError as exc:
        raise bad_request("CAS_BATCH_DELETE_INVALID", str(exc)) from exc

    if not payload.dry_run and int(res.get("deleted_manifests") or 0) > 0:
        with session_scope(auto_commit=True) as adb:
            audit.write_audit_log(
                adb,
                actor_user_id=current.user.id,
                action="dl302.cas.batch_delete",
                target_type="cas_assets",
                target_id=f"batch:{len(payload.store_rel_paths)}",
                ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                success=True,
                detail=(
                    f"requested={res.get('requested_count', 0)} deleted={res.get('deleted_manifests', 0)} "
                    f"replicas={res.get('replicas_marked_deleted', 0)} remote_deleted={res.get('remote_deleted', 0)}"
                ),
            )
    return res
