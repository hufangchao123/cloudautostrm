"""CAS 2.0: 新增 media_replicas 统一副本账本表（SQLite / MySQL 8.0 双库幂等）。

Revision ID: 20261210_add_media_replicas
Revises: 20261208_mysql_dedup_unique_indexes
Create Date: 2026-12-10 12:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261210_add_media_replicas"
down_revision = "20261208_mysql_dedup_unique_indexes"
branch_labels = None
depends_on = None

_TABLE_NAME = "media_replicas"


def _table_exists(insp: sa.Inspector, table_name: str) -> bool:
    return table_name in set(insp.get_table_names())


def _index_exists(insp: sa.Inspector, table_name: str, index_name: str) -> bool:
    if not _table_exists(insp, table_name):
        return False
    return any(idx.get("name") == index_name for idx in insp.get_indexes(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    path_type = sa.String(length=2048).with_variant(sa.String(length=750), "mysql")

    if not _table_exists(insp, _TABLE_NAME):
        op.create_table(
            _TABLE_NAME,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("origin_account_id", sa.Integer(), nullable=False),
            sa.Column("origin_drive_type", sa.String(length=64), nullable=False),
            sa.Column("origin_rel_path", path_type, nullable=False),
            sa.Column("origin_path_hash", sa.String(length=64), nullable=False),
            sa.Column("replica_account_id", sa.Integer(), nullable=False),
            sa.Column("replica_drive_type", sa.String(length=64), nullable=False),
            sa.Column("replica_role", sa.String(length=24), nullable=False, server_default="cas_backup"),
            sa.Column("materialized_via", sa.String(length=32), nullable=False, server_default="rapid_upload"),
            sa.Column("replica_fid", sa.String(length=128), nullable=False),
            sa.Column("replica_pick_code", sa.String(length=128), nullable=True),
            sa.Column("replica_path", path_type, nullable=False),
            sa.Column("file_size", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("content_sha1", sa.String(length=40), nullable=True),
            sa.Column("content_md5", sa.String(length=32), nullable=True),
            sa.Column("content_sha256", sa.String(length=64), nullable=True),
            sa.Column("state", sa.String(length=24), nullable=False, server_default="active"),
            sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint(
                "origin_account_id",
                "replica_account_id",
                "origin_path_hash",
                "replica_role",
                name="uq_media_replicas_origin_target_path_role",
            ),
            sqlite_autoincrement=True,
        )

    indexes_to_ensure: tuple[tuple[str, list[str]], ...] = (
        ("ix_media_replicas_origin_account_id", ["origin_account_id"]),
        ("ix_media_replicas_replica_account_id", ["replica_account_id"]),
        (
            "ix_media_replicas_sub_lru",
            ["replica_account_id", "replica_role", "state", "last_accessed_at"],
        ),
        (
            "ix_media_replicas_origin_state",
            ["origin_account_id", "origin_path_hash", "state"],
        ),
    )
    for idx_name, cols in indexes_to_ensure:
        if not _index_exists(insp, _TABLE_NAME, idx_name):
            op.create_index(idx_name, _TABLE_NAME, cols, unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if _table_exists(insp, _TABLE_NAME):
        for idx_name in (
            "ix_media_replicas_origin_state",
            "ix_media_replicas_sub_lru",
            "ix_media_replicas_replica_account_id",
            "ix_media_replicas_origin_account_id",
        ):
            if _index_exists(insp, _TABLE_NAME, idx_name):
                op.drop_index(idx_name, table_name=_TABLE_NAME)
        op.drop_table(_TABLE_NAME)
