from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as futures_wait
from datetime import datetime, timezone
import logging
import math
import os
import random
import threading
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

from cachetools import TTLCache
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.errors import not_found
from app.core.settings import settings
from app.db.session import SessionLocal
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.share_preview_batch_cache import SharePreviewBatchCache
from app.schemas.task_browse import SharePreviewBatchIn, SharePreviewBatchItemOut, SharePreviewBatchOut
from app.services.invalid_share_links import upsert_invalid_share_link
from app.services.outbound_probe_coordinator import CircuitOpenError, outbound_probe_coordinator
from app.services.share_preview_batch_cache import (
    get_cached_preview_batch_item,
    purge_old_preview_batch_cache,
    upsert_preview_batch_cache,
)

_ORIG_GET_CACHED_PREVIEW_BATCH_ITEM = get_cached_preview_batch_item


_share_preview_batch_cache = TTLCache(
    maxsize=max(1, int(getattr(settings, "tasks_share_preview_batch_cache_max_entries", 2000) or 2000)),
    ttl=max(1, int(getattr(settings, "tasks_share_preview_batch_cache_ttl_seconds", 300) or 300)),
)
_share_preview_batch_cache_lock = threading.Lock()


def cache_clear() -> None:
    with _share_preview_batch_cache_lock:
        _share_preview_batch_cache.clear()


def _share_preview_batch_cache_get(*, shareurl: str) -> SharePreviewBatchItemOut | None:
    key = shareurl
    with _share_preview_batch_cache_lock:
        hit = _share_preview_batch_cache.get(key)
    if hit is None:
        return None
    if (not bool(hit.ok)) and (not _should_persist_invalid_share_link(hit.message)):
        with _share_preview_batch_cache_lock:
            _share_preview_batch_cache.pop(key, None)
        return None
    return hit.model_copy()


def _share_preview_batch_cache_set(*, shareurl: str, item: SharePreviewBatchItemOut) -> None:
    # M-25: 内存缓存同样受确定性死链白名单门控，严禁把瞬时超时/账号不可用/SSL/5xx 写入负缓存
    if (not bool(item.ok)) and (not _should_persist_invalid_share_link(item.message)):
        return
    key = shareurl
    with _share_preview_batch_cache_lock:
        _share_preview_batch_cache[key] = item


_DETERMINISTIC_DEAD_SHARE_HINTS_ZH: tuple[str, ...] = (
    "不存在",
    "已失效",
    "链接失效",
    "分享失效",
    "失效",
    "已取消",
    "被取消",
    "取消分享",
    "已删除",
    "被删除",
    "已过期",
    "分享过期",
    "链接过期",
    "违规",
    "涉嫌",
    "提取码错误",
    "访问码错误",
    "密码错误",
    "提取码不正确",
    "链接无效",
    "无效分享",
    "停止分享",
    "已被屏蔽",
    "禁止访问",
    "无法识别的网盘分享链接",
    "找不到",
    "已清空",
    "分享为空",
    "无文件",
)
_DETERMINISTIC_DEAD_SHARE_HINTS_EN: tuple[str, ...] = (
    "not found",
    "does not exist",
    "no such",
    "expired",
    "deleted",
    "cancelled",
    "canceled",
    "invalid share",
    "share closed",
    "revoked",
    "violat",
    "wrong password",
    "wrong passcode",
    "invalid passcode",
    "invalid password",
    "404",
    "410",
    "gone",
    "removed",
)


def _should_persist_invalid_share_link(message: str | None) -> bool:
    """M-25: 正向确定性死链白名单门控——先剔除本地/网络/账号/限流/5xx 瞬时错，再要求命中明确死链语义才允许写入负缓存与坏链库。"""
    msg = str(message or "").strip()
    if not msg:
        return False
    lowered = msg.lower()
    if any(
        x in lowered
        for x in (
            "detachedinstanceerror",
            "is not bound to a session",
            "sqlalchemy",
            "operationalerror",
            "interfaceerror",
            "unboundlocalerror",
            "attributeerror",
            "typeerror",
            "keyerror",
            "runtimeerror",
            "timeout",
            "timed out",
            "connectionerror",
            "connecterror",
            "readtimeout",
            "proxyerror",
            "connection reset",
            "name or service not known",
            "temporary failure",
            "name resolution",
            "getaddrinfo",
            "ssl",
            "tls",
            "certificate",
            "handshake",
            "eof occurred",
            "bad gateway",
            "service unavailable",
            "gateway timeout",
            "internal server error",
            "500",
            "502",
            "503",
            "504",
            "429",
            "rate limit",
            "ratelimit",
            "too many requests",
            "circuit",
        )
    ):
        return False
    if any(
        x in msg
        for x in (
            "超时",
            "连接超时",
            "网络",
            "连接失败",
            "连接被重置",
            "搜索总预算超限",
            "候选预览超时",
            "没有可用的驱动账号",
            "没有可用账号",
            "指定账号不存在",
            "不可用",
            "登录失败",
            "未登录",
            "响应解析失败",
            "被限流",
            "限流",
            "冷却中",
            "熔断",
            "系统繁忙",
            "服务繁忙",
        )
    ):
        return False
    if "cookie" in lowered or "token" in lowered:
        return False
    if any(tok in msg for tok in _DETERMINISTIC_DEAD_SHARE_HINTS_ZH):
        return True
    if any(tok in lowered for tok in _DETERMINISTIC_DEAD_SHARE_HINTS_EN):
        return True
    return False


