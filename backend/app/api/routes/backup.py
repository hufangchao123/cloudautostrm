"""F-043 备份与恢复 + F-050 配置即代码 + F-048 安全状态 API（挂载在 `/api/backup`）。"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, File, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_scoped,
    require_permissions,
    require_permissions_scoped,
)
from app.core.errors import bad_request, forbidden, not_found
from app.core.net_safety import get_client_ip
from app.core.permissions import AUDIT_READ, TASK_READ, TASK_WRITE, USER_WRITE
from app.db.session import get_db, session_scope
from app.services import audit, backup_scheduler, backup_upload
from app.services import backup_restore as service

router = APIRouter()


class BackupCreateIn(BaseModel):
    tag: str | None = Field(default=None, max_length=24)
    include_secrets: bool = False
    confirm: bool = False


class BackupRestoreIn(BaseModel):
    dry_run: bool = False
    mode: Literal["config_only", "full_database"] = "config_only"
    confirm: bool = False


class ConfigImportIn(BaseModel):
    config: dict[str, Any]
    dry_run: bool = True


@router.get("/list", dependencies=[Depends(require_permissions(AUDIT_READ))])
def list_backups(current: CurrentUser = Depends(get_current_user)):
    return {"items": service.list_backup_snapshots()}


@router.post("/create", dependencies=[Depends(require_permissions(USER_WRITE))])
def create_backup(
    request: Request,
    payload: BackupCreateIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """R2-85: 创建备份快照属于落盘副作用操作，必须显式传 `{"confirm": true}`，拒绝空 body 误触。"""
    if payload is None or not bool(payload.confirm):
        raise bad_request("BACKUP_CONFIRM_REQUIRED", "创建备份快照必须显式传入 confirm=true")
    body = payload
    res = service.create_backup_snapshot(db, tag=body.tag, include_secrets=body.include_secrets)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="backup.create",
        target_type="backup",
        target_id=res["filename"],
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return res


def _write_backup_upload_audit(
    request: Request,
    *,
    actor_user_id: int,
    filename: str,
    size_bytes: int,
    file_count: int,
) -> None:
    """短会话写入 backup.upload 审计日志（兼容测试 dependency_overrides[get_db]，严禁长 I/O 占池）。"""
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_get_db = overrides.get(get_db)
    if callable(override_get_db):
        gen = override_get_db()
        db = next(gen)
        try:
            audit.write_audit_log(
                db,
                actor_user_id=actor_user_id,
                action="backup.upload",
                target_type="backup",
                target_id=filename,
                ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                success=True,
                detail=f"size={size_bytes} files={file_count}",
            )
            db.commit()
        finally:
            next(gen, None)
        return
    with session_scope(auto_commit=True) as adb:
        audit.write_audit_log(
            adb,
            actor_user_id=actor_user_id,
            action="backup.upload",
            target_type="backup",
            target_id=filename,
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"size={size_bytes} files={file_count}",
        )


@router.post("/upload", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
async def upload_backup_zip(
    request: Request,
    file: UploadFile = File(...),
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """受权上传本地 .zip 备份快照至受管备份目录（长 I/O 零 get_db、线程池校验落盘、流式解压上限、manifest.json 与结构强检）。"""
    max_bytes = backup_upload.MAX_BACKUP_UPLOAD_BYTES
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise bad_request("BACKUP_UPLOAD_TOO_LARGE", f"备份文件超过上限（最大 {max_bytes // (1024 * 1024)} MB）")
        chunks.append(chunk)
    raw = b"".join(chunks)
    try:
        res = await asyncio.to_thread(
            backup_upload.save_uploaded_backup_zip,
            original_filename=file.filename or "",
            content=raw,
        )
    except ValueError as exc:
        raise bad_request("BACKUP_UPLOAD_INVALID", str(exc)) from exc
    await asyncio.to_thread(
        _write_backup_upload_audit,
        request,
        actor_user_id=current.user.id,
        filename=res["filename"],
        size_bytes=int(res["size_bytes"]),
        file_count=len(res.get("files") or []),
    )
    return res


@router.get("/{filename}/download", dependencies=[Depends(require_permissions(USER_WRITE))])
def download_backup(filename: str, current: CurrentUser = Depends(get_current_user)):
    try:
        target = service.validate_backup_filename(filename)
    except ValueError as exc:
        raise bad_request("BACKUP_FILENAME_INVALID", str(exc)) from exc
    if not target.exists():
        raise not_found("BACKUP_NOT_FOUND", "备份文件不存在")
    return FileResponse(path=str(target), filename=target.name, media_type="application/zip")


@router.post("/{filename}/restore", dependencies=[Depends(require_permissions(USER_WRITE))])
def restore_backup(
    filename: str,
    request: Request,
    payload: BackupRestoreIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    body = payload or BackupRestoreIn()
    try:
        res = service.restore_backup_snapshot(
            db,
            filename,
            dry_run=body.dry_run,
            mode=body.mode,
            confirm=body.confirm,
        )
    except FileNotFoundError as exc:
        raise not_found("BACKUP_NOT_FOUND", str(exc)) from exc
    except ValueError as exc:
        raise bad_request("BACKUP_RESTORE_INVALID", str(exc)) from exc
    if not body.dry_run:
        if body.mode != "full_database":
            audit.write_audit_log(
                db,
                actor_user_id=current.user.id,
                action="backup.restore",
                target_type="backup",
                target_id=filename,
                ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                success=True,
            )
            db.commit()
    return res


@router.delete("/{filename}", dependencies=[Depends(require_permissions(USER_WRITE))])
def delete_backup(
    filename: str,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        target = service.validate_backup_filename(filename)
    except ValueError as exc:
        raise bad_request("BACKUP_FILENAME_INVALID", str(exc)) from exc
    if not target.exists():
        raise not_found("BACKUP_NOT_FOUND", "备份文件不存在")
    target.unlink()
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="backup.delete",
        target_type="backup",
        target_id=filename,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return {"ok": True, "deleted": filename}


@router.get("/config-export", dependencies=[Depends(require_permissions(AUDIT_READ))])
def export_config(
    include_secrets: bool = Query(default=False),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    if include_secrets and USER_WRITE not in (current.permissions or set()):
        raise forbidden("AUTH_FORBIDDEN", "导出含敏感凭据的配置需要管理员权限（user:write）")
    return service.export_declarative_config(db, include_secrets=include_secrets)


@router.post("/config-import", dependencies=[Depends(require_permissions(USER_WRITE))])
def import_config(
    request: Request,
    payload: ConfigImportIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        res = service.import_declarative_config(db, payload.config, dry_run=payload.dry_run)
    except ValueError as exc:
        raise bad_request("CONFIG_IMPORT_INVALID", str(exc)) from exc
    if not payload.dry_run:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="backup.config_import",
            target_type="system_config",
            target_id="declarative",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
        )
        db.commit()
    return res


@router.get("/security-status", dependencies=[Depends(require_permissions(AUDIT_READ))])
def security_status(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    return service.get_security_status(db)


class BackupScheduleUpdateIn(BaseModel):
    enabled: bool | None = None
    hour: int | None = Field(default=None, ge=0, le=23)
    minute: int | None = Field(default=None, ge=0, le=59)
    keep: int | None = Field(default=None, ge=1, le=60)
    include_secrets: bool | None = None


@router.get("/schedule", dependencies=[Depends(require_permissions(TASK_READ))])
def get_backup_schedule(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """T20 / R2-117 / R2-135: 查询内置定时备份计划（含旧版 include_secrets=true 历史行自动收敛，默认每日 04:50，保留最近 7 份自动备份）。"""
    if backup_scheduler.migrate_legacy_backup_schedule_secrets(db):
        db.commit()
    return backup_scheduler.get_backup_schedule_status(db)


@router.put("/schedule", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_backup_schedule(
    request: Request,
    payload: BackupScheduleUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """T20 / R2-117: 更新内置定时备份计划并热重载 APScheduler daily_backup 任务（hour/minute 为 Asia/Shanghai 本地时间 / 北京时间）。"""
    if payload.include_secrets is True and USER_WRITE not in set(current.permissions or []):
        raise forbidden("AUTH_FORBIDDEN", "开启含凭据定时备份需要管理员权限（user:write）")
    cfg = backup_scheduler.save_backup_schedule_config(db, payload.model_dump(exclude_none=True))
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        task_scheduler_manager.apply_backup_schedule_job(cfg)
    except Exception as exc:
        raise bad_request("BACKUP_SCHEDULE_RELOAD_FAILED", f"重载定时备份任务失败：{exc}") from exc
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="backup.schedule.update",
        target_type="backup_schedule",
        target_id="daily_backup",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"enabled={cfg['enabled']} {cfg['hour']:02d}:{cfg['minute']:02d} keep={cfg['keep']}",
    )
    db.commit()
    return backup_scheduler.get_backup_schedule_status(db)
