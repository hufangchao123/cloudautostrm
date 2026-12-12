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

from app.services.dl302_strm_parts.platform_migrate_parts.matching import (_ALIGN_META_SAMPLE_LIMIT, _CacheMatchIndex, _CachedMediaRef, _METADATA_COMPANION_SUBDIRS, _METADATA_IMAGE_EXTS, _METADATA_SUBTITLE_EXTS, _PreviewCancelledError, _SKIP_DIR_NAMES, _VIDEO_SKIP_EXTS, _extract_id_hints_from_url, _extract_url_tail_candidates, _norm_dir_key, _normalize_prefix_seg, _strip_media_ext)

def _iter_disk_strm_files(
    root: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> Iterator[tuple[Path, str]]:
    """高速安全迭代目标目录下全部真实 `.strm` 文件（单趟 DirEntry，仅目录级防符号链接逃逸，零单文件 resolve）。"""
    resolved_root = root.resolve()
    stack: list[tuple[Path, str]] = [(resolved_root, "")]
    scanned_dirs = 0
    scanned_strm = 0
    last_emit = time.monotonic()

    while stack:
        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()
        cur_dir, cur_rel = stack.pop()
        scanned_dirs += 1
        subdirs: list[tuple[Path, str]] = []
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    if name in _SKIP_DIR_NAMES or name.startswith(".dl302_strm_"):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            sub_path = Path(entry.path)
                            sub_res = sub_path.resolve()
                            if is_path_within(sub_res, resolved_root, strict_child=True):
                                sub_rel = f"{cur_rel}/{name}" if cur_rel else name
                                subdirs.append((sub_res, sub_rel))
                            continue
                        if not name.lower().endswith(".strm"):
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError as exc:
                        logger.debug("scandir entry skipped path=%s err=%s", entry.path, exc)
                        continue
                    rel_posix = f"{cur_rel}/{name}" if cur_rel else name
                    scanned_strm += 1
                    yield Path(entry.path), rel_posix
                    if cancel_ev is not None and (scanned_strm & 255) == 0 and cancel_ev.is_set():
                        raise _PreviewCancelledError()
                    if progress_cb is not None and (
                        (scanned_strm % 500 == 0) or (time.monotonic() - last_emit >= 0.25)
                    ):
                        last_emit = time.monotonic()
                        progress_cb(scanned_dirs, scanned_strm)
        except OSError as exc:
            logger.debug("scandir skipped cur=%s err=%s", cur_dir, exc)
            continue
        for sd in reversed(subdirs):
            stack.append(sd)
        if progress_cb is not None and (
            (scanned_dirs % 200 == 0) or (time.monotonic() - last_emit >= 0.25)
        ):
            last_emit = time.monotonic()
            progress_cb(scanned_dirs, scanned_strm)
    if progress_cb is not None:
        progress_cb(scanned_dirs, scanned_strm)

def _detect_best_strm_alignment(
    sample_rels: list[str],
    cache_idx: _CacheMatchIndex,
    *,
    explicit_strip: str | None = None,
    explicit_prepend: str | None = None,
) -> tuple[str, str, str]:
    """自动探测磁盘 `.strm` 相对路径到网盘缓存路径的最佳前缀对齐规则。"""
    strip_override = _normalize_prefix_seg(explicit_strip) if explicit_strip is not None and str(explicit_strip).strip() else None
    prepend_override = _normalize_prefix_seg(explicit_prepend) if explicit_prepend is not None and str(explicit_prepend).strip() else None

    if strip_override is not None or prepend_override is not None:
        s_val = strip_override or ""
        p_val = prepend_override or ""
        # 检查 full 还是 rel 命中更多
        rel_hits = 0
        full_hits = 0
        for rel in sample_rels:
            no_ext = _strip_media_ext(rel).lower()
            if s_val and no_ext.startswith(s_val.lower()):
                no_ext = no_ext[len(s_val) :]
            cand = f"{p_val.lower()}{no_ext}" if p_val else no_ext
            if cand in cache_idx.by_rel_no_ext:
                rel_hits += 1
            if cand in cache_idx.by_full_no_ext:
                full_hits += 1
        field = "full" if full_hits > rel_hits else "rel"
        return s_val, p_val, field

    # 收集候选剥离前缀（空 + 磁盘样本前 1~2 级高频目录 + 账号名 + 扫描根段）
    top1_counter: Counter[str] = Counter()
    top2_counter: Counter[str] = Counter()
    for rel in sample_rels:
        parts = [p for p in rel.split("/") if p]
        if len(parts) >= 2:
            top1_counter[f"{parts[0]}/"] += 1
        if len(parts) >= 3:
            top2_counter[f"{parts[0]}/{parts[1]}/"] += 1

    strip_cands: list[str] = [""]
    for pref, _ in top1_counter.most_common(4):
        if pref not in strip_cands:
            strip_cands.append(pref)
    for pref, _ in top2_counter.most_common(4):
        if pref not in strip_cands:
            strip_cands.append(pref)
    for acc in cache_idx.account_names:
        cand = f"{acc}/"
        if cand not in strip_cands:
            strip_cands.append(cand)
    for seg in cache_idx.scan_root_segs:
        cand = f"{seg}/"
        if cand not in strip_cands:
            strip_cands.append(cand)

    prepend_cands: list[str] = [""]
    for seg in cache_idx.scan_root_segs:
        cand = f"{seg}/"
        if cand not in prepend_cands:
            prepend_cands.append(cand)

    best_score = -1
    best_tuple = ("", "", "rel")
    for s_val in strip_cands:
        s_low = s_val.lower()
        for p_val in prepend_cands:
            p_low = p_val.lower()
            for field, table in (("rel", cache_idx.by_rel_no_ext), ("full", cache_idx.by_full_no_ext)):
                hits = 0
                for rel in sample_rels:
                    no_ext = _strip_media_ext(rel).lower()
                    if s_low:
                        if not no_ext.startswith(s_low):
                            continue
                        no_ext = no_ext[len(s_low) :]
                    cand = f"{p_low}{no_ext}" if p_low else no_ext
                    if cand in table:
                        hits += 1
                # 同分优先更简洁规则（少剥离、少补齐、rel 优先）
                tie_bonus = (0 if s_val else 2) + (0 if p_val else 1) + (1 if field == "rel" else 0)
                score = hits * 10 + tie_bonus
                if hits > 0 and score > best_score:
                    best_score = score
                    best_tuple = (s_val, p_val, field)
    return best_tuple

def _match_single_strm(
    rel_posix: str,
    first_line: str,
    cache_idx: _CacheMatchIndex,
    *,
    strip_prefix: str,
    prepend_prefix: str,
    align_field: str,
) -> tuple[str, _CachedMediaRef | None]:
    """4 级零 API 匹配：返回 (strategy_or_reason, matched_ref)。"""
    # Level 1: pick_code / fid 直连
    pc, fid = _extract_id_hints_from_url(first_line)
    if pc:
        hits = cache_idx.by_pick_code.get(pc.lower()) or []
        if len(hits) == 1:
            return "id_direct", hits[0]
    if fid:
        hits = cache_idx.by_fid.get(fid) or []
        if len(hits) == 1:
            return "id_direct", hits[0]

    # Level 2a: 磁盘相对路径经对齐映射
    no_ext = _strip_media_ext(rel_posix).lower()
    s_low = strip_prefix.lower()
    p_low = prepend_prefix.lower()
    aligned = no_ext[len(s_low) :] if (s_low and no_ext.startswith(s_low)) else no_ext
    aligned = f"{p_low}{aligned}" if p_low else aligned

    primary_table = cache_idx.by_full_no_ext if align_field == "full" else cache_idx.by_rel_no_ext
    secondary_table = cache_idx.by_rel_no_ext if align_field == "full" else cache_idx.by_full_no_ext

    for table in (primary_table, secondary_table):
        hits = table.get(aligned) or []
        if len(hits) == 1:
            return "path_aligned", hits[0]
        if len(hits) > 1:
            return "ambiguous", None

    # Level 2b: 解析旧 .strm URL 内部携带的网盘路径尾部
    for tail in _extract_url_tail_candidates(first_line):
        for table in (cache_idx.by_full_no_ext, cache_idx.by_rel_no_ext):
            hits = table.get(tail) or []
            if len(hits) == 1:
                return "url_path", hits[0]

    # Level 3: 「父目录名 + 去后缀文件名」严格唯一兜底
    parts = [p for p in no_ext.split("/") if p]
    if len(parts) >= 2:
        key = (parts[-2], parts[-1])
        hits = cache_idx.by_parent_stem.get(key) or []
        if len(hits) == 1:
            return "parent_stem", hits[0]
        if len(hits) > 1:
            return "ambiguous", None

    return "unmatched", None

def _is_importable_metadata_name(name: str) -> bool:
    """纯字符串过滤可导入的本地元数据文件名（0 系统调用）。"""
    if not name or name.startswith(".") or name.startswith(".dl302_strm_"):
        return False
    low = name.lower()
    dot_idx = low.rfind(".")
    ext = low[dot_idx:] if dot_idx > 0 else ""
    if ext in _VIDEO_SKIP_EXTS:
        return False
    if ext == ".nfo" or ext in _METADATA_IMAGE_EXTS or ext in _METADATA_SUBTITLE_EXTS:
        return True
    if low.endswith("-mediainfo.json"):
        return True
    return False

def _is_importable_metadata_file(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    return _is_importable_metadata_name(path.name)

_SEASON_SUBDIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|specials|第\s*\d+\s*季|特别篇|番外篇?)$",
    re.IGNORECASE,
)

