"""Telegram 机器人与群组监控运行日志查询服务。"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.operation_log import OperationLog
from app.services.telegram_bot.config import sanitize_telegram_error

logger = logging.getLogger(__name__)


def list_telegram_operation_logs(db: Session, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            select(OperationLog)
            .where(OperationLog.module == "telegram")
            .order_by(OperationLog.id.desc())
            .limit(int(limit))
        ).all()
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        dt = r.started_at or r.finished_at
        created = dt.isoformat() + "Z" if dt else None
        if created and created.endswith("+00:00Z"):
            created = created[:-7] + "Z"
        detail_obj: dict[str, Any] = {}
        if r.detail_json:
            try:
                parsed = json.loads(r.detail_json)
                if isinstance(parsed, dict):
                    detail_obj = parsed
            except Exception as exc:
                logger.debug("parse telegram log detail_json failed id=%s: %s", r.id, exc)
        items.append(
            {
                "id": int(r.id),
                "created_at": created,
                "action": str(r.action or ""),
                "status": str(r.status or ""),
                "trigger": str(r.trigger or ""),
                "summary": sanitize_telegram_error(r.summary),
                "error_message": sanitize_telegram_error(r.error_message) or None,
                "detail": detail_obj,
            }
        )
    return items
