"""v3.3.0 WP-4: 1 PB 级 STRM 流式紧凑 16B `seen` 索引与增量差分 DB Manifest 写盘器。

严守 INV-49：
1. `_StreamingSeenIndex` 使用临时本地 SQLite `WITHOUT ROWID` 存 16B `bytes.fromhex(rhash[:32])`（峰值 RAM <80 MB），
   兼做跨 chunk 去重，`finally` 无条件关闭并清理临时目录；
2. Phase A 每批点查 `get_manifest_url_hashes_by_hash`，无变更条目 0 次 DB 写入，`dry_run=True` 全程 0 次 DB 写入；
3. Phase B 按 5,000 行主键游标分页扫描 `strm_manifest_entries`，同步清理磁盘已删的幽灵 DB 清单行；
   万级大库（`prev_db_count >= 10,000` 或 `scan_disk_orphans=False`）自动跳过例行全盘 `os.scandir`，小库 100% 保持 STAGING-B2；
4. 精确维护 `stats["generated_files"]` 语义守恒（含 `merge_manifest=True` 与 `dry_run=True`）。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
import logging
import os
from pathlib import Path
import posixpath
import sqlite3
import tempfile
import threading
import time
from typing import Any

from sqlalchemy import select

from app.models.strm_manifest_entry import StrmManifestEntry
from app.services.dl302_strm_parts import manifest_store as mstore

logger = logging.getLogger(__name__)

STRM_DISK_SCAN_MAX_ENTRIES = 10_000
_PHASE_B_PAGE_SIZE = 5000


def _key16(rhash: str) -> bytes:
    return bytes.fromhex(str(rhash or "")[:32])


class _StreamingSeenIndex:
    """临时本地 SQLite 16B 紧凑去重索引（`WITHOUT ROWID`），峰值内存 <80 MB，支持跨 chunk 去重与批量点查。"""

    def __init__(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="strm_seen_")
        self.tmpdir_path = Path(self._tmpdir.name)
        self._db_path = self.tmpdir_path / "seen.db"
        self._conn: sqlite3.Connection | None = sqlite3.connect(str(self._db_path))
        self._conn.execute("PRAGMA synchronous=OFF")
        self._conn.execute("PRAGMA journal_mode=OFF")
        self._conn.execute("PRAGMA temp_store=FILE")
        self._conn.execute("PRAGMA cache_size=-4096")
        self._conn.execute("CREATE TABLE seen(h BLOB PRIMARY KEY) WITHOUT ROWID")
        self._count = 0
        self._closed = False

    def __enter__(self) -> "_StreamingSeenIndex":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def add_if_new(self, rhash: str) -> bool:
        assert self._conn is not None
        cur = self._conn.execute("INSERT OR IGNORE INTO seen(h) VALUES (?)", (_key16(rhash),))
        if cur.rowcount == 1:
            self._count += 1
            return True
        return False

    def remove(self, rhash: str) -> None:
        assert self._conn is not None
        cur = self._conn.execute("DELETE FROM seen WHERE h = ?", (_key16(rhash),))
        if cur.rowcount == 1:
            self._count = max(0, self._count - 1)

    def contains(self, rhash: str) -> bool:
        assert self._conn is not None
        row = self._conn.execute("SELECT 1 FROM seen WHERE h = ? LIMIT 1", (_key16(rhash),)).fetchone()
        return row is not None

    def contains_batch(self, rhashes: Sequence[str]) -> set[str]:
        assert self._conn is not None
        if not rhashes:
            return set()
        blob_to_hashes: dict[bytes, list[str]] = {}
        for rh in rhashes:
            b = _key16(rh)
            blob_to_hashes.setdefault(b, []).append(rh)
        blobs = list(blob_to_hashes.keys())
        found: set[str] = set()
        for idx in range(0, len(blobs), 400):
            chunk = blobs[idx : idx + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(f"SELECT h FROM seen WHERE h IN ({placeholders})", chunk).fetchall()
            for (h_blob,) in rows:
                for orig in blob_to_hashes.get(bytes(h_blob), ()):
                    found.add(orig)
        return found

    def count(self) -> int:
        return self._count

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                logger.debug("_StreamingSeenIndex close conn skipped: %s", exc)
        try:
            self._tmpdir.cleanup()
        except Exception as exc:
            logger.debug("_StreamingSeenIndex cleanup tmpdir skipped: %s", exc)


def probe_db_manifest_streaming(
    *,
    root: Path,
    norm_mode: str,
    manifest_path: Path,
) -> tuple[bool, bool, int]:
    """检测是否可启用 DB Manifest 流式模式，返回 `(enabled, has_valid_manifest, prev_db_count)`。"""
    if manifest_path.is_file() or mstore.is_legacy_manifest_pending_migration(root, norm_mode):
        return False, False, 0
    from app.db.session import SessionLocal

    try:
        with SessionLocal() as db:
            prev_count = mstore.count_db_manifest_entries(db, root_dir=root, mode=norm_mode)
        has_valid = (prev_count > 0) or mstore.is_db_manifest_initialized(root, norm_mode)
        return True, has_valid, prev_count
    except Exception as exc:
        logger.debug("probe_db_manifest_streaming fallback to legacy writer: %s", exc)
        return False, False, 0


def _run_phase_a_db_streaming(
    *,
    entries: Iterable[tuple[str, str]],
    root: Path,
    norm_mode: str,
    dry_run: bool,
    eff_workers: int,
    eff_chunk_size: int,
    dir_cache: Any,
    seen_index: _StreamingSeenIndex,
    cancel_event: threading.Event | None,
    progress_cb: Callable[[int, int, str], None] | None,
    heartbeat_cb: Callable[[int], None] | None,
    total_hint: int | None,
) -> dict[str, Any]:
    from app.db.session import SessionLocal
    from app.services.dl302_strm_parts import streaming_writer as sw

    state: dict[str, Any] = {
        "generated_dirs": set(),
        "changed_dirs": set(),
        "changed_urls": [],
        "changed_strm_paths": [],
        "all_urls": [],
        "added_files": 0,
        "updated_files": 0,
        "unchanged_files": 0,
        "skipped_os_errors": 0,
        "processed_items": 0,
        "chunks_processed": 0,
        "dry_run_added": 0,
        "db_upserted_rows": 0,
        "cancelled": False,
        "last_rel_seen": "",
    }
    pool: ThreadPoolExecutor | None = None
    try:
        def _flush_chunk(batch: dict[str, tuple[Any, str]]) -> None:
            nonlocal pool
            if not batch:
                return
            state["chunks_processed"] += 1
            hash_to_rel = {rh: wi.safe_rel for wi, rh in batch.values()}
            with SessionLocal() as rdb:
                prev_map = mstore.get_manifest_url_hashes_by_hash(
                    rdb, root_dir=root, mode=norm_mode, hash_to_rel=hash_to_rel
                )
            items = []
            rel_to_hash: dict[str, str] = {}
            for wi, rh in batch.values():
                wi.prev_hash = prev_map.get(wi.safe_rel)
                items.append(wi)
                rel_to_hash[wi.safe_rel] = rh

            if eff_workers > 1 and len(items) >= sw._CONCURRENT_THRESHOLD:
                if pool is None:
                    pool = ThreadPoolExecutor(max_workers=eff_workers, thread_name_prefix="strm-write")
                slice_len = max(16, (len(items) + (eff_workers * 2) - 1) // (eff_workers * 2))
                futures = [
                    pool.submit(
                        sw._execute_write_microbatch,
                        items[idx : idx + slice_len],
                        dir_cache=dir_cache,
                        root=root,
                        dry_run=dry_run,
                    )
                    for idx in range(0, len(items), slice_len)
                ]
                outcomes = []
                for fut in futures:
                    outcomes.extend(fut.result())
            else:
                outcomes = sw._execute_write_microbatch(items, dir_cache=dir_cache, root=root, dry_run=dry_run)

            delta_upserts: list[tuple[str, str, int | None]] = []
            for out in outcomes:
                state["processed_items"] += 1
                state["last_rel_seen"] = out.safe_rel
                if out.status in ("skip_unsafe", "os_error"):
                    seen_index.remove(rel_to_hash[out.safe_rel])
                    if out.status == "os_error":
                        state["skipped_os_errors"] += 1
                    continue
                if len(state["all_urls"]) < sw._MAX_COLLECTED_PREWARM_URLS:
                    state["all_urls"].append(out.desired)
                if out.parent_rel:
                    state["generated_dirs"].add(out.parent_rel)
                if out.status == "unchanged":
                    state["unchanged_files"] += 1
                elif out.status == "added":
                    state["added_files"] += 1
                    if len(state["changed_urls"]) < sw._MAX_COLLECTED_PREWARM_URLS:
                        state["changed_urls"].append(out.desired)
                    if len(state["changed_strm_paths"]) < 64:
                        state["changed_strm_paths"].append(out.safe_rel)
                    state["changed_dirs"].add(out.parent_rel or ".")
                elif out.status == "updated":
                    state["updated_files"] += 1
                    if len(state["changed_urls"]) < sw._MAX_COLLECTED_PREWARM_URLS:
                        state["changed_urls"].append(out.desired)
                    if len(state["changed_strm_paths"]) < 64:
                        state["changed_strm_paths"].append(out.safe_rel)
                    state["changed_dirs"].add(out.parent_rel or ".")

                prev_h = prev_map.get(out.safe_rel)
                if prev_h is None:
                    state["dry_run_added"] += 1
                if prev_h != out.desired_hash:
                    delta_upserts.append((out.safe_rel, out.desired_hash, None))

            if not dry_run and delta_upserts:
                with SessionLocal() as wdb:
                    state["db_upserted_rows"] += mstore.upsert_manifest_entries_batch(
                        wdb, root_dir=root, mode=norm_mode, entries=delta_upserts
                    )
                    wdb.commit()

            if heartbeat_cb is not None:
                try:
                    heartbeat_cb(state["processed_items"])
                except Exception as hb_exc:
                    logger.debug("strm db streaming heartbeat_cb error: %s", hb_exc)
            if progress_cb is not None:
                denom = max(state["processed_items"], int(total_hint or 0))
                try:
                    progress_cb(state["processed_items"], denom, state["last_rel_seen"])
                except Exception as cb_exc:
                    logger.debug("strm db streaming progress_cb error: %s", cb_exc)

        pending: dict[str, tuple[Any, str]] = {}
        for raw_rel, raw_url in entries:
            if cancel_event is not None and cancel_event.is_set():
                state["cancelled"] = True
                break
            wi = sw._normalize_work_item(raw_rel, raw_url, {})
            if wi is None:
                continue
            rhash = mstore.compute_rel_path_hash(wi.safe_rel)
            if not seen_index.add_if_new(rhash):
                continue
            pending[wi.safe_rel] = (wi, rhash)
            if len(pending) >= eff_chunk_size:
                _flush_chunk(pending)
                pending.clear()
                if cancel_event is not None and cancel_event.is_set():
                    state["cancelled"] = True
                    break
        if pending:
            _flush_chunk(pending)
            pending.clear()
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    return state


def _run_phase_b_db_prune(
    *,
    root: Path,
    norm_mode: str,
    eff_prune: bool,
    eff_merge: bool,
    dry_run: bool,
    prev_db_count: int,
    protected_set: set[str],
    eff_predicate: Any,
    prefix_url: str,
    scan_disk_orphans: bool | None,
    seen_index: _StreamingSeenIndex,
) -> dict[str, Any]:
    from app.db.session import SessionLocal
    from app.services import dl302_strm as strm

    root_key = mstore.compute_strm_root_key(root)
    removed_files = 0
    removed_sidecars = 0
    protected_skipped = 0
    skipped_unmanaged_external = 0
    stale_db_cleaned = 0
    skipped_orphans = 0
    disk_orphan_scan_skipped = False
    pruned_preview: list[str] = []
    removed_dirs: set[str] = set()

    if not eff_prune:
        if prev_db_count > 0:
            if prev_db_count < STRM_DISK_SCAN_MAX_ENTRIES:
                last_id = 0
                with SessionLocal() as rdb:
                    while True:
                        page = rdb.execute(
                            select(StrmManifestEntry.id, StrmManifestEntry.rel_path, StrmManifestEntry.rel_path_hash)
                            .where(
                                StrmManifestEntry.root_key == root_key,
                                StrmManifestEntry.mode == norm_mode,
                                StrmManifestEntry.id > last_id,
                            )
                            .order_by(StrmManifestEntry.id.asc())
                            .limit(_PHASE_B_PAGE_SIZE)
                        ).all()
                        if not page:
                            break
                        last_id = int(page[-1][0])
                        present = seen_index.contains_batch([str(r[2]) for r in page])
                        for _rid, rel, rh in page:
                            if str(rh) not in present and str(rel) not in protected_set:
                                skipped_orphans += 1
            else:
                skipped_orphans = max(0, prev_db_count - seen_index.count())
        return {
            "removed_files": 0,
            "removed_sidecars": 0,
            "protected_skipped": 0,
            "skipped_unmanaged_external": 0,
            "stale_db_cleaned": 0,
            "skipped_orphans": skipped_orphans,
            "disk_orphan_scan_skipped": False,
            "pruned_paths": [],
            "removed_dirs": removed_dirs,
        }

    # 1) 按 5,000 行主键游标分页清扫 DB 清单中的孤儿与磁盘已删幽灵行
    last_id = 0
    while True:
        with SessionLocal() as rdb:
            page = rdb.execute(
                select(StrmManifestEntry.id, StrmManifestEntry.rel_path, StrmManifestEntry.rel_path_hash)
                .where(
                    StrmManifestEntry.root_key == root_key,
                    StrmManifestEntry.mode == norm_mode,
                    StrmManifestEntry.id > last_id,
                )
                .order_by(StrmManifestEntry.id.asc())
                .limit(_PHASE_B_PAGE_SIZE)
            ).all()
        if not page:
            break
        last_id = int(page[-1][0])
        present = seen_index.contains_batch([str(r[2]) for r in page])
        page_delete_rels: list[str] = []
        for _rid, rel_raw, rhash in page:
            rel_path = str(rel_raw or "")
            if not rel_path or str(rhash) in present or rel_path in protected_set:
                continue
            if callable(eff_predicate):
                if not eff_predicate(rel_path, (root / Path(rel_path)).resolve()):
                    protected_skipped += 1
                    continue
            if dry_run:
                removed_files += 1
                if len(pruned_preview) < 50:
                    pruned_preview.append(rel_path)
            else:
                del_ok, sidecar_cnt = strm._delete_managed_file_with_stats(root, rel_path)
                page_delete_rels.append(rel_path)
                if del_ok:
                    removed_files += 1
                    removed_sidecars += sidecar_cnt
                    if len(pruned_preview) < 50:
                        pruned_preview.append(rel_path)
                    removed_dirs.add(posixpath.dirname(rel_path.replace("\\", "/")).strip("/") or ".")
                else:
                    stale_db_cleaned += 1
        if not dry_run and page_delete_rels:
            with SessionLocal() as wdb:
                mstore.delete_manifest_entries(wdb, root_dir=root, mode=norm_mode, rel_paths=page_delete_rels)
                wdb.commit()

    # 2) 条件跳过大库例行全盘 os.scandir；小库 100% 保持 STAGING-B2
    skip_disk_scan = (scan_disk_orphans is False) or (
        scan_disk_orphans is None and prev_db_count >= STRM_DISK_SCAN_MAX_ENTRIES
    )
    if not eff_merge and root.exists():
        if skip_disk_scan:
            disk_orphan_scan_skipped = True
        else:
            disk_strm_files = strm._iter_disk_strm_rel_paths(root)
            for rel_candidate in sorted(disk_strm_files):
                if rel_candidate in protected_set or seen_index.contains(mstore.compute_rel_path_hash(rel_candidate)):
                    continue
                if not strm._is_owned_unmanaged_strm_file(root, rel_candidate, prefix_url=prefix_url):
                    skipped_unmanaged_external += 1
                    continue
                if callable(eff_predicate):
                    if not eff_predicate(rel_candidate, (root / Path(rel_candidate)).resolve()):
                        protected_skipped += 1
                        continue
                if dry_run:
                    removed_files += 1
                    if len(pruned_preview) < 50:
                        pruned_preview.append(rel_candidate)
                else:
                    del_ok, sidecar_cnt = strm._delete_managed_file_with_stats(root, rel_candidate)
                    if del_ok:
                        removed_files += 1
                        removed_sidecars += sidecar_cnt
                        if len(pruned_preview) < 50:
                            pruned_preview.append(rel_candidate)
                        removed_dirs.add(posixpath.dirname(rel_candidate.replace("\\", "/")).strip("/") or ".")

    return {
        "removed_files": removed_files,
        "removed_sidecars": removed_sidecars,
        "protected_skipped": protected_skipped,
        "skipped_unmanaged_external": skipped_unmanaged_external,
        "stale_db_cleaned": stale_db_cleaned,
        "skipped_orphans": protected_skipped,
        "disk_orphan_scan_skipped": disk_orphan_scan_skipped,
        "pruned_paths": pruned_preview,
        "removed_dirs": removed_dirs,
    }


def write_strm_files_db_streaming(
    *,
    root: Path,
    norm_mode: str,
    entries: Iterable[tuple[str, str]],
    has_valid_manifest: bool,
    prev_db_count: int,
    prune_orphans: bool,
    merge_manifest: bool,
    dry_run: bool,
    protected_keys: set[str] | None,
    prune_predicate: Any,
    prefix_url: str,
    progress_cb: Callable[[int, int, str], None] | None,
    heartbeat_cb: Callable[[int], None] | None,
    post_stream_safety_cb: Callable[[], tuple[bool, Any]] | None,
    cancel_event: threading.Event | None,
    total_hint: int | None,
    eff_workers: int,
    eff_chunk_size: int,
    streaming_mode: bool,
    scan_disk_orphans: bool | None,
    started_mono: float,
) -> dict[str, Any]:
    """1 PB 级 DB Manifest 流式写盘主流程（零全表常驻内存、无变更 0 写 DB、`dry_run` 0 写 DB）。"""
    from app.db.session import SessionLocal
    from app.services.dl302_strm_parts import streaming_writer as sw

    dir_cache = sw._SafeDirCache(root)
    with _StreamingSeenIndex() as seen_index:
        pa = _run_phase_a_db_streaming(
            entries=entries,
            root=root,
            norm_mode=norm_mode,
            dry_run=dry_run,
            eff_workers=eff_workers,
            eff_chunk_size=eff_chunk_size,
            dir_cache=dir_cache,
            seen_index=seen_index,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
            heartbeat_cb=heartbeat_cb,
            total_hint=total_hint,
        )

        eff_prune = bool(prune_orphans)
        eff_merge = bool(merge_manifest)
        eff_predicate = prune_predicate
        if pa["cancelled"]:
            eff_prune = False
            eff_merge = True
        elif callable(post_stream_safety_cb):
            eff_prune, eff_predicate = post_stream_safety_cb()
            eff_prune = bool(eff_prune)

        downgraded_reason: str | None = None
        if eff_prune and not has_valid_manifest:
            eff_prune = False
            downgraded_reason = "first_sync_no_manifest"
            logger.warning(
                "STRM 写盘纵深守卫触发：首次运行尚无有效历史 manifest（generated=%d），已强制禁用孤儿清理 root=%s",
                seen_index.count(),
                root,
            )
        elif eff_prune and seen_index.count() == 0 and prev_db_count == 0:
            eff_prune = False
            downgraded_reason = "empty_output_no_previous_manifest"

        protected_set = set(protected_keys or ())
        pb = _run_phase_b_db_prune(
            root=root,
            norm_mode=norm_mode,
            eff_prune=eff_prune,
            eff_merge=eff_merge,
            dry_run=dry_run,
            prev_db_count=prev_db_count,
            protected_set=protected_set,
            eff_predicate=eff_predicate,
            prefix_url=prefix_url,
            scan_disk_orphans=scan_disk_orphans,
            seen_index=seen_index,
        )

        # R2-P1-1: 精确维护 stats["generated_files"] 语义守恒
        if not dry_run:
            with SessionLocal() as rdb:
                generated_total = mstore.count_db_manifest_entries(rdb, root_dir=root, mode=norm_mode)
            if generated_total > 0 or has_valid_manifest:
                mstore._mark_db_manifest_initialized(root, norm_mode, total_entries=generated_total)
        else:
            if eff_prune and not eff_merge and not protected_set and not callable(eff_predicate):
                generated_total = seen_index.count()
            else:
                generated_total = max(0, prev_db_count + pa["dry_run_added"] - pb["removed_files"])

    elapsed_sec = max(0.0001, time.monotonic() - started_mono)
    processed_items = pa["processed_items"]
    if progress_cb is not None and processed_items > 0:
        try:
            progress_cb(processed_items, processed_items, pa["last_rel_seen"])
        except Exception as final_cb_exc:
            logger.debug("strm db streaming final progress_cb error: %s", final_cb_exc)

    return {
        "generated_files": generated_total,
        "generated_dirs": len(pa["generated_dirs"]),
        "added_files": pa["added_files"],
        "updated_files": pa["updated_files"],
        "removed_files": pb["removed_files"],
        "removed_sidecars": pb["removed_sidecars"],
        "unchanged_files": pa["unchanged_files"],
        "skipped_os_errors": pa["skipped_os_errors"],
        "skipped_orphans": pb["skipped_orphans"],
        "skipped_unmanaged_external": pb["skipped_unmanaged_external"],
        "prune_downgraded_reason": downgraded_reason,
        "pruned_paths": pb["pruned_paths"],
        "changed_urls": pa["changed_urls"],
        "changed_strm_paths": pa["changed_strm_paths"],
        "all_urls": pa["all_urls"],
        "changed_dirs": sorted(pa["changed_dirs"]),
        "removed_dirs": sorted(pb["removed_dirs"]),
        "candidates": processed_items,
        "write_workers": eff_workers,
        "write_duration_ms": int(round(elapsed_sec * 1000)),
        "write_rate_per_sec": round(processed_items / elapsed_sec, 1) if processed_items > 0 else 0.0,
        "streaming_mode": bool(streaming_mode),
        "chunks_processed": pa["chunks_processed"],
        "cancelled": pa["cancelled"],
        "disk_orphan_scan_skipped": pb["disk_orphan_scan_skipped"],
        "db_manifest_streaming": True,
        "db_upserted_rows": pa["db_upserted_rows"],
        "stale_db_manifest_cleaned": pb["stale_db_cleaned"],
    }
