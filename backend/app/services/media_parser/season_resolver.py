"""5 级确定性定季引擎 + Tier 4 四项红队强化 + 多季绝对集号折算（100% 无状态纯函数）。"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import re
from typing import Any, Sequence

from app.services.media_parser.info_path import extract_dir_single_season, parse_media_path
from app.services.media_parser.normalizers import is_multi_season_range_dir, normalize_title_key
from app.services.media_parser.types import ParsedMedia, is_video_filename

logger = logging.getLogger(__name__)

_RE_AIR_YEAR = re.compile(r"((?:19|20)\d{2})")


@dataclass(frozen=True, slots=True)
class SeasonDecision:
    """确定性定季结果（100% 可追溯 tier 与原因）。"""

    season: int
    episode: int | None
    ep_end: int | None = None
    tier: int = 5  # 1..5
    reason: str = ""
    needs_confirm: bool = False
    converted_from_abs: bool = False
    episode_group_id: str | None = None


@dataclass(frozen=True, slots=True)
class DirEpisodeSummary:
    """全目录视频集号汇总（前置 S00 剥离 + 平铺多篇章按 arc_key 分桶）。"""

    ep_set: frozenset[int] = frozenset()
    dir_max_ep: int = 0
    bucket_ep_sets: dict[str, frozenset[int]] = field(default_factory=dict)
    special_count: int = 0
    total_videos: int = 0

    @property
    def has_multi_arcs(self) -> bool:
        non_empty = [k for k in self.bucket_ep_sets if k]
        return len(non_empty) >= 2


@dataclass(frozen=True, slots=True)
class _NormSeason:
    season_number: int
    episode_count: int
    air_year: int | None
    name: str


def _normalize_tv_seasons(tv_seasons: Sequence[dict[str, Any]] | None) -> list[_NormSeason]:
    """抽取正片季（season_number >= 1）并按季号升序排列。"""
    if not tv_seasons:
        return []
    out: list[_NormSeason] = []
    for raw in tv_seasons:
        if not isinstance(raw, dict):
            continue
        sn_raw = raw.get("season_number")
        if isinstance(sn_raw, bool) or sn_raw is None:
            continue
        try:
            sn = int(sn_raw)
        except (TypeError, ValueError) as exc:
            logger.debug("skip invalid season_number=%r: %s", sn_raw, exc)
            continue
        if sn < 1:
            continue
        eps = raw.get("episodes")
        if isinstance(eps, list) and eps:
            ec = len(eps)
        else:
            try:
                ec = int(raw.get("episode_count") or 0)
            except (TypeError, ValueError) as exc:
                logger.debug("skip invalid episode_count=%r: %s", raw.get("episode_count"), exc)
                ec = 0
        if ec <= 0:
            continue
        air_raw = str(raw.get("air_date") or "").strip()
        if not air_raw and isinstance(eps, list) and eps and isinstance(eps[0], dict):
            air_raw = str(eps[0].get("air_date") or "").strip()
        m_y = _RE_AIR_YEAR.search(air_raw)
        air_year = int(m_y.group(1)) if m_y else None
        out.append(_NormSeason(season_number=sn, episode_count=ec, air_year=air_year, name=str(raw.get("name") or "").strip()))
    out.sort(key=lambda s: s.season_number)
    return out


def detect_cumulative_episode_offset(
    tv_seasons: Sequence[dict[str, Any]] | None,
    target_season: int,
    dir_ep_set: Sequence[int] | set[int] | frozenset[int],
    *,
    has_explicit_season_in_filename: bool = False,
) -> int | None:
    """v3.3.0 WP-2.1: 6 条刚性门控推导目录级累计集号偏移（缺任一条件即返回 None，严防增量 move 误减）。"""
    if has_explicit_season_in_filename:
        return None
    if not isinstance(target_season, int) or isinstance(target_season, bool) or target_season < 2:
        return None
    eps = sorted({int(e) for e in (dir_ep_set or ()) if isinstance(e, int) and not isinstance(e, bool) and e > 0})
    if len(eps) < 2:
        return None
    dir_min, dir_max = eps[0], eps[-1]
    if dir_min <= 1:
        return None
    seasons = _normalize_tv_seasons(tv_seasons)
    if not seasons:
        return None
    target_obj = next((s for s in seasons if s.season_number == target_season), None)
    if target_obj is None or target_obj.episode_count <= 0:
        return None
    # 门控 4：越界刚性门控（常规增量 move 模式下 S02 共 24 集新来 13.mkv, 14.mkv 满足 14 <= 24，100% 拦下）
    if dir_max <= target_obj.episode_count:
        return None
    prev_total = sum(s.episode_count for s in seasons if 1 <= s.season_number < target_season)
    if prev_total <= 0:
        return None
    # 门控 5 & 6：前序正片季累计集数严格等于 dir_min - 1，且折算后最大集号不超过本季总集数
    if prev_total != dir_min - 1:
        return None
    if dir_max - prev_total > target_obj.episode_count:
        return None
    return prev_total


def convert_absolute_episode(
    tv_seasons: Sequence[dict[str, Any]] | None,
    absolute_ep: int,
    *,
    current_season: int | None = None,
) -> tuple[int, int] | None:
    """多季动漫/剧集绝对集号折算（减去前序正片季累计集数：如 24 集/季时 EP 30 → S02E06）。"""
    if not isinstance(absolute_ep, int) or isinstance(absolute_ep, bool) or absolute_ep <= 0:
        return None
    seasons = _normalize_tv_seasons(tv_seasons)
    if not seasons:
        return None
    cur_s = int(current_season) if isinstance(current_season, int) and current_season >= 1 else seasons[0].season_number
    cur_count = next((s.episode_count for s in seasons if s.season_number == cur_s), 0)
    if cur_count > 0 and absolute_ep <= cur_count:
        return None

    remaining = absolute_ep
    for s in seasons:
        if remaining <= s.episode_count:
            return s.season_number, remaining
        remaining -= s.episode_count
    return None


def summarize_directory_episodes(
    file_names: Sequence[str],
    *,
    parent_dir: str = "",
    pre_parsed: Sequence[ParsedMedia] | None = None,
) -> DirEpisodeSummary:
    """全目录轻量扫描统计正片集号集合（前置剥离 S00/OVA/SP，并按归一化篇章主干分桶）。

    专供 `task_share_preview.py` 在切片 `raw_items[:max_items]` 之前先算完整 `dir_ep_set`/`dir_max_ep`！
    """
    parsed_items: list[ParsedMedia]
    if pre_parsed is not None:
        parsed_items = list(pre_parsed)
    else:
        parsed_items = []
        for fn in file_names or ():
            name = str(fn or "").strip()
            if not name:
                continue
            if "." in name and not is_video_filename(name, include_cas=True):
                continue
            parsed_items.append(parse_media_path(name, parent_dir=parent_dir))

    all_eps: set[int] = set()
    buckets: dict[str, set[int]] = {}
    special_count = 0
    total_videos = 0

    for item in parsed_items:
        total_videos += 1
        if item.is_extra:
            continue
        # 红队 P1-4 强化 1：前置 S00/OVA/SP/特典/番外剥离，严禁混入正片 ep_set
        if item.is_special or item.season == 0:
            special_count += 1
            continue
        ep_nums = item.episode_set
        if not ep_nums:
            continue
        # 红队 P1-4 强化 2：平铺多篇章按归一化篇章主干分桶
        arc_norm = normalize_title_key(item.arc_key) if item.arc_key else ""
        bucket = buckets.setdefault(arc_norm, set())
        for e in ep_nums:
            if 0 < e <= 9999:
                bucket.add(e)
                all_eps.add(e)

    frozen_buckets = {k: frozenset(v) for k, v in buckets.items() if v}
    return DirEpisodeSummary(
        ep_set=frozenset(all_eps),
        dir_max_ep=max(all_eps) if all_eps else 0,
        bucket_ep_sets=frozen_buckets,
        special_count=special_count,
        total_videos=total_videos,
    )


def _scan_parent_explicit_single_season(parent_dir: str) -> int | None:
    """Tier 2：自内向外扫显式单季目录标记，严格跳过多季合集范围（如 `1-5季全`/`S01-S05`）。"""
    if not parent_dir:
        return None
    segs = [s.strip() for s in str(parent_dir).replace("\\", "/").split("/") if s.strip()]
    for seg in reversed(segs):
        if is_multi_season_range_dir(seg):
            continue
        sv, _is_pure = extract_dir_single_season(seg)
        if sv is not None:
            return sv
    return None


def _match_season_by_arc(arc_key: str, seasons: list[_NormSeason]) -> _NormSeason | None:
    """当目录存在平铺多篇章（如 立志篇/游郭篇/刀匠村篇）时，按 TMDB 季名匹配唯一对应季。"""
    norm_arc = normalize_title_key(arc_key)
    if not norm_arc or not seasons:
        return None
    hits = [s for s in seasons if s.name and (norm_arc in normalize_title_key(s.name) or normalize_title_key(s.name) in norm_arc)]
    return hits[0] if len(hits) == 1 else None


def extract_existing_dest_episodes(dest_names: Iterable[str] | None) -> frozenset[tuple[int, int]]:
    """从目标目录已有文件名中提取显式正片 `(season, episode)` 集合，供分割放送碰撞防洗版护栏使用。"""
    if not dest_names:
        return frozenset()
    out: set[tuple[int, int]] = set()
    for name in dest_names:
        s_name = str(name or "").strip()
        if not s_name:
            continue
        ir = parse_media_path(s_name)
        if ir.is_extra or ir.is_special:
            continue
        if ir.season is not None and ir.season >= 1 and ir.ep_start is not None and ir.ep_start > 0:
            end_ep = ir.ep_end if (ir.ep_end is not None and ir.ep_end >= ir.ep_start and ir.ep_end - ir.ep_start <= 20) else ir.ep_start
            for e in range(ir.ep_start, end_ep + 1):
                out.add((ir.season, e))
    return frozenset(out)


def _check_split_cour_collision(
    *,
    season: int,
    episode: int | None,
    ep_end: int | None,
    existing_dest_episodes: set[tuple[int, int]] | frozenset[tuple[int, int]] | None,
    cour_offset: int | None,
    episode_group_id: str | None,
    parsed: ParsedMedia,
    matched_air_year: int | None = None,
) -> tuple[int, int | None, int | None, bool, str]:
    """红队 P1-4 强化 3：分割放送番剧防洗版误删（仅无文件级显式季号且具备分割放送特征时标 needs_confirm）。"""
    if episode is None:
        return season, episode, ep_end, False, ""
    if cour_offset is not None and cour_offset > 0:
        new_ep = episode + cour_offset
        new_end = (ep_end + cour_offset) if ep_end is not None else None
        return season, new_ep, new_end, False, f"cour_offset+{cour_offset}"
    if not existing_dest_episodes:
        return season, episode, ep_end, False, ""

    # 仅在无文件级显式季号，且撞上已有同季同集号并具备分割放送信号（篇章名或年份严格晚于命中季首播年）时触发
    has_file_explicit_season = bool(parsed.has_explicit_season and not parsed.season_from_dir)
    if has_file_explicit_season:
        return season, episode, ep_end, False, ""
    collides = (season, episode) in existing_dest_episodes
    if not collides:
        return season, episode, ep_end, False, ""
    has_split_cour_signal = bool(parsed.arc_key) or bool(
        parsed.year is not None
        and not parsed.year_from_root_dir
        and matched_air_year is not None
        and parsed.year > matched_air_year
    )
    if not has_split_cour_signal:
        return season, episode, ep_end, False, ""
    if episode_group_id or parsed.episode_group_id:
        return season, episode, ep_end, False, f"episode_group:{episode_group_id or parsed.episode_group_id}"
    return season, episode, ep_end, True, "split_cour_collision_needs_confirm"


def _resolve_tier3_by_year(
    parsed: ParsedMedia,
    seasons: list[_NormSeason],
    *,
    ongoing_latest_mode: bool,
) -> _NormSeason | None:
    """Tier 3（年份 × TMDB 季 air_date · 红队 P1-5 守卫）：±1 年且必须唯一命中 1 季。"""
    if parsed.year is None or not seasons:
        return None
    dated = [s for s in seasons if s.air_year is not None]
    if not dated:
        return None

    # 精确同年优先；若同年命中多季（如 `/顶楼 (2021)/` 同时命中 S02/S03），立即放弃锁定交下层
    exact_hits = [s for s in dated if s.air_year == parsed.year]
    if len(exact_hits) > 1:
        return None
    if len(exact_hits) == 1:
        picked = exact_hits[0]
    else:
        near_hits = [s for s in dated if s.air_year is not None and abs(s.air_year - parsed.year) <= 1]
        if len(near_hits) != 1:
            return None
        picked = near_hits[0]

    # 红队 P1-5 守卫：仅来自剧集总根目录首播年且剧集已有更新季（如 `/庆余年 (2019)/E01.mkv`）不死锁回 S01
    if (
        parsed.year_from_root_dir
        and picked.season_number == seasons[0].season_number
        and len(seasons) >= 2
        and any((s.air_year or 0) > (picked.air_year or 0) for s in seasons[1:])
    ):
        # 仅当无独立单季目录且无本季独占证据时放行到 Tier 4/5（若目录有 16 集而 S02 仅 10 集，Tier 4 仍精准锁 S01）
        if ongoing_latest_mode or parsed.ep_start is not None:
            return None
    return picked


def _make_decision_with_collision(
    *,
    season: int,
    episode: int | None,
    ep_end: int | None,
    tier: int,
    base_reason: str,
    existing_dest_episodes: set[tuple[int, int]] | frozenset[tuple[int, int]] | None,
    cour_offset: int | None,
    eff_gid: str | None,
    parsed: ParsedMedia,
    matched_air_year: int | None = None,
) -> SeasonDecision:
    s_out, e_out, end_out, nc, c_note = _check_split_cour_collision(
        season=season,
        episode=episode,
        ep_end=ep_end,
        existing_dest_episodes=existing_dest_episodes,
        cour_offset=cour_offset,
        episode_group_id=eff_gid,
        parsed=parsed,
        matched_air_year=matched_air_year,
    )
    return SeasonDecision(
        season=s_out,
        episode=e_out,
        ep_end=end_out,
        tier=tier,
        reason=f"{base_reason}:{c_note}" if c_note else base_reason,
        needs_confirm=nc,
        episode_group_id=eff_gid,
    )


def _resolve_tier4_batch(
    parsed: ParsedMedia,
    *,
    seasons: list[_NormSeason],
    tv_seasons: Sequence[dict[str, Any]] | None,
    summary: DirEpisodeSummary | None,
    existing_dest_episodes: set[tuple[int, int]] | frozenset[tuple[int, int]] | None,
    ongoing_latest_mode: bool,
    cour_offset: int | None,
    eff_gid: str | None,
) -> tuple[SeasonDecision | None, int]:
    """Tier 4：同目录批次同季守恒（S00 已剥离 + 多篇章分桶/单篇章季名匹配 + 全目录 dir_max_ep 守恒 + 绝对集号折算）。"""
    ep, ep_end = parsed.ep_start, parsed.ep_end
    arc_norm = normalize_title_key(parsed.arc_key) if parsed.arc_key else ""
    if arc_norm:
        arc_season = _match_season_by_arc(parsed.arc_key, seasons)
        if arc_season is not None:
            return (
                _make_decision_with_collision(
                    season=arc_season.season_number,
                    episode=ep,
                    ep_end=ep_end,
                    tier=4,
                    base_reason="tier4_arc_bucket_matched",
                    existing_dest_episodes=existing_dest_episodes,
                    cour_offset=cour_offset,
                    eff_gid=eff_gid,
                    parsed=parsed,
                    matched_air_year=arc_season.air_year,
                ),
                0,
            )
        if summary is not None and summary.has_multi_arcs:
            return (
                SeasonDecision(
                    season=1,
                    episode=ep,
                    ep_end=ep_end,
                    tier=4,
                    reason="tier4_multi_arc_ambiguous_needs_confirm",
                    needs_confirm=True,
                    episode_group_id=eff_gid,
                ),
                0,
            )

    bucket_eps = (summary.bucket_ep_sets.get(arc_norm) if (summary and arc_norm) else None) or (
        summary.ep_set if summary else frozenset()
    )
    bucket_max = max(bucket_eps) if bucket_eps else (summary.dir_max_ep if summary else 0)
    eff_max_ep = max(bucket_max, ep or 0, ep_end or 0)
    if not (seasons and eff_max_ep > 0):
        return None, eff_max_ep

    # R2-M1: 无多集兄弟批次、无篇章名、非追最新季模式下，若单文件集号已超首季总集数（如 [12,12,36] 遇 EP18），
    # 优先走多季绝对集号折算（S02E06），避免误落入仅靠容量匹配的后续长季（S03E18）或与外部折算撕裂成 S03E06
    is_single_file_no_batch = summary is None or len(summary.ep_set) <= 1
    if (
        is_single_file_no_batch
        and not arc_norm
        and not ongoing_latest_mode
        and ep is not None
        and ep > seasons[0].episode_count
    ):
        conv = convert_absolute_episode(tv_seasons, ep)
        if conv is not None:
            c_season, c_ep = conv
            c_end = (c_ep + (ep_end - ep)) if (ep_end is not None and ep_end > ep) else None
            return (
                SeasonDecision(
                    season=c_season,
                    episode=c_ep,
                    ep_end=c_end,
                    tier=4,
                    reason="tier4_absolute_episode_converted",
                    converted_from_abs=True,
                    episode_group_id=eff_gid,
                ),
                eff_max_ep,
            )

    fitting = [s for s in seasons if s.episode_count >= eff_max_ep]
    if fitting:
        if len(fitting) == 1:
            chosen, t4_reason = fitting[0], "tier4_dir_max_ep_unique"
        elif ongoing_latest_mode and (parsed.year is None or parsed.year_from_root_dir):
            chosen, t4_reason = fitting[-1], "tier4_dir_ongoing_latest"
        else:
            chosen, t4_reason = fitting[0], "tier4_dir_batch_consistent"
        return (
            _make_decision_with_collision(
                season=chosen.season_number,
                episode=ep,
                ep_end=ep_end,
                tier=4,
                base_reason=t4_reason,
                existing_dest_episodes=existing_dest_episodes,
                cour_offset=cour_offset,
                eff_gid=eff_gid,
                parsed=parsed,
                matched_air_year=chosen.air_year,
            ),
            eff_max_ep,
        )

    if ep is not None and ep > seasons[0].episode_count:
        conv = convert_absolute_episode(tv_seasons, ep)
        if conv is not None:
            c_season, c_ep = conv
            c_end = (c_ep + (ep_end - ep)) if (ep_end is not None and ep_end > ep) else None
            return (
                SeasonDecision(
                    season=c_season,
                    episode=c_ep,
                    ep_end=c_end,
                    tier=4,
                    reason="tier4_absolute_episode_converted",
                    converted_from_abs=True,
                    episode_group_id=eff_gid,
                ),
                eff_max_ep,
            )
    return None, eff_max_ep


def resolve_season_single(
    parsed: ParsedMedia,
    *,
    tv_seasons: Sequence[dict[str, Any]] | None = None,
    parent_dir: str = "",
    bound_season: int | None = None,
    locked_season: int | None = None,
    dir_summary: DirEpisodeSummary | None = None,
    sibling_names: Sequence[str] | None = None,
    existing_dest_episodes: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
    ongoing_latest_mode: bool = False,
    episode_group_id: str | None = None,
    cour_offset: int | None = None,
) -> SeasonDecision:
    """5 级确定性定季主入口（彻底消灭盲猜最新季与同目录裂季）。"""
    eff_gid = episode_group_id or parsed.episode_group_id
    ep, ep_end = parsed.ep_start, parsed.ep_end

    if parsed.is_special or parsed.season == 0:
        return SeasonDecision(
            season=0, episode=ep if ep is not None else 1, ep_end=ep_end, tier=1, reason="special_s00", episode_group_id=eff_gid
        )

    seasons = _normalize_tv_seasons(tv_seasons)

    # Tier 1：人工锁季 / 全局识别词 bound_season / 内嵌标签 / 文件名显式单季
    t1_season: int | None = None
    t1_reason = ""
    if locked_season is not None and locked_season >= 0:
        t1_season, t1_reason = int(locked_season), "tier1_locked_season"
    elif bound_season is not None and bound_season >= 0:
        t1_season, t1_reason = int(bound_season), "tier1_bound_season"
    elif parsed.embedded_season is not None and parsed.embedded_season >= 0:
        t1_season, t1_reason = int(parsed.embedded_season), "tier1_embedded_tag"
    elif parsed.has_explicit_season and not parsed.season_from_dir and parsed.season is not None:
        t1_season, t1_reason = int(parsed.season), "tier1_explicit_filename_season"
    if t1_season is not None:
        return _make_decision_with_collision(
            season=t1_season, episode=ep, ep_end=ep_end, tier=1, base_reason=t1_reason,
            existing_dest_episodes=existing_dest_episodes, cour_offset=cour_offset, eff_gid=eff_gid, parsed=parsed,
        )

    # Tier 2：父目录显式单季（跳过多季合集范围 `1-5季全`）
    t2_season = parsed.season if (parsed.season_from_dir and parsed.season is not None) else _scan_parent_explicit_single_season(parent_dir)
    if t2_season is not None:
        summary_t2 = dir_summary if dir_summary is not None else (
            summarize_directory_episodes(sibling_names, parent_dir=parent_dir) if sibling_names else None
        )
        cum_off = (
            detect_cumulative_episode_offset(
                tv_seasons,
                int(t2_season),
                summary_t2.ep_set if summary_t2 else (),
                has_explicit_season_in_filename=bool(parsed.has_explicit_season and not parsed.season_from_dir),
            )
            if (summary_t2 is not None and ep is not None and int(t2_season) >= 2)
            else None
        )
        if cum_off is not None and ep is not None and ep > cum_off:
            new_ep = ep - cum_off
            new_end = (ep_end - cum_off) if (ep_end is not None and ep_end > cum_off) else None
            return SeasonDecision(
                season=int(t2_season),
                episode=new_ep,
                ep_end=new_end,
                tier=2,
                reason=f"tier2_cumulative_episode_offset-{cum_off}",
                converted_from_abs=True,
                episode_group_id=eff_gid,
            )
        return _make_decision_with_collision(
            season=int(t2_season), episode=ep, ep_end=ep_end, tier=2, base_reason="tier2_parent_explicit_season",
            existing_dest_episodes=existing_dest_episodes, cour_offset=cour_offset, eff_gid=eff_gid, parsed=parsed,
        )

    # Tier 3：年份 × TMDB 季 air_date（±1 年且必须唯一命中 1 季，含 P1-5 双守卫）
    t3_hit = _resolve_tier3_by_year(parsed, seasons, ongoing_latest_mode=ongoing_latest_mode)
    if t3_hit is not None:
        summary_t3 = dir_summary if dir_summary is not None else (
            summarize_directory_episodes(sibling_names, parent_dir=parent_dir) if sibling_names else None
        )
        cum_off3 = (
            detect_cumulative_episode_offset(
                tv_seasons,
                t3_hit.season_number,
                summary_t3.ep_set if summary_t3 else (),
                has_explicit_season_in_filename=bool(parsed.has_explicit_season and not parsed.season_from_dir),
            )
            if (summary_t3 is not None and ep is not None and t3_hit.season_number >= 2)
            else None
        )
        if cum_off3 is not None and ep is not None and ep > cum_off3:
            new_ep = ep - cum_off3
            new_end = (ep_end - cum_off3) if (ep_end is not None and ep_end > cum_off3) else None
            return SeasonDecision(
                season=t3_hit.season_number,
                episode=new_ep,
                ep_end=new_end,
                tier=3,
                reason=f"tier3_cumulative_episode_offset-{cum_off3}",
                converted_from_abs=True,
                episode_group_id=eff_gid,
            )
        return _make_decision_with_collision(
            season=t3_hit.season_number, episode=ep, ep_end=ep_end, tier=3, base_reason="tier3_year_air_date",
            existing_dest_episodes=existing_dest_episodes, cour_offset=cour_offset, eff_gid=eff_gid, parsed=parsed,
            matched_air_year=t3_hit.air_year,
        )

    # Tier 4：同目录批次同季守恒
    summary = dir_summary if dir_summary is not None else (
        summarize_directory_episodes(sibling_names, parent_dir=parent_dir) if sibling_names else None
    )
    t4_dec, eff_max_ep = _resolve_tier4_batch(
        parsed, seasons=seasons, tv_seasons=tv_seasons, summary=summary,
        existing_dest_episodes=existing_dest_episodes, ongoing_latest_mode=ongoing_latest_mode,
        cour_offset=cour_offset, eff_gid=eff_gid,
    )
    if t4_dec is not None:
        return t4_dec

    # Tier 5：保守兜底默认 S01（仅连载追最新季模式 + 无独立旧季年份线索 + 未超最新季集数才选最新季）
    default_season, t5_reason = 1, "tier5_default_s01"
    default_air_year: int | None = seasons[0].air_year if seasons else None
    if seasons:
        latest = seasons[-1]
        if ongoing_latest_mode and (parsed.year is None or parsed.year_from_root_dir) and eff_max_ep > 0 and eff_max_ep <= latest.episode_count:
            default_season, t5_reason = latest.season_number, "tier5_ongoing_latest_season"
            default_air_year = latest.air_year
        elif ep is not None and ep > seasons[0].episode_count:
            conv = convert_absolute_episode(tv_seasons, ep)
            if conv is not None:
                c_season, c_ep = conv
                c_end = (c_ep + (ep_end - ep)) if (ep_end is not None and ep_end > ep) else None
                return SeasonDecision(
                    season=c_season, episode=c_ep, ep_end=c_end, tier=5,
                    reason="tier5_absolute_episode_converted", converted_from_abs=True, episode_group_id=eff_gid,
                )

    return _make_decision_with_collision(
        season=default_season, episode=ep, ep_end=ep_end, tier=5, base_reason=t5_reason,
        existing_dest_episodes=existing_dest_episodes, cour_offset=cour_offset, eff_gid=eff_gid, parsed=parsed,
        matched_air_year=default_air_year,
    )


def resolve_season_batch(
    items: Sequence[ParsedMedia],
    *,
    tv_seasons: Sequence[dict[str, Any]] | None = None,
    parent_dir: str = "",
    bound_season: int | None = None,
    locked_season: int | None = None,
    existing_dest_episodes: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
    ongoing_latest_mode: bool = False,
    episode_group_id: str | None = None,
    cour_offset: int | None = None,
) -> list[SeasonDecision]:
    """整目录批次同季定季入口（自动先算全量 DirEpisodeSummary，保证同目录同季守恒 INV-30）。"""
    summary = summarize_directory_episodes((), parent_dir=parent_dir, pre_parsed=items)
    return [
        resolve_season_single(
            item,
            tv_seasons=tv_seasons,
            parent_dir=parent_dir,
            bound_season=bound_season,
            locked_season=locked_season,
            dir_summary=summary,
            existing_dest_episodes=existing_dest_episodes,
            ongoing_latest_mode=ongoing_latest_mode,
            episode_group_id=episode_group_id,
            cour_offset=cour_offset,
        )
        for item in items
    ]


__all__ = [
    "DirEpisodeSummary",
    "SeasonDecision",
    "convert_absolute_episode",
    "detect_cumulative_episode_offset",
    "extract_existing_dest_episodes",
    "resolve_season_batch",
    "resolve_season_single",
    "summarize_directory_episodes",
]
