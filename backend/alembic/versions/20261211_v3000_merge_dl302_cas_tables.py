"""v3.0.0: 归并 `dl302.db` 3 张 CAS 表（`cas_hash_cache` / `dl302_cas_tasks` / `dl302_cas_task_items`）至主库。

Revision ID: 20261211_v3000_merge_dl302_cas_tables
Revises: 20261210_v2660_biglib_manifest_progress
Create Date: 2026-12-11 06:30:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261211_v3000_merge_dl302_cas_tables"
down_revision = "20261210_v2660_biglib_manifest_progress"
branch_labels = None
depends_on = None


def _table_exists(insp: sa.Inspector, table_name: str) -> bool:
    return table_name in set(insp.get_table_names())


def _index_exists(insp: sa.Inspector, table_name: str, index_name: str) -> bool:
    if not _table_exists(insp, table_name):
        return False
    return any(idx.get("name") == index_name for idx in insp.get_indexes(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not _table_exists(insp, "cas_hash_cache"):
        op.create_table(
            "cas_hash_cache",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("account_id", sa.Integer(), nullable=False),
            sa.Column("file_id", sa.String(length=128), server_default="", nullable=False),
            sa.Column("file_path_hash", sa.String(length=64), nullable=False),
            sa.Column("file_path", sa.String(length=2048).with_variant(sa.String(length=750), "mysql"), nullable=False),
            sa.Column("file_size", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("md5", sa.String(length=64), server_default="", nullable=False),
            sa.Column("sha1", sa.String(length=64), server_default="", nullable=False),
            sa.Column("sha256", sa.String(length=128), server_default="", nullable=False),
            sa.Column("pre_sha1", sa.String(length=64), server_default="", nullable=False),
            sa.Column("pre_md5", sa.String(length=64), server_default="", nullable=False),
            sa.Column("slice_md5", sa.String(length=64), server_default="", nullable=False),
            sa.Column("updated_at", sa.String(length=64), server_default="", nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("account_id", "file_path_hash", name="uq_cas_hash_cache_acc_path_hash"),
        )
    if not _index_exists(insp, "cas_hash_cache", "ix_cas_hash_cache_acc_fid_size"):
        op.create_index(
            "ix_cas_hash_cache_acc_fid_size",
            "cas_hash_cache",
            ["account_id", "file_id", "file_size"],
            unique=False,
        )
    if not _index_exists(insp, "cas_hash_cache", "ix_cas_hash_cache_size"):
        op.create_index(
            "ix_cas_hash_cache_size",
            "cas_hash_cache",
            ["file_size"],
            unique=False,
        )

    if not _table_exists(insp, "dl302_cas_tasks"):
        op.create_table(
            "dl302_cas_tasks",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.String(length=128), nullable=False),
            sa.Column("drive_type", sa.String(length=64), server_default="", nullable=False),
            sa.Column("account", sa.String(length=256), server_default="", nullable=False),
            sa.Column("base_path", sa.String(length=2048).with_variant(sa.String(length=750), "mysql"), server_default="", nullable=False),
            sa.Column("options_json", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
            sa.Column("total_items", sa.Integer(), server_default="0", nullable=False),
            sa.Column("done_items", sa.Integer(), server_default="0", nullable=False),
            sa.Column("failed_items", sa.Integer(), server_default="0", nullable=False),
            sa.Column("skipped_items", sa.Integer(), server_default="0", nullable=False),
            sa.Column("total_bytes", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("done_bytes", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("current_item_id", sa.Integer(), server_default="0", nullable=False),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.String(length=64), server_default="", nullable=False),
            sa.Column("updated_at", sa.String(length=64), server_default="", nullable=False),
            sa.Column("finished_at", sa.String(length=64), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("task_id", name="uq_dl302_cas_tasks_task_id"),
        )
    if not _index_exists(insp, "dl302_cas_tasks", "ix_dl302_cas_tasks_status"):
        op.create_index("ix_dl302_cas_tasks_status", "dl302_cas_tasks", ["status"], unique=False)
    if not _index_exists(insp, "dl302_cas_tasks", "ix_dl302_cas_tasks_drive_acc"):
        op.create_index("ix_dl302_cas_tasks_drive_acc", "dl302_cas_tasks", ["drive_type", "account"], unique=False)

    if not _table_exists(insp, "dl302_cas_task_items"):
        op.create_table(
            "dl302_cas_task_items",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.String(length=128), nullable=False),
            sa.Column("file_id", sa.String(length=128), server_default="", nullable=False),
            sa.Column("file_path", sa.String(length=2048).with_variant(sa.String(length=750), "mysql"), nullable=False),
            sa.Column("name", sa.String(length=512), server_default="", nullable=False),
            sa.Column("file_size", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
            sa.Column("stage", sa.String(length=64), server_default="", nullable=False),
            sa.Column("stage_done", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("stage_total", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("retry_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("error_class", sa.String(length=64), server_default="", nullable=False),
            sa.Column("rapid_drive_types", sa.String(length=256), server_default="", nullable=False),
            sa.Column("rapid_detail_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.String(length=64), server_default="", nullable=False),
            sa.Column("updated_at", sa.String(length=64), server_default="", nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    if not _index_exists(insp, "dl302_cas_task_items", "ix_dl302_cas_task_items_task_id"):
        op.create_index("ix_dl302_cas_task_items_task_id", "dl302_cas_task_items", ["task_id"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _table_exists(insp, "dl302_cas_task_items"):
        op.drop_table("dl302_cas_task_items")
    if _table_exists(insp, "dl302_cas_tasks"):
        op.drop_table("dl302_cas_tasks")
    if _table_exists(insp, "cas_hash_cache"):
        op.drop_table("cas_hash_cache")
