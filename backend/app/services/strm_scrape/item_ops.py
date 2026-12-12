"""STRM 刮削条目批量状态更新辅助服务。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.strm_scrape import StrmScrapeItem


def batch_lock_scrape_items(db: Session, *, item_ids: Sequence[int], locked: bool) -> int:
    valid_ids = sorted({int(x) for x in item_ids if isinstance(x, int) and x > 0})
    if not valid_ids:
        return 0
    res = db.execute(
        update(StrmScrapeItem)
        .where(StrmScrapeItem.id.in_(valid_ids))
        .values(locked=bool(locked))
    )
    return int(res.rowcount or 0)
