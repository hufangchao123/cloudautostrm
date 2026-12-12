"""v2.65.0: 向后兼容薄门面——纯规范化逻辑统一委托 `app.services.media_parser`，仅保留本地 `.nfo` 文件读取。"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re

from app.core.net_safety import is_path_within
from app.services.media_parser.info_path import _STRUCTURAL_DIR_RE

from app.services.media_parser.normalizers import (
    NO_VOTE_DIR_KEYWORDS,
    clean_anti_censorship_text,
    extract_homophone_dir_hint,
    extract_roman_or_english_season,
    is_no_vote_collection_dir,
    rescue_obfuscated_bracket_title,
    should_unwrap_single_wrapper_dir,
    strip_collection_dir_suffix,
    strip_leading_platform_prefix,
    trad_to_simp,
)
from app.services.media_parser.season_resolver import (
    convert_absolute_episode as convert_absolute_episode_via_seasons,
)

logger = logging.getLogger(__name__)

_RE_NFO_TMDBID = re.compile(
    r"<\s*(?:tmdbid|uniqueid[^>]*type=[\"']tmdb[\"'][^>]*)>\s*(\d{1,10})\s*<\s*/\s*(?:tmdbid|uniqueid)\s*>",
    re.I,
)


def _read_single_nfo_tmdbid(path: str) -> int | None:
    if not path or os.path.islink(path) or not os.path.isfile(path):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "r", encoding="utf-8", errors="ignore") as fp:
            content = fp.read(16384)
    except OSError as exc:
        logger.debug("read local nfo %s failed: %s", path, exc)
        return None
    m = _RE_NFO_TMDBID.search(content)
    if m and m.group(1).isdigit():
        tid = int(m.group(1))
        if tid > 0:
            return tid
    return None


def read_tmdbid_from_local_nfo(dir_path: str, stem: str = "", *, root_boundary: str = "") -> int | None:
    """同目录已有 `.nfo` 提取 `<tmdbid>`；季子目录（Season 01 等）安全上溯一层读取 `parent/tvshow.nfo`。"""
    if not dir_path or os.path.islink(dir_path) or not os.path.isdir(dir_path):
        return None
    candidates: list[str] = []
    if stem:
        candidates.append(os.path.join(dir_path, f"{stem}.nfo"))
    candidates.append(os.path.join(dir_path, "tvshow.nfo"))
    candidates.append(os.path.join(dir_path, "movie.nfo"))
    for path in candidates:
        tid = _read_single_nfo_tmdbid(path)
        if tid is not None:
            return tid

    # v3.3.0 WP-2.6: 若当前目录是季子目录，安全上溯一层读取父目录 tvshow.nfo
    base_name = os.path.basename(os.path.normpath(dir_path)).strip()
    if base_name and _STRUCTURAL_DIR_RE.match(base_name):
        parent_dir = os.path.dirname(os.path.normpath(dir_path))
        if parent_dir and parent_dir != os.path.normpath(dir_path) and not os.path.islink(parent_dir) and os.path.isdir(parent_dir):
            if root_boundary:
                try:
                    if not is_path_within(Path(parent_dir).resolve(), Path(root_boundary).resolve()):
                        return None
                except OSError as exc:
                    logger.debug("read_tmdbid_from_local_nfo resolve parent failed: %s", exc)
                    return None
            return _read_single_nfo_tmdbid(os.path.join(parent_dir, "tvshow.nfo"))
    return None


__all__ = [
    "NO_VOTE_DIR_KEYWORDS",
    "clean_anti_censorship_text",
    "convert_absolute_episode_via_seasons",
    "extract_homophone_dir_hint",
    "extract_roman_or_english_season",
    "is_no_vote_collection_dir",
    "read_tmdbid_from_local_nfo",
    "rescue_obfuscated_bracket_title",
    "should_unwrap_single_wrapper_dir",
    "strip_collection_dir_suffix",
    "strip_leading_platform_prefix",
    "trad_to_simp",
]
