#!/usr/bin/env python3
"""v2.66.0 (P3-2): MySQL 8.0 `drive_account_lsdir_cache.full_path` 独立离线排序规则迁移脚本。

严禁在 Wave 0 自动迁移中对百万行 `drive_account_lsdir_cache` 执行阻塞 ALTER TABLE！
运维人员可在低峰期显式运行本脚本将 `full_path` 转为 `utf8mb4_bin`，转换完成后
`drive_account_lsdir_cache.py` 会通过 `information_schema` 自动探测并关闭 `_ci_path_key` 开销。

用法：
  python scripts/convert_mysql_lsdir_collation.py --dry-run
  python scripts/convert_mysql_lsdir_collation.py --apply
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import text

from app.db.session import SessionLocal


def inspect_current_collation(db) -> tuple[str, str]:
    bind = db.get_bind()
    dialect = str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()
    if not dialect.startswith(("mysql", "mariadb")):
        return dialect, ""
    row = db.execute(
        text(
            "SELECT COLLATION_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'drive_account_lsdir_cache' "
            "AND COLUMN_NAME = 'full_path' LIMIT 1"
        )
    ).first()
    return dialect, str(row[0] or "") if row else ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert MySQL lsdir_cache.full_path to utf8mb4_bin (offline).")
    parser.add_argument("--dry-run", action="store_true", help="Inspect current collation and print DDL without applying.")
    parser.add_argument("--apply", action="store_true", help="Execute ALTER TABLE MODIFY full_path to utf8mb4_bin.")
    args = parser.parse_args()

    ddl = (
        "ALTER TABLE drive_account_lsdir_cache "
        "MODIFY COLUMN full_path VARCHAR(750) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL"
    )
    with SessionLocal() as db:
        dialect, collation = inspect_current_collation(db)
        if not dialect.startswith(("mysql", "mariadb")):
            print(f"[SKIP] Current dialect is '{dialect}', only MySQL/MariaDB requires collation conversion.")
            return 0
        print(f"[INFO] Current drive_account_lsdir_cache.full_path collation: {collation or '<unknown>'}")
        if collation.lower() == "utf8mb4_bin":
            print("[OK] Already utf8mb4_bin, nothing to do.")
            return 0
        if not args.apply or args.dry_run:
            print(f"[DRY-RUN] Planned DDL:\n  {ddl}")
            return 0
        db.execute(text(ddl))
        db.commit()
        _, after_collation = inspect_current_collation(db)
        print(f"[APPLIED] Collation is now: {after_collation}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
