"""v3.3.1 WP-D (INV-55): 追剧 115 磁力/RSS 离线兜底引擎（在途上限=1、画质门控、受监控目录解析与 BTIH 归一化）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services import offline_downloads
from app.services.drama_quality_policy import (
    QUALITY_LABEL_TO_RANK,
    normalize_quality_state,
    parse_media_quality,
    prune_quality_state,
    resolve_effective_quality_policy,
)
from app.services.media_parser import parse_media_path
from app.services.system_settings import get_drama_quality_policy

logger = logging.getLogger(__name__)

MAX_INFLIGHT_OFFLINE_PER_DRAMA = 1
_INFLIGHT_STATUSES = frozenset({"pending", "downloading", "submitted", "running"})
_DEFAULT_OFFLINE_DIR = "/云下载"
_EP_SEASON_RE = re.compile(r"S(\d{1,2})E(\d{1,4})", re.I)


def _load_extra(task: Any) -> dict[str, Any]:
    raw = getattr(task, "extra_json", None)
    if not raw:
        return {}
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
        return dict(obj) if isinstance(obj, dict) else {}
    except (TypeError, ValueError) as exc:
        logger.debug("drama_magnet_fallback parse extra_json skipped: %s", exc)
        return {}


def _save_extra(task: Any, extra: dict[str, Any]) -> None:
    task.extra_json = json.dumps(extra, ensure_ascii=False)


def _resolve_115_offline_account(db: Session, task: Any, extra: dict[str, Any]) -> DriveAccount | None:
    """解析用于磁力离线兜底的已启用 115 账号（排除 sub_player 只读子号，优先任务绑定/偏好账号，否则按全局 priority 取首位 115）。"""
    from app.services.drama_source_reputation import is_sub_player_account

    raw_accounts = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == "115")
            .order_by(
                DriveAccount.priority.asc(),
                DriveAccount.is_default.desc(),
                DriveAccount.id.asc(),
            )
        )
        .scalars()
        .all()
    )
    accounts = [a for a in raw_accounts if not is_sub_player_account(a)]
    if not accounts:
        return None
    by_name = {str(a.name or "").strip(): a for a in accounts}
    task_acc = str(getattr(task, "account_name", "") or "").strip()
    if task_acc and task_acc in by_name:
        return by_name[task_acc]
    pref_accs = extra.get("preferred_accounts") if isinstance(extra.get("preferred_accounts"), list) else []
    for pname in pref_accs:
        clean = str(pname or "").strip()
        if clean in by_name:
            return by_name[clean]
    return accounts[0]


def resolve_monitored_offline_save_dir(db: Session, account: DriveAccount) -> str:
    """解析受监控 115 离线目录：启用 recent_poll 监控源目录 → 账号 offline_dir/default_transfer_dir → 兜底 '/云下载'。"""
    acc_name = str(getattr(account, "name", "") or "").strip()
    sources = (
        db.execute(
            select(MonitorSource)
            .where(
                MonitorSource.enabled.is_(True),
                MonitorSource.source_type == "account",
                MonitorSource.account_name == acc_name,
            )
            .order_by(MonitorSource.id.asc())
        )
        .scalars()
        .all()
    )
    for src in sources:
        mode = str(getattr(src, "monitor_mode", "") or "").strip().lower()
        dpath = str(getattr(src, "dir_path", "") or "").strip()
        if mode == "recent_poll" and dpath and dpath != "/":
            return dpath
    for src in sources:
        dpath = str(getattr(src, "dir_path", "") or "").strip()
        if dpath and dpath != "/":
            return dpath

    raw_cfg = getattr(account, "config_json", None)
    if raw_cfg:
        try:
            cfg = json.loads(raw_cfg) if isinstance(raw_cfg, str) else raw_cfg
            if isinstance(cfg, dict):
                for key in ("offline_dir", "default_offline_dir", "default_transfer_dir"):
                    val = str(cfg.get(key) or "").strip()
                    if val and val != "/":
                        return val
        except (TypeError, ValueError):
            logger.debug("parse account config_json for offline_dir skipped acc=%s", acc_name)
    return _DEFAULT_OFFLINE_DIR


def _collect_linked_offline_tasks(db: Session, drama_task_id: int) -> tuple[int, set[str], set[str]]:
    """统计归属该追剧任务的在途未完成离线数、有效（非 failed）BTIH 与已失败 BTIH 集合。"""
    rows = (
        db.execute(
            select(Task)
            .where(Task.task_type == "offline")
            .order_by(Task.id.desc())
        )
        .scalars()
        .all()
    )
    inflight_count = 0
    active_hashes: set[str] = set()
    failed_hashes: set[str] = set()
    for row in rows:
        ex = _load_extra(row)
        parent_id = ex.get("parent_drama_task_id")
        try:
            if parent_id is None or int(parent_id) != int(drama_task_id):
                continue
        except (TypeError, ValueError) as exc:
            logger.debug("drama_magnet_fallback invalid parent_drama_task_id=%r: %s", parent_id, exc)
            continue
        st = offline_downloads.get_offline_state(row)
        status = str(st.get("status") or "pending").strip().lower()
        if status in _INFLIGHT_STATUSES:
            inflight_count += 1
        ih = offline_downloads.extract_info_hash(str(getattr(row, "shareurl", "") or ""))
        if not ih:
            ih = str(st.get("info_hash") or "").strip().lower()
        if not ih:
            continue
        if status == "failed":
            failed_hashes.add(ih)
        else:
            active_hashes.add(ih)
    return inflight_count, active_hashes, failed_hashes


def _extract_candidate_progress(title: str) -> tuple[int | None, int | None]:
    parsed = parse_media_path(str(title or ""), treat_as_path=False)
    sn = int(parsed.season) if parsed.season is not None else None
    ep = int(parsed.ep_end or parsed.ep_start) if (parsed.ep_end or parsed.ep_start) is not None else None
    if sn is None or ep is None:
        m = _EP_SEASON_RE.search(str(title or ""))
        if m:
            sn = sn if sn is not None else int(m.group(1))
            ep = ep if ep is not None else int(m.group(2))
    return sn, ep


def _passes_magnet_quality_and_progress(
    *,
    title: str,
    size_bytes: int | None,
    eff_qp: Any,
    q_state: dict[str, Any],
    current_season: int | None,
    current_episode: int | None,
    media_type: str,
    quality_recheck: bool,
) -> tuple[bool, str]:
    info = parse_media_quality(title, file_size=size_bytes)
    if eff_qp.enabled:
        if eff_qp.block_cam_ts and info.is_cam_ts:
            return False, "cam_blocked"
        if str(getattr(eff_qp, "hdr_preference", "") or "").lower() in ("sdr_only", "no_dv", "exclude_dv") and info.is_dv_only:
            return False, "dv_excluded"
        max_gb = float(getattr(eff_qp, "max_file_size_gb", 0) or 0)
        if max_gb > 0 and size_bytes and size_bytes > int(max_gb * (1024**3)):
            return False, "oversize"
        pending_eps = q_state.get("pending_episodes") or {}
        if pending_eps:
            target_rank = QUALITY_LABEL_TO_RANK.get(str(eff_qp.target_quality or "4k").lower(), 4)
            if info.rank < target_rank:
                return False, "waiting_quality_not_met"

    if media_type != "movie":
        cand_sn, cand_ep = _extract_candidate_progress(title)
        if current_episode is not None and cand_ep is not None:
            cur_sn = int(current_season or 1)
            eff_sn = int(cand_sn or cur_sn)
            if (eff_sn, cand_ep) <= (cur_sn, int(current_episode)):
                if not quality_recheck:
                    return False, "episode_not_higher"
                target_rank = QUALITY_LABEL_TO_RANK.get(str(eff_qp.target_quality or "4k").lower(), 4)
                if not eff_qp.enabled or info.rank < target_rank:
                    return False, "upgrade_quality_not_higher"
    return True, "ok"


def try_submit_drama_magnet_fallback(
    db: Session,
    task: Task,
    *,
    magnet_candidates: list[dict[str, Any]],
    current_season: int | None = None,
    current_episode: int | None = None,
    quality_recheck: bool = False,
    tmdb_genres: Any = None,
    trigger: str = "drama_auto_search",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """当分享链搜源未命中可用候选且任务启用 magnet_fallback_enabled 时，走 115 磁力离线兜底闭环。"""
    extra = _load_extra(task)
    if not bool(extra.get("magnet_fallback_enabled")):
        return {"submitted": False, "reason": "magnet_fallback_disabled"}
    if not magnet_candidates:
        return {"submitted": False, "reason": "no_magnet_candidates"}

    acc_115 = _resolve_115_offline_account(db, task, extra)
    if acc_115 is None:
        return {"submitted": False, "reason": "no_enabled_115_account"}

    drama_task_id = int(getattr(task, "id", 0) or 0)
    inflight_count, active_hashes, failed_hashes = _collect_linked_offline_tasks(db, drama_task_id)
    if inflight_count >= MAX_INFLIGHT_OFFLINE_PER_DRAMA:
        return {
            "submitted": False,
            "reason": "inflight_limit_reached",
            "inflight_count": inflight_count,
        }

    eff_now = now_utc or datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    global_qp = get_drama_quality_policy(db)
    eff_qp = resolve_effective_quality_policy(global_qp, task_or_data=task, tmdb_genres=tmdb_genres)
    q_state = prune_quality_state(normalize_quality_state(extra.get("quality_state")), now_utc=eff_now)
    media_type = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower() or "tv"

    prior_hashes = {
        str(h or "").strip().lower()
        for h in (extra.get("submitted_magnet_hashes") if isinstance(extra.get("submitted_magnet_hashes"), list) else [])
        if str(h or "").strip()
    }
    known_hashes = (prior_hashes - failed_hashes) | active_hashes

    selected: dict[str, Any] | None = None
    selected_hash = ""
    rejected_reasons: list[str] = []
    for cand in magnet_candidates:
        url = str(cand.get("shareurl") or "").strip()
        if not url.lower().startswith("magnet:?"):
            continue
        btih = offline_downloads.extract_info_hash(url)
        if not btih:
            rejected_reasons.append("missing_btih")
            continue
        if btih in known_hashes:
            rejected_reasons.append("duplicate_btih")
            continue
        title = str(cand.get("taskname") or cand.get("content") or getattr(task, "taskname", "") or "").strip()
        size_raw = cand.get("size")
        size_bytes = int(size_raw) if isinstance(size_raw, (int, float)) and not isinstance(size_raw, bool) and size_raw > 0 else None
        passed, rej_reason = _passes_magnet_quality_and_progress(
            title=title,
            size_bytes=size_bytes,
            eff_qp=eff_qp,
            q_state=q_state,
            current_season=current_season,
            current_episode=current_episode,
            media_type=media_type,
            quality_recheck=quality_recheck,
        )
        if not passed:
            rejected_reasons.append(rej_reason)
            continue
        selected = cand
        selected_hash = btih
        break

    if selected is None:
        return {
            "submitted": False,
            "reason": rejected_reasons[0] if rejected_reasons else "no_qualified_magnet",
            "rejected_reasons": rejected_reasons[:10],
        }

    save_dir = resolve_monitored_offline_save_dir(db, acc_115)
    magnet_url = str(selected.get("shareurl") or "").strip()
    cand_title = str(selected.get("taskname") or getattr(task, "taskname", "") or "磁力离线任务").strip()[:160]
    offline_extra = {
        "parent_drama_task_id": drama_task_id,
        "parent_drama_task_uid": str(getattr(task, "task_uid", "") or ""),
        "source": str(selected.get("source") or ""),
        "ad_filter_enabled": True,
        "offline_state": {"status": "pending", "info_hash": selected_hash, "percent": 0.0},
    }
    off_task = Task(
        task_uid=uuid.uuid4().hex,
        task_type="offline",
        taskname=f"[磁力兜底] {cand_title}"[:200],
        shareurl=magnet_url,
        savepath=save_dir,
        account_name=acc_115.name,
        enabled=True,
        tmdb_id=getattr(task, "tmdb_id", None),
        tmdb_media_type=getattr(task, "tmdb_media_type", None),
        extra_json=json.dumps(offline_extra, ensure_ascii=False),
    )
    db.add(off_task)
    db.flush()

    submit_res = offline_downloads.submit_offline_task(db, off_task, trigger=trigger)
    if bool(submit_res.get("ok")):
        recorded = list(
            dict.fromkeys(
                [
                    *[
                        str(h or "").strip().lower()
                        for h in (extra.get("submitted_magnet_hashes") if isinstance(extra.get("submitted_magnet_hashes"), list) else [])
                        if str(h or "").strip()
                    ],
                    selected_hash,
                ]
            )
        )[-100:]
        extra["submitted_magnet_hashes"] = recorded
        _save_extra(task, extra)
        db.flush()
        return {
            "submitted": True,
            "reason": "magnet_offline_submitted",
            "offline_task_id": int(off_task.id),
            "account_name": acc_115.name,
            "savepath": save_dir,
            "info_hash": selected_hash,
            "title": cand_title,
        }

    return {
        "submitted": False,
        "reason": "offline_submit_failed",
        "offline_task_id": int(off_task.id),
        "error": str(submit_res.get("error") or ""),
    }


def try_autoupdate_magnet_fallback_response(
    db: Session,
    task: Task,
    *,
    enabled: bool,
    magnet_suggestions: list[dict[str, Any]],
    current_season: int | None,
    current_episode: int | None,
    quality_recheck: bool,
    tmdb_detail: Any,
    trigger: str,
) -> dict[str, Any] | None:
    if not enabled or not magnet_suggestions:
        return None
    genres = tmdb_detail.get("genres") if isinstance(tmdb_detail, dict) else None
    mf_res = try_submit_drama_magnet_fallback(
        db,
        task,
        magnet_candidates=magnet_suggestions,
        current_season=current_season,
        current_episode=current_episode,
        quality_recheck=quality_recheck,
        tmdb_genres=genres,
        trigger=trigger,
    )
    if mf_res.get("submitted"):
        return {
            "checked": True,
            "updated": False,
            "magnet_fallback_submitted": True,
            "reason": "magnet_offline_submitted",
            "magnet_fallback": mf_res,
            "db_changed": True,
        }
    return None
