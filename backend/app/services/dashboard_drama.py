from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services.task_scheduler import get_or_create_task_scheduler_setting
import logging
logger = logging.getLogger(__name__)


def _safe_json_object(value: str | None) -> dict:
    if not value:
        return {}
    try:
        data = json.loads(value)
    except (TypeError, ValueError) as _exc:
        logger.debug("handled exception at services/dashboard_drama.py:20: %s", _exc)
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_weekdays(value: object) -> list[int]:
    arr = value if isinstance(value, list) else []
    days: list[int] = []
    for item in arr:
        try:
            n = int(item)
        except (TypeError, ValueError) as _exc:
            logger.debug("handled exception at services/dashboard_drama.py:31: %s", _exc)
            continue
        if 1 <= n <= 7:
            days.append(n)
    return sorted(set(days))


def _daterange(start: date, end: date) -> list[date]:
    if start > end:
        return []
    days: list[date] = []
    cursor = start
    while cursor <= end:
        days.append(cursor)
        cursor = cursor + timedelta(days=1)
    return days


def _query_drama_execution_aggregates(
    db: Session,
    *,
    since: datetime,
    month_start: datetime,
    start_day: date,
    end_day: date,
) -> tuple[dict[str, int | float], dict[str, dict[str, object]], list[dict]]:
    trend_map: dict[str, dict[str, object]] = {
        d.isoformat(): {"total": 0, "success": 0, "failed": 0, "skipped": 0, "dur_sum": 0.0, "dur_cnt": 0}
        for d in _daterange(start_day, end_day)
    }

    execution_total = 0
    execution_success = 0
    execution_failed = 0
    execution_skipped = 0
    duration_sum = 0.0
    duration_count = 0
    monthly_success_count = 0

    # 仅投影聚合所需的 3 个标量列，完全跳过 run_log / tree_summary / adapter_snapshot 等大字段及 ORM 实例化
    exec_stmt = (
        select(TaskExecution.status, TaskExecution.started_at, TaskExecution.finished_at)
        .join(Task, Task.id == TaskExecution.task_id)
        .where(Task.task_type == "drama", TaskExecution.started_at >= since)
    )
    for raw_status, started_at, finished_at in db.execute(exec_stmt):
        status = str(raw_status or "").strip().lower()
        execution_total += 1
        if status == "success":
            execution_success += 1
        elif status == "skipped":
            execution_skipped += 1
        else:
            execution_failed += 1

        day_key = started_at.date().isoformat()
        bucket = trend_map.get(day_key)
        if bucket is not None:
            bucket["total"] = int(bucket["total"]) + 1
            if status == "success":
                bucket["success"] = int(bucket["success"]) + 1
            elif status == "skipped":
                bucket["skipped"] = int(bucket["skipped"]) + 1
            else:
                bucket["failed"] = int(bucket["failed"]) + 1

        if finished_at is not None:
            delta = (finished_at - started_at).total_seconds()
            if 0 <= delta < 172800:
                duration_sum += float(delta)
                duration_count += 1
                if bucket is not None:
                    bucket["dur_sum"] = float(bucket["dur_sum"]) + float(delta)
                    bucket["dur_cnt"] = int(bucket["dur_cnt"]) + 1

        if status == "success" and started_at >= month_start:
            monthly_success_count += 1

    fail_rows = db.execute(
        select(
            TaskExecution.task_id,
            Task.taskname,
            TaskExecution.status,
            TaskExecution.started_at,
            TaskExecution.stage,
            TaskExecution.message,
        )
        .join(Task, Task.id == TaskExecution.task_id)
        .where(
            Task.task_type == "drama",
            TaskExecution.started_at >= since,
            func.lower(func.trim(TaskExecution.status)) == "failed",
        )
        .order_by(TaskExecution.started_at.desc(), TaskExecution.id.desc())
        .limit(12)
    ).all()

    recent_failures = [
        {
            "task_id": int(task_id),
            "taskname": str(taskname or "").strip() or f"任务 #{task_id}",
            "status": str(raw_status or "").strip().lower(),
            "started_at": started_at,
            "stage": str(stage or "").strip() or None,
            "message": str(message or "").strip() or None,
        }
        for task_id, taskname, raw_status, started_at, stage, message in fail_rows
    ]

    totals: dict[str, int | float] = {
        "execution_total": execution_total,
        "execution_success": execution_success,
        "execution_failed": execution_failed,
        "execution_skipped": execution_skipped,
        "duration_sum": duration_sum,
        "duration_count": duration_count,
        "monthly_success_count": monthly_success_count,
    }
    return totals, trend_map, recent_failures


