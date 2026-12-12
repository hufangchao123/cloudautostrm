"""v3.3.0 WP-1: 资源搜索分享链接身份规范化、去重合并、综合打分、TMDB 提权与季感知查询构造。

从 resource_search.py / resource_search_providers.py / drama_share_autoupdate.py 拆薄而出，
严守结构棘轮与 INV-46 不变量：
1. 保留非根子目录 fid 的规范化去重键 `(drive_type, share_code, subdir_fid)`；
2. 画质 × 集数/季覆盖 × 时效透明综合打分 `rank_score`（0-1000）；
3. 聚影本地 TMDB 提权（0 额外请求）与 RE0 TMDB 透传/详情页提权；
4. 进度索引季感知推导（严禁访问不存在的 `task.season`）与 `search_queries` / `match_names` 拆分。
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex
from app.services.drama_quality_policy import parse_media_quality
from app.services.drama_update_progress import resolve_tmdb_latest_aired_episode
from app.services.media_parser import parse_media_path

logger = logging.getLogger(__name__)

_ROOT_FID_TOKENS = frozenset({"", "0", "root"})
_MAGNET_BTIH_RE = re.compile(r"(?:^|[?&])xt=urn:btih:([A-Za-z0-9]+)", re.IGNORECASE)
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_BASE32_32_RE = re.compile(r"^[A-Z2-7]{32}$")
_LIST_SHARE_FID_RE = re.compile(r"/list/share/([^?#]+)", re.IGNORECASE)
_QUARK_UC_FID_LABEL_RE = re.compile(r"^([A-Za-z0-9_]{2,128})-(.+)$")
_ALIYUN_FOLDER_RE = re.compile(r"/s/([A-Za-z0-9_-]+)/folder/([A-Za-z0-9_-]{2,128})", re.IGNORECASE)
_SHARE_CODE_S_RE = re.compile(r"/s/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)
_CLOUD189_T_RE = re.compile(r"/t/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)
_CLOUD139_WI_RE = re.compile(r"/(?:w|m)/i/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)

_SEASON_MARKER_RE = re.compile(
    r"(?:第\s*(?:\d{1,2}|[一二三四五六七八九十]+)\s*季|\bS0?\d{1,2}\b|\bSeason\s*\d{1,2}\b)",
    re.IGNORECASE,
)
_CN_SEASON_RE = re.compile(r"第\s*(\d{1,2}|[一二三四五六七八九十]+)\s*季")
_FULL_SERIES_RE = re.compile(r"(?:全\s*(\d{1,4})\s*[集话話期]|全集|完结|完結|complete|full\s*season)", re.IGNORECASE)
_UPDATED_TO_EP_RE = re.compile(r"(?:更(?:新)?至|连载至|已更)\s*第?\s*(\d{1,4})\s*[集话話期]?", re.IGNORECASE)
_EP_RANGE_RE = re.compile(r"\bE(?:P)?\s*(\d{1,4})\s*[-~～]\s*E?(?:P)?\s*(\d{1,4})\b", re.IGNORECASE)
_TRAILER_NOISE_RE = re.compile(
    r"(?:预告|預告|花絮|先导片|先導片|样片|樣片|片花|特辑|\btrailer\b|\bteaser\b|\bsample\b|\bpv\b|\bcm\b)",
    re.IGNORECASE,
)

_CN_DIGIT_MAP = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

_HOST_DRIVE_MAP: tuple[tuple[str, str], ...] = (
    ("pan.quark.cn", "quark"),
    ("drive.uc.cn", "uc"),
    ("115.com", "115"),
    ("115cdn.com", "115"),
    ("anxia.com", "115"),
    ("115vod.com", "115"),
    ("123pan.com", "123"),
    ("123pan.cn", "123"),
    ("123684.com", "123"),
    ("123865.com", "123"),
    ("123912.com", "123"),
    ("123592.com", "123"),
    ("alipan.com", "aliyun"),
    ("aliyundrive.com", "aliyun"),
    ("cloud.189.cn", "cloud189"),
    ("caiyun.139.com", "cloud139"),
    ("yun.139.com", "cloud139"),
    ("pan.baidu.com", "baidu"),
    ("yun.baidu.com", "baidu"),
    ("pan.xunlei.com", "xunlei"),
    ("guangya", "guangya"),
)

_DRIVE_ALIAS_MAP = {
    "ali": "aliyun",
    "alipan": "aliyun",
    "aliyundrive": "aliyun",
    "189": "cloud189",
    "tianyi": "cloud189",
    "139": "cloud139",
    "caiyun": "cloud139",
    "mobile": "cloud139",
    "123pan": "123",
    "baidupan": "baidu",
    "bd": "baidu",
    "xl": "xunlei",
    "gy": "guangya",
}


def _canonical_drive(raw: str | None) -> str:
    s = str(raw or "").strip().lower()
    return _DRIVE_ALIAS_MAP.get(s, s)


def _detect_drive_from_host(host: str, hint: str | None = None) -> str:
    h = host.lower().strip()
    for suffix, dt in _HOST_DRIVE_MAP:
        if h == suffix or h.endswith("." + suffix) or (suffix == "guangya" and "guangya" in h):
            return dt
    return _canonical_drive(hint)


def _clean_subdir_fid(raw: str | None, *, from_list_share: bool = False, drive_type: str = "") -> str:
    s = unquote(str(raw or "")).strip().strip("/")
    if not s or s.lower() in _ROOT_FID_TOKENS:
        return ""
    if "/" in s:
        parts = [p.strip() for p in s.split("/") if p.strip()]
        if not parts:
            return ""
        if from_list_share or parts[0].lower() in ("list", "share", "folder"):
            s = parts[-1]
        else:
            s = "/".join(parts)
    if from_list_share and "-" in s:
        m_lbl = _QUARK_UC_FID_LABEL_RE.match(s)
        if m_lbl:
            fid_part, label_part = m_lbl.group(1), m_lbl.group(2)
            # 夸克/UC `<fid>-<目录显示名>` 统一剥离显示名后缀；非 ASCII 显示名或 32 位十六进制 fid 亦剥离
            if drive_type in ("quark", "uc") or any(ord(ch) > 127 or ch.isspace() for ch in label_part) or len(fid_part) == 32:
                s = fid_part
    return "" if s.lower() in _ROOT_FID_TOKENS else s


def _first_param(qs: dict[str, list[str]], keys: tuple[str, ...]) -> str:
    lower_map = {k.lower(): v for k, v in qs.items()}
    for key in keys:
        vals = lower_map.get(key.lower())
        if vals:
            val = str(vals[0] or "").strip()
            if val:
                return val
    return ""


def _parse_fragment_query(fragment: str) -> tuple[str, dict[str, list[str]]]:
    frag = str(fragment or "").strip()
    if "?" in frag:
        fpath, fq = frag.split("?", 1)
        return fpath, parse_qs(fq, keep_blank_values=False)
    return frag, {}


def normalize_share_identity(url: str, drive_type: str | None = None) -> tuple[str, str, str, str] | None:
    """规范化分享链接为 `(drive_type, share_code, subdir_fid, pwd)`。

    - 剥离 `entry`/`from`/`utm_*` 等噪声查询参数与裸锚点（`#`、`#/`、`#/list/share`）；
    - 严格保留非根子目录 `subdir_fid`（如 `#/list/share/<fid>`、`?fid=<fid>`、`/folder/<fid>`）；
    - 磁力链统一将 32 位 base32 / 40 位 hex BTIH 归一化为 40 位小写十六进制。
    """
    raw = str(url or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("magnet:"):
        m = _MAGNET_BTIH_RE.search(raw)
        if not m:
            return None
        btih = m.group(1).strip()
        if _HEX40_RE.match(btih):
            norm_hash = btih.lower()
        elif _BASE32_32_RE.match(btih.upper()):
            try:
                norm_hash = base64.b32decode(btih.upper()).hex().lower()
            except Exception:
                norm_hash = btih.lower()
        else:
            norm_hash = btih
        return ("magnet", norm_hash, "", "")

    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None

    dt = _detect_drive_from_host(parsed.hostname or "", hint=drive_type)
    if not dt:
        return None

    path = parsed.path or ""
    qs = parse_qs(parsed.query or "", keep_blank_values=False)
    frag_path, frag_qs = _parse_fragment_query(parsed.fragment or "")

    share_code = ""
    subdir_fid = ""
    pwd = _first_param(qs, ("pwd", "password", "passcode", "receive_code", "accesscode", "sharepwd", "passwd"))
    if not pwd:
        pwd = _first_param(frag_qs, ("pwd", "password", "passcode", "receive_code", "accesscode", "sharepwd", "passwd"))

    if dt == "aliyun":
        m_folder = _ALIYUN_FOLDER_RE.search(path)
        if m_folder:
            share_code = m_folder.group(1)
            subdir_fid = _clean_subdir_fid(m_folder.group(2))
        else:
            m_s = _SHARE_CODE_S_RE.search(path)
            if m_s:
                share_code = m_s.group(1)
    elif dt == "cloud189":
        m_t = _CLOUD189_T_RE.search(path)
        if m_t:
            share_code = m_t.group(1)
        else:
            share_code = _first_param(qs, ("code",)) or _first_param(frag_qs, ("code",))
        subdir_fid = _clean_subdir_fid(
            _first_param(qs, ("fid", "folderid", "fileid")) or _first_param(frag_qs, ("fid", "folderid", "fileid"))
        )
    elif dt == "cloud139":
        m_wi = _CLOUD139_WI_RE.search(path) or _CLOUD139_WI_RE.search(frag_path)
        if m_wi:
            share_code = m_wi.group(1)
        else:
            share_code = _first_param(qs, ("linkid", "code")) or _first_param(frag_qs, ("linkid", "code"))
            if not share_code and path.rstrip("/").endswith("/m/i") and parsed.query:
                first_tok = parsed.query.split("&", 1)[0].strip()
                if first_tok and "=" not in first_tok:
                    share_code = first_tok
        subdir_fid = _clean_subdir_fid(_first_param(qs, ("fid", "catalogid")) or _first_param(frag_qs, ("fid", "catalogid")))
    elif dt == "baidu":
        m_s = _SHARE_CODE_S_RE.search(path)
        if m_s:
            share_code = m_s.group(1)
            if share_code.startswith("1") and len(share_code) > 6:
                share_code = share_code[1:]
        else:
            share_code = _first_param(qs, ("surl",))
        subdir_fid = _clean_subdir_fid(_first_param(qs, ("path", "dir", "fid")) or _first_param(frag_qs, ("path", "dir", "fid")))
    else:
        m_s = _SHARE_CODE_S_RE.search(path)
        if m_s:
            share_code = m_s.group(1)

    if not share_code:
        return None

    # 通用 `#/list/share/<subdir_fid>` 及显式 query fid 提取
    if not subdir_fid:
        m_ls = _LIST_SHARE_FID_RE.search(frag_path)
        if m_ls:
            subdir_fid = _clean_subdir_fid(m_ls.group(1), from_list_share=True, drive_type=dt)
    if not subdir_fid:
        subdir_fid = _clean_subdir_fid(
            _first_param(qs, ("fid", "cid", "parentfileid", "parent_id"))
            or _first_param(frag_qs, ("fid", "cid", "parentfileid", "parent_id"))
        )

    return (dt, share_code, subdir_fid, pwd)


def _merge_item_metadata(target: dict[str, Any], incoming: dict[str, Any], *, prefer_incoming_url: bool) -> None:
    sources = list(target.get("merged_sources") or [])
    for src_val in (target.get("source"), incoming.get("source")):
        s = str(src_val or "").strip()
        if s and s not in sources:
            sources.append(s)
    if sources:
        target["merged_sources"] = sources

    if prefer_incoming_url and str(incoming.get("shareurl") or "").strip():
        target["shareurl"] = str(incoming.get("shareurl") or "").strip()

    inc_dt = str(incoming.get("datetime") or "").strip()
    cur_dt = str(target.get("datetime") or "").strip()
    if inc_dt and (not cur_dt or inc_dt > cur_dt):
        target["datetime"] = inc_dt

    inc_name = str(incoming.get("taskname") or "").strip()
    cur_name = str(target.get("taskname") or "").strip()
    if len(inc_name) > len(cur_name):
        target["taskname"] = inc_name

    inc_content = str(incoming.get("content") or "").strip()
    cur_content = str(target.get("content") or "").strip()
    if len(inc_content) > len(cur_content):
        target["content"] = inc_content


def dedupe_search_results(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 `(drive_type, share_code, subdir_fid)` 规范化去重合并多来源结果。

    - 同 `(drive_type, share_code, subdir_fid)`：一有 pwd 一无 pwd 合并并保留带 pwd 的 URL；
      两条带不同非空 pwd 分别保留绝不误合并；
    - 合并时汇总 `merged_sources` 并保留较新 `datetime` 与更完整标题。
    """
    sorted_items = sorted(
        (dict(x) for x in (items or []) if isinstance(x, dict)),
        key=lambda x: str(x.get("datetime") or ""),
        reverse=True,
    )
    results: list[dict[str, Any]] = []
    # base_key -> list of (pwd, item_ref)
    by_base: dict[tuple[str, str, str], list[tuple[str, dict[str, Any]]]] = {}
    fallback_urls: set[str] = set()

    for item in sorted_items:
        url = str(item.get("shareurl") or "").strip()
        if not url:
            continue
        item["shareurl"] = url
        src = str(item.get("source") or "").strip()
        if src:
            item["merged_sources"] = [src]
        ident = normalize_share_identity(url, drive_type=str(item.get("drive_type") or item.get("type") or ""))
        if ident is None:
            if url in fallback_urls:
                continue
            fallback_urls.add(url)
            results.append(item)
            continue

        dt, code, subdir_fid, pwd = ident
        base_key = (dt, code, subdir_fid)
        bucket = by_base.setdefault(base_key, [])

        matched_idx: int | None = None
        for idx, (ex_pwd, _ex_item) in enumerate(bucket):
            if ex_pwd == pwd or (not ex_pwd) or (not pwd):
                # 同 pwd 或其中一方缺 pwd 时允许合并；不同非空 pwd 不合并
                if ex_pwd and pwd and ex_pwd != pwd:
                    continue
                matched_idx = idx
                break

        if matched_idx is None:
            bucket.append((pwd, item))
            results.append(item)
        else:
            ex_pwd, ex_item = bucket[matched_idx]
            prefer_incoming = bool(pwd and not ex_pwd)
            _merge_item_metadata(ex_item, item, prefer_incoming_url=prefer_incoming)
            if prefer_incoming:
                bucket[matched_idx] = (pwd, ex_item)

    return results


