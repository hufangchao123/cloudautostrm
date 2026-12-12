"""v2.63.0: 纯索引幂等迁移（SQLite / MySQL 8.0 双库安全，零删列、零改语义）。

Revision ID: 20261210_v2630_perf_indexes
Revises: 20261210_add_media_replicas
Create Date: 2026-12-10 15:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261210_v2630_perf_indexes"
down_revision = "20261210_add_media_replicas"
branch_labels = None
depends_on = None

_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("drive_account_lsdir_cache", "ix_lsdir_cache_is_dir_name", ["is_dir", "name"]),
    ("drive_account_lsdir_cache", "ix_lsdir_cache_acc_dir_scanned", ["account_id", "is_dir", "scanned_at"]),
    ("task_executions", "ix_task_exec_task_started", ["task_id", "started_at"]),
    ("monitor_file_records", "ix_monitor_file_records_source_status", ["source_id", "status"]),
    ("monitor_organize_plan_items", "ix_monitor_plan_items_run_status", ["run_id", "status"]),
)


def _table_exists(insp: sa.Inspector, table_name: str) -> bool:
    return table_name in set(insp.get_table_names())


def _index_exists(insp: sa.Inspector, table_name: str, index_name: str) -> bool:
    if not _table_exists(insp, table_name):
        return False
    return any(idx.get("name") == index_name for idx in insp.get_indexes(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for table_name, index_name, cols in _INDEXES:
        if _table_exists(insp, table_name) and not _index_exists(insp, table_name, index_name):
            op.create_index(index_name, table_name, cols, unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for table_name, index_name, _cols in reversed(_INDEXES):
        if _table_exists(insp, table_name) and _index_exists(insp, table_name, index_name):
            op.drop_index(index_name, table_name=table_name)