def build_drama_overview(db: Session, *, days: int = 30) -> dict:
    try:
        window_days = int(days)
    except (TypeError, ValueError):
        window_days = 30
    window_days = max(1, min(365, window_days))

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    since = now_utc - timedelta(days=window_days)
    month_start = datetime(now_utc.year, now_utc.month, 1)

    scheduler = get_or_create_task_scheduler_setting(db)
    task_rows = db.execute(
        select(Task.enabled, Task.tmdb_id, Task.shareurl_ban, Task.extra_json)
        .where(Task.task_type == "drama")
        .order_by(Task.id.asc())
    ).all()

    enabled_task_count = 0
    tmdb_bound_count = 0
    banned_count = 0
    unknown_schedule_count = 0

    for enabled, tmdb_id, shareurl_ban, extra_json in task_rows:
        if enabled:
            enabled_task_count += 1
        if tmdb_id is not None:
            tmdb_bound_count += 1
        if str(shareurl_ban or "").strip():
            banned_count += 1

        if enabled and tmdb_id is None:
            extra = _safe_json_object(extra_json)
            runweek = _normalize_weekdays(extra.get("runweek"))
            if not runweek:
                unknown_schedule_count += 1

    start_day = since.date()
    end_day = now_utc.date()
    totals, trend_map, recent_failures = _query_drama_execution_aggregates(
        db,
        since=since,
        month_start=month_start,
        start_day=start_day,
        end_day=end_day,
    )
    execution_total = int(totals["execution_total"])
    execution_success = int(totals["execution_success"])
    execution_failed = int(totals["execution_failed"])
    execution_skipped = int(totals["execution_skipped"])
    duration_sum = float(totals["duration_sum"])
    duration_count = int(totals["duration_count"])
    monthly_success_count = int(totals["monthly_success_count"])

    trend: list[dict] = []
    for d in _daterange(start_day, end_day):
        key = d.isoformat()
        bucket = trend_map.get(key) or {}
        dur_cnt = int(bucket.get("dur_cnt") or 0)
        dur_sum = float(bucket.get("dur_sum") or 0.0)
        trend.append(
            {
                "date": key,
                "total": int(bucket.get("total") or 0),
                "success": int(bucket.get("success") or 0),
                "failed": int(bucket.get("failed") or 0),
                "skipped": int(bucket.get("skipped") or 0),
                "avg_duration_s": round(dur_sum / dur_cnt, 2) if dur_cnt > 0 else None,
            }
        )

    effective_total = execution_success + execution_failed
    success_rate = round(execution_success / effective_total, 4) if effective_total > 0 else None
    avg_duration_s = round(duration_sum / duration_count, 2) if duration_count > 0 else None

    return {
        "scheduler": {
            "enabled": bool(scheduler.enabled),
            "crontab": str(scheduler.crontab),
            "timezone": str(scheduler.timezone),
        },
        "summary": {
            "task_count": len(task_rows),
            "enabled_task_count": enabled_task_count,
            "tmdb_bound_count": tmdb_bound_count,
            "banned_count": banned_count,
            "unknown_schedule_count": unknown_schedule_count,
            "monthly_success_count": monthly_success_count,
            "window_days": window_days,
            "execution_total": execution_total,
            "execution_success": execution_success,
            "execution_failed": execution_failed,
            "execution_skipped": execution_skipped,
            "success_rate": success_rate,
            "avg_duration_s": avg_duration_s,
        },
        "trend": trend,
        "recent_failures": recent_failures,
        "updated_at": now_utc,
    }
