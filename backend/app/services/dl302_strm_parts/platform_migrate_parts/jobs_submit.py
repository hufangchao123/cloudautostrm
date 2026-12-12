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

from app.services.dl302_strm_parts.platform_migrate_parts.matching import (_MAX_RETAINED_JOBS, _MIGRATE_CANCEL_EVENTS, _MIGRATE_JOBS, _MIGRATE_JOBS_LOCK, _PREVIEW_CANCEL_EVENTS, _PREVIEW_JOBS, _PREVIEW_JOBS_LOCK, _PreviewCancelledError, _check_dir_writable, _facade, _now_utc_z, _validate_allowed_dir)
from app.services.dl302_strm_parts.platform_migrate_parts.metadata_plan import (list_platform_migrate_backups)
from app.services.dl302_strm_parts.platform_migrate_parts.preview_ops import (_public_preview_job, _update_preview_job, preview_platform_strm_migration)

def _run_platform_preview_job(
    job_id: str,
    params: dict[str, Any],
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    def _on_progress(update: dict[str, Any]) -> None:
        if cancel_ev.is_set() or ctx.cancelled:
            raise _PreviewCancelledError()
        _update_preview_job(job_id, status="running", **update)
        ctx.update(
            stage=str(update.get("stage") or "running"),
            message=str(update.get("message") or ""),
        )

    try:
        if cancel_ev.is_set() or ctx.cancelled:
            raise _PreviewCancelledError()
        _update_preview_job(job_id, status="running", stage="scanning_target", stage_index=1, percent=4)
        res = preview_platform_strm_migration(
            None,
            mode=str(params["mode"]),
            source_dir=params.get("source_dir") or None,
            target_dir=params.get("target_dir") or None,
            account_ids=params.get("account_ids") or None,
            strip_prefix=params.get("strip_prefix") or None,
            prepend_prefix=params.get("prepend_prefix") or None,
            only_matched_strm_dirs=bool(params.get("only_matched_strm_dirs", True)),
            overwrite_existing=bool(params.get("overwrite_existing", False)),
            transfer_mode=str(params.get("transfer_mode") or "auto"),
            auto_queue_missing_nfo=bool(params.get("auto_queue_missing_nfo", True)),
            prune_orphan_strm=bool(params.get("prune_orphan_strm", False)),
            preloaded_prefix_url=params.get("prefix_url") or None,
            progress_cb=_on_progress,
            cancel_ev=cancel_ev,
        )
        if cancel_ev.is_set() or ctx.cancelled:
            raise _PreviewCancelledError()
        _update_preview_job(
            job_id,
            status="completed",
            stage="completed",
            stage_index=3,
            percent=100,
            finished=True,
            cancelled=False,
            result=res,
            message=str(res.get("message") or "预演分析完成"),
        )
        return {"ok": True, "job_id": job_id}
    except _PreviewCancelledError:
        _update_preview_job(
            job_id,
            status="cancelled",
            stage="cancelled",
            finished=True,
            cancelled=True,
            cancel_requested=True,
            message="已取消预演分析",
        )
        return {"ok": True, "job_id": job_id, "cancelled": True}
    except Exception as exc:
        logger.warning("跨平台迁移异步预演失败 job_id=%s err=%s", job_id, exc)
        _update_preview_job(
            job_id,
            status="failed",
            stage="failed",
            finished=True,
            error=str(exc)[:400],
            message=f"预演分析失败：{exc}",
        )
        return {"ok": False, "job_id": job_id, "error": str(exc)[:400]}
    finally:
        with _PREVIEW_JOBS_LOCK:
            _PREVIEW_CANCEL_EVENTS.pop(job_id, None)

def get_platform_strm_preview_job(job_id: str) -> dict[str, Any]:
    with _PREVIEW_JOBS_LOCK:
        job = _PREVIEW_JOBS.get(job_id)
        if not job:
            raise not_found("STRM_MIGRATE_PREVIEW_JOB_NOT_FOUND", "未找到指定的跨平台迁移预演任务")
        snap = _public_preview_job(job)
    return {"ok": True, "job": snap}

def get_active_platform_strm_preview_job(mode: str | None = None) -> dict[str, Any]:
    """查询当前运行中或最近一次预演任务（支持页面中途刷新自动接续进度条，以及完成后刷新恢复预演结果）。"""
    clean_mode = str(mode or "").strip() or None
    with _PREVIEW_JOBS_LOCK:
        running = None
        latest = None
        latest_ts = -1.0
        latest_by_mode: dict[str, dict[str, Any] | None] = {
            "rewrite_strm": None,
            "import_metadata": None,
        }
        latest_mode_ts: dict[str, float] = {"rewrite_strm": -1.0, "import_metadata": -1.0}

        for item in _PREVIEW_JOBS.values():
            item_mode = str(item.get("mode") or "")
            ts = float(item.get("_started_mono") or 0.0)
            if item_mode in latest_by_mode and item.get("status") == "completed" and item.get("result"):
                if ts >= latest_mode_ts[item_mode]:
                    latest_mode_ts[item_mode] = ts
                    latest_by_mode[item_mode] = _public_preview_job(item)

            if clean_mode and item_mode != clean_mode:
                continue
            if not item.get("finished"):
                running = _public_preview_job(item)
            elif ts >= latest_ts:
                latest_ts = ts
                latest = _public_preview_job(item)

    return {
        "ok": True,
        "job": running or latest,
        "latest_by_mode": latest_by_mode,
    }

def cancel_platform_strm_preview_job(job_id: str) -> dict[str, Any]:
    with _PREVIEW_JOBS_LOCK:
        job = _PREVIEW_JOBS.get(job_id)
        if not job:
            raise not_found("STRM_MIGRATE_PREVIEW_JOB_NOT_FOUND", "未找到指定的跨平台迁移预演任务")
        if job.get("finished"):
            return {"ok": True, "job": _public_preview_job(job), "message": "预演任务已结束"}
        ev = _PREVIEW_CANCEL_EVENTS.get(job_id)
        if ev is not None:
            ev.set()
        job["cancel_requested"] = True
        job["message"] = "正在取消预演分析..."
        job["updated_at"] = _now_utc_z()
        snap = _public_preview_job(job)
    background_job_manager.cancel(
        "strm_platform_preview",
        job_id,
        message="用户主动取消预演分析",
    )
    return {"ok": True, "job": snap, "message": "已请求取消预演分析"}

def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    started = float(job.get("_started_mono") or 0.0)
    finished = float(job.get("_finished_mono") or 0.0)
    if started > 0:
        elapsed = max(0.0, (finished if finished > 0 else time.monotonic()) - started)
        out["elapsed_sec"] = round(elapsed, 1)
        done = int(job.get("done") or 0)
        total = int(job.get("total") or 0)
        if elapsed >= 0.5 and done > 0:
            rate = done / elapsed
            out["rate_per_sec"] = round(rate, 1)
            if total > done and not job.get("finished"):
                out["eta_seconds"] = max(1, int((total - done) / max(rate, 0.1)))
            else:
                out["eta_seconds"] = 0
        else:
            out["rate_per_sec"] = 0.0
            out["eta_seconds"] = None
    return out

def _update_job(job_id: str, **updates: Any) -> None:
    with _MIGRATE_JOBS_LOCK:
        job = _MIGRATE_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = _now_utc_z()
        if updates.get("finished") and not job.get("_finished_mono"):
            job["_finished_mono"] = time.monotonic()

def _prune_old_jobs_locked() -> None:
    if len(_MIGRATE_JOBS) <= _MAX_RETAINED_JOBS:
        return
    finished = [
        (jid, float(item.get("_started_mono") or 0.0))
        for jid, item in _MIGRATE_JOBS.items()
        if item.get("finished")
    ]
    finished.sort(key=lambda pair: pair[1])
    for jid, _ in finished[: max(0, len(_MIGRATE_JOBS) - _MAX_RETAINED_JOBS)]:
        _MIGRATE_JOBS.pop(jid, None)
        _MIGRATE_CANCEL_EVENTS.pop(jid, None)

def get_active_platform_migrate_job() -> dict[str, Any]:
    with _MIGRATE_JOBS_LOCK:
        running = None
        latest = None
        latest_ts = -1.0
        for item in _MIGRATE_JOBS.values():
            if not item.get("finished"):
                running = _public_job(item)
                break
            ts = float(item.get("_started_mono") or 0.0)
            if ts >= latest_ts:
                latest_ts = ts
                latest = _public_job(item)
    return {
        "ok": True,
        "job": running or latest,
        "backups": list_platform_migrate_backups(),
    }

def pause_platform_migrate_job(job_id: str) -> dict[str, Any]:
    with _MIGRATE_JOBS_LOCK:
        job = _MIGRATE_JOBS.get(job_id)
        if not job:
            raise not_found("STRM_MIGRATE_JOB_NOT_FOUND", "未找到指定的跨平台迁移任务")
        if job.get("finished"):
            return {"ok": True, "job": _public_job(job), "message": "迁移任务已结束"}
        ev = _MIGRATE_CANCEL_EVENTS.get(job_id)
        if ev is not None:
            ev.set()
        job["cancel_requested"] = True
        job["message"] = "正在安全暂停（已完成文件安全保留）..."
        job["updated_at"] = _now_utc_z()
        snap = _public_job(job)
    background_job_manager.cancel(
        "strm_platform_migrate",
        job_id,
        message="已请求安全暂停，当前文件完成后立即停止",
    )
    return {"ok": True, "job": snap, "message": "已请求安全暂停，当前文件完成后立即停止"}

def submit_platform_strm_migrate_job(
    db: Session,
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
    backup: bool = True,
    auto_queue_missing_nfo: bool = True,
    prune_orphan_strm: bool = False,
) -> dict[str, Any]:
    """提交后台异步跨平台迁移作业（单飞防并发写盘冲突）。"""
    strm = _facade()
    cfg = strm.load_effective_strm_config(db)
    eff_strm_root = str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm"

    if mode == "rewrite_strm":
        target_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if not _check_dir_writable(target_path):
            raise bad_request(
                "STRM_MIGRATE_DIR_READONLY",
                f"目录 {target_path.as_posix()} 为只读挂载，无法原地改写 .strm（建议改用模式 2 只读导入 NFO/海报）",
            )
        prefix_url = strm.ensure_strm_prefix_url(db, request, persist_if_empty=False) or str(cfg.get("strm_prefix_url") or "").strip()
        if not prefix_url:
            raise bad_request("STRM_PREFIX_INVALID", "请先在「STRM 开关与配置」中设置有效的 STRM 前缀 URL")
        src_str = ""
        dst_str = target_path.as_posix()
    elif mode == "import_metadata":
        src_path = _validate_allowed_dir(source_dir, field_name="旧平台源目录", must_exist=True)
        dst_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if src_path == dst_path or is_path_within(src_path, dst_path) or is_path_within(dst_path, src_path):
            raise bad_request("STRM_MIGRATE_DIR_OVERLAP", "旧平台源目录与目标 STRM 目录不能相同或相互嵌套")
        if not _check_dir_writable(dst_path):
            raise bad_request("STRM_MIGRATE_DIR_READONLY", f"目标 STRM 目录 {dst_path.as_posix()} 不可写")
        prefix_url = ""
        src_str = src_path.as_posix()
        dst_str = dst_path.as_posix()
    else:
        raise bad_request("STRM_MIGRATE_DIR_INVALID", f"不支持的迁移模式：{mode}")

    with _MIGRATE_JOBS_LOCK:
        for existing in _MIGRATE_JOBS.values():
            if not existing.get("finished"):
                return {
                    "ok": True,
                    "reused": True,
                    "job_id": existing["job_id"],
                    "job": _public_job(existing),
                    "message": "已有迁移任务正在后台执行，已自动接续进度",
                }
        job_id = uuid.uuid4().hex
        cancel_ev = threading.Event()
        now_iso = _now_utc_z()
        job_state: dict[str, Any] = {
            "job_id": job_id,
            "mode": mode,
            "source_dir": src_str,
            "target_dir": dst_str,
            "status": "queued",
            "stage": "queued",
            "finished": False,
            "paused": False,
            "cancel_requested": False,
            "done": 0,
            "total": 0,
            "percent": 0,
            "rewritten": 0,
            "already_migrated": 0,
            "copied": 0,
            "hardlinked": 0,
            "skipped": 0,
            "skipped_existing": 0,
            "skipped_unmatched_dir": 0,
            "show_parent_matched_count": 0,
            "companion_subdir_matched_count": 0,
            "unmatched_top_prefixes": [],
            "ambiguous": 0,
            "unmatched": 0,
            "failed": 0,
            "bytes_transferred": 0,
            "pruned_orphans": 0,
            "pruned_sidecars": 0,
            "pruned_dirs": 0,
            "missing_nfo_dirs": 0,
            "tmdb_backfill_queued": False,
            "tmdb_backfill_job_id": None,
            "tmdb_backfill_message": "",
            "backup_filename": None,
            "message": "迁移任务已提交，准备开始...",
            "error": None,
            "created_at": now_iso,
            "updated_at": now_iso,
            "_started_mono": time.monotonic(),
            "_finished_mono": 0.0,
        }
        _MIGRATE_JOBS[job_id] = job_state
        _MIGRATE_CANCEL_EVENTS[job_id] = cancel_ev
        _prune_old_jobs_locked()
        snap = _public_job(job_state)

    params = {
        "mode": mode,
        "source_dir": src_str,
        "target_dir": dst_str,
        "prefix_url": prefix_url,
        "account_ids": list(account_ids or []),
        "strip_prefix": strip_prefix,
        "prepend_prefix": prepend_prefix,
        "only_matched_strm_dirs": bool(only_matched_strm_dirs),
        "overwrite_existing": bool(overwrite_existing),
        "transfer_mode": str(transfer_mode or "auto"),
        "backup": bool(backup),
        "auto_queue_missing_nfo": bool(auto_queue_missing_nfo),
        "prune_orphan_strm": bool(prune_orphan_strm),
    }

    def _on_queued_cancel() -> None:
        cancel_ev.set()
        with _MIGRATE_JOBS_LOCK:
            cur = _MIGRATE_JOBS.get(job_id)
            if cur is not None and not cur.get("finished"):
                cur["status"] = "paused"
                cur["stage"] = "paused"
                cur["paused"] = True
                cur["cancel_requested"] = True
                cur["finished"] = True
                cur["message"] = "迁移任务在排队阶段已安全暂停"
                cur["updated_at"] = _now_utc_z()
                cur["_finished_mono"] = time.monotonic()
            _MIGRATE_CANCEL_EVENTS.pop(job_id, None)

    try:
        background_job_manager.submit(
            "strm_platform_migrate",
            lambda ctx: _run_platform_migrate_job(job_id, params, cancel_ev, ctx),
            name="跨平台 STRM 原地改写" if mode == "rewrite_strm" else "旧平台本地元数据导入",
            max_concurrency=1,
            stoppable=True,
            job_id=job_id,
            cancel_event=cancel_ev,
            on_cancel=_on_queued_cancel,
        )
    except Exception as exc:
        with _MIGRATE_JOBS_LOCK:
            cur = _MIGRATE_JOBS.get(job_id)
            if cur is not None:
                cur["status"] = "failed"
                cur["stage"] = "failed"
                cur["finished"] = True
                cur["error"] = str(exc)[:400]
                cur["message"] = f"迁移任务提交失败：{exc}"
                cur["updated_at"] = _now_utc_z()
                cur["_finished_mono"] = time.monotonic()
            _MIGRATE_CANCEL_EVENTS.pop(job_id, None)
        raise
    return {"ok": True, "reused": False, "job_id": job_id, "job": snap, "message": "迁移任务已启动"}

def _run_platform_migrate_job(
    job_id: str,
    params: dict[str, Any],
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    mode = str(params["mode"])
    try:
        if mode == "rewrite_strm":
            return _execute_rewrite_strm_job(job_id, params, cancel_ev, ctx)
        return _execute_import_metadata_job(job_id, params, cancel_ev, ctx)
    except Exception as exc:
        logger.exception("跨平台 STRM/元数据迁移任务异常 job_id=%s mode=%s", job_id, mode)
        _update_job(
            job_id,
            status="failed",
            stage="failed",
            finished=True,
            error=str(exc)[:400],
            message=f"迁移失败：{exc}",
        )
        _write_migrate_oplog(mode=mode, status="failed", target=params.get("target_dir") or "", summary=f"迁移失败：{exc}", detail={"job_id": job_id})
        raise

def _write_migrate_oplog(*, mode: str, status: str, target: str, summary: str, detail: dict[str, Any]) -> None:
    try:
        from app.services import operation_logs

        with SessionLocal() as ldb:
            operation_logs.write_operation_log(
                ldb,
                module="strm_rewrite",
                action=f"platform_{mode}",
                status=status,
                trigger="manual",
                target_type="strm",
                target_name=target,
                summary=summary[:240],
                detail=detail,
            )
            ldb.commit()
    except Exception as exc:
        logger.warning("写入跨平台迁移运行日志失败: %s", exc)

from app.services.dl302_strm_parts.platform_migrate_parts.jobs_exec import (_execute_import_metadata_job, _execute_rewrite_strm_job)  # noqa: E402