def _classify_transient_preview_error(message: str | None) -> tuple[bool, int | None, float | None]:
    msg = str(message or "").strip()
    if not msg:
        return False, None, None
    lowered = msg.lower()
    if "429" in lowered or "too many requests" in lowered or "限流" in msg:
        return True, 429, 60.0
    for code in (500, 502, 503, 504):
        if str(code) in lowered:
            return True, code, None
    if any(
        tok in lowered
        for tok in ("timeout", "timed out", "readtimeout", "connecterror", "connectionerror", "connection reset", "proxyerror")
    ) or any(tok in msg for tok in ("超时", "连接失败", "连接被重置")):
        return True, None, None
    return False, None, None


class _SharePreviewTransientError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


def _bool_is_dir(payload: dict) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("file_type") is not None:
        value = str(payload.get("file_type"))
        if value in ("0", "dir", "folder"):
            return True
        if value in ("1", "file"):
            return False
    return False


def _pick_name(payload: dict) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    )


def _pick_fid(payload: dict) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def _pick_updated_at(payload: dict):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


def _pick_size(payload: dict) -> int | None:
    if payload.get("size") is None:
        return None
    try:
        return int(payload.get("size"))
    except (TypeError, ValueError) as exc:
        logger.debug("parse preview size failed: %s", exc)
        return None


from app.services.media_parser.types import VIDEO_EXTS_WITH_CAS as _MP_VIDEO_EXTS_WITH_CAS

video_exts = _MP_VIDEO_EXTS_WITH_CAS | frozenset({".zip"})


def _is_video_name(name: str) -> bool:
    try:
        _base, _ext = os.path.splitext(str(name or ""))
    except Exception as exc:
        logger.debug("splitext failed for %r: %s", name, exc)
        return False
    return bool(_ext) and _ext.lower() in video_exts


def _to_ts(v):
    try:
        return float(v)
    except Exception as exc:
        logger.debug("float timestamp parse failed for %r: %s", v, exc)
        return None


def _auto_resolve_latest_video(adapter, pwd_id: str, stoken: str, start_fid: str) -> tuple[str, dict | None, dict[str, Any]]:
    current_fid = str(start_fid or "").strip()
    latest: dict | None = None
    stats: dict[str, Any] = {
        "video_count": 0,
        "total_bytes": 0,
        "max_file_size": 0,
        "sample_names": [],
        "root_dir_names": [],
    }
    for _depth in range(10):
        detail = adapter.get_detail(pwd_id, stoken, current_fid)
        raw_items = (((detail or {}).get("data") or {}).get("list")) or []
        if _depth == 0:
            top_dirs = [str(_pick_name(x) or "").strip() for x in raw_items if _bool_is_dir(x)]
            stats["root_dir_names"] = [n for n in top_dirs if n][:8]
        files = [x for x in raw_items if not _bool_is_dir(x)]
        videos = [x for x in files if _is_video_name(_pick_name(x))]
        if videos:
            sizes = [int(_pick_size(x) or 0) for x in videos]
            stats["video_count"] = len(videos)
            stats["total_bytes"] = sum(max(0, sz) for sz in sizes)
            stats["max_file_size"] = max(sizes) if sizes else 0
            videos.sort(key=lambda x: _to_ts(_pick_updated_at(x)) or 0, reverse=True)
            stats["sample_names"] = [str(_pick_name(x) or "") for x in videos[:10] if _pick_name(x)]
            hit = videos[0]
            latest = {
                "fid": _pick_fid(hit) or None,
                "name": _pick_name(hit) or None,
                "updated_at": _pick_updated_at(hit),
                "size": _pick_size(hit),
            }
            break
        dirs = [x for x in raw_items if _bool_is_dir(x)]
        if not dirs:
            break
        if len(dirs) > 1:
            dirs.sort(key=lambda x: _to_ts(_pick_updated_at(x)) or 0, reverse=True)
        next_dir = dirs[0]
        next_fid = str(_pick_fid(next_dir) or "").strip()
        if not next_fid or next_fid == current_fid:
            break
        current_fid = next_fid
    return current_fid, latest, stats


