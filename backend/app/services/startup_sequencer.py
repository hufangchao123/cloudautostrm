"""v2.60.0 (P2-0) / v3.3.1: 轻量三波次开机错峰编排器（基于 BackgroundJobManager + stop_event 0ms 优雅取消 + 空操作免干等）。

分层原则：
- Wave 0（T=0s，`main.py` lifespan `yield` 前）：仅 Alembic 迁移、权限/遗留脱敏、脏锁/中断态清理与纯只读反代加载；
- Wave 1（T+3~8s）：轻量交互守护（TG Bot / TG 个人号 / 本地监控）与 APScheduler（IntervalTrigger 延迟 20s 首发）；
- Wave 2（T+20~45s）：重度写库/长扫描恢复（进入休眠前先做 <1ms 只读 `should_run` 预判，无需执行则立标 `skipped_noop` 免干等）。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Callable

from app.services.background_jobs import BackgroundJobManager, JobContext, background_job_manager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StartupStep:
    name: str
    wave: int
    delay_seconds: float
    fn: Callable[[], Any]
    should_run: Callable[[], bool] | None = None


class StartupSequencer:
    """三波次开机错峰编排器：单作业串行按时间轴推进，停机时 `stop_event.wait` 0ms 响应取消。"""

    def __init__(self, *, job_manager: BackgroundJobManager | None = None) -> None:
        self._job_manager = job_manager
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._done_event = threading.Event()
        self._done_event.set()
        self._running = False
        self._job_id: str | None = None
        self._completed: list[str] = []
        self._skipped_noop: list[str] = []
        self._failed: dict[str, str] = {}
        self._pending: list[str] = []

    def _manager(self) -> BackgroundJobManager:
        return self._job_manager if self._job_manager is not None else background_job_manager

    def start(self, steps: list[StartupStep]) -> dict[str, Any]:
        ordered = sorted(
            [s for s in steps if callable(s.fn)],
            key=lambda s: (int(s.wave), max(0.0, float(s.delay_seconds))),
        )
        with self._lock:
            if self._running:
                return self._status_locked()
            self._stop_event.clear()
            self._done_event.clear()
            self._running = True
            self._completed = []
            self._skipped_noop = []
            self._failed = {}
            self._pending = [s.name for s in ordered]
            self._job_id = None

        if not ordered:
            with self._lock:
                self._running = False
                self._done_event.set()
            return self.status()

        def _on_cancel() -> None:
            self._stop_event.set()
            with self._lock:
                self._running = False
                self._done_event.set()

        def _run_waves(ctx: JobContext) -> dict[str, Any]:
            started_mono = time.monotonic()
            try:
                for idx, step in enumerate(ordered):
                    if self._stop_event.is_set() or ctx.cancelled:
                        break
                    if callable(step.should_run):
                        need_run = True
                        try:
                            need_run = bool(step.should_run())
                        except Exception as pre_exc:
                            logger.debug("startup_sequencer should_run fallback True step=%s err=%s", step.name, pre_exc)
                            need_run = True
                        if not need_run:
                            with self._lock:
                                self._skipped_noop.append(step.name)
                                if step.name in self._pending:
                                    self._pending.remove(step.name)
                            logger.info("startup_sequencer skipped_noop wave=%s step=%s", step.wave, step.name)
                            continue
                    wait_s = max(0.0, float(step.delay_seconds) - (time.monotonic() - started_mono))
                    if wait_s > 0.0:
                        ctx.update(
                            stage=f"wave_{step.wave}_wait",
                            done=idx,
                            total=len(ordered),
                            message=f"Wave {step.wave}: 错峰等待中（剩余 {max(1, int(round(wait_s)))}s）",
                        )
                        if self._stop_event.wait(wait_s):
                            break
                    if self._stop_event.is_set() or ctx.cancelled:
                        break
                    ctx.update(
                        stage=f"wave_{step.wave}",
                        done=idx,
                        total=len(ordered),
                        message=f"Wave {step.wave}: 启动 {step.name}",
                    )
                    try:
                        step.fn()
                        with self._lock:
                            self._completed.append(step.name)
                            if step.name in self._pending:
                                self._pending.remove(step.name)
                        logger.info(
                            "startup_sequencer completed wave=%s step=%s (+%.1fs)",
                            step.wave,
                            step.name,
                            time.monotonic() - started_mono,
                        )
                    except Exception as exc:
                        err_msg = str(exc)[:240] or type(exc).__name__
                        with self._lock:
                            self._failed[step.name] = err_msg
                            if step.name in self._pending:
                                self._pending.remove(step.name)
                        logger.warning(
                            "startup_sequencer step failed wave=%s step=%s err=%s",
                            step.wave,
                            step.name,
                            exc,
                            exc_info=True,
                        )
                return self.status()
            finally:
                with self._lock:
                    self._running = False
                    self._done_event.set()

        mgr = self._manager()
        try:
            snap = mgr.submit(
                "startup_sequencer",
                _run_waves,
                name="三波次开机错峰编排",
                dedup_key="app_startup_waves",
                max_concurrency=1,
                persist_oplog=False,
                cancel_event=self._stop_event,
                on_cancel=_on_cancel,
            )
            with self._lock:
                self._job_id = str(snap.get("job_id") or "") or None
        except RuntimeError as exc:
            logger.debug("startup_sequencer submit skipped (manager shutting down): %s", exc)
            with self._lock:
                self._running = False
                self._done_event.set()
        return self.status()

    def stop(self, *, wait_seconds: float = 1.0) -> None:
        self._stop_event.set()
        with self._lock:
            job_id = self._job_id
        if job_id:
            try:
                self._manager().cancel("startup_sequencer", job_id, message="服务停机，取消剩余开机波次")
            except Exception as exc:
                logger.debug("startup_sequencer cancel ignored: %s", exc)
        self._done_event.wait(timeout=max(0.0, float(wait_seconds)))
        with self._lock:
            self._running = False

    def _status_locked(self) -> dict[str, Any]:
        return {
            "running": bool(self._running),
            "stop_requested": bool(self._stop_event.is_set()),
            "job_id": self._job_id,
            "completed": list(self._completed),
            "skipped_noop": list(self._skipped_noop),
            "failed": dict(self._failed),
            "pending": list(self._pending),
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()


startup_sequencer = StartupSequencer()


def should_run_wave2_life_115() -> bool:
    """<1ms 只读预判：是否存在启用中的 115 账号。"""
    from sqlalchemy import select
    from app.db.session import SessionLocal
    from app.models.drive_account import DriveAccount

    with SessionLocal() as db:
        row = db.execute(
            select(DriveAccount.id).where(DriveAccount.drive_type == "115", DriveAccount.enabled.is_(True)).limit(1)
        ).first()
        return row is not None


def should_run_wave2_recover_lsdir() -> bool:
    """<1ms 只读预判：是否存在有未完成断点需要续扫的活跃账号。"""
    from app.db.session import SessionLocal
    from app.models.drive_account import DriveAccount
    from app.services.drive_account_lsdir_scan import (
        extract_dl302_cache_base_path,
        extract_dl302_static_cache_base_path,
        extract_dl302_strm_scan_base_path,
        load_lsdir_scan_state,
    )

    with SessionLocal() as db:
        accounts = (
            db.query(DriveAccount)
            .filter(DriveAccount.enabled.is_(True), DriveAccount.runtime_status == "active")
            .all()
        )
    for acc in accounts:
        base_path = (
            extract_dl302_cache_base_path(acc)
            or extract_dl302_strm_scan_base_path(acc)
            or extract_dl302_static_cache_base_path(acc)
        )
        if not base_path:
            continue
        state = load_lsdir_scan_state(int(acc.id), str(acc.drive_type or ""))
        if not state or str(state.get("status") or "") not in ("completed", "done"):
            return True
    return False


def should_run_wave2_strm_manifest_migration() -> bool:
    """<1ms 只读预判：是否存在未迁移完的旧 `.manifest.json`。"""
    from app.db.session import SessionLocal
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts.manifest_store import is_legacy_manifest_pending_migration

    with SessionLocal() as db:
        cfg = strm.load_effective_strm_config(db)
    root_dir = str(cfg.get("strm_root_dir") or "").strip()
    if not root_dir:
        return False
    mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
    return bool(is_legacy_manifest_pending_migration(root_dir, mode))


def should_run_wave2_dl302_db_migration() -> bool:
    """<1ms 只读预判：是否存在未完成迁移的旧 `dl302.db`。"""
    from app.db.session import SessionLocal
    from app.services.cas_db_migration import get_migration_state, resolve_legacy_dl302_db_path

    lp = resolve_legacy_dl302_db_path()
    if not (lp.is_file() and not lp.is_symlink()):
        return False
    with SessionLocal() as db:
        st = get_migration_state(db)
        return str(st.get("state") or "") != "done"


def should_run_wave2_recover_static_scans() -> bool:
    """<1ms 只读预判：是否存在待续扫的静态路径活跃账号。"""
    from app.db.session import SessionLocal
    from app.models.drive_account import DriveAccount
    from app.services.drive_account_lsdir_scan import (
        _build_static_signature,
        extract_dl302_static_cache_base_path,
        should_rescan_static_path,
    )

    with SessionLocal() as db:
        accounts = (
            db.query(DriveAccount)
            .filter(DriveAccount.enabled.is_(True), DriveAccount.runtime_status == "active")
            .all()
        )
    for acc in accounts:
        sp = extract_dl302_static_cache_base_path(acc)
        if sp and should_rescan_static_path(
            int(acc.id),
            str(acc.drive_type or ""),
            static_path=sp,
            signature=_build_static_signature(int(acc.id), str(acc.drive_type or ""), sp),
        ):
            return True
    return False


def run_wave2_strm_manifest_migration_step() -> dict[str, Any]:
    """Wave 2 (GAP-09): 可中断分块迁移旧 `.manifest.json` 至 `strm_manifest_entries`，绝不阻塞 Wave 0。"""
    from app.services.dl302_strm_parts.manifest_store import run_wave2_strm_manifest_migration

    return run_wave2_strm_manifest_migration(cancel_event=startup_sequencer._stop_event)


def run_wave2_dl302_db_migration_step() -> dict[str, Any]:
    """Wave 2 (v3.0.0): 分块回填旧 `dl302.db` 3 表至主库并 0-diff 原子切主归档，绝不阻塞 Wave 0。"""
    from app.services.cas_db_migration import run_wave2_dl302_db_migration

    return run_wave2_dl302_db_migration(cancel_event=startup_sequencer._stop_event)


def reconcile_zombie_cas_tasks_wave0() -> dict[str, Any]:
    """Wave 0 启动自愈：清理 dl302.db 残留的 pending/running 僵尸 CAS 任务（external 不可达时静默跳过）。"""
    from app.services import core_client

    try:
        return core_client.reconcile_zombie_cas_tasks_on_startup()
    except Exception as exc:
        logger.warning("Wave 0 CAS 僵尸任务自愈异常: %s", exc)
        return {"ok": False, "error": str(exc)[:140]}
