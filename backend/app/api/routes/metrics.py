"""F-047 指标导出 API：保留 `/api/metrics` JSON 快照并支持 Prometheus 文本格式（`?format=prometheus` 或 `/api/metrics/prometheus`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.metrics import metrics_store
from app.core.permissions import TASK_READ
from app.db.session import get_db
from app.services.metrics_export import build_prometheus_text

router = APIRouter()


@router.get("/metrics", dependencies=[Depends(require_permissions(TASK_READ))])
def metrics(
    request: Request,
    format: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> Any:
    accept = str(request.headers.get("accept") or "").lower()
    if (format and format.strip().lower() == "prometheus") or ("text/plain" in accept and "application/json" not in accept):
        return PlainTextResponse(build_prometheus_text(db), media_type="text/plain; version=0.0.4; charset=utf-8")
    return {"metrics": metrics_store.snapshot()}


@router.get("/metrics/prometheus", dependencies=[Depends(require_permissions(TASK_READ))])
def metrics_prometheus(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    return PlainTextResponse(build_prometheus_text(db), media_type="text/plain; version=0.0.4; charset=utf-8")
