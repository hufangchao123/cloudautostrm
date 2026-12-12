"""全局自定义识别词与显式 `{tmdb-ID}` 强锁定引擎（零数据库迁移，持久化于 SystemConfig）。

支持 5 种可视化规则（同时作用于父目录名与文件名）：
- `ignore`        : 屏蔽词/正则（命中即删除）
- `replace`       : 普通文本替换（如 `跑男12` -> `奔跑吧 S12`）
- `regex_replace` : 正则替换（支持分组回引，经 validate_safe_regex 防 ReDoS）
- `tmdb_bind`     : 命中关键词/正则直接强锁定 `tmdb_id` + `media_type` + 可选 `season`
- `ep_offset`     : 命中关键词/正则为识别出的集号叠加 `episode_offset`（支持正负偏移）
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import re
import uuid
from typing import Any, Iterable

from sqlalchemy.orm import Session

from app.core.net_safety import validate_safe_regex
from app.services.media_parser.info_path import extract_parent_season_year as _mp_extract_parent_season_year
from app.services.media_parser.words_bridge import (
    apply_mpv2_offset_word,
    extract_embedded_meta_tag,
    validate_mpv2_offset_rule,
)
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

GLOBAL_IDENTIFY_WORDS_KEY = "global_identify_words"
GLOBAL_RULE_TYPES: tuple[str, ...] = (
    "ignore",
    "replace",
    "regex_replace",
    "tmdb_bind",
    "ep_offset",
)


@dataclass(slots=True)
class IdentifyWordsOutcome:
    """应用全局自定义识别词后的结果。"""

    file_name: str
    parent_dir: str
    bound_tmdb_id: int | None = None
    bound_media_type: str | None = None
    bound_season: int | None = None
    episode_offset: int = 0
    episode_override: int | None = None
    episode_group_id: str | None = None
    matched_rules: list[str] = field(default_factory=list)
    pending_mpv2_rules: list[tuple[str, str]] = field(default_factory=list)


def extract_explicit_tmdb_tag(file_name: str = "", parent_dir: str = "") -> tuple[int | None, str | None, str]:
    """从文件名或父目录提取显式 `{[tmdbid=...]}` / `{tmdb-12345}` 强锁定标记（委托 media_parser）。"""
    tag = extract_embedded_meta_tag(file_name=file_name, parent_dir=parent_dir)
    if tag is None or tag.tmdb_id is None:
        return None, None, ""
    return tag.tmdb_id, tag.media_type, tag.raw_tag


def extract_parent_season_year(parent_dir: str = "", directory_title: str = "") -> tuple[int | None, int | None]:
    """从多级父目录提取显式单季号与发行年份（委托 media_parser，跳过多季合集范围）。"""
    return _mp_extract_parent_season_year(parent_dir, directory_title)


def _is_safe_regex(pattern: str) -> bool:
    try:
        validate_safe_regex(pattern)
        return True
    except ValueError as exc:
        logger.debug("unsafe or invalid identify_word regex %r: %s", pattern, exc)
        return False


def normalize_global_identify_words(raw: Any) -> list[dict[str, Any]]:
    """规范化并校验全局自定义识别词列表（拒绝危险 ReDoS 正则）。"""
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception as exc:
            logger.debug("parse global_identify_words json failed: %s", exc)
            return []
    if not isinstance(raw, list):
        return []

    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rule_type = str(item.get("rule_type") or "replace").strip().lower()
        if rule_type not in GLOBAL_RULE_TYPES:
            continue
        pattern = str(item.get("pattern") or "").strip()
        if not pattern:
            continue
        if rule_type in ("ignore", "regex_replace", "tmdb_bind", "ep_offset"):
            if rule_type == "ep_offset" and ">>" in pattern:
                if not validate_mpv2_offset_rule(pattern):
                    continue
            elif not _is_safe_regex(pattern):
                continue
        rid = str(item.get("id") or "").strip() or f"iw_{uuid.uuid4().hex[:10]}"
        enabled = bool(item.get("enabled", True))
        replacement = str(item.get("replacement") or "") if rule_type in ("replace", "regex_replace") else ""
        tmdb_id: int | None = None
        if rule_type == "tmdb_bind":
            try:
                v = int(item.get("tmdb_id") or 0)
                if v > 0:
                    tmdb_id = v
            except (TypeError, ValueError):
                tmdb_id = None
            if tmdb_id is None:
                continue
        media_type = str(item.get("media_type") or "auto").strip().lower()
        if media_type not in ("auto", "tv", "movie"):
            media_type = "auto"
        season: int | None = None
        if item.get("season") not in (None, ""):
            try:
                sv = int(item.get("season"))
                if 0 <= sv <= 99:
                    season = sv
            except (TypeError, ValueError):
                season = None
        episode_group_id: str | None = None
        if rule_type == "tmdb_bind":
            raw_gid = str(item.get("episode_group_id") or "").strip()
            if raw_gid and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_gid):
                episode_group_id = raw_gid
        ep_offset = 0
        if rule_type == "ep_offset":
            try:
                ep_offset = max(-5000, min(5000, int(item.get("episode_offset") or 0)))
            except (TypeError, ValueError):
                ep_offset = 0
            if ep_offset == 0 and ">>" not in pattern:
                continue
        note = str(item.get("note") or "").strip()[:120]
        out.append(
            {
                "id": rid,
                "enabled": enabled,
                "rule_type": rule_type,
                "pattern": pattern,
                "replacement": replacement,
                "tmdb_id": tmdb_id,
                "media_type": media_type,
                "season": season,
                "episode_group_id": episode_group_id,
                "episode_offset": ep_offset,
                "note": note,
            }
        )
    return out


def get_global_identify_words(db: Session | None) -> list[dict[str, Any]]:
    """读取全部全局自定义识别词（统一走 system_config_store）。"""
    if db is None:
        return []
    try:
        raw = read_config_raw(db, GLOBAL_IDENTIFY_WORDS_KEY)
    except Exception as exc:
        logger.debug("load global_identify_words failed: %s", exc)
        return []
    if not raw:
        return []
    return normalize_global_identify_words(raw)


def save_global_identify_words(db: Session, rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验并持久化全局自定义识别词至 SystemConfig（统一走 system_config_store）。"""
    normalized = normalize_global_identify_words(rules)
    write_config_raw(db, GLOBAL_IDENTIFY_WORDS_KEY, normalized, commit=False)
    return normalized


