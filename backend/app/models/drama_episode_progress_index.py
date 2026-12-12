"""v2.66.0: 追剧分集物化进度索引表（消灭 LIKE 全表扫描 + GAP-08 一等 content_variant 隔离）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DramaEpisodeProgressIndex(Base):
    __tablename__ = "drama_episode_progress_index"
    __table_args__ = (
        UniqueConstraint(
            "task_id",
            "season",
            "episode",
            "content_variant",
            name="uq_drama_ep_progress_task_se_variant",
        ),
        Index("ix_drama_ep_progress_task_acc", "task_id", "account_id"),
        Index("ix_drama_ep_progress_task_se", "task_id", "season", "episode"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season: Mapped[int] = mapped_column(Integer, nullable=False)
    episode: Mapped[int] = mapped_column(Integer, nullable=False)
    content_variant: Mapped[str] = mapped_column(String(32), nullable=False, server_default="main")
    quality_rank: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["DramaEpisodeProgressIndex"]