# v2.37.1: 分享链接批量预览分盘并发上限与提交节流抖动（防 115/夸克/UC 6 并发打爆风控）
_DRIVE_PREVIEW_MAX_WORKERS: dict[str, int] = {
    "115": 1,
    "quark": 2,
    "uc": 2,
    "cloud189": 2,
    "aliyun": 2,
    "123pan": 2,
    "cloud139": 2,
    "guangya": 2,
}
_DRIVE_PREVIEW_PACING: dict[str, tuple[float, float]] = {
    "115": (0.65, 1.05),
    "quark": (0.25, 0.45),
    "uc": (0.25, 0.45),
    "cloud189": (0.15, 0.30),
    "aliyun": (0.20, 0.35),
}
_DEFAULT_PREVIEW_PACING: tuple[float, float] = (0.15, 0.30)


def _resolve_preview_workers(drive_type: str, requested: int | None, url_count: int) -> int:
    drv = str(drive_type or "").strip().lower()
    cap = _DRIVE_PREVIEW_MAX_WORKERS.get(drv, 2)
    req = int(requested) if requested is not None else cap
    return max(1, min(req, cap, max(1, int(url_count))))


def _short_preview_tx(fn):
    with SessionLocal() as s:
        s.expire_on_commit = False
        try:
            out = fn(s)
            s.commit()
            return out
        except Exception:
            s.rollback()
            raise


def _safe_preview_error(e: Exception) -> str:
    text = f"{type(e).__name__}: {str(e)}"
    text = text.strip() or type(e).__name__
    if len(text) > 240:
        text = text[:120] + " ... " + text[-80:]
    return text


def _collect_cached_preview_items(
    shareurls: list[str],
    emit_progress: Callable[[str], None],
) -> tuple[list[SharePreviewBatchItemOut], dict[str, list[str]], list[str], bool]:
    """批量检查内存 + DB 缓存（单次只读查询，延迟汇总 hit_count 至单事务更新）。"""
    items: list[SharePreviewBatchItemOut] = []
    per_drive: dict[str, list[str]] = {}
    db_hit_urls: list[str] = []
    monkeypatched_hit_changed = False
    miss_mem_urls: list[str] = []

    for url in shareurls:
        cached = _share_preview_batch_cache_get(shareurl=url)
        if cached is not None:
            items.append(cached)
            emit_progress(url)
        else:
            miss_mem_urls.append(url)

    db_rows_by_url: dict[str, SharePreviewBatchCache] = {}
    if miss_mem_urls:
        try:
            if get_cached_preview_batch_item is _ORIG_GET_CACHED_PREVIEW_BATCH_ITEM:
                now_naive = datetime.now(timezone.utc).replace(tzinfo=None)

                def _batch_read(s: Session) -> dict[str, SharePreviewBatchCache]:
                    found: dict[str, SharePreviewBatchCache] = {}
                    for i in range(0, len(miss_mem_urls), 400):
                        batch = miss_mem_urls[i : i + 400]
                        rows = s.scalars(
                            select(SharePreviewBatchCache).where(
                                SharePreviewBatchCache.shareurl.in_(batch),
                                SharePreviewBatchCache.expires_at > now_naive,
                            )
                        ).all()
                        for r in rows:
                            s.expunge(r)
                            found[str(r.shareurl)] = r
                    return found

                db_rows_by_url = _short_preview_tx(_batch_read)
            else:
                def _compat_read(s: Session) -> tuple[dict[str, SharePreviewBatchCache], bool]:
                    found: dict[str, SharePreviewBatchCache] = {}
                    any_chg = False
                    for u in miss_mem_urls:
                        row, chg = get_cached_preview_batch_item(s, shareurl=u)
                        if row is not None:
                            found[u] = row
                            if chg:
                                any_chg = True
                    return found, any_chg

                db_rows_by_url, monkeypatched_hit_changed = _short_preview_tx(_compat_read)
        except Exception:
            db_rows_by_url = {}

    for url in miss_mem_urls:
        row = db_rows_by_url.get(url)
        if row is not None:
            if (not bool(row.ok)) and (not _should_persist_invalid_share_link(row.message)):
                row = None
            elif not bool(row.ok):
                out = SharePreviewBatchItemOut(
                    shareurl=row.shareurl,
                    drive_type=row.drive_type,
                    ok=bool(row.ok),
                    message=row.message,
                )
                items.append(out)
                _share_preview_batch_cache_set(shareurl=url, item=out)
                db_hit_urls.append(url)
                emit_progress(url)
                continue
        drive_type = AdapterRegistry.detect_drive_type(url) or (row.drive_type if row is not None else None)
        if drive_type is None:
            items.append(SharePreviewBatchItemOut(shareurl=url, drive_type=None, ok=False, message="无法识别的网盘分享链接"))
            emit_progress(url)
            continue
        per_drive.setdefault(str(drive_type), []).append(url)

    return items, per_drive, db_hit_urls, monkeypatched_hit_changed