def _parse_cn_or_int_season(token: str) -> int | None:
    t = str(token or "").strip()
    if t.isdigit():
        val = int(t)
        return val if 1 <= val <= 50 else None
    if t in _CN_DIGIT_MAP:
        return _CN_DIGIT_MAP[t]
    if t.startswith("十") and len(t) == 2 and t[1] in _CN_DIGIT_MAP:
        return 10 + _CN_DIGIT_MAP[t[1]]
    return None


def _parse_datetime_utc(raw: str | None) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    norm = s.replace("Z", "+00:00").replace("/", "-")
    for candidate in (norm, norm[:19], norm[:10]):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError as exc:
            logger.debug("resource_share_identity skip datetime candidate=%r: %s", candidate, exc)
            continue
    return None


def compute_suggestion_rank_score(
    item: dict[str, Any],
    *,
    target_season: int | None = None,
    now_utc: datetime | None = None,
) -> tuple[int, str, str]:
    """计算搜索条目的透明综合排序分（0–1000）与展示标签 `(rank_score, quality_label, episode_hint)`。"""
    title = str(item.get("taskname") or "").strip()
    content = str(item.get("content") or "").strip()
    combined = f"{title} {content}".strip()

    # 1. 画质分（0-400）
    qinfo = parse_media_quality(title or content, context_hint=content if title else None)
    rank_to_score = {0: 0, 1: 80, 2: 140, 3: 240, 4: 340, 5: 375}
    quality_score = rank_to_score.get(int(qinfo.rank), 80)
    if qinfo.is_cam_ts:
        quality_score = 0
    elif qinfo.rank >= 3:
        if qinfo.has_dv and qinfo.has_hdr:
            quality_score = min(400, quality_score + 40)
        elif qinfo.has_dv or qinfo.has_hdr:
            quality_score = min(400, quality_score + 25)
    quality_label = ""
    if qinfo.label and qinfo.label != "unknown":
        quality_label = qinfo.label
        if qinfo.has_dv and qinfo.has_hdr:
            quality_label += " DV/HDR"
        elif qinfo.has_dv:
            quality_label += " DV"
        elif qinfo.has_hdr:
            quality_label += " HDR"

    # 2. 集数与季覆盖分（0-350）
    parsed = parse_media_path(title or content, treat_as_path=False)
    detected_season = parsed.season
    if detected_season is None:
        m_cn = _CN_SEASON_RE.search(combined)
        if m_cn:
            detected_season = _parse_cn_or_int_season(m_cn.group(1))

    ep_score = 30
    episode_hint = ""
    m_full = _FULL_SERIES_RE.search(combined)
    m_upd = _UPDATED_TO_EP_RE.search(combined)
    m_rng = _EP_RANGE_RE.search(combined)

    if m_full:
        ep_score = 210
        cnt = m_full.group(1)
        episode_hint = f"全{cnt}集" if cnt else "全集"
    elif m_upd:
        ep_num = int(m_upd.group(1))
        ep_score = min(220, 100 + min(120, ep_num * 3))
        episode_hint = f"更至{ep_num}集"
    elif m_rng:
        e1, e2 = int(m_rng.group(1)), int(m_rng.group(2))
        ep_score = min(220, 100 + min(120, max(e1, e2) * 3))
        episode_hint = f"E{e1:02d}-E{e2:02d}"
    elif parsed.ep_end is not None and parsed.ep_start is not None and parsed.ep_end > parsed.ep_start:
        ep_score = min(220, 100 + min(120, parsed.ep_end * 3))
        episode_hint = f"E{parsed.ep_start:02d}-E{parsed.ep_end:02d}"
    elif parsed.ep_start is not None:
        ep_score = min(180, 80 + min(100, parsed.ep_start * 2))
        episode_hint = f"E{parsed.ep_start:02d}"

    if detected_season is not None and episode_hint:
        episode_hint = f"S{detected_season:02d} {episode_hint}"
    elif detected_season is not None:
        episode_hint = f"S{detected_season:02d}"

    if target_season is not None and target_season > 0:
        if detected_season == target_season:
            ep_score += 120
        elif detected_season is not None and detected_season != target_season:
            ep_score -= 80

    ep_score = max(0, min(350, ep_score))

    # 3. 时效新鲜度分（0-150）
    ref_now = now_utc or datetime.now(timezone.utc)
    dt_val = _parse_datetime_utc(str(item.get("datetime") or ""))
    if dt_val is None:
        fresh_score = 10
    else:
        age_days = max(0.0, (ref_now - dt_val).total_seconds() / 86400.0)
        if age_days <= 7.0:
            fresh_score = 150
        elif age_days <= 30.0:
            fresh_score = 100
        elif age_days <= 180.0:
            fresh_score = 50
        else:
            fresh_score = 10

    # 4. 预告/花絮/样片惩罚（-200）
    penalty = 0
    if _TRAILER_NOISE_RE.search(combined) and not m_full and not m_upd and not m_rng:
        penalty = 200

    total = max(0, min(1000, quality_score + ep_score + fresh_score - penalty))
    return (total, quality_label, episode_hint)