def _is_season_subdir_name(name: str) -> bool:
    clean = str(name or "").strip()
    if not clean:
        return False
    if _SEASON_SUBDIR_RE.match(clean):
        return True
    from app.services.strm_scrape.batch_engine import is_season_dir_name

    return bool(is_season_dir_name(clean))

@dataclass
class _TargetStrmSnapshot:
    """目标 STRM 目录单趟扫描快照：同时服务于目录对齐、剧集父目录放行、已有文件判重与缺失 NFO 计算。"""

    direct_strm_dirs: dict[str, str] = field(default_factory=dict)
    show_parent_dirs: set[str] = field(default_factory=set)
    dir_rel_by_key: dict[str, str] = field(default_factory=dict)
    existing_files_by_dir: dict[str, set[str]] = field(default_factory=dict)
    strm_rels_by_dir: dict[str, list[str]] = field(default_factory=dict)
    dirs_with_nfo: set[str] = field(default_factory=set)
    dirs_with_tvshow_nfo: set[str] = field(default_factory=set)
    strm_count: int = 0
    scanned_dirs: int = 0

def _scan_target_strm_tree(
    root: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> _TargetStrmSnapshot:
    """单趟高速扫描目标 STRM 目录树（零单文件 resolve / stat，单趟产出全量目录与文件快照）。"""
    from app.services.strm_scrape.batch_engine import is_season_dir_name

    resolved_root = root.resolve()
    snap = _TargetStrmSnapshot()
    stack: list[tuple[Path, str]] = [(resolved_root, "")]
    last_emit = time.monotonic()

    while stack:
        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()
        cur_dir, cur_rel = stack.pop()
        snap.scanned_dirs += 1
        dir_key = _norm_dir_key(cur_rel)
        if dir_key not in snap.dir_rel_by_key:
            snap.dir_rel_by_key[dir_key] = cur_rel

        existing_names: set[str] | None = None
        dir_strm_rels: list[str] | None = None
        has_nfo = False
        has_tvshow_nfo = False
        subdirs: list[tuple[Path, str]] = []

        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    name_low = name.lower()
                    if name in _SKIP_DIR_NAMES or name.startswith(".dl302_strm_"):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if name.startswith(".") and name_low != ".actors":
                                continue
                            sub_res = Path(entry.path).resolve()
                            if is_path_within(sub_res, resolved_root, strict_child=True):
                                sub_rel = f"{cur_rel}/{name}" if cur_rel else name
                                subdirs.append((sub_res, sub_rel))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError as exc:
                        logger.debug("target scandir entry skipped path=%s err=%s", entry.path, exc)
                        continue

                    if existing_names is None:
                        existing_names = set()
                    existing_names.add(_norm_dir_key(name))

                    if name_low.endswith(".strm"):
                        rel_posix = f"{cur_rel}/{name}" if cur_rel else name
                        if dir_strm_rels is None:
                            dir_strm_rels = []
                        dir_strm_rels.append(rel_posix)
                        snap.strm_count += 1
                    elif name_low.endswith(".nfo"):
                        has_nfo = True
                        if name_low == "tvshow.nfo":
                            has_tvshow_nfo = True
        except OSError as exc:
            logger.debug("target scandir skipped cur=%s err=%s", cur_dir, exc)
            continue

        if existing_names:
            snap.existing_files_by_dir[dir_key] = existing_names
        if has_nfo:
            snap.dirs_with_nfo.add(dir_key)
        if has_tvshow_nfo:
            snap.dirs_with_tvshow_nfo.add(dir_key)
        if dir_strm_rels:
            if dir_key not in snap.direct_strm_dirs:
                snap.direct_strm_dirs[dir_key] = cur_rel
            snap.strm_rels_by_dir[dir_key] = dir_strm_rels
            if cur_rel:
                leaf = cur_rel.rsplit("/", 1)[-1].strip()
                if _SEASON_SUBDIR_RE.match(leaf) or is_season_dir_name(leaf):
                    grand = posixpath_dirname(cur_rel)
                    if grand:
                        snap.show_parent_dirs.add(_norm_dir_key(grand))

        for sd in reversed(subdirs):
            stack.append(sd)

        if progress_cb is not None and (
            (snap.scanned_dirs % 200 == 0) or (time.monotonic() - last_emit >= 0.25)
        ):
            last_emit = time.monotonic()
            progress_cb(snap.scanned_dirs, snap.strm_count)

    if progress_cb is not None:
        progress_cb(snap.scanned_dirs, snap.strm_count)
    return snap

def _collect_strm_parent_dirs(root: Path) -> set[str]:
    """收集目标目录内包含至少一个 .strm 文件的相对目录集合（NFC 小写键）及其季目录的直接剧集父目录。"""
    snap = _scan_target_strm_tree(root)
    return set(snap.direct_strm_dirs.keys()) | snap.show_parent_dirs

def _is_allowed_metadata_target_dir(
    dst_parent_key: str,
    direct_dirs: set[str] | dict[str, str],
    show_parents: set[str],
) -> tuple[bool, str]:
    """判断映射后的目标父目录是否命中允许的 STRM 作品目录体系（direct / show_parent / companion_subdir）。"""
    if dst_parent_key in direct_dirs:
        return True, "direct"
    if dst_parent_key and dst_parent_key in show_parents:
        return True, "show_parent"
    if dst_parent_key:
        parent_key, _, leaf = dst_parent_key.rpartition("/")
        if leaf in _METADATA_COMPANION_SUBDIRS:
            if parent_key in direct_dirs or (parent_key and parent_key in show_parents):
                return True, "companion_subdir"
    return False, "unmatched"

def _resolve_canonical_target_rel(mapped_rel: str, dir_rel_by_key: dict[str, str]) -> str:
    """在区分大小写的 Linux 盘上，将映射目录对齐到目标已存在的实际大小写目录路径，防止裂出重复目录。"""
    parent_rel, sep, fname = mapped_rel.rpartition("/")
    if not sep or not parent_rel:
        return mapped_rel
    parent_key = _norm_dir_key(parent_rel)
    canonical_parent = dir_rel_by_key.get(parent_key)
    if canonical_parent is not None:
        return f"{canonical_parent}/{fname}" if canonical_parent else fname
    grand_rel, g_sep, leaf = parent_rel.rpartition("/")
    if g_sep and grand_rel and leaf.lower() in _METADATA_COMPANION_SUBDIRS:
        canonical_grand = dir_rel_by_key.get(_norm_dir_key(grand_rel))
        if canonical_grand is not None:
            prefix = f"{canonical_grand}/{leaf}" if canonical_grand else leaf
            return f"{prefix}/{fname}"
    return mapped_rel

def posixpath_dirname(rel_posix: str) -> str:
    clean = str(rel_posix or "").replace("\\", "/").strip("/")
    parent, _, _ = clean.rpartition("/")
    return parent

def _iter_importable_metadata_files_fast(
    src_root: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> Iterator[tuple[Path, str, int]]:
    """单趟高速遍历源目录可导入元数据文件（允许 `.actors`；先纯字符串过滤后缀再单次 stat；零单文件 resolve）。"""
    resolved_root = src_root.resolve()
    stack: list[tuple[Path, str]] = [(resolved_root, "")]
    scanned_dirs = 0
    scanned_files = 0
    last_emit = time.monotonic()

    while stack:
        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()
        cur_dir, cur_rel = stack.pop()
        scanned_dirs += 1
        subdirs: list[tuple[Path, str]] = []
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    name_low = name.lower()
                    if name in _SKIP_DIR_NAMES or name.startswith(".dl302_strm_"):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if name.startswith(".") and name_low != ".actors":
                                continue
                            sub_res = Path(entry.path).resolve()
                            if is_path_within(sub_res, resolved_root, strict_child=True):
                                sub_rel = f"{cur_rel}/{name}" if cur_rel else name
                                subdirs.append((sub_res, sub_rel))
                            continue
                        if not _is_importable_metadata_name(name):
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        logger.debug("metadata entry skipped path=%s err=%s", entry.path, exc)
                        continue
                    rel_posix = f"{cur_rel}/{name}" if cur_rel else name
                    scanned_files += 1
                    yield Path(entry.path), rel_posix, int(st.st_size or 0)
                    if cancel_ev is not None and (scanned_files & 255) == 0 and cancel_ev.is_set():
                        raise _PreviewCancelledError()
                    if progress_cb is not None and (
                        (scanned_files % 500 == 0) or (time.monotonic() - last_emit >= 0.25)
                    ):
                        last_emit = time.monotonic()
                        progress_cb(scanned_dirs, scanned_files)
        except OSError as exc:
            logger.debug("metadata scandir skipped cur=%s err=%s", cur_dir, exc)
            continue
        for sd in reversed(subdirs):
            stack.append(sd)
        if progress_cb is not None and (
            (scanned_dirs % 200 == 0) or (time.monotonic() - last_emit >= 0.25)
        ):
            last_emit = time.monotonic()
            progress_cb(scanned_dirs, scanned_files)
    if progress_cb is not None:
        progress_cb(scanned_dirs, scanned_files)

def _iter_importable_metadata_files(src_root: Path) -> Iterator[tuple[Path, str, int]]:
    return _iter_importable_metadata_files_fast(src_root)

def _stratified_sample_dirs(
    all_dirs: Iterable[str],
    *,
    limit: int = _ALIGN_META_SAMPLE_LIMIT,
) -> list[str]:
    """按一级目录分层均匀抽样唯一目录，彻底消除字母序前 300 个目录的抽样偏倚。"""
    buckets: dict[str, list[str]] = {}
    seen: set[str] = set()
    for raw_dir in all_dirs:
        key = _norm_dir_key(raw_dir)
        if key in seen:
            continue
        seen.add(key)
        top = key.split("/", 1)[0] if key else ""
        buckets.setdefault(top, []).append(raw_dir)

    if not buckets:
        return []
    sampled: list[str] = []
    bucket_lists = list(buckets.values())
    idx = 0
    while len(sampled) < limit:
        added_any = False
        for items in bucket_lists:
            if idx < len(items):
                sampled.append(items[idx])
                added_any = True
                if len(sampled) >= limit:
                    break
        if not added_any:
            break
        idx += 1
    return sampled

def _detect_best_metadata_dir_alignment(
    sample_src_dirs: list[str],
    target_strm_dirs_lower: set[str],
    target_root: Path,
    *,
    source_name: str,
    explicit_strip: str | None = None,
    explicit_prepend: str | None = None,
    target_orig_dirs: Iterable[str] | None = None,
) -> tuple[str, str]:
    strip_override = _normalize_prefix_seg(explicit_strip) if explicit_strip is not None and str(explicit_strip).strip() else None
    prepend_override = _normalize_prefix_seg(explicit_prepend) if explicit_prepend is not None and str(explicit_prepend).strip() else None
    if strip_override is not None or prepend_override is not None:
        return strip_override or "", prepend_override or ""

    if not target_strm_dirs_lower:
        return "", ""

    target_keys = {_norm_dir_key(d) for d in target_strm_dirs_lower}

    strip_cands: list[str] = [""]
    strip_seen: set[str] = {""}
    top1_src: Counter[str] = Counter()
    top2_src: Counter[str] = Counter()
    for d in sample_src_dirs:
        parts = [p for p in str(d or "").replace("\\", "/").strip("/").split("/") if p]
        if len(parts) >= 2:
            top1_src[f"{parts[0]}/"] += 1
        if len(parts) >= 3:
            top2_src[f"{parts[0]}/{parts[1]}/"] += 1
    for pref, _ in top1_src.most_common(6) + top2_src.most_common(6):
        pk = _norm_dir_key(pref)
        if pk not in strip_seen:
            strip_seen.add(pk)
            strip_cands.append(pref)

    prepend_cands: list[str] = [""]
    prepend_seen: set[str] = {""}

    def _add_prepend(cand: str) -> None:
        ck = _norm_dir_key(cand)
        if ck and ck not in prepend_seen:
            prepend_seen.add(ck)
            prepend_cands.append(cand)

    if source_name:
        _add_prepend(f"{source_name}/")
    try:
        with os.scandir(target_root) as it:
            top_count = 0
            for e in it:
                if not e.name.startswith(".") and e.is_dir(follow_symlinks=False):
                    _add_prepend(f"{e.name}/")
                    top_count += 1
                    if top_count >= 16:
                        break
    except OSError as exc:
        logger.debug("scan target top dirs skipped root=%s err=%s", target_root, exc)

    if target_orig_dirs is not None:
        top1_dst: Counter[str] = Counter()
        top2_dst: Counter[str] = Counter()
        for td in target_orig_dirs:
            parts = [p for p in str(td or "").replace("\\", "/").strip("/").split("/") if p]
            if len(parts) >= 2:
                top1_dst[f"{parts[0]}/"] += 1
            if len(parts) >= 3:
                top2_dst[f"{parts[0]}/{parts[1]}/"] += 1
        for pref, _ in top1_dst.most_common(6) + top2_dst.most_common(6):
            _add_prepend(pref)

    sample_norm_parts = [
        [seg for seg in _norm_dir_key(d).split("/") if seg]
        for d in sample_src_dirs
    ]
    strip_parsed = [(s_val, [seg for seg in _norm_dir_key(s_val).split("/") if seg]) for s_val in strip_cands]
    prepend_parsed = [(p_val, _norm_dir_key(p_val)) for p_val in prepend_cands]

    best_score = -1
    best_pair = ("", "")
    for s_val, s_segs in strip_parsed:
        s_len = len(s_segs)
        # 预过滤可剥离的样本目录，加速内层循环
        stripped_samples: list[str] = []
        for d_segs in sample_norm_parts:
            if s_len:
                if len(d_segs) < s_len or d_segs[:s_len] != s_segs:
                    continue
                stripped_samples.append("/".join(d_segs[s_len:]))
            else:
                stripped_samples.append("/".join(d_segs))
        if not stripped_samples:
            continue

        for p_val, p_key in prepend_parsed:
            hits = 0
            for rem in stripped_samples:
                cand = f"{p_key}/{rem}" if (p_key and rem) else (p_key or rem)
                if cand in target_keys:
                    hits += 1
            if hits <= 0:
                continue
            depth_penalty = s_len * 2 + (p_key.count("/") + 1 if p_key else 0)
            score = hits * 100 - depth_penalty
            if score > best_score:
                best_score = score
                best_pair = (s_val, p_val)
    return best_pair

def _map_rel_path(rel_posix: str, strip_prefix: str, prepend_prefix: str) -> str:
    clean = str(rel_posix or "").replace("\\", "/").strip("/")
    if strip_prefix:
        strip_segs = [s for s in strip_prefix.replace("\\", "/").strip("/").split("/") if s]
        rel_segs = [s for s in clean.split("/") if s]
        if (
            strip_segs
            and len(rel_segs) >= len(strip_segs)
            and all(_norm_dir_key(rel_segs[i]) == _norm_dir_key(strip_segs[i]) for i in range(len(strip_segs)))
        ):
            clean = "/".join(rel_segs[len(strip_segs) :])
    if prepend_prefix:
        pref = prepend_prefix.replace("\\", "/").strip("/")
        clean = f"{pref}/{clean}" if clean else pref
    return clean

def _extract_unmatched_prefix_bucket(src_dir: str) -> str:
    """将未命中源目录按 1~2 级分类目录聚合成可操作的跳过分布桶。"""
    parts = [p for p in str(src_dir or "").replace("\\", "/").strip("/").split("/") if p]
    if len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}/"
    if len(parts) >= 1:
        return f"{parts[0]}/"
    return "(根目录)"