def _flush_preview_hit_counts(db_hit_urls: list[str]) -> bool:
    """在单个 DB 事务中批量回写缓存 hit_count。"""
    if not db_hit_urls:
        return False
    unique_urls = list(dict.fromkeys(db_hit_urls))
    try:
        def _batch_inc(s: Session) -> bool:
            updated = 0
            for i in range(0, len(unique_urls), 400):
                batch = unique_urls[i : i + 400]
                res = s.execute(
                    update(SharePreviewBatchCache)
                    .where(SharePreviewBatchCache.shareurl.in_(batch))
                    .values(hit_count=func.coalesce(SharePreviewBatchCache.hit_count, 0) + 1)
                )
                updated += int(getattr(res, "rowcount", 0) or 0)
            s.flush()
            return updated > 0

        return bool(_short_preview_tx(_batch_inc))
    except Exception as exc:
        logger.debug("batch update share preview hit_count failed: %s", exc)
        return False


def _load_candidate_accounts_by_drive(
    db: Session,
    drive_types: list[str],
    *,
    specified_account: str | None,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    if not drive_types:
        return {}, {}
    raw_rows = db.execute(
        select(
            DriveAccount.id,
            DriveAccount.drive_type,
            DriveAccount.name,
            DriveAccount.is_default,
            DriveAccount.runtime_status,
        )
        .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type.in_(drive_types))
        .order_by(DriveAccount.id.asc())
    ).all()
    grouped: dict[str, list[dict[str, Any]]] = {dt: [] for dt in drive_types}
    for r_id, r_dt, r_name, r_def, r_status in raw_rows:
        name_s = str(r_name or "").strip()
        dt_s = str(r_dt or "").strip()
        if not name_s or dt_s not in grouped:
            continue
        grouped[dt_s].append(
            {
                "id": int(r_id or 0),
                "name": name_s,
                "is_default": bool(r_def),
                "runtime_status": str(r_status or ""),
            }
        )
    out: dict[str, list[str]] = {}
    errors: dict[str, str] = {}
    spec_name = str(specified_account or "").strip()
    for dt, candidates in grouped.items():
        candidates.sort(
            key=lambda x: (
                0 if x["is_default"] else 1,
                0 if x["runtime_status"] == "active" else 1,
                x["id"],
            )
        )
        if spec_name:
            hit = next((x for x in candidates if x["name"] == spec_name), None)
            if hit is None:
                errors[dt] = _safe_preview_error(not_found("DRIVE_ACCOUNT_NOT_FOUND", "指定账号不存在或不可用"))
                continue
            candidates = [hit] + [x for x in candidates if x["name"] != spec_name]
        out[dt] = [x["name"] for x in candidates]
    return out, errors