def score_and_annotate_suggestions(
    items: list[dict[str, Any]],
    *,
    target_season: int | None = None,
) -> list[dict[str, Any]]:
    now_utc = datetime.now(timezone.utc)
    for item in items:
        score, q_label, ep_hint = compute_suggestion_rank_score(item, target_season=target_season, now_utc=now_utc)
        item["rank_score"] = score
        if q_label:
            item["quality_label"] = q_label
        if ep_hint:
            item["episode_hint"] = ep_hint
    return items


def boost_juying_tmdb_matches(movies: list[Any], tmdb_id: Any) -> list[Any]:
    """聚影本地 TMDB 提权：单次响应内把 `tmdb_id` 精确命中项排到最前（0 额外配额/请求）。"""
    if not isinstance(movies, list) or len(movies) <= 1:
        return movies if isinstance(movies, list) else []
    try:
        tid = int(tmdb_id or 0)
    except (TypeError, ValueError):
        return movies
    if tid <= 0:
        return movies
    matched: list[Any] = []
    others: list[Any] = []
    for mv in movies:
        if isinstance(mv, dict):
            try:
                mv_tid = int(mv.get("tmdb_id") or mv.get("tmdbId") or 0)
            except (TypeError, ValueError):
                mv_tid = 0
            if mv_tid == tid:
                matched.append(mv)
                continue
        others.append(mv)
    return matched + others