def _apply_text_rule(text: str, rule_type: str, pattern: str, replacement: str) -> tuple[str, bool]:
    if not text:
        return text, False
    if rule_type == "replace":
        if pattern in text:
            return text.replace(pattern, replacement), True
        return text, False
    if not _is_safe_regex(pattern):
        return text, False
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        logger.debug("compile identify word regex %r failed: %s", pattern, exc)
        return text, False
    if not compiled.search(text):
        return text, False
    try:
        replaced = compiled.sub("" if rule_type == "ignore" else replacement, text)
        return replaced, replaced != text
    except re.error as exc:
        logger.debug("apply identify word regex %r failed: %s", pattern, exc)
        return text, False


def apply_global_identify_words(
    *,
    file_name: str,
    parent_dir: str = "",
    rules: Iterable[dict[str, Any]] = (),
) -> IdentifyWordsOutcome:
    """将全局自定义识别词同时作用于文件名与父目录名，并提取 TMDB 强绑定与集号偏移。"""
    cur_file = str(file_name or "")
    cur_parent = str(parent_dir or "")
    outcome = IdentifyWordsOutcome(file_name=cur_file, parent_dir=cur_parent)

    for rule in rules or ():
        if not isinstance(rule, dict) or not bool(rule.get("enabled", True)):
            continue
        rtype = str(rule.get("rule_type") or "").strip().lower()
        pattern = str(rule.get("pattern") or "").strip()
        if not pattern:
            continue
        note = str(rule.get("note") or "").strip()

        if rtype in ("ignore", "replace", "regex_replace"):
            repl = str(rule.get("replacement") or "")
            new_file, hit_f = _apply_text_rule(cur_file, rtype, pattern, repl)
            new_parent, hit_p = _apply_text_rule(cur_parent, rtype, pattern, repl)
            if hit_f or hit_p:
                cur_file = new_file
                cur_parent = new_parent
                label = note or f"{rtype}:{pattern}"
                outcome.matched_rules.append(label)
        elif rtype == "ep_offset" and ">>" in pattern:
            haystack = f"{cur_parent}/{cur_file}" if cur_parent else cur_file
            if "<>" in pattern:
                mp_res = apply_mpv2_offset_word(haystack, pattern)
                if mp_res.matched:
                    if mp_res.new_episode is not None:
                        outcome.episode_override = mp_res.new_episode
                    if mp_res.new_season is not None:
                        outcome.bound_season = mp_res.new_season
                    outcome.matched_rules.append(f"MPv2 定位偏移（{note or pattern}）")
            else:
                outcome.pending_mpv2_rules.append((pattern, note))
        elif rtype in ("tmdb_bind", "ep_offset"):
            if not _is_safe_regex(pattern):
                continue
            try:
                compiled = re.compile(pattern, re.I)
            except re.error as exc:
                logger.debug("compile identify word pattern %r failed: %s", pattern, exc)
                continue
            haystack = f"{cur_parent}/{cur_file}" if cur_parent else cur_file
            if not compiled.search(haystack):
                continue
            if rtype == "tmdb_bind" and outcome.bound_tmdb_id is None:
                tid = rule.get("tmdb_id")
                if tid and int(tid) > 0:
                    outcome.bound_tmdb_id = int(tid)
                    mt = str(rule.get("media_type") or "auto").strip().lower()
                    outcome.bound_media_type = mt if mt in ("tv", "movie") else None
                    if rule.get("season") is not None:
                        outcome.bound_season = int(rule["season"])
                    raw_gid = str(rule.get("episode_group_id") or "").strip()
                    if raw_gid and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_gid):
                        outcome.episode_group_id = raw_gid
                    season_suffix = f" S{int(outcome.bound_season):02d}" if outcome.bound_season is not None else ""
                    outcome.matched_rules.append(
                        f"识别词强绑 TMDB:{outcome.bound_tmdb_id}{season_suffix}"
                        + (f"（{note}）" if note else "")
                    )
            elif rtype == "ep_offset":
                off = int(rule.get("episode_offset") or 0)
                if off != 0:
                    outcome.episode_offset += off
                    sign = "+" if off > 0 else ""
                    outcome.matched_rules.append(f"集号偏移 {sign}{off}" + (f"（{note}）" if note else ""))

    outcome.file_name = cur_file
    outcome.parent_dir = cur_parent
    return outcome