def _run_upstream_share_preview(
    *,
    url: str,
    candidate_names: list[str],
    get_ready_adapter: Callable[[str], Any],
    get_adapter_call_lock: Callable[[str], threading.Lock],
) -> tuple[bool, str | None, str | None, str | None, dict | None, dict[str, Any]]:
    ok_inner = False
    last_error_inner: str | None = None
    used_name_inner: str | None = None
    resolved_pdir_fid_inner: str | None = None
    latest_video_inner: dict | None = None
    video_stats_inner: dict[str, Any] = {}
    for acc_name in candidate_names:
        adapter = get_ready_adapter(acc_name)
        if adapter is None:
            last_error_inner = f"账号 {acc_name}: 不可用"
            continue
        try:
            pwd_id, passcode, extracted_pdir_fid, _ = adapter.extract_url(url)
        except Exception as e:
            last_error_inner = _safe_preview_error(e)
            break
        if not pwd_id:
            last_error_inner = "无法解析分享链接"
            break
        acc_lock = get_adapter_call_lock(acc_name)
        try:
            with acc_lock:
                token_response = adapter.get_stoken(pwd_id, passcode or "")
        except Exception as e:
            last_error_inner = f"账号 {acc_name}: {_safe_preview_error(e)}"
            continue
        token_data = (token_response or {}).get("data") or {}
        stoken = token_data.get("stoken")
        if not stoken:
            message = (token_response or {}).get("message") or "获取分享 token 失败"
            last_error_inner = f"账号 {acc_name}: {str(message)}"
            continue
        share_title_inner = str(
            token_data.get("title")
            or token_data.get("share_title")
            or token_data.get("share_name")
            or token_data.get("name")
            or ""
        ).strip() or None
        try:
            with acc_lock:
                resolved_pdir_fid_inner, latest_video_inner, video_stats_inner = _auto_resolve_latest_video(
                    adapter, pwd_id, stoken, extracted_pdir_fid or ""
                )
        except Exception as e:
            last_error_inner = f"账号 {acc_name}: {_safe_preview_error(e)}"
            continue
        if share_title_inner and isinstance(video_stats_inner, dict):
            video_stats_inner["share_title"] = share_title_inner
        if latest_video_inner and latest_video_inner.get("name"):
            try:
                from app.services.library_episode_dedup import extract_episode_signature

                sig = extract_episode_signature(str(latest_video_inner.get("name") or ""))
                if sig.get("episode") is not None:
                    latest_video_inner["season"] = int(sig.get("season") or 1)
                    latest_video_inner["episode"] = int(sig["episode"])
            except Exception as exc:
                logger.debug("preview_batch extract_episode_signature err=%s", exc)
            if latest_video_inner.get("episode") is None:
                try:
                    from app.extensions.runtime.guessit_fallback import guessit_episode_numbers

                    s, e2 = guessit_episode_numbers(str(latest_video_inner.get("name") or ""), trace_tag="preview_batch")
                    if s is not None and e2 is not None:
                        latest_video_inner["season"] = int(s)
                        latest_video_inner["episode"] = int(e2)
                except Exception as exc:
                    logger.debug("preview_batch guessit err=%s", exc)
        ok_inner = True
        used_name_inner = acc_name or None
        break
    if not ok_inner:
        is_transient, sc, ra = _classify_transient_preview_error(last_error_inner)
        if is_transient:
            raise _SharePreviewTransientError(
                last_error_inner or "分享预览上游临时失败",
                status_code=sc,
                retry_after_seconds=ra,
            )
    return (
        ok_inner,
        last_error_inner,
        used_name_inner,
        resolved_pdir_fid_inner,
        latest_video_inner,
        video_stats_inner,
    )


def _persist_preview_outcome(out: SharePreviewBatchItemOut, url: str) -> tuple[bool, bool]:
    local_cache_changed = False
    local_invalid_changed = False
    persist_invalid = (not out.ok) and _should_persist_invalid_share_link(out.message)
    if out.ok or persist_invalid:
        _share_preview_batch_cache_set(shareurl=url, item=out)
        ttl_s = int(getattr(settings, "tasks_share_preview_batch_db_cache_ttl_seconds", 6 * 60 * 60) or 6 * 60 * 60)
        try:
            if _short_preview_tx(
                lambda s: upsert_preview_batch_cache(
                    s,
                    shareurl=out.shareurl,
                    drive_type=out.drive_type,
                    ok=out.ok,
                    message=out.message,
                    ttl_seconds=ttl_s,
                )
            ):
                local_cache_changed = True
        except Exception as cache_exc:
            logger.debug("persist share preview batch cache failed: %s", cache_exc)
    if persist_invalid:
        try:
            if _short_preview_tx(
                lambda s: upsert_invalid_share_link(
                    s, shareurl=out.shareurl, drive_type=out.drive_type, message=out.message
                )
            ):
                local_invalid_changed = True
        except Exception as inv_exc:
            logger.debug("persist invalid share link failed: %s", inv_exc)
    return local_cache_changed, local_invalid_changed