def build_re0_openapi_params(keyword: str, deep: int, cfg: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """构造 RE0 OpenAPI 查询参数；若配置透传 `_tmdb_id` 则附带 `tmdb_id`/`media_type`。"""
    params: dict[str, Any] = {"q": keyword, "query": keyword, "page": 1, "page_size": 20 if deep else 10}
    has_tmdb = False
    c = cfg or {}
    try:
        tid = int(c.get("_tmdb_id") or 0)
    except (TypeError, ValueError):
        tid = 0
    if tid > 0:
        params["tmdb_id"] = tid
        has_tmdb = True
        mt = str(c.get("_media_type") or "").strip().lower()
        if mt in ("tv", "movie"):
            params["media_type"] = mt
    return params, has_tmdb


def prioritize_re0_detail_paths(
    html_search: str,
    detail_paths: list[str],
    *,
    tmdb_id: Any = None,
    keyword: str = "",
) -> list[str]:
    """RE0 Cookie 网页检索模式优先挑选附近包含目标 `tmdb_id` 或精确片名的详情链接。"""
    if not detail_paths or len(detail_paths) <= 1:
        return detail_paths
    tid_str = ""
    try:
        tid_val = int(tmdb_id or 0)
        if tid_val > 0:
            tid_str = str(tid_val)
    except (TypeError, ValueError):
        tid_str = ""
    kw_low = str(keyword or "").strip().lower()
    html_low = str(html_search or "").lower()

    def _score_path(dp: str) -> tuple[int, int]:
        pos = html_low.find(dp.lower())
        if pos < 0:
            return (0, 0)
        start = html_low.rfind("<a", max(0, pos - 120), pos)
        if start < 0:
            start = max(0, pos - 60)
        end_tag = html_low.find("</a>", pos + len(dp))
        next_a = html_low.find("<a", pos + len(dp))
        candidates = [p for p in (end_tag + 4 if end_tag >= 0 else -1, next_a) if p > pos]
        end = min(candidates) if candidates else min(len(html_low), pos + len(dp) + 160)
        win = html_low[start:end]
        s_tmdb = 1 if (tid_str and tid_str in win) else 0
        s_kw = 1 if (kw_low and len(kw_low) >= 2 and kw_low in win) else 0
        return (s_tmdb, s_kw)

    scored = sorted(enumerate(detail_paths), key=lambda pair: (_score_path(pair[1]), -pair[0]), reverse=True)
    return [dp for _idx, dp in scored]


def _parse_task_extra(task: Any) -> dict[str, Any]:
    raw = getattr(task, "extra_json", None)
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except (TypeError, ValueError) as exc:
            logger.debug("resource_share_identity skip malformed extra_json: %s", exc)
    return {}


def derive_target_season_for_task(
    db: Session,
    task: Any,
    *,
    tmdb_detail: dict[str, Any] | None = None,
) -> int | None:
    """推导追剧任务当前目标季号（严禁访问不存在的 `task.season` 列）。"""
    extra = _parse_task_extra(task)
    for key in ("target_season", "season", "only_after_season"):
        val = extra.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                iv = int(val)
                if iv > 0:
                    return iv
            except (TypeError, ValueError) as exc:
                logger.debug("resource_share_identity skip non-int season key=%s: %s", key, exc)
                continue

    task_id = int(getattr(task, "id", 0) or 0)
    max_season: int | None = None
    max_ep: int = 0
    if task_id > 0:
        try:
            row = db.execute(
                select(
                    DramaEpisodeProgressIndex.season,
                    func.max(DramaEpisodeProgressIndex.episode),
                )
                .where(DramaEpisodeProgressIndex.task_id == task_id)
                .group_by(DramaEpisodeProgressIndex.season)
                .order_by(DramaEpisodeProgressIndex.season.desc())
                .limit(1)
            ).first()
            if row and row[0] is not None:
                max_season = int(row[0])
                max_ep = int(row[1] or 0)
        except Exception as exc:
            logger.debug("derive_target_season_for_task progress query skipped: %s", exc)

    tmdb_s, tmdb_e, _reason = resolve_tmdb_latest_aired_episode(tmdb_detail)
    if max_season is not None and max_season > 0:
        # 若该季在 TMDB 已完结/已追平且 TMDB 最新已播季更高，切到最新季
        if tmdb_s is not None and tmdb_s > max_season:
            seasons_list = tmdb_detail.get("seasons") if isinstance(tmdb_detail, dict) else None
            cur_season_total = 0
            if isinstance(seasons_list, list):
                for s_obj in seasons_list:
                    if isinstance(s_obj, dict) and int(s_obj.get("season_number") or 0) == max_season:
                        cur_season_total = int(s_obj.get("episode_count") or 0)
                        break
            if cur_season_total <= 0 or max_ep >= cur_season_total:
                return int(tmdb_s)
        return max_season

    if tmdb_s is not None and tmdb_s > 0:
        return int(tmdb_s)
    return None


def build_season_aware_search_queries(base_names: list[str], target_season: int | None) -> list[str]:
    """为 `target_season >= 2` 构造季感知检索词，保留原名兜底（与 `match_names` 严格拆分）。"""
    clean_base = [str(x or "").strip() for x in (base_names or []) if str(x or "").strip()]
    if not clean_base:
        return []
    if target_season is None or int(target_season) < 2:
        return clean_base
    s_num = int(target_season)
    out: list[str] = []
    seen: set[str] = set()
    for name in clean_base:
        if not _SEASON_MARKER_RE.search(name):
            season_kw = f"{name} 第{s_num}季"
            if season_kw.lower() not in seen:
                seen.add(season_kw.lower())
                out.append(season_kw)
        if name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out