def apply_pending_mpv2_offset_words(
    outcome: IdentifyWordsOutcome,
    *,
    current_ep: int | None,
) -> tuple[int | None, int | None]:
    """对无 `<>` 的条件型 MPv2 偏移词（如 `千年血战篇-相克谭 >> EP+26`）代入基础集号延迟求值。"""
    if current_ep is None or not outcome.pending_mpv2_rules:
        return None, None
    haystack = f"{outcome.parent_dir}/{outcome.file_name}" if outcome.parent_dir else outcome.file_name
    for pattern, note in outcome.pending_mpv2_rules:
        mp_res = apply_mpv2_offset_word(haystack, pattern, current_ep=current_ep)
        if mp_res.matched:
            if mp_res.new_episode is not None:
                outcome.episode_override = mp_res.new_episode
            if mp_res.new_season is not None:
                outcome.bound_season = mp_res.new_season
            label = f"MPv2 条件偏移（{note or pattern}）"
            if label not in outcome.matched_rules:
                outcome.matched_rules.append(label)
            return mp_res.new_episode, mp_res.new_season
    return None, None


__all__ = [
    "GLOBAL_IDENTIFY_WORDS_KEY",
    "GLOBAL_RULE_TYPES",
    "IdentifyWordsOutcome",
    "apply_global_identify_words",
    "extract_explicit_tmdb_tag",
    "extract_parent_season_year",
    "get_global_identify_words",
    "normalize_global_identify_words",
    "save_global_identify_words",
]