def _preview_one_url_task(
    *,
    drive_type: str,
    url: str,
    candidate_names: list[str],
    drive_sem: threading.BoundedSemaphore,
    get_ready_adapter: Callable[[str], Any],
    get_adapter_call_lock: Callable[[str], threading.Lock],
    emit_progress: Callable[[str], None],
) -> tuple[SharePreviewBatchItemOut, bool, bool]:
    try:
        ok = False
        last_error: str | None = None
        used_name: str | None = None
        resolved_pdir_fid: str | None = None
        latest_video: dict | None = None
        video_stats: dict[str, Any] = {}

        drive_sem.acquire()
        try:
            (
                ok,
                last_error,
                used_name,
                resolved_pdir_fid,
                latest_video,
                video_stats,
            ) = outbound_probe_coordinator.execute(
                domain="share_preview",
                source_key=f"share:{drive_type}",
                request_key=f"preview:{drive_type}:{url}",
                single_flight=True,
                fn=lambda: _run_upstream_share_preview(
                    url=url,
                    candidate_names=candidate_names,
                    get_ready_adapter=get_ready_adapter,
                    get_adapter_call_lock=get_adapter_call_lock,
                ),
            )
        except CircuitOpenError as ce:
            rem_s = max(1, int(math.ceil(ce.remaining_seconds)))
            ok = False
            last_error = f"分享预览冷却中（剩余 {rem_s}s）"
        except _SharePreviewTransientError as te:
            ok = False
            last_error = str(te)
        finally:
            drive_sem.release()

        out = SharePreviewBatchItemOut(
            shareurl=url,
            drive_type=drive_type,
            ok=ok,
            message=None if ok else (last_error or "没有可用账号"),
            suggested_account_name=used_name,
            pdir_fid=resolved_pdir_fid if ok else None,
            resolved_pdir_fid=resolved_pdir_fid if ok else None,
            latest_video=latest_video if ok else None,
            video_count=int(video_stats.get("video_count") or 0) if ok else None,
            total_bytes=int(video_stats.get("total_bytes") or 0) if ok else None,
            max_file_size=int(video_stats.get("max_file_size") or 0) if ok else None,
            sample_names=list(video_stats.get("sample_names") or []) if ok else [],
            share_title=(str(video_stats.get("share_title") or "").strip() or None) if ok else None,
            root_dir_names=list(video_stats.get("root_dir_names") or []) if ok else [],
        )
        local_cache_changed, local_invalid_changed = _persist_preview_outcome(out, url)
        return out, local_cache_changed, local_invalid_changed
    except Exception as e:
        out = SharePreviewBatchItemOut(shareurl=url, drive_type=drive_type, ok=False, message=_safe_preview_error(e))
        local_cache_changed, local_invalid_changed = _persist_preview_outcome(out, url)
        return out, local_cache_changed, local_invalid_changed
    finally:
        emit_progress(url)


