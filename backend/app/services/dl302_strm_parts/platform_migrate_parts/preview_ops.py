"""跨平台 STRM 一键改写（保留本地 NFO/海报/字幕）与只读本地元数据导入引擎。

双模式零迁移设计：
1. 模式 1（rewrite_strm）：原地将其他 302/STRM 平台（CloudMediaSync / P115StrmHelper /
   OpenList / CloudDrive2 / Symedia 等）生成的存量 `.strm` 首行改写为本系统标准 302 播放地址：
   - 4 级零网盘 API 匹配（ID/PickCode 直连 → 自动路径前缀对齐 → URL 路径提取 → 唯一父目录+文件名兜底）；
   - 绝对零删除（不删任何 .nfo / 图片 / 字幕 / 未匹配或歧义 .strm）；
   - 改写前自动 ZIP 备份待改 `.strm`，支持一键原子回滚（防 ZIP Slip）。
2. 模式 2（import_metadata）：从旧平台目录（支持只读挂载如 `/media/115`）一键导入现成本地元数据
   （.nfo / 海报剧照 / 外挂字幕 / -mediainfo.json）到目标 STRM 目录：
   - 源目录严格只读零改动，绝不复制旧 `.strm` 或视频文件；
   - 自动探测源→目标目录层级偏移，默认仅迁移目标已有对应 `.strm` 的作品目录；
   - 同卷优先硬链接（0 额外空间），跨卷差量原子复制，默认跳过已存在文件，支持实时进度与安全暂停。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import threading
import time
from typing import Any, Callable, Iterable, Iterator
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import zipfile

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import get_allowed_local_roots, is_path_within, validate_strm_root_path
from app.core.settings import settings
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.background_jobs import JobContext, background_job_manager

logger = logging.getLogger(__name__)

from app.services.dl302_strm_parts.platform_migrate_parts.matching import (_ALIGN_META_SAMPLE_LIMIT, _CacheMatchIndex, _MAX_PREVIEW_SAMPLES, _MAX_RETAINED_PREVIEW_JOBS, _MAX_UNMATCHED_SAMPLES, _PREVIEW_CANCEL_EVENTS, _PREVIEW_JOBS, _PREVIEW_JOBS_LOCK, _PreviewCancelledError, _SAMPLE_ALIGN_LIMIT, _SOURCE_PLATFORM_LABELS, _build_cache_match_index, _check_dir_writable, _facade, _now_utc_z, _render_target_url, _resolve_rel_to_strm_root, _validate_allowed_dir, classify_strm_source_url)
from app.services.dl302_strm_parts.platform_migrate_parts.metadata_plan import (_check_orphan_prune_guard, _collect_missing_nfo_strm_dirs, _compute_missing_nfo_from_snapshot, _find_orphan_strm_targets, _is_tmdb_configured_for_backfill, _plan_import_metadata_items, _smooth_stage_percent)
from app.services.dl302_strm_parts.platform_migrate_parts.scanning import (_detect_best_metadata_dir_alignment, _detect_best_strm_alignment, _iter_disk_strm_files, _iter_importable_metadata_files_fast, _match_single_strm, _scan_target_strm_tree, _stratified_sample_dirs, posixpath_dirname)

def preview_platform_strm_migration(
    db: Session | None = None,
    *,
    request: Request | None = None,
    mode: str,
    source_dir: str | None = None,
    target_dir: str | None = None,
    account_ids: list[int] | None = None,
    strip_prefix: str | None = None,
    prepend_prefix: str | None = None,
    only_matched_strm_dirs: bool = True,
    overwrite_existing: bool = False,
    transfer_mode: str = "auto",
    auto_queue_missing_nfo: bool = True,
    prune_orphan_strm: bool = False,
    preloaded_prefix_url: str | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> dict[str, Any]:
    """预演分析（Dry-Run，零写盘、零删文件，短会话读缓存后立即释放 DB 连接再执行高速单趟磁盘扫描）。"""
    strm = _facade()

    def _emit_progress(**payload: Any) -> None:
        if progress_cb is not None:
            progress_cb(payload)

    def _load_db_inputs(
        sdb: Session,
    ) -> tuple[dict[str, Any], str, _CacheMatchIndex | None, bool, tuple[bool, str]]:
        loaded_cfg = strm.load_effective_strm_config(sdb)
        loaded_prefix = str(preloaded_prefix_url or "").strip()
        loaded_idx: _CacheMatchIndex | None = None
        need_cache = (mode == "rewrite_strm") or bool(prune_orphan_strm)
        if need_cache:
            if not loaded_prefix:
                loaded_prefix = (
                    strm.ensure_strm_prefix_url(sdb, request, persist_if_empty=False)
                    or str(loaded_cfg.get("strm_prefix_url") or "").strip()
                )
            eff_m = strm._normalize_strm_mode(loaded_cfg.get("strm_mode"))
            loaded_idx = _build_cache_match_index(sdb, loaded_cfg, account_ids=account_ids, mode=eff_m)
        tmdb_ok = _is_tmdb_configured_for_backfill(sdb)
        prune_guard = (
            _check_orphan_prune_guard(sdb, account_ids=account_ids, cache_idx=loaded_idx)
            if prune_orphan_strm
            else (False, "")
        )
        return loaded_cfg, loaded_prefix, loaded_idx, tmdb_ok, prune_guard

    if db is not None:
        cfg, loaded_prefix, loaded_idx, tmdb_configured, (prune_allowed, prune_guard_reason) = _load_db_inputs(db)
    else:
        with SessionLocal() as short_db:
            cfg, loaded_prefix, loaded_idx, tmdb_configured, (prune_allowed, prune_guard_reason) = _load_db_inputs(short_db)
    eff_strm_root = str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm"
    eff_strm_root_path = Path(eff_strm_root).resolve()

    if mode == "rewrite_strm":
        target_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        writable = _check_dir_writable(target_path)
        prefix_url = loaded_prefix
        if not prefix_url:
            raise bad_request("STRM_PREFIX_INVALID", "请先在「STRM 开关与配置」中设置有效的 STRM 前缀 URL")
        eff_mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
        dl2_drives = cfg.get("dl2_strm_drives")
        url_token = str(cfg.get("dl2_url_token") or "").strip() or None
        embed_anchor = bool(cfg.get("strm_embed_fid_anchor", True)) and eff_mode == "independent"

        cache_idx = loaded_idx if loaded_idx is not None else _CacheMatchIndex()
        backfill_rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root_path)
        tmdb_backfill_eligible = backfill_rel_prefix is not None

        _emit_progress(
            stage="scanning_target",
            stage_index=1,
            percent=8,
            message="阶段 1/3：正在高速扫描目标目录 .strm 文件...",
        )

        disk_entries: list[tuple[Path, str, str]] = []
        source_dist: Counter[str] = Counter()

        def _on_rewrite_scan(s_dirs: int, s_strm: int) -> None:
            _emit_progress(
                stage="scanning_target",
                stage_index=1,
                percent=_smooth_stage_percent(8, 46, s_strm, 6000.0),
                scanned_target_dirs=s_dirs,
                scanned_target_strm=s_strm,
                message=f"阶段 1/3：已扫描 {s_dirs} 个目录，发现 {s_strm} 个 .strm 文件...",
            )

        for fp, rel in _iter_disk_strm_files(target_path, progress_cb=_on_rewrite_scan, cancel_ev=cancel_ev):
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                    first_line = fh.readline().rstrip("\r\n").strip()
            except OSError as exc:
                logger.debug("read strm preview skipped path=%s err=%s", fp, exc)
                first_line = ""
            disk_entries.append((fp, rel, first_line))
            source_dist[classify_strm_source_url(first_line, prefix_url)] += 1

        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()

        _emit_progress(
            stage="scanning_source",
            stage_index=2,
            percent=60,
            scanned_target_strm=len(disk_entries),
            scanned_source_files=len(disk_entries),
            message=f"阶段 2/3：正在对齐 {len(disk_entries)} 个 .strm 与本地网盘目录缓存...",
        )

        sample_rels = [rel for _, rel, _ in disk_entries[:_SAMPLE_ALIGN_LIMIT]]
        best_strip, best_prepend, align_field = _detect_best_strm_alignment(
            sample_rels,
            cache_idx,
            explicit_strip=strip_prefix,
            explicit_prepend=prepend_prefix,
        )

        counts = {
            "scanned": len(disk_entries),
            "will_rewrite": 0,
            "already_migrated": 0,
            "id_direct": 0,
            "path_aligned": 0,
            "url_path": 0,
            "parent_stem": 0,
            "ambiguous": 0,
            "unmatched": 0,
        }
        samples: list[dict[str, str]] = []
        unmatched_samples: list[dict[str, str]] = []

        for idx_i, (_fp, rel, first_line) in enumerate(disk_entries):
            if cancel_ev is not None and (idx_i & 511) == 0 and cancel_ev.is_set():
                raise _PreviewCancelledError()
            strategy, ref = _match_single_strm(
                rel,
                first_line,
                cache_idx,
                strip_prefix=best_strip,
                prepend_prefix=best_prepend,
                align_field=align_field,
            )
            if ref is None:
                counts[strategy] = counts.get(strategy, 0) + 1
                if len(unmatched_samples) < _MAX_UNMATCHED_SAMPLES:
                    unmatched_samples.append({"path": rel, "reason": strategy, "old_url": first_line[:220]})
                continue
            counts[strategy] = counts.get(strategy, 0) + 1
            new_url = _render_target_url(
                ref,
                prefix_url=prefix_url,
                eff_mode=eff_mode,
                dl2_drives=dl2_drives,
                url_token=url_token,
                embed_fid_anchor=embed_anchor,
            )
            if first_line == new_url:
                counts["already_migrated"] += 1
            else:
                counts["will_rewrite"] += 1
                if len(samples) < _MAX_PREVIEW_SAMPLES:
                    samples.append(
                        {
                            "path": rel,
                            "strategy": strategy,
                            "before": first_line[:240],
                            "after": new_url[:240],
                            "account": ref.account_name,
                        }
                    )

        _emit_progress(
            stage="analyzing",
            stage_index=3,
            percent=86,
            message="阶段 3/3：正在核算孤儿 .strm 与缺失 NFO 作品目录...",
        )

        detected_sources = [
            {"key": k, "label": _SOURCE_PLATFORM_LABELS.get(k, k), "count": int(v)}
            for k, v in source_dist.most_common()
        ]
        matched_total = counts["will_rewrite"] + counts["already_migrated"]
        hit_rate = round((matched_total / counts["scanned"] * 100.0), 1) if counts["scanned"] > 0 else 0.0

        orphan_rels: set[str] = set()
        orphan_samples: list[str] = []
        orphan_empty_dirs_count = 0
        if prune_orphan_strm and prune_allowed:
            orphan_list, orphan_empty_dirs_count, orphan_samples = _find_orphan_strm_targets(
                target_path,
                cache_idx=cache_idx,
                explicit_strip=strip_prefix,
                explicit_prepend=prepend_prefix,
            )
            orphan_rels = {rel for _, rel in orphan_list}
        counts["orphan_strm_count"] = len(orphan_rels)
        counts["orphan_empty_dirs_count"] = orphan_empty_dirs_count

        missing_nfo_count, missing_nfo_samples = (
            _collect_missing_nfo_strm_dirs(target_path, excluded_strm_rels=orphan_rels)
            if auto_queue_missing_nfo
            else (0, [])
        )
        counts["missing_nfo_dirs"] = missing_nfo_count

        warning = ""
        if not writable:
            warning = (
                f"目录 {target_path.as_posix()} 当前为只读挂载（:ro），无法直接原地改写 .strm。"
                "建议切换到「从旧目录导入 NFO/海报/字幕」模式无损过渡，或在 Docker Compose 中改为读写挂载后再执行原地改写。"
            )
        elif cache_idx.total_media_items == 0:
            warning = "选定网盘账号的本地目录缓存为 0，请先在网盘账号页完成一次目录缓存扫描后再执行跨平台匹配。"
        elif prune_orphan_strm and not prune_allowed and prune_guard_reason:
            warning = prune_guard_reason

        extra_hints: list[str] = []
        if auto_queue_missing_nfo and missing_nfo_count > 0:
            if not tmdb_backfill_eligible:
                extra_hints.append(
                    f"发现 {missing_nfo_count} 个缺 NFO 目录（当前目录不在生效 STRM 根目录 {eff_strm_root_path.as_posix()} 内，执行后不会自动排队 TMDB 补全）"
                )
            elif tmdb_configured:
                scope_tip = f"（仅范围：{backfill_rel_prefix}）" if backfill_rel_prefix else ""
                extra_hints.append(f"将自动排队 TMDB 补全 {missing_nfo_count} 个缺 NFO 作品目录{scope_tip}")
            else:
                extra_hints.append(f"发现 {missing_nfo_count} 个缺 NFO 作品目录（配置 TMDB API Key 后可自动补全）")
        if prune_orphan_strm and prune_allowed and len(orphan_rels) > 0:
            extra_hints.append(f"将备份并清理 {len(orphan_rels)} 个失联孤儿 .strm（含 {orphan_empty_dirs_count} 个空作品目录）")

        return {
            "ok": True,
            "mode": "rewrite_strm",
            "target_dir": target_path.as_posix(),
            "writable": writable,
            "warning": warning,
            "cache_media_total": cache_idx.total_media_items,
            "tmdb_configured": tmdb_configured,
            "tmdb_backfill_eligible": tmdb_backfill_eligible,
            "tmdb_backfill_dir_prefix": backfill_rel_prefix or "",
            "orphan_prune_allowed": bool(prune_orphan_strm and prune_allowed),
            "orphan_prune_guard_reason": prune_guard_reason if prune_orphan_strm else "",
            "alignment": {
                "strip_prefix": best_strip,
                "prepend_prefix": best_prepend,
                "match_field": align_field,
            },
            "detected_sources": detected_sources,
            "hit_rate_percent": hit_rate,
            "counts": counts,
            "samples": samples,
            "unmatched_samples": unmatched_samples,
            "missing_nfo_samples": missing_nfo_samples,
            "orphan_samples": orphan_samples,
            "embed_fid_anchor": embed_anchor,
            "prefix_url": prefix_url,
            "message": (
                f"扫描 {counts['scanned']} 个 .strm：可改写 {counts['will_rewrite']} 个、已就绪 {counts['already_migrated']} 个"
                f"（命中率 {hit_rate}%，歧义 {counts['ambiguous']}，未匹配 {counts['unmatched']}）"
                + (f"；{'，'.join(extra_hints)}" if extra_hints else "；所有本地 NFO/海报/字幕将 100% 原地保留")
            ),
        }

    if mode == "import_metadata":
        src_path = _validate_allowed_dir(source_dir, field_name="旧平台源目录", must_exist=True)
        dst_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if src_path == dst_path or is_path_within(src_path, dst_path) or is_path_within(dst_path, src_path):
            raise bad_request("STRM_MIGRATE_DIR_OVERLAP", "旧平台源目录与目标 STRM 目录不能相同或相互嵌套")
        dst_writable = _check_dir_writable(dst_path)
        same_fs = False
        try:
            same_fs = os.stat(src_path).st_dev == os.stat(dst_path).st_dev
        except OSError as exc:
            logger.debug("stat st_dev compare skipped err=%s", exc)

        backfill_rel_prefix = _resolve_rel_to_strm_root(dst_path, eff_strm_root_path)
        tmdb_backfill_eligible = backfill_rel_prefix is not None

        _emit_progress(
            stage="scanning_target",
            stage_index=1,
            percent=5,
            message=f"阶段 1/3：正在单趟扫描目标 STRM 目录（{dst_path.as_posix()}）...",
        )

        def _on_target_scan(t_dirs: int, t_strm: int) -> None:
            _emit_progress(
                stage="scanning_target",
                stage_index=1,
                percent=_smooth_stage_percent(5, 30, t_dirs, 800.0),
                scanned_target_dirs=t_dirs,
                scanned_target_strm=t_strm,
                message=f"阶段 1/3：已扫描目标 {t_dirs} 个目录，定位 {t_strm} 个 .strm 文件...",
            )

        target_snap = _scan_target_strm_tree(dst_path, progress_cb=_on_target_scan, cancel_ev=cancel_ev)
        align_target_dirs = set(target_snap.direct_strm_dirs.keys()) | target_snap.show_parent_dirs

        _emit_progress(
            stage="scanning_source",
            stage_index=2,
            percent=38,
            scanned_target_dirs=target_snap.scanned_dirs,
            scanned_target_strm=target_snap.strm_count,
            message=f"阶段 2/3：正在扫描旧平台源目录（{src_path.as_posix()}）中的 NFO/海报/字幕...",
        )

        def _on_source_scan(s_dirs: int, s_files: int) -> None:
            _emit_progress(
                stage="scanning_source",
                stage_index=2,
                percent=_smooth_stage_percent(38, 42, s_files, 15000.0),
                scanned_source_dirs=s_dirs,
                scanned_source_files=s_files,
                message=f"阶段 2/3：已扫描源目录 {s_dirs} 个文件夹，发现 {s_files} 个可导入元数据文件...",
            )

        all_meta = list(
            _iter_importable_metadata_files_fast(src_path, progress_cb=_on_source_scan, cancel_ev=cancel_ev)
        )

        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()

        _emit_progress(
            stage="analyzing",
            stage_index=3,
            percent=84,
            scanned_source_files=len(all_meta),
            message=f"阶段 3/3：正在对 {len(all_meta)} 个元数据文件计算 0/1/2 级目录对齐与跳过归因...",
        )

        sample_src_dirs = _stratified_sample_dirs(
            (posixpath_dirname(rel) for _, rel, _ in all_meta),
            limit=_ALIGN_META_SAMPLE_LIMIT,
        )
        best_strip, best_prepend = _detect_best_metadata_dir_alignment(
            sample_src_dirs,
            align_target_dirs,
            dst_path,
            source_name=src_path.name,
            explicit_strip=strip_prefix,
            explicit_prepend=prepend_prefix,
            target_orig_dirs=target_snap.direct_strm_dirs.values(),
        )

        effective_action = "hardlink" if (transfer_mode == "auto" and same_fs) else "copy"
        planned = _plan_import_metadata_items(
            all_meta=all_meta,
            target_snap=target_snap,
            best_strip=best_strip,
            best_prepend=best_prepend,
            only_matched_strm_dirs=only_matched_strm_dirs,
            overwrite_existing=overwrite_existing,
            effective_action=effective_action,
            collect_plan_paths=False,
            dst_root=dst_path,
            cancel_ev=cancel_ev,
        )
        counts = planned["counts"]
        samples = planned["samples"]
        planned_nfo_dirs_key = planned["planned_nfo_dirs_key"]
        unmatched_top_prefixes = planned["unmatched_top_prefixes"]
        unmatched_dir_samples = planned["unmatched_dir_samples"]

        _emit_progress(
            stage="analyzing",
            stage_index=3,
            percent=94,
            message="阶段 3/3：正在核算孤儿 .strm 与导入后缺失 NFO 目录...",
        )

        orphan_rels: set[str] = set()
        orphan_samples: list[str] = []
        orphan_empty_dirs_count = 0
        if prune_orphan_strm and prune_allowed and loaded_idx is not None:
            orphan_list, orphan_empty_dirs_count, orphan_samples = _find_orphan_strm_targets(
                dst_path,
                cache_idx=loaded_idx,
                explicit_strip=None,
                explicit_prepend=None,
            )
            orphan_rels = {rel for _, rel in orphan_list}
        counts["orphan_strm_count"] = len(orphan_rels)
        counts["orphan_empty_dirs_count"] = orphan_empty_dirs_count

        missing_nfo_count, missing_nfo_samples = (
            _compute_missing_nfo_from_snapshot(
                target_snap,
                planned_import_nfo_dirs_key=planned_nfo_dirs_key,
                excluded_strm_rels=orphan_rels,
            )
            if auto_queue_missing_nfo
            else (0, [])
        )
        counts["missing_nfo_dirs"] = missing_nfo_count

        warning = ""
        if not dst_writable:
            warning = f"目标 STRM 目录 {dst_path.as_posix()} 不可写，请检查容器挂载权限。"
        elif only_matched_strm_dirs and not target_snap.direct_strm_dirs:
            warning = f"目标目录 {dst_path.as_posix()} 中尚未检测到 .strm 文件，请先完成一次 STRM 同步，或取消勾选「仅导入目标已有 .strm 的作品目录」。"
        elif prune_orphan_strm and not prune_allowed and prune_guard_reason:
            warning = prune_guard_reason

        extra_hints = []
        if auto_queue_missing_nfo and missing_nfo_count > 0:
            if not tmdb_backfill_eligible:
                extra_hints.append(
                    f"导入后仍有 {missing_nfo_count} 个缺 NFO 目录（目标不在当前 STRM 根目录 {eff_strm_root_path.as_posix()} 内，执行后不会自动排队 TMDB 补全）"
                )
            elif tmdb_configured:
                scope_tip = f"（仅范围：{backfill_rel_prefix}）" if backfill_rel_prefix else ""
                extra_hints.append(f"导入后将自动排队 TMDB 补全 {missing_nfo_count} 个缺 NFO 作品目录{scope_tip}")
            else:
                extra_hints.append(f"导入后仍有 {missing_nfo_count} 个缺 NFO 作品目录（配置 TMDB 后可自动补全）")
        if prune_orphan_strm and prune_allowed and len(orphan_rels) > 0:
            extra_hints.append(f"将备份并清理目标目录 {len(orphan_rels)} 个失联孤儿 .strm（含 {orphan_empty_dirs_count} 个空目录）")

        tv_companion_note = ""
        if counts["show_parent_matched_count"] or counts["companion_subdir_matched_count"]:
            tv_companion_note = (
                f"，含剧集父目录 {counts['show_parent_matched_count']} / 附属子目录 {counts['companion_subdir_matched_count']}"
            )

        return {
            "ok": True,
            "mode": "import_metadata",
            "source_dir": src_path.as_posix(),
            "target_dir": dst_path.as_posix(),
            "writable": dst_writable,
            "same_filesystem": same_fs,
            "effective_action": effective_action,
            "tmdb_configured": tmdb_configured,
            "tmdb_backfill_eligible": tmdb_backfill_eligible,
            "tmdb_backfill_dir_prefix": backfill_rel_prefix or "",
            "orphan_prune_allowed": bool(prune_orphan_strm and prune_allowed),
            "orphan_prune_guard_reason": prune_guard_reason if prune_orphan_strm else "",
            "warning": warning,
            "alignment": {
                "strip_prefix": best_strip,
                "prepend_prefix": best_prepend,
            },
            "target_strm_dir_count": len(target_snap.direct_strm_dirs),
            "counts": counts,
            "samples": samples,
            "unmatched_top_prefixes": unmatched_top_prefixes,
            "unmatched_dir_samples": unmatched_dir_samples,
            "missing_nfo_samples": missing_nfo_samples,
            "orphan_samples": orphan_samples,
            "message": (
                f"发现 {counts['scanned']} 个本地元数据文件：待导入 {counts['will_import']} 个"
                f"（NFO {counts['nfo_count']} / 图片 {counts['image_count']} / 字幕 {counts['subtitle_count']}{tv_companion_note}），"
                f"跳过已存在 {counts['skipped_existing']} 个、无对应 STRM 目录 {counts['skipped_unmatched_dir']} 个"
                f"（方式：{'同卷零空间硬链接' if effective_action == 'hardlink' else '跨卷差量复制'}，源目录严格只读）"
                + (f"；{'，'.join(extra_hints)}" if extra_hints else "")
            ),
        }

    raise bad_request("STRM_MIGRATE_DIR_INVALID", f"不支持的迁移模式：{mode}")

def _public_preview_job(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    started = float(job.get("_started_mono") or 0.0)
    finished = float(job.get("_finished_mono") or 0.0)
    if started > 0:
        elapsed = max(0.0, (finished if finished > 0 else time.monotonic()) - started)
        out["elapsed_sec"] = round(elapsed, 1)
    else:
        out["elapsed_sec"] = 0.0
    return out

def _update_preview_job(job_id: str, **updates: Any) -> None:
    with _PREVIEW_JOBS_LOCK:
        job = _PREVIEW_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = _now_utc_z()
        if updates.get("finished") and not job.get("_finished_mono"):
            job["_finished_mono"] = time.monotonic()

def _prune_old_preview_jobs_locked() -> None:
    if len(_PREVIEW_JOBS) <= _MAX_RETAINED_PREVIEW_JOBS:
        return
    finished = [
        (jid, float(item.get("_started_mono") or 0.0))
        for jid, item in _PREVIEW_JOBS.items()
        if item.get("finished")
    ]
    finished.sort(key=lambda pair: pair[1])
    for jid, _ in finished[: max(0, len(_PREVIEW_JOBS) - _MAX_RETAINED_PREVIEW_JOBS)]:
        _PREVIEW_JOBS.pop(jid, None)
        _PREVIEW_CANCEL_EVENTS.pop(jid, None)

def submit_platform_strm_preview_job(
    db: Session | None = None,
    *,
    request: Request | None = None,
    mode: str,
    source_dir: str | None = None,
    target_dir: str | None = None,
    account_ids: list[int] | None = None,
    strip_prefix: str | None = None,
    prepend_prefix: str | None = None,
    only_matched_strm_dirs: bool = True,
    overwrite_existing: bool = False,
    transfer_mode: str = "auto",
    auto_queue_missing_nfo: bool = True,
    prune_orphan_strm: bool = False,
) -> dict[str, Any]:
    """提交后台异步预演分析任务（统一归口 BackgroundJobManager，支持实时进度轮询、取消与刷新页自动续传）。"""
    strm = _facade()

    def _read_cfg_and_prefix(sdb: Session) -> tuple[dict[str, Any], str]:
        loaded_cfg = strm.load_effective_strm_config(sdb)
        loaded_prefix = ""
        if mode == "rewrite_strm":
            loaded_prefix = (
                strm.ensure_strm_prefix_url(sdb, request, persist_if_empty=False)
                or str(loaded_cfg.get("strm_prefix_url") or "").strip()
            )
        return loaded_cfg, loaded_prefix

    if db is not None:
        cfg, prefix_url = _read_cfg_and_prefix(db)
    else:
        with SessionLocal() as short_db:
            cfg, prefix_url = _read_cfg_and_prefix(short_db)
    eff_strm_root = str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm"

    if mode == "rewrite_strm":
        target_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if not prefix_url:
            raise bad_request("STRM_PREFIX_INVALID", "请先在「STRM 开关与配置」中设置有效的 STRM 前缀 URL")
        src_str = ""
        dst_str = target_path.as_posix()
    elif mode == "import_metadata":
        src_path = _validate_allowed_dir(source_dir, field_name="旧平台源目录", must_exist=True)
        dst_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if src_path == dst_path or is_path_within(src_path, dst_path) or is_path_within(dst_path, src_path):
            raise bad_request("STRM_MIGRATE_DIR_OVERLAP", "旧平台源目录与目标 STRM 目录不能相同或相互嵌套")
        src_str = src_path.as_posix()
        dst_str = dst_path.as_posix()
        prefix_url = ""
    else:
        raise bad_request("STRM_MIGRATE_DIR_INVALID", f"不支持的迁移模式：{mode}")

    norm_acc_ids = sorted(int(x) for x in (account_ids or []))
    public_params = {
        "mode": mode,
        "source_dir": src_str,
        "target_dir": dst_str,
        "account_ids": norm_acc_ids,
        "strip_prefix": str(strip_prefix or "").strip(),
        "prepend_prefix": str(prepend_prefix or "").strip(),
        "only_matched_strm_dirs": bool(only_matched_strm_dirs),
        "overwrite_existing": bool(overwrite_existing),
        "transfer_mode": str(transfer_mode or "auto"),
        "auto_queue_missing_nfo": bool(auto_queue_missing_nfo),
        "prune_orphan_strm": bool(prune_orphan_strm),
    }
    params_sig = json.dumps(public_params, sort_keys=True, ensure_ascii=False)
    superseded_ids: list[str] = []

    with _PREVIEW_JOBS_LOCK:
        for existing in _PREVIEW_JOBS.values():
            if existing.get("finished"):
                continue
            if existing.get("_params_sig") == params_sig:
                return {
                    "ok": True,
                    "reused": True,
                    "job_id": existing["job_id"],
                    "job": _public_preview_job(existing),
                    "message": "相同参数的预演分析正在进行中，已自动接续进度",
                }
            # 参数已变更：平滑取消旧预演，排队新预演
            old_id = str(existing["job_id"])
            old_ev = _PREVIEW_CANCEL_EVENTS.get(old_id)
            if old_ev is not None:
                old_ev.set()
            existing["cancel_requested"] = True
            existing["message"] = "已发起新预演参数，正在取消旧预演..."
            existing["updated_at"] = _now_utc_z()
            superseded_ids.append(old_id)

        job_id = uuid.uuid4().hex
        cancel_ev = threading.Event()
        now_iso = _now_utc_z()
        job_state: dict[str, Any] = {
            "job_id": job_id,
            "mode": mode,
            "status": "queued",
            "stage": "queued",
            "stage_index": 0,
            "stage_total": 3,
            "percent": 2,
            "finished": False,
            "cancelled": False,
            "cancel_requested": False,
            "scanned_target_dirs": 0,
            "scanned_target_strm": 0,
            "scanned_source_dirs": 0,
            "scanned_source_files": 0,
            "message": "预演分析已提交，准备开始扫描...",
            "error": None,
            "result": None,
            "params": public_params,
            "created_at": now_iso,
            "updated_at": now_iso,
            "_started_mono": time.monotonic(),
            "_finished_mono": 0.0,
            "_params_sig": params_sig,
        }
        _PREVIEW_JOBS[job_id] = job_state
        _PREVIEW_CANCEL_EVENTS[job_id] = cancel_ev
        _prune_old_preview_jobs_locked()
        snap = _public_preview_job(job_state)

    for old_id in superseded_ids:
        background_job_manager.cancel("strm_platform_preview", old_id, message="已被新预演请求替代")

    worker_params = dict(public_params)
    worker_params["prefix_url"] = prefix_url

    def _on_queued_cancel() -> None:
        cancel_ev.set()
        with _PREVIEW_JOBS_LOCK:
            cur = _PREVIEW_JOBS.get(job_id)
            if cur is not None and not cur.get("finished"):
                cur["status"] = "cancelled"
                cur["stage"] = "cancelled"
                cur["cancelled"] = True
                cur["cancel_requested"] = True
                cur["finished"] = True
                cur["message"] = "预演任务在排队阶段已取消"
                cur["updated_at"] = _now_utc_z()
                cur["_finished_mono"] = time.monotonic()
            _PREVIEW_CANCEL_EVENTS.pop(job_id, None)

    try:
        background_job_manager.submit(
            "strm_platform_preview",
            lambda ctx: _run_platform_preview_job(job_id, worker_params, cancel_ev, ctx),
            name="跨平台 STRM 匹配预演" if mode == "rewrite_strm" else "旧平台元数据目录对齐预演",
            max_concurrency=1,
            stoppable=True,
            job_id=job_id,
            cancel_event=cancel_ev,
            on_cancel=_on_queued_cancel,
        )
    except Exception as exc:
        with _PREVIEW_JOBS_LOCK:
            cur = _PREVIEW_JOBS.get(job_id)
            if cur is not None:
                cur["status"] = "failed"
                cur["stage"] = "failed"
                cur["finished"] = True
                cur["error"] = str(exc)[:400]
                cur["message"] = f"预演任务提交失败：{exc}"
                cur["updated_at"] = _now_utc_z()
                cur["_finished_mono"] = time.monotonic()
            _PREVIEW_CANCEL_EVENTS.pop(job_id, None)
        raise

    return {"ok": True, "reused": False, "job_id": job_id, "job": snap, "message": "预演任务已启动"}

from app.services.dl302_strm_parts.platform_migrate_parts.jobs_submit import (_run_platform_preview_job)  # noqa: E402
