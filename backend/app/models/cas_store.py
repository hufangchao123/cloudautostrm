"""v3.0.0: 归并原 `dl302.db` 3 张 CAS 表至主库（SQLite + MySQL 8.0 双库兼容）。"""

from __future__ import annotations

from sqlalchemy import BigInteger, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CasHashCache(Base):
    __tablename__ = "cas_hash_cache"
    __table_args__ = (
        UniqueConstraint("account_id", "file_path_hash", name="uq_cas_hash_cache_acc_path_hash"),
        Index("ix_cas_hash_cache_acc_fid_size", "account_id", "file_id", "file_size"),
        Index("ix_cas_hash_cache_size", "file_size"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False)
    file_id: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    file_path_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    file_path: Mapped[str] = mapped_column(
        String(2048).with_variant(String(750), "mysql"),
        nullable=False,
    )
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    md5: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    sha1: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    sha256: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    pre_sha1: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    pre_md5: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    slice_md5: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")


class Dl302CasTask(Base):
    __tablename__ = "dl302_cas_tasks"
    __table_args__ = (
        UniqueConstraint("task_id", name="uq_dl302_cas_tasks_task_id"),
        Index("ix_dl302_cas_tasks_status", "status"),
        Index("ix_dl302_cas_tasks_drive_acc", "drive_type", "account"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    drive_type: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    account: Mapped[str] = mapped_column(String(256), nullable=False, server_default="")
    base_path: Mapped[str] = mapped_column(
        String(2048).with_variant(String(750), "mysql"),
        nullable=False,
        server_default="",
    )
    options_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    total_items: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    done_items: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failed_items: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    skipped_items: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    done_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    current_item_id: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    finished_at: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Dl302CasTaskItem(Base):
    __tablename__ = "dl302_cas_task_items"
    __table_args__ = (
        Index("ix_dl302_cas_task_items_task_id", "task_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    file_id: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    file_path: Mapped[str] = mapped_column(
        String(2048).with_variant(String(750), "mysql"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(512), nullable=False, server_default="")
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    stage: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    stage_done: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    stage_total: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_class: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    rapid_drive_types: Mapped[str] = mapped_column(String(256), nullable=False, server_default="")
    rapid_detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