def _run_drive_preview_batch(
    drive_type: str,
    urls: list[str],
    candidate_names: list[str],
    *,
    max_workers: int,
    item_timeout_s: float,
    overall_deadline: float | None,
    total_budget_s: float | None,
    get_ready_adapter: Callable[[str], Any],
    get_adapter_call_lock: Callable[[str], threading.Lock],
    emit_progress: Callable[[str], None],
) -> tuple[list[SharePreviewBatchItemOut], bool, bool]:
    if not candidate_names:
        out_empty = [
            SharePreviewBatchItemOut(shareurl=url, drive_type=drive_type, ok=False, message="没有可用的驱动账号")
            for url in urls
        ]
        for url in urls:
            emit_progress(url)
        return out_empty, False, False

    if overall_deadline is not None and time.monotonic() >= overall_deadline:
        out_budget = [
            SharePreviewBatchItemOut(
                shareurl=url,
                drive_type=drive_type,
                ok=False,
                message=f"搜索总预算超限（>{float(total_budget_s or 45):g}s）",
            )
            for url in urls
        ]
        for url in urls:
            emit_progress(url)
        return out_budget, False, False

    workers = _resolve_preview_workers(drive_type, max_workers, len(urls))
    drive_sem = threading.BoundedSemaphore(workers)
    pace_min, pace_max = _DRIVE_PREVIEW_PACING.get(str(drive_type or "").strip().lower(), _DEFAULT_PREVIEW_PACING)
    apply_pacing = (os.getenv("XXM_TESTING") != "1") and len(urls) > 1
    ordered_results: dict[int, SharePreviewBatchItemOut] = {}
    fut_meta: dict[Any, tuple[int, str, float]] = {}
    local_cache_changed = False
    local_invalid_changed = False

    for idx, url in enumerate(urls):
        if apply_pacing and idx > 0:
            now_mono = time.monotonic()
            if overall_deadline is not None and now_mono >= overall_deadline:
                ordered_results[idx] = SharePreviewBatchItemOut(
                    shareurl=url,
                    drive_type=drive_type,
                    ok=False,
                    message=f"搜索总预算超限（>{float(total_budget_s or 45):g}s）",
                )
                emit_progress(url)
                continue
            delay = random.uniform(pace_min, pace_max)
            if overall_deadline is not None:
                delay = min(delay, max(0.0, overall_deadline - now_mono))
            if delay > 0:
                time.sleep(delay)
        submit_now = time.monotonic()
        fut = outbound_probe_coordinator.submit(
            _preview_one_url_task,
            drive_type=drive_type,
            url=url,
            candidate_names=candidate_names,
            drive_sem=drive_sem,
            get_ready_adapter=get_ready_adapter,
            get_adapter_call_lock=get_adapter_call_lock,
            emit_progress=emit_progress,
        )
        fut_meta[fut] = (idx, url, submit_now)

    pending = set(fut_meta.keys())
    while pending:
        now_mono = time.monotonic()
        if overall_deadline is not None and now_mono >= overall_deadline:
            for fut in list(pending):
                idx, url, _started = fut_meta[fut]
                fut.cancel()
                if idx not in ordered_results:
                    ordered_results[idx] = SharePreviewBatchItemOut(
                        shareurl=url,
                        drive_type=drive_type,
                        ok=False,
                        message=f"搜索总预算超限（>{float(total_budget_s or 45):g}s）",
                    )
                    emit_progress(url)
            pending.clear()
            break
        step_wait = 0.2
        if overall_deadline is not None:
            step_wait = min(step_wait, max(0.01, overall_deadline - now_mono))
        done_set, pending = futures_wait(pending, timeout=step_wait, return_when=FIRST_COMPLETED)
        for fut in done_set:
            idx, url, _started = fut_meta[fut]
            try:
                out, c_chg, i_chg = fut.result()
            except Exception as exc:
                out = SharePreviewBatchItemOut(shareurl=url, drive_type=drive_type, ok=False, message=_safe_preview_error(exc))
                c_chg, i_chg = False, False
            ordered_results[idx] = out
            if c_chg:
                local_cache_changed = True
            if i_chg:
                local_invalid_changed = True
        now_after = time.monotonic()
        expired = [fut for fut in pending if (now_after - fut_meta[fut][2]) >= item_timeout_s]
        for fut in expired:
            pending.discard(fut)
            idx, url, _started = fut_meta[fut]
            fut.cancel()
            if idx not in ordered_results:
                ordered_results[idx] = SharePreviewBatchItemOut(
                    shareurl=url,
                    drive_type=drive_type,
                    ok=False,
                    message=f"候选预览超时（>{item_timeout_s:g}s）",
                )
                emit_progress(url)

    out_list = [ordered_results[idx] for idx in range(len(urls)) if idx in ordered_results]
    return out_list, local_cache_changed, local_invalid_changed


