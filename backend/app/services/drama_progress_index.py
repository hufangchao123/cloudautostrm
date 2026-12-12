"""v2.66.0: 追剧分集物化进度索引服务与 GAP-08 一等 `content_variant` 语义隔离。

核心契约：
1. 物化表 `drama_episode_progress_index(task_id, account_id, season, episode, content_variant, quality_rank, file_size, fid, updated_at)`
   提供单条 `IN (...)` 批量 O(1) 查询，消灭 `drama_update_progress` 与 `task_drama_ops` 多次全表 LIKE 扫；
2. GAP-08 一等 `content_variant` 语义隔离：
   - 正片统一标记为 `content_variant="main"`；
   - 衍生版（Plus/Pure/Preview/Extra/Immersive/加更版/花絮/超前等）独立占用各自 `content_variant` 坑位；
   - 画质洗版仅允许在同一 `content_variant` 内用更高 `quality_rank` 覆盖旧版本，严禁衍生版与正片互删或占正片坑位！
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Mapping, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.orm import Session

from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex

logger = logging.getLogger(__name__)

MAIN_CONTENT_VARIANT = "main"
_MAIN_ALIASES = frozenset({"", "main", "normal", "regular", "正片"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def normalize_content_variant(raw_variant: str | None) -> str:
    """将一等 `content_variant` 规范化为稳定短标识（正片恒为 `'main'`，衍生版保留语义且 <= 32 字符）。"""
    text = str(raw_variant or "").strip().strip(". _-").lower()
    if not text or text in _MAIN_ALIASES:
        return MAIN_CONTENT_VARIANT
    return text[:32]


def is_same_content_variant(existing_variant: str | None, incoming_variant: str | None) -> bool:
    """GAP-08: 判断两个文件是否属于同一内容变体槽位。"""
    return normalize_content_variant(existing_variant) == normalize_content_variant(incoming_variant)


def can_quality_upgrade_replace(
    *,
    existing_variant: str | None,
    incoming_variant: str | None,
    existing_quality_rank: int,
    incoming_quality_rank: int,
) -> tuple[bool, str]:
    """GAP-08 核心判官：严格区分画质洗版（允许覆盖）与内容变体（严禁与正片互删或占坑）。"""
    ex_v = normalize_content_variant(existing_variant)
    in_v = normalize_content_variant(incoming_variant)
    if ex_v != in_v:
        return False, f"content_variant_mismatch:{ex_v}!={in_v}"
    if int(incoming_quality_rank) > int(existing_quality_rank):
        return True, "quality_upgrade"
    return False, "quality_not_higher"


def _dialect_name(db: Session) -> str:
    bind = getattr(db, "bind", None)
    if bind is None:
        try:
            bind = db.connection().engine
        except Exception as exc:
            logger.debug("drama_progress_index dialect inspect fallback: %s", exc)
            return ""
    return str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()


def upsert_drama_episode_progress(
    db: Session,
    *,
    task_id: int,
    account_id: int | None,
    entries: Sequence[Mapping[str, Any]],
    replace_task: bool = False,
) -> int:
    """增量物化追剧分集进度索引（SQLite ON CONFLICT / MySQL ON DUPLICATE KEY UPDATE）。"""
    tid = int(task_id)
    if tid <= 0:
        return 0
    now = _utcnow()
    if replace_task:
        db.execute(delete(DramaEpisodeProgressIndex).where(DramaEpisodeProgressIndex.task_id == tid))

    dedup: dict[tuple[int, int, str], dict[str, Any]] = {}
    for raw in entries or ():
        if not isinstance(raw, Mapping):
            continue
        try:
            season = int(raw.get("season") or 1)
            episode = int(raw.get("episode") or 0)
        except (TypeError, ValueError) as exc:
            logger.debug("drama_progress_index skip invalid season/ep row=%r err=%s", raw, exc)
            continue
        if season < 0 or episode <= 0:
            continue
        cv = normalize_content_variant(raw.get("content_variant") or raw.get("version"))
        qrank = int(raw.get("quality_rank") if raw.get("quality_rank") is not None else 1)
        fsize_raw = raw.get("file_size")
        fsize = int(fsize_raw) if (fsize_raw is not None and str(fsize_raw).strip() != "") else None
        fid = str(raw.get("fid") or "").strip()[:128] or None
        key = (season, episode, cv)
        prev = dedup.get(key)
        # 同批同槽位仅保留更高画质（画质相同则保留体积较大者）
        if prev is not None:
            if qrank < int(prev["quality_rank"]):
                continue
            if qrank == int(prev["quality_rank"]) and (fsize or 0) < int(prev["file_size"] or 0):
                continue
        dedup[key] = {
            "task_id": tid,
            "account_id": int(account_id) if account_id is not None else None,
            "season": season,
            "episode": episode,
            "content_variant": cv,
            "quality_rank": qrank,
            "file_size": fsize,
            "fid": fid,
            "updated_at": now,
        }

    rows = list(dedup.values())
    if not rows:
        db.flush()
        return 0

    dname = _dialect_name(db)
    table = DramaEpisodeProgressIndex.__table__
    for idx in range(0, len(rows), 500):
        batch = rows[idx : idx + 500]
        if dname == "sqlite":
            stmt = sqlite_dialect.insert(table).values(batch)
            stmt = stmt.on_conflict_do_update(
                index_elements=["task_id", "season", "episode", "content_variant"],
                set_={
                    "account_id": func.coalesce(stmt.excluded.account_id, table.c.account_id),
                    "quality_rank": func.max(table.c.quality_rank, stmt.excluded.quality_rank),
                    "file_size": func.coalesce(stmt.excluded.file_size, table.c.file_size),
                    "fid": func.coalesce(stmt.excluded.fid, table.c.fid),
                    "updated_at": stmt.excluded.updated_at,
                },
            )
            db.execute(stmt)
        elif dname.startswith(("mysql", "mariadb")):
            stmt = mysql_dialect.insert(table).values(batch)
            stmt = stmt.on_duplicate_key_update(
                account_id=func.coalesce(stmt.inserted.account_id, table.c.account_id),
                quality_rank=func.greatest(table.c.quality_rank, stmt.inserted.quality_rank),
                file_size=func.coalesce(stmt.inserted.file_size, table.c.file_size),
                fid=func.coalesce(stmt.inserted.fid, table.c.fid),
                updated_at=stmt.inserted.updated_at,
            )
            db.execute(stmt)
        else:
            existing = {
                (int(r.season), int(r.episode), str(r.content_variant)): r
                for r in db.execute(
                    select(DramaEpisodeProgressIndex).where(DramaEpisodeProgressIndex.task_id == tid)
                ).scalars().all()
            }
            for item in batch:
                hit = existing.get((item["season"], item["episode"], item["content_variant"]))
                if hit is not None:
                    if item["account_id"] is not None:
                        hit.account_id = item["account_id"]
                    if int(item["quality_rank"]) >= int(hit.quality_rank):
                        hit.quality_rank = int(item["quality_rank"])
                        if item["file_size"] is not None:
                            hit.file_size = item["file_size"]
                        if item["fid"] is not None:
                            hit.fid = item["fid"]
                    hit.updated_at = item["updated_at"]
                else:
                    db.add(DramaEpisodeProgressIndex(**item))
    db.flush()
    return len(rows)


def delete_task_episode_progress(db: Session, task_id: int) -> int:
    res = db.execute(delete(DramaEpisodeProgressIndex).where(DramaEpisodeProgressIndex.task_id == int(task_id)))
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def query_drama_episode_progress_batch(
    db: Session,
    task_ids: Sequence[int],
) -> dict[int, list[DramaEpisodeProgressIndex]]:
    """单条 `IN (...)` 批量读取物化进度索引，零全表 LIKE 扫描。"""
    clean_ids = list(dict.fromkeys(int(i) for i in task_ids if int(i or 0) > 0))
    if not clean_ids:
        return {}
    out: dict[int, list[DramaEpisodeProgressIndex]] = {}
    for idx in range(0, len(clean_ids), 300):
        chunk = clean_ids[idx : idx + 300]
        rows = db.execute(
            select(DramaEpisodeProgressIndex)
            .where(DramaEpisodeProgressIndex.task_id.in_(chunk))
            .order_by(
                DramaEpisodeProgressIndex.task_id.asc(),
                DramaEpisodeProgressIndex.season.asc(),
                DramaEpisodeProgressIndex.episode.asc(),
            )
        ).scalars().all()
        for row in rows:
            out.setdefault(int(row.task_id), []).append(row)
    return out


def extract_progress_entry_from_file(
    *,
    filename: str,
    full_path: str = "",
    file_size: int | None = None,
    fid: str | None = None,
    default_season: int = 1,
) -> dict[str, Any] | None:
    """统一基于 `media_parser` + `drama_quality_policy` 提取单文件物化索引记录（含一等 `content_variant`）。"""
    from app.services import drama_quality_policy as dqp
    from app.services import library_episode_dedup

    sig = library_episode_dedup.extract_episode_signature(filename, full_path=full_path)
    ep = sig.get("episode")
    if ep is None or int(ep) <= 0:
        return None
    season = int(sig.get("season") or default_season or 1)
    cv = normalize_content_variant(sig.get("content_variant") or sig.get("version"))
    qinfo = dqp.parse_media_quality(filename, parent_path=full_path)
    return {
        "season": season,
        "episode": int(ep),
        "content_variant": cv,
        "quality_rank": int(qinfo.rank),
        "file_size": int(file_size) if file_size is not None else None,
        "fid": str(fid or "").strip()[:128] or None,
    }


def extract_content_variant_from_name(filename: str | None, *, full_path: str = "") -> str:
    """GAP-08: 从文件名/路径提取一等 `content_variant`（正片返回 `'main'`）。"""
    text = str(filename or "").strip()
    if not text:
        return MAIN_CONTENT_VARIANT
    try:
        from app.services.media_parser import parse_media_path

        ir = parse_media_path(text, parent_dir=full_path or "")
        if getattr(ir, "content_variant", ""):
            return normalize_content_variant(ir.content_variant)
    except Exception as exc:
        logger.debug("extract_content_variant parse_media_path fallback filename=%s err=%s", text[:80], exc)
    try:
        from app.services import library_episode_dedup

        sig = library_episode_dedup.extract_episode_signature(text, full_path=full_path)
        return normalize_content_variant(sig.get("content_variant") or sig.get("version"))
    except Exception as exc:
        logger.debug("extract_content_variant dedup fallback filename=%s err=%s", text[:80], exc)
        return MAIN_CONTENT_VARIANT


def filter_same_variant_replace_targets(
    incoming_filename: str,
    existing_metas: Sequence[Any],
    *,
    incoming_variant: str | None = None,
) -> list[Any]:
    """GAP-08: 过滤出与新入库文件同 `content_variant` 的旧目标，严禁正片与衍生版（Plus/Pure/Preview/Extra）互删或占坑。"""
    in_cv = (
        normalize_content_variant(incoming_variant)
        if incoming_variant is not None
        else extract_content_variant_from_name(incoming_filename)
    )
    matched: list[Any] = []
    for raw in existing_metas or ():
        if isinstance(raw, Mapping):
            raw_cv = raw.get("content_variant") or raw.get("version")
            raw_name = str(raw.get("file_name") or raw.get("name") or "")
            raw_path = str(raw.get("full_path") or "")
        else:
            raw_cv = getattr(raw, "content_variant", None)
            raw_name = str(getattr(raw, "file_name", "") or "")
            raw_path = str(getattr(raw, "full_path", "") or "")
        ex_cv = (
            normalize_content_variant(raw_cv)
            if raw_cv not in (None, "")
            else extract_content_variant_from_name(raw_name, full_path=raw_path)
        )
        if ex_cv == in_cv:
            matched.append(raw)
    return matched


def compute_progress_summary_from_index_rows(
    *,
    task: Any,
    tmdb_payload: dict[str, Any] | None,
    extra: dict[str, Any] | None,
    rows: Sequence[DramaEpisodeProgressIndex],
) -> dict[str, Any]:
    """从 `drama_episode_progress_index` 物化行计算与 `compute_task_library_progress` 完全对齐的进度视图。"""
    from app.services.drama_update_progress import resolve_tmdb_latest_aired_episode

    ext_cfg = extra if isinstance(extra, dict) else {}
    raw_mt = str(getattr(task, "tmdb_media_type", "") or ext_cfg.get("media_type") or "").strip().lower()
    if raw_mt == "movie":
        cnt = len(rows)
        return {
            "is_series": False,
            "media_type": "movie",
            "saved_episodes": cnt,
            "saved_files_count": cnt,
            "saved_episode_numbers": [],
            "missing_episodes": [],
            "variant_counts": {},
            "total_episodes": 0,
            "total_source": "movie",
            "progress_percent": None,
        }

    main_eps: set[tuple[int, int]] = set()
    variant_keys: dict[str, set[tuple[int, int]]] = {}
    for row in rows:
        se = (int(row.season), int(row.episode))
        cv = normalize_content_variant(row.content_variant)
        if cv == MAIN_CONTENT_VARIANT:
            main_eps.add(se)
        else:
            variant_keys.setdefault(cv, set()).add(se)

    # GAP-08 严格隔离：衍生版绝不占正片坑位！仅 main_eps 计入正片已存集数
    effective_se = sorted(main_eps)

    target_season_raw = ext_cfg.get("target_season")
    if target_season_raw is None:
        target_season_raw = ext_cfg.get("season")
    target_season: int | None = None
    if isinstance(target_season_raw, (int, float)) and not isinstance(target_season_raw, bool) and int(target_season_raw) > 0:
        target_season = int(target_season_raw)
    elif isinstance(target_season_raw, str) and target_season_raw.strip().isdigit() and int(target_season_raw.strip()) > 0:
        target_season = int(target_season_raw.strip())

    tmdb_latest_season: int | None = None
    aired_ep = 0
    if isinstance(tmdb_payload, dict):
        t_sn, t_ep, _err = resolve_tmdb_latest_aired_episode(tmdb_payload)
        if t_sn is not None and int(t_sn) > 0:
            tmdb_latest_season = int(t_sn)
        if t_ep is not None and int(t_ep) > 0:
            aired_ep = int(t_ep)

    if target_season is not None:
        scoped_se = [(sn, ep) for sn, ep in effective_se if sn == target_season]
        active_season = target_season
    else:
        scoped_se = effective_se
        seasons_present = sorted({sn for sn, _ in effective_se})
        if tmdb_latest_season is not None:
            active_season = tmdb_latest_season
        elif seasons_present:
            active_season = seasons_present[-1]
        else:
            active_season = 1

    saved_by_season: dict[int, list[int]] = {}
    for sn, ep in scoped_se:
        saved_by_season.setdefault(sn, []).append(ep)
    for sn in list(saved_by_season.keys()):
        saved_by_season[sn] = sorted(set(saved_by_season[sn]))

    saved_eps_count = len(scoped_se)
    effective_eps = list(saved_by_season.get(active_season, []))
    variant_counts = {k: len(v) for k, v in sorted(variant_keys.items())}

    total_eps = 0
    total_source = "unknown"
    if isinstance(tmdb_payload, dict):
        if target_season is not None and isinstance(tmdb_payload.get("seasons"), list):
            for s_item in tmdb_payload.get("seasons") or []:
                if isinstance(s_item, dict) and int(s_item.get("season_number") or 0) == target_season:
                    ep_cnt = int(s_item.get("episode_count") or 0)
                    if ep_cnt > 0:
                        total_eps = ep_cnt
                        total_source = "tmdb_season"
                        break
        if total_eps <= 0 and int(tmdb_payload.get("number_of_episodes") or 0) > 0:
            total_eps = int(tmdb_payload.get("number_of_episodes") or 0)
            total_source = "tmdb"
    if total_eps <= 0 and isinstance(ext_cfg.get("total_episodes"), (int, float)) and int(ext_cfg["total_episodes"]) > 0:
        total_eps = int(ext_cfg["total_episodes"])
        total_source = "extra"

    active_aired_ep = aired_ep if (tmdb_latest_season is None or tmdb_latest_season == active_season) else 0
    saved_max = effective_eps[-1] if effective_eps else 0
    upper = max(saved_max, active_aired_ep)
    saved_set = set(effective_eps)
    missing_episodes = [n for n in range(1, min(upper, 2000) + 1) if n not in saved_set][:200] if upper > 0 else []
    progress_percent = min(100, int(round((saved_eps_count / total_eps) * 100))) if total_eps > 0 else None

    return {
        "is_series": True,
        "media_type": "tv",
        "saved_episodes": saved_eps_count,
        "saved_files_count": len(rows),
        "saved_episode_numbers": effective_eps,
        "saved_season_episodes": [[sn, ep] for sn, ep in scoped_se],
        "saved_by_season": {str(sn): eps for sn, eps in sorted(saved_by_season.items())},
        "active_season": active_season,
        "missing_episodes": missing_episodes,
        "variant_counts": variant_counts,
        "total_episodes": total_eps,
        "total_source": total_source,
        "progress_percent": progress_percent,
    }
