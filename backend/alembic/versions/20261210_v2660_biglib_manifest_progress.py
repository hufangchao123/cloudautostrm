"""v2.66.0: 百万级大库 DB Manifest (`strm_manifest_entries`) 与追剧物化进度索引 (`drama_episode_progress_index`) 双库迁移。

Revision ID: 20261210_v2660_biglib_manifest_progress
Revises: 20261210_v2630_perf_indexes
Create Date: 2026-12-10 20:30:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261210_v2660_biglib_manifest_progress"
down_revision = "20261210_v2630_perf_indexes"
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

    if not _table_exists(insp, "strm_manifest_entries"):
        op.create_table(
            "strm_manifest_entries",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("root_key", sa.String(length=128), nullable=False),
            sa.Column("mode", sa.String(length=32), nullable=False),
            sa.Column("rel_path_hash", sa.String(length=64), nullable=False),
            sa.Column("rel_path", sa.String(length=2048).with_variant(sa.String(length=750), "mysql"), nullable=False),
            sa.Column("url_hash", sa.String(length=64), nullable=False),
            sa.Column("account_id", sa.Integer(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("root_key", "mode", "rel_path_hash", name="uq_strm_manifest_root_mode_relhash"),
        )
    if not _index_exists(insp, "strm_manifest_entries", "ix_strm_manifest_root_mode_acc"):
        op.create_index(
            "ix_strm_manifest_root_mode_acc",
            "strm_manifest_entries",
            ["root_key", "mode", "account_id"],
            unique=False,
        )
    if not _index_exists(insp, "strm_manifest_entries", "ix_strm_manifest_root_mode_updated"):
        op.create_index(
            "ix_strm_manifest_root_mode_updated",
            "strm_manifest_entries",
            ["root_key", "mode", "updated_at"],
            unique=False,
        )

    if not _table_exists(insp, "drama_episode_progress_index"):
        op.create_table(
            "drama_episode_progress_index",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("account_id", sa.Integer(), nullable=True),
            sa.Column("season", sa.Integer(), nullable=False),
            sa.Column("episode", sa.Integer(), nullable=False),
            sa.Column("content_variant", sa.String(length=32), server_default="main", nullable=False),
            sa.Column("quality_rank", sa.Integer(), server_default="1", nullable=False),
            sa.Column("file_size", sa.BigInteger(), nullable=True),
            sa.Column("fid", sa.String(length=128), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "task_id",
                "season",
                "episode",
                "content_variant",
                name="uq_drama_ep_progress_task_se_variant",
            ),
        )
    if not _index_exists(insp, "drama_episode_progress_index", "ix_drama_ep_progress_task_acc"):
        op.create_index(
            "ix_drama_ep_progress_task_acc",
            "drama_episode_progress_index",
            ["task_id", "account_id"],
            unique=False,
        )
    if not _index_exists(insp, "drama_episode_progress_index", "ix_drama_ep_progress_task_se"):
        op.create_index(
            "ix_drama_ep_progress_task_se",
            "drama_episode_progress_index",
            ["task_id", "season", "episode"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _table_exists(insp, "drama_episode_progress_index"):
        op.drop_table("drama_episode_progress_index")
    if _table_exists(insp, "strm_manifest_entries"):
        op.drop_table("strm_manifest_entries")