def preview_share_batch(
    db: Session,
    payload: SharePreviewBatchIn,
    *,
    on_progress: Callable[[int, int, str], None] | None = None,
    max_workers: int = 2,
    per_item_timeout_s: float = 5.0,
    total_budget_s: float | None = 45.0,
) -> tuple[SharePreviewBatchOut, bool]:
    shareurls = [str(x or "").strip() for x in (payload.shareurls or [])]
    shareurls = [x for x in shareurls if x]
    shareurls = list(dict.fromkeys(shareurls))
    if not shareurls:
        return SharePreviewBatchOut(items=[]), False

    cache_changed = False
    try:
        purged = _short_preview_tx(
            lambda s: purge_old_preview_batch_cache(
                s,
                retention_seconds=int(
                    getattr(settings, "tasks_share_preview_batch_db_cache_retention_seconds", 7 * 24 * 60 * 60)
                    or 7 * 24 * 60 * 60
                ),
            )
        )
        if purged > 0:
            cache_changed = True
    except Exception:
        purged = 0

    total_all = max(1, len(shareurls))
    state_lock = threading.Lock()
    done_count = 0

    def _emit_progress(url: str) -> None:
        nonlocal done_count
        with state_lock:
            done_count += 1
            cur = done_count
        if callable(on_progress):
            try:
                on_progress(cur, total_all, url)
            except Exception as exc:
                logger.debug("preview_share_batch on_progress err=%s", exc)

    items, per_drive, db_hit_urls, hit_changed_compat = _collect_cached_preview_items(shareurls, _emit_progress)
    if hit_changed_compat:
        cache_changed = True

    invalid_changed = False
    if per_drive:
        manager = DatabaseAccountManager(db, no_login=True)
        adapter_cache: dict[str, object] = {}
        adapter_cache_lock = threading.Lock()
        adapter_call_locks: dict[str, threading.Lock] = {}

        def _get_adapter_call_lock(account_name: str) -> threading.Lock:
            with adapter_cache_lock:
                lk = adapter_call_locks.get(account_name)
                if lk is None:
                    lk = threading.Lock()
                    adapter_call_locks[account_name] = lk
                return lk

        def _get_ready_adapter(account_name: str):
            name = str(account_name or "").strip()
            if not name:
                return None
            with adapter_cache_lock:
                cached = adapter_cache.get(name)
                if cached is not None:
                    return cached
                adapter = manager.manager.get_adapter(name)
            if adapter is None:
                return None
            if (not bool(getattr(adapter, "is_active", False))) and (not bool(getattr(adapter, "no_login", False))):
                try:
                    ok = adapter.init()
                except Exception:
                    ok = None
                if not ok:
                    return None
            with adapter_cache_lock:
                adapter_cache[name] = adapter
            return adapter

        candidates_by_drive, drive_errors = _load_candidate_accounts_by_drive(
            db,
            list(per_drive.keys()),
            specified_account=payload.account_name,
        )
        for dt_err, err_msg in drive_errors.items():
            for u_err in per_drive.pop(dt_err, []):
                items.append(SharePreviewBatchItemOut(shareurl=u_err, drive_type=dt_err, ok=False, message=err_msg))
                _emit_progress(u_err)
        # 在主线程预热每个网盘的首个可用适配器，避免并发线程同时 init 竞争
        for cnames in candidates_by_drive.values():
            for acc_name in cnames[:1]:
                _get_ready_adapter(acc_name)

        overall_deadline: float | None = (
            time.monotonic() + float(total_budget_s)
            if total_budget_s is not None and float(total_budget_s) > 0
            else None
        )
        item_timeout_s = float(per_item_timeout_s) if per_item_timeout_s and float(per_item_timeout_s) > 0 else 5.0

        if len(per_drive) == 1:
            dt, urls = next(iter(per_drive.items()))
            drv_items, c_chg, i_chg = _run_drive_preview_batch(
                dt,
                urls,
                candidates_by_drive.get(dt, []),
                max_workers=max_workers,
                item_timeout_s=item_timeout_s,
                overall_deadline=overall_deadline,
                total_budget_s=total_budget_s,
                get_ready_adapter=_get_ready_adapter,
                get_adapter_call_lock=_get_adapter_call_lock,
                emit_progress=_emit_progress,
            )
            items.extend(drv_items)
            if c_chg:
                cache_changed = True
            if i_chg:
                invalid_changed = True
        else:
            pool_workers = min(len(per_drive), 4)
            with ThreadPoolExecutor(max_workers=pool_workers, thread_name_prefix="share_prev_drv") as pool:
                futs = {
                    pool.submit(
                        _run_drive_preview_batch,
                        dt,
                        urls,
                        candidates_by_drive.get(dt, []),
                        max_workers=max_workers,
                        item_timeout_s=item_timeout_s,
                        overall_deadline=overall_deadline,
                        total_budget_s=total_budget_s,
                        get_ready_adapter=_get_ready_adapter,
                        get_adapter_call_lock=_get_adapter_call_lock,
                        emit_progress=_emit_progress,
                    ): dt
                    for dt, urls in per_drive.items()
                }
                for fut, _dt in futs.items():
                    drv_items, c_chg, i_chg = fut.result()
                    items.extend(drv_items)
                    if c_chg:
                        cache_changed = True
                    if i_chg:
                        invalid_changed = True

    if _flush_preview_hit_counts(db_hit_urls):
        cache_changed = True

    order_index = {url: i for i, url in enumerate(shareurls)}
    items.sort(key=lambda x: order_index.get(str(getattr(x, "shareurl", "") or ""), len(shareurls)))
    return SharePreviewBatchOut(items=items), bool(invalid_changed or cache_changed)
