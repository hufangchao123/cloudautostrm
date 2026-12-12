"""同步任务路由专用数据库查询与状态快照聚合服务。"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.models.drive_account import DriveAccount
from app.models.sync_execution import SyncExecution
from app.models.sync_execution_file import SyncExecutionFile
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task

logger = logging.getLogger(__name__)


def build_sync_task_account_map(db: Session, rows: list[SyncTask]) -> dict[int, dict[str, object]]:
    account_ids: set[int] = set()
    for item in rows:
        for raw in (getattr(item, "source_account_id", None), getattr(item, "target_account_id", None)):
            try:
                if raw is not None:
                    account_ids.add(int(raw))
            except (TypeError, ValueError) as exc:
                logger.debug("skip invalid sync_task account_id=%r: %s", raw, exc)
                continue
    if not account_ids:
        return {}
    accounts = db.execute(select(DriveAccount).where(DriveAccount.id.in_(sorted(account_ids)))).scalars().all()
    return {
        int(item.id): {
            "account_id": int(item.id),
            "account_name": str(getattr(item, "name", "") or "").strip() or None,
            "drive_type": str(getattr(item, "drive_type", "") or "").strip() or None,
        }
        for item in accounts
    }


def get_sync_execution_for_task(db: Session, *, sync_task_id: int, sync_execution_id: int) -> SyncExecution | None:
    return (
        db.execute(
            select(SyncExecution).where(
                SyncExecution.id == int(sync_execution_id),
                SyncExecution.sync_task_id == int(sync_task_id),
            )
        )
        .scalars()
        .first()
    )


def load_sync_task_drama_links_map(db: Session, sync_task_uids: list[str]) -> dict[str, list[str]]:
    if not sync_task_uids:
        return {}
    links = (
        db.execute(
            select(SyncTaskDramaLink)
            .join(Task, SyncTaskDramaLink.task_uid == Task.task_uid)
            .where(SyncTaskDramaLink.sync_task_uid.in_(sync_task_uids))
        )
        .scalars()
        .all()
    )
    mapping: dict[str, list[str]] = {}
    for it in links:
        mapping.setdefault(str(it.sync_task_uid), []).append(str(it.task_uid))
    return mapping


def list_linked_drama_task_uids(db: Session, sync_task_uid: str) -> list[str]:
    linked = (
        db.execute(
            select(SyncTaskDramaLink.task_uid)
            .join(Task, SyncTaskDramaLink.task_uid == Task.task_uid)
            .where(SyncTaskDramaLink.sync_task_uid == str(sync_task_uid))
        )
        .scalars()
        .all()
    )
    return [str(x) for x in linked if x]


def load_sync_tasks_execution_snapshots(
    db: Session,
    task_ids: list[int],
) -> tuple[dict[int, int], dict[int, dict[str, Any]]]:
    running_map: dict[int, int] = {}
    latest_map: dict[int, dict[str, Any]] = {}
    if not task_ids:
        return running_map, latest_map
    recent_execs = (
        db.execute(
            select(SyncExecution)
            .where(SyncExecution.sync_task_id.in_(task_ids))
            .order_by(SyncExecution.started_at.desc(), SyncExecution.id.desc())
        )
        .scalars()
        .all()
    )
    for ex in recent_execs:
        tid = int(ex.sync_task_id)
        if ex.status == "running" and ex.finished_at is None and tid not in running_map:
            running_map[tid] = int(ex.id)
        if tid not in latest_map:
            st: dict[str, Any] = {}
            if ex.stats_json:
                try:
                    parsed = json.loads(ex.stats_json)
                    if isinstance(parsed, dict):
                        st = parsed
                except Exception as exc:
                    logger.debug("parse latest sync execution stats failed id=%s err=%s", ex.id, exc)
            latest_map[tid] = {
                "id": int(ex.id),
                "status": str(ex.status or ""),
                "stage": ex.stage,
                "started_at": ex.started_at.isoformat() if ex.started_at else None,
                "finished_at": ex.finished_at.isoformat() if ex.finished_at else None,
                "total_files": int(st.get("total_files", 0) or 0),
                "done_files": int(st.get("done_files", 0) or 0),
                "copied_files": int(st.get("copied_files", 0) or 0),
                "deleted_files": int(st.get("deleted_files", 0) or 0),
                "skipped_files": int(st.get("skipped_files", 0) or 0),
                "failed_files": int(st.get("failed_files", 0) or 0),
                "total_bytes": int(st.get("total_bytes", 0) or 0),
                "done_bytes": int(st.get("done_bytes", 0) or 0),
                "source_deleted_files": int(st.get("source_deleted_files", 0) or 0),
                "message": ex.message,
            }
    return running_map, latest_map


def get_drive_account_by_name(db: Session, account_name: str) -> DriveAccount | None:
    return db.execute(select(DriveAccount).where(DriveAccount.name == str(account_name))).scalars().first()


def find_running_sync_execution(db: Session, sync_task_id: int) -> SyncExecution | None:
    return (
        db.execute(
            select(SyncExecution)
            .where(
                SyncExecution.sync_task_id == int(sync_task_id),
                SyncExecution.status == "running",
                SyncExecution.finished_at.is_(None),
            )
            .order_by(SyncExecution.started_at.desc())
        )
        .scalars()
        .first()
    )


def resolve_retry_failed_paths(db: Session, sync_task_id: int, retry_execution_id: int) -> list[str]:
    """v2.40.0: 从指定历史执行中提取所有失败文件路径，用于一键仅重试失败文件。"""
    exe = get_sync_execution_for_task(db, sync_task_id=sync_task_id, sync_execution_id=retry_execution_id)
    if exe is None:
        raise ApiError(code="SYNC_EXECUTION_NOT_FOUND", message="未找到要重试的历史执行记录", http_status=404)
    rows = (
        db.execute(
            select(SyncExecutionFile.path).where(
                SyncExecutionFile.sync_execution_id == int(retry_execution_id),
                SyncExecutionFile.status == "failed",
            )
        )
        .scalars()
        .all()
    )
    paths = [str(p).strip() for p in rows if str(p or "").strip()]
    if not paths:
        raise ApiError(code="SYNC_NO_FAILED_FILES", message="该次执行没有失败的文件需要重试", http_status=400)
    return paths
