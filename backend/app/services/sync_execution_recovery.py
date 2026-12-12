from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.sync_execution import SyncExecution
from app.models.sync_task_lock import SyncTaskLock


logger = logging.getLogger(__name__)


def _load_execution_stats(execution: SyncExecution) -> dict[str, Any]:
    raw = str(getattr(execution, "stats_json", "") or "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except Exception as _exc:
        logger.debug("handled exception at services/sync_execution_recovery.py:35: %s", _exc)
        return {}
    return payload if isinstance(payload, dict) else {}


def get_sync_execution_dl302_task_id(execution: SyncExecution) -> str:
    stats = _load_execution_stats(execution)
    return str(stats.get("dl302_task_id") or "").strip()


def refresh_running_sync_execution(db: Session, execution: SyncExecution, *, try_cancel: bool = False) -> bool:
    """内置 Go dl302 已移除；运行中孤儿任务交由调用方按重启/超时统一收敛为 aborted。"""
    _ = (db, execution, try_cancel)
    return False


def recover_running_sync_executions_on_startup(db: Session) -> int:
    rows = (
        db.execute(select(SyncExecution).where(SyncExecution.status == "running", SyncExecution.finished_at.is_(None)))
        .scalars()
        .all()
    )
    if not rows:
        return 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for r in rows:
        if refresh_running_sync_execution(db, r, try_cancel=True):
            continue
        r.status = "aborted"
        r.stage = "aborted"
        r.finished_at = now
        r.heartbeat_at = now
        r.message = "aborted: server restarted"
    return len(rows)


def abort_stale_running_sync_executions(db: Session, *, threshold_seconds: int) -> int:
    threshold = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=int(threshold_seconds))
    rows = (
        db.execute(select(SyncExecution).where(SyncExecution.status == "running", SyncExecution.finished_at.is_(None)))
        .scalars()
        .all()
    )
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    n = 0
    for r in rows:
        ts = r.heartbeat_at or r.started_at
        if ts and ts > threshold:
            continue
        if refresh_running_sync_execution(db, r, try_cancel=True):
            n += 1
            continue
        r.status = "aborted"
        r.stage = "aborted"
        r.finished_at = now
        r.heartbeat_at = now
        r.message = "aborted: stale (no heartbeat > 2h)"
        n += 1
    return n


def release_all_sync_task_locks_on_startup(db: Session) -> int:
    ids = db.execute(select(SyncTaskLock.sync_task_id)).scalars().all()
    if not ids:
        return 0
    db.execute(delete(SyncTaskLock))
    return len(ids)
