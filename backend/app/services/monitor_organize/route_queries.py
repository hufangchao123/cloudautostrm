"""监控整理路由专用数据库查询辅助服务。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, noload

from app.models.category_rule import CategoryRule
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_override import MonitorOrganizeOverride
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource


def get_drive_type_by_account_name(db: Session, account_name: str) -> str | None:
    if not account_name:
        return None
    return db.execute(select(DriveAccount.drive_type).where(DriveAccount.name == account_name)).scalar_one_or_none()


def list_drive_type_map(db: Session) -> dict[str, str]:
    return {
        str(n): str(dt)
        for n, dt in db.execute(select(DriveAccount.name, DriveAccount.drive_type)).all()
        if n
    }


def get_drive_account_by_name(db: Session, account_name: str) -> DriveAccount | None:
    if not account_name:
        return None
    return db.execute(select(DriveAccount).where(DriveAccount.name == account_name)).scalars().first()


def list_monitor_sources(db: Session) -> list[MonitorSource]:
    return list(db.scalars(select(MonitorSource).order_by(MonitorSource.id.asc())).all())


def list_monitor_organize_tasks(db: Session) -> list[MonitorOrganizeTask]:
    return list(db.scalars(select(MonitorOrganizeTask).order_by(MonitorOrganizeTask.id.asc())).all())


def latest_successful_dry_run(db: Session, task_id: int) -> MonitorOrganizeRun | None:
    return db.scalars(
        select(MonitorOrganizeRun)
        .where(
            MonitorOrganizeRun.task_id == int(task_id),
            MonitorOrganizeRun.mode == "dry_run",
            MonitorOrganizeRun.status.in_(("success", "partial")),
        )
        .order_by(MonitorOrganizeRun.id.desc())
        .limit(1)
    ).first()


def list_task_runs(db: Session, task_id: int, *, limit: int) -> list[MonitorOrganizeRun]:
    return list(
        db.scalars(
            select(MonitorOrganizeRun)
            .options(noload(MonitorOrganizeRun.items))
            .where(MonitorOrganizeRun.task_id == int(task_id))
            .order_by(MonitorOrganizeRun.id.desc())
            .limit(int(limit))
        ).all()
    )


def list_task_overrides(db: Session, task_id: int) -> list[MonitorOrganizeOverride]:
    return list(
        db.scalars(
            select(MonitorOrganizeOverride)
            .where(MonitorOrganizeOverride.task_id == int(task_id))
            .order_by(MonitorOrganizeOverride.id.desc())
        ).all()
    )


def list_all_category_rules(db: Session) -> list[CategoryRule]:
    return list(
        db.scalars(
            select(CategoryRule).order_by(
                CategoryRule.media_type.asc(),
                CategoryRule.sort_order.asc(),
                CategoryRule.id.asc(),
            )
        ).all()
    )
