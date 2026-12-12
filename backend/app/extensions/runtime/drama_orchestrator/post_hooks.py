"""v2.66.0: 追剧画质门禁、洗版安全删旧、库判重与后置 StorageMutationEvent 钩子。"""

from __future__ import annotations

import logging
import posixpath
from typing import Any

from app.extensions.runtime.drama_orchestrator.common import _get_fid, _get_name, _is_dir, _is_video_name, _normalize_name

logger = logging.getLogger(__name__)


class DramaPostHooksMixin:
    @staticmethod
    def _coerce_quality_file_size(file_size: Any) -> int | None:
        if file_size is None or isinstance(file_size, bool):
            return None
        try:
            return int(file_size)
        except (TypeError, ValueError) as exc:
            logger.debug("coerce_quality_file_size invalid value=%r: %s", file_size, exc)
            return None

    def _is_upgrade_policy_active(self) -> bool:
        return bool(
            self.quality_policy is not None
            and self.quality_policy.enabled
            and self.quality_policy.mode in ("upgrade", "wait_then_upgrade")
        )

    def _lookup_library_existing_metas(self, origin_name: str) -> list[Any]:
        if not self._is_upgrade_policy_active() or not self.library_existing_episodes_detailed:
            return []
        if not _is_video_name(origin_name):
            return []
        from app.services.drama_quality_policy import derive_episode_key

        eff_mt = self.task_data.get("tmdb_media_type") or (
            "movie" if (self.quality_policy and self.quality_policy.profile == "movie") else "tv"
        )
        ep_key = derive_episode_key(
            origin_name,
            media_type=eff_mt,
            taskname=str(self.task_data.get("taskname") or ""),
        )
        return list(self.library_existing_episodes_detailed.get(ep_key) or [])

    def _precheck_quality_gate(
        self,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
        existing_metas: list[Any] | None = None,
        parent_path: str = "",
        context_hint: str = "",
    ) -> Any:
        """只读预判画质硬过滤（枪版/超体积/纯DV）、自动洗版四道护栏及本轮已转存同集跳过，不写 pending_episodes。"""
        if self.quality_policy is None or not self.quality_policy.enabled:
            return None
        if not _is_video_name(origin_name):
            return None
        from app.services.drama_quality_policy import QualityDecision, evaluate_episode_quality_decision

        size_int = self._coerce_quality_file_size(file_size)
        has_existing = bool(existing_metas)
        eff_ctx_hint = str(context_hint or self.task_data.get("taskname") or "")
        decision = evaluate_episode_quality_decision(
            origin_name,
            file_size=size_int,
            policy=self.quality_policy,
            quality_state=self.quality_state,
            now_utc=self.quality_now_utc,
            existing_in_library=has_existing,
            existing_metas=existing_metas or None,
            manual_full_upgrade=self.manual_full_upgrade,
            force_bypass_quality_wait=bool(self.task_data.get("force_bypass_quality_wait")),
            media_type=self.task_data.get("tmdb_media_type"),
            taskname=str(self.task_data.get("taskname") or ""),
            parent_path=parent_path or None,
            context_hint=eff_ctx_hint or None,
            mutate_state=False,
        )
        label = context_label or origin_name
        if decision.action in (
            "skip_cam_blocked",
            "skip_oversize",
            "skip_dv_excluded",
            "skip_existing",
            "skip_existing_quality_ok",
        ):
            self._line(f"跳过: {decision.reason} file={label}")
            return decision
        if decision.ep_key in self.quality_saved_ep_keys:
            self._line(f"跳过: 本轮已转存同集版本（ep={decision.ep_key}） file={label}")
            return QualityDecision(
                action="skip_already_saved_ep",
                reason="本轮已转存同集版本",
                ep_key=decision.ep_key,
                quality=decision.quality,
            )
        return decision

    def _select_best_quality_entries(
        self,
        entries: list[dict[str, Any]],
        *,
        label_fn: Callable[[dict[str, Any]], str],
    ) -> list[dict[str, Any]]:
        """同批次存在多个非过滤候选命中同一 ep_key 时，按 (rank, prefer_hdr_bonus, file_size) 仅保留最高画质候选。"""
        if self.quality_policy is None or not self.quality_policy.enabled or len(entries) <= 1:
            return entries
        from app.services.drama_quality_policy import quality_candidate_sort_key

        best_idx_by_ep: dict[str, tuple[tuple[int, int, int], int, str]] = {}
        for idx, entry in enumerate(entries):
            dec = entry.get("q_decision")
            if dec is None:
                continue
            ek = str(dec.ep_key or "")
            if not ek:
                continue
            score = quality_candidate_sort_key(dec.quality, hdr_preference=self.quality_policy.hdr_preference)
            prev = best_idx_by_ep.get(ek)
            if prev is None or score > prev[0]:
                best_idx_by_ep[ek] = (score, idx, str(dec.quality.label))

        kept: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            dec = entry.get("q_decision")
            if dec is None or not str(dec.ep_key or ""):
                kept.append(entry)
                continue
            ek = str(dec.ep_key)
            _score, win_idx, win_label = best_idx_by_ep[ek]
            if idx == win_idx:
                kept.append(entry)
            else:
                self._line(f"跳过: 同集择优保留更高画质版本（{win_label}） file={label_fn(entry)}")
        return kept

    def _commit_quality_decision(
        self,
        decision: Any,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
        parent_path: str = "",
        context_hint: str = "",
    ) -> bool:
        """对择优后的单集候选提交等待态或放行（返回 True=继续转存，False=挂起/跳过）。"""
        if decision is None:
            return True
        label = context_label or origin_name
        if decision.action in (
            "skip_cam_blocked",
            "skip_oversize",
            "skip_dv_excluded",
            "skip_already_saved_ep",
            "skip_existing",
            "skip_existing_quality_ok",
        ):
            return False
        if decision.ep_key in self.quality_saved_ep_keys:
            self._line(f"跳过: 本轮已转存同集版本（ep={decision.ep_key}） file={label}")
            return False
        if decision.action == "upgrade_replace":
            self._line(f"画质洗版放行: {decision.reason} file={label}")
            return True
        if decision.action == "wait_higher_quality":
            from app.services.drama_quality_policy import evaluate_episode_quality_decision

            size_int = self._coerce_quality_file_size(file_size)
            eff_ctx_hint = str(context_hint or self.task_data.get("taskname") or "")
            evaluate_episode_quality_decision(
                origin_name,
                file_size=size_int,
                policy=self.quality_policy,  # type: ignore[arg-type]
                quality_state=self.quality_state,
                now_utc=self.quality_now_utc,
                existing_in_library=False,
                force_bypass_quality_wait=False,
                ep_key=decision.ep_key,
                media_type=self.task_data.get("tmdb_media_type"),
                taskname=str(self.task_data.get("taskname") or ""),
                parent_path=parent_path or None,
                context_hint=eff_ctx_hint or None,
                mutate_state=True,
            )
            self.quality_state_dirty = True
            self.quality_waiting_ep_keys.add(decision.ep_key)
            self.quality_waiting_count = len(self.quality_waiting_ep_keys - self.quality_saved_ep_keys)
            self._line(f"等待高画质: {decision.reason} file={label}")
            return False
        if decision.action == "save_wait_fallback":
            self._line(f"画质兜底放行: {decision.reason} file={label}")
        return True

    def _evaluate_quality_gate(
        self,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
        parent_path: str = "",
        context_hint: str = "",
    ) -> Any:
        """v2.59.0 Stage 1: 对候选视频执行枪版/体积/纯DV过滤与等待高画质窗口判定。"""
        decision = self._precheck_quality_gate(
            origin_name=origin_name,
            file_size=file_size,
            context_label=context_label,
            parent_path=parent_path,
            context_hint=context_hint,
        )
        if decision is None:
            return None
        self._commit_quality_decision(
            decision,
            origin_name=origin_name,
            file_size=file_size,
            context_label=context_label,
            parent_path=parent_path,
            context_hint=context_hint,
        )
        return decision

    @staticmethod
    def _norm_cloud_path(raw: str | None) -> str:
        text = str(raw or "").strip().replace("\\", "/")
        if not text:
            return ""
        stripped = text.strip("/")
        return "/" if not stripped else "/" + stripped

    def _compose_saved_full_path(self, *, dest_relative_path: str, file_name: str) -> tuple[str, str]:
        base_save = self._norm_cloud_path(self.task_data.get("savepath") or "/") or "/"
        rel_clean = str(dest_relative_path or "").strip().strip("/")
        if rel_clean:
            dir_path = f"{base_save.rstrip('/')}/{rel_clean}" if base_save != "/" else f"/{rel_clean}"
        else:
            dir_path = base_save
        fn = str(file_name or "").strip().lstrip("/")
        full_path = f"{dir_path.rstrip('/')}/{fn}" if (dir_path != "/" and fn) else (f"/{fn}" if fn else dir_path)
        return dir_path, full_path

    def _would_collide_with_replace_target(
        self,
        *,
        target_name: str,
        dest_relative_path: str,
        replace_target: Any,
    ) -> bool:
        if replace_target is None or not target_name:
            return False
        old_full_path = self._norm_cloud_path(getattr(replace_target, "full_path", None))
        if not old_full_path:
            return False
        _dir_p, cand_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=target_name,
        )
        return cand_full_path.lower() == old_full_path.lower()

    @staticmethod
    def _resolve_dl2_drive_key(eff_drive: str) -> str:
        from app.core.playback_contract import DL2_DRIVE_SPECS

        low = str(eff_drive or "").strip().lower()
        if not low:
            return ""
        if low in DL2_DRIVE_SPECS:
            return low
        for spec_key, spec in DL2_DRIVE_SPECS.items():
            if str(getattr(spec, "drive_type", "") or "").strip().lower() == low:
                return str(spec_key)
        return low

    def _evict_upgrade_playback_cache(self, eff_drive: str, old_full_path: str) -> None:
        clean = str(old_full_path or "").strip().lstrip("/")
        dl2_key = self._resolve_dl2_drive_key(eff_drive)
        if not dl2_key or not clean:
            return
        try:
            from app.services import playback_sync

            playback_sync.evict_playback_path_cache(drive_key=dl2_key, clean_path=clean)
        except Exception as exc:
            logger.debug("drama_quality_upgrade evict_playback_path_cache skipped drive=%s path=%s err=%s", dl2_key, clean, exc)

    def _cleanup_upgrade_strm_after_rename_failure(self) -> None:
        """延迟碰撞重命名失败时补删旧 .strm，防磁盘残留坏链（护栏 G-2）。"""
        if not getattr(self, "_last_upgrade_preserved_strm", False):
            return
        ctx = getattr(self, "_last_upgrade_strm_fallback_ctx", None)
        self._last_upgrade_preserved_strm = False
        self._last_upgrade_strm_fallback_ctx = None
        if not isinstance(ctx, tuple) or len(ctx) != 3:
            return
        old_fid, old_full_path, acc_id = ctx
        if not old_full_path or int(acc_id or 0) <= 0:
            return
        try:
            from app.db import session as _db_session
            from app.models.drive_account import DriveAccount
            from app.services.dl302_strm_parts.delete_sync import apply_instant_cloud_delete_strm_sync

            with _db_session.SessionLocal() as db:
                acc_row = db.get(DriveAccount, int(acc_id))
                if acc_row is not None:
                    apply_instant_cloud_delete_strm_sync(
                        db,
                        account=acc_row,
                        deleted_items=[{"fid": str(old_fid or ""), "path": str(old_full_path), "is_dir": False}],
                        trigger="drama_quality_upgrade_rename_failed",
                    )
                    db.commit()
        except Exception as exc:
            logger.warning("drama_quality_upgrade fallback strm cleanup failed path=%s err=%s", old_full_path, exc)

    def _handle_post_save_upgrade_replace(
        self,
        *,
        saved_fid: str,
        final_name: str,
        dest_relative_path: str,
        ep_key: str,
        new_quality_label: str,
        replace_target: Any,
        planned_target_name: str = "",
    ) -> tuple[bool, str]:
        """v2.59.0 + v3.3.1 (护栏 G-2): 先落地校验、再安全删旧闭环（同名洗版保 .strm/Emby 进度、跨目录 monitor 移交、精准驱逐 302 缓存）。"""
        from app.services import drive_trash
        from app.services.dl302_strm import is_staging_path
        from app.services.drama_quality_policy import record_upgraded_episode
        from app.services.lsdir_engine.profiles import get_drive_scan_profile

        self._last_upgrade_preserved_strm = False
        self._last_upgrade_strm_fallback_ctx = None

        eff_fid = str(saved_fid or "").strip()
        if not eff_fid or replace_target is None:
            self._line(f"WARN: 洗版安全拦截：未拿到新文件有效 fid，保留旧文件不删 ep={ep_key}")
            return False, eff_fid

        old_fid = str(getattr(replace_target, "fid", "") or "").strip()
        old_full_path = self._norm_cloud_path(getattr(replace_target, "full_path", None))
        old_file_name = str(getattr(replace_target, "file_name", "") or "").strip()
        old_quality = str(getattr(replace_target, "quality_label", "") or "unknown")
        old_acc_id = getattr(replace_target, "account_id", None)
        old_acc_name = str(getattr(replace_target, "account_name", "") or "").strip()
        old_drive_type = str(getattr(replace_target, "drive_type", "") or "").strip().lower()
        if old_drive_type == "189":
            old_drive_type = "cloud189"

        cur_drive_type_pre = str(
            self.task_data.get("_runtime_drive_type")
            or getattr(self, "drive_type", None)
            or getattr(self.adapter, "DRIVE_TYPE", None)
            or ""
        ).strip().lower()
        if cur_drive_type_pre == "189":
            cur_drive_type_pre = "cloud189"
        is_path_mode_drive = get_drive_scan_profile(old_drive_type or cur_drive_type_pre).dir_id_mode == "path"

        savepath_raw = str(self.task_data.get("savepath") or "").strip()
        new_dir_path, new_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=final_name,
        )
        planned_name = str(planned_target_name or final_name or "").strip() or final_name
        _planned_dir, planned_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=planned_name,
        )
        is_same_final_path = bool(old_full_path and planned_full_path.lower() == old_full_path.lower())

        # 1. 防自删核验：必须存在有效旧定位；非路径型网盘当 old_fid 与 eff_fid 不同时允许按 fids=[old_fid] 删旧
        if not old_fid and not old_full_path:
            self._line(f"WARN: 洗版安全拦截：旧文件缺少 fid 与路径信息，保留旧文件不删 ep={ep_key}")
            return False, eff_fid
        same_fid = bool(old_fid and eff_fid == old_fid)
        same_path_block = bool(
            old_full_path
            and new_full_path.lower() == old_full_path.lower()
            and (not old_fid or is_path_mode_drive)
        )
        if same_fid or same_path_block:
            self._line(
                f"WARN: 洗版安全拦截：新落地文件与旧文件 fid/路径一致（防误删刚落盘新文件），已保留 fid={eff_fid} path={new_full_path}"
            )
            return False, eff_fid

        def _record_outcome(old_deleted: bool, skip_reason: str = "") -> None:
            record_upgraded_episode(
                self.quality_state,
                ep_key,
                from_quality=old_quality,
                to_quality=new_quality_label,
                old_name=old_file_name,
                new_name=final_name,
                old_deleted=old_deleted,
                now_utc=self.quality_now_utc,
            )
            self.quality_state_dirty = True
            self.quality_upgrade_count += 1
            self.quality_upgraded_details.append(
                {
                    "ep_key": ep_key,
                    "from_quality": old_quality,
                    "to_quality": new_quality_label,
                    "old_path": old_full_path,
                    "old_fid": old_fid,
                    "new_path": new_full_path,
                    "new_fid": eff_fid,
                    "old_deleted": bool(old_deleted),
                    "skip_delete_reason": skip_reason,
                }
            )

        # 2. 暂存目录 / 跨目录监控接管分流：保留媒体库旧文件交由后续监控整理替换，防断片
        if is_staging_path(savepath_raw) or is_staging_path(new_dir_path):
            self._line(
                f"INFO: 洗版转存落点为暂存目录（{new_dir_path}），不在此处删除媒体库旧文件（{old_full_path or old_fid}），交由后续监控整理替换"
            )
            _record_outcome(False, "staging_path")
            return False, eff_fid
        old_dir_path = (posixpath.dirname(old_full_path) or "/") if old_full_path else ""
        if (
            str(self.task_data.get("_ingest_owner") or "").strip().lower() == "monitor"
            and old_dir_path
            and new_dir_path.rstrip("/").lower() != old_dir_path.rstrip("/").lower()
        ):
            self._line(
                f"INFO: 跨目录洗版由活跃监控源接管（{new_dir_path} ≠ {old_dir_path}），保留媒体库旧文件待监控入库升级替换"
            )
            _record_outcome(False, "monitor_handoff")
            return False, eff_fid

        # 3. 策略为保留旧文件（old_file_action == "keep"）
        if self.quality_policy is None or self.quality_policy.old_file_action != "recycle":
            self._line(
                f"INFO: 洗版升级完成（{ep_key}: {old_quality} → {new_quality_label}），策略为保留旧文件（keep）：{old_full_path or old_fid}"
            )
            _record_outcome(False, "keep_policy")
            return False, eff_fid

        # 4 & 5. 跨账号保护 + 10 盘安全回收能力校验
        acc_ok, cur_acc_id, cur_acc_name, eff_drive = self._validate_upgrade_account_and_drive(
            old_acc_id=old_acc_id,
            old_acc_name=old_acc_name,
            old_drive_type=old_drive_type,
            old_full_path=old_full_path,
            old_fid=old_fid,
            record_outcome=_record_outcome,
        )
        if not acc_ok:
            return False, eff_fid

        # 6. 执行可恢复删除（native 回收站或 /_回收 隔离区，永不物理强删）并联动缓存 + STRM/Emby 局部刷新
        return self._execute_upgrade_old_file_trash(
            eff_fid=eff_fid,
            old_fid=old_fid,
            old_full_path=old_full_path,
            old_quality=old_quality,
            new_dir_path=new_dir_path,
            new_full_path=planned_full_path if is_same_final_path else new_full_path,
            cur_acc_id=int(cur_acc_id),
            cur_acc_name=cur_acc_name,
            eff_drive=eff_drive,
            ep_key=ep_key,
            new_quality_label=new_quality_label,
            record_outcome=_record_outcome,
            is_same_final_path=is_same_final_path,
        )

    def _validate_upgrade_account_and_drive(
        self,
        *,
        old_acc_id: Any,
        old_acc_name: str,
        old_drive_type: str,
        old_full_path: str,
        old_fid: str,
        record_outcome: Any,
    ) -> tuple[bool, int, str, str]:
        from app.services import drive_trash

        cur_acc_name = str(
            self.task_data.get("_runtime_account_name")
            or getattr(self, "account_name", None)
            or getattr(self.adapter, "account_name", None)
            or self.task_data.get("account_name")
            or ""
        ).strip()
        cur_acc_id = self.task_data.get("_runtime_account_id")
        if cur_acc_id is None:
            cur_acc_id = getattr(self, "account_id", None)
        cur_drive_type = str(
            self.task_data.get("_runtime_drive_type")
            or getattr(self, "drive_type", None)
            or getattr(self.adapter, "DRIVE_TYPE", None)
            or ""
        ).strip().lower()
        if cur_drive_type == "189":
            cur_drive_type = "cloud189"

        if (
            not cur_acc_name
            or not old_acc_name
            or cur_acc_name != old_acc_name
            or cur_acc_id is None
            or old_acc_id is None
            or int(cur_acc_id) <= 0
            or int(old_acc_id) <= 0
            or int(cur_acc_id) != int(old_acc_id)
            or (old_drive_type and cur_drive_type and old_drive_type != cur_drive_type)
        ):
            self._line(
                f"WARN: 洗版安全拦截（跨账号保护）：旧文件归属账号 {old_acc_name}(id={old_acc_id}) "
                f"与当前账号 {cur_acc_name}(id={cur_acc_id}) 不一致，保留旧文件不删"
            )
            record_outcome(False, "cross_account")
            return False, 0, cur_acc_name, old_drive_type or cur_drive_type

        eff_drive = old_drive_type or cur_drive_type
        can_safe, semantics, _supports_move = drive_trash.get_drive_safe_trash_capability(eff_drive)
        if not can_safe:
            self._line(
                f"WARN: 洗版安全拦截：网盘 {eff_drive or 'unknown'}（删除语义={semantics}）不支持回收站或 /_回收 软删隔离区，"
                f"严格阻断物理强删并保留旧文件：{old_full_path or old_fid}"
            )
            record_outcome(False, "unsafe_drive_blocked")
            return False, int(cur_acc_id), cur_acc_name, eff_drive
        return True, int(cur_acc_id), cur_acc_name, eff_drive

    def _execute_upgrade_old_file_trash(
        self,
        *,
        eff_fid: str,
        old_fid: str,
        old_full_path: str,
        old_quality: str,
        new_dir_path: str,
        new_full_path: str,
        cur_acc_id: int,
        cur_acc_name: str,
        eff_drive: str,
        ep_key: str,
        new_quality_label: str,
        record_outcome: Any,
        is_same_final_path: bool = False,
    ) -> tuple[bool, str]:
        from app.db import session as _db_session
        from app.models.drive_account import DriveAccount
        from app.services import drive_trash
        from app.services.cache_freshness_coordinator import notify_mutation
        from app.services.dl302_strm_parts.delete_sync import apply_instant_cloud_delete_strm_sync

        try:
            with _db_session.SessionLocal() as db:
                trash_res = drive_trash.trash_drive_files(
                    db,
                    account_id=int(cur_acc_id),
                    fids=[old_fid] if old_fid else None,
                    paths=[old_full_path] if (not old_fid and old_full_path) else None,
                    dry_run=False,
                    confirm=True,
                    permanent=False,
                    deleted_by="drama_quality_upgrade",
                    reason=f"自动洗版升级 {ep_key}（{old_quality} → {new_quality_label}）",
                    trigger="drama_quality_upgrade",
                    adapter_override=self.adapter,
                    sync_strm_delete=False,
                    require_safe_trash=True,
                    path_hints={old_fid: old_full_path} if (old_fid and old_full_path) else None,
                )
                if not isinstance(trash_res, dict) or not bool(trash_res.get("ok")) or int(trash_res.get("trashed_count") or 0) <= 0:
                    msg = str((trash_res or {}).get("message") or "未删除任何文件") if isinstance(trash_res, dict) else "返回异常"
                    self._line(f"WARN: 洗版旧文件安全删除未生效（新文件已保留）：{msg}")
                    record_outcome(False, "trash_noop")
                    return False, eff_fid

                acc_row = db.get(DriveAccount, int(cur_acc_id))
                parent_dir = posixpath.dirname(old_full_path) or "/" if old_full_path else new_dir_path
                try:
                    notify_mutation(
                        acc_row if acc_row is not None else {"id": int(cur_acc_id), "name": cur_acc_name, "drive_type": eff_drive},
                        [parent_dir],
                        write_through_done=True,
                        invalidate_adapter_cache=False,
                        source=f"drama_quality_upgrade:task_id={int(self.task_data.get('task_id') or 0)}",
                        wake_monitor=False,
                    )
                except Exception as mut_exc:
                    logger.warning("drama_quality_upgrade notify_mutation skipped: %s", mut_exc)

                if acc_row is not None and old_full_path:
                    res_targets = trash_res.get("targets") if isinstance(trash_res, dict) else None
                    synced_fid = (
                        str(res_targets[0].get("fid") or "").strip()
                        if isinstance(res_targets, list) and res_targets and isinstance(res_targets[0], dict)
                        else ""
                    ) or old_fid
                    if is_same_final_path:
                        self._last_upgrade_preserved_strm = True
                        self._last_upgrade_strm_fallback_ctx = (synced_fid, old_full_path, int(cur_acc_id))
                        self._line(f"INFO: 同名洗版保留本地 .strm（保 Emby 已看进度），精准驱逐直链缓存并局部刷新元数据：{old_full_path}")
                        try:
                            from app.services.media_post.refresh import refresh_dirty_dirs_enabled

                            refresh_dirty_dirs_enabled(
                                db,
                                paths=[parent_dir],
                                trigger="drama_quality_upgrade",
                                source_trigger="same_name_upgrade",
                            )
                        except Exception as emby_exc:
                            logger.debug("drama_quality_upgrade same-name emby refresh skipped: %s", emby_exc)
                    else:
                        try:
                            apply_instant_cloud_delete_strm_sync(
                                db,
                                account=acc_row,
                                deleted_items=[{"fid": synced_fid, "path": old_full_path, "is_dir": False}],
                                trigger="drama_quality_upgrade",
                            )
                        except Exception as strm_exc:
                            logger.warning("drama_quality_upgrade strm delete sync skipped: %s", strm_exc)

                if old_full_path:
                    self._evict_upgrade_playback_cache(eff_drive, old_full_path)
                    from app.services import core_client

                    core_client.mark_media_replicas_orphaned(
                        db,
                        account_id=int(cur_acc_id),
                        rel_paths=[old_full_path],
                    )
                    db.commit()

            if old_full_path:
                from app.services import core_client

                core_client.notify_cas_source_lifecycle_change(
                    event="upgrade_replace",
                    account_id=int(cur_acc_id),
                    rel_paths=[old_full_path],
                    new_rel_path=new_full_path or None,
                )

            self._line(
                f"OK: 洗版升级完成并安全移旧入回收站/隔离区 {ep_key}（{old_quality} → {new_quality_label}）：{old_full_path or old_fid}"
            )
            record_outcome(True, "")
            return True, eff_fid
        except Exception as trash_exc:
            err_text = str(trash_exc).strip() or type(trash_exc).__name__
            self._line(f"WARN: 洗版旧文件安全删除失败（新文件已保留）：{err_text}")
            logger.warning("drama_quality_upgrade safe trash failed ep=%s old=%s err=%s", ep_key, old_full_path or old_fid, trash_exc)
            record_outcome(False, f"trash_error:{err_text[:80]}")
            return False, eff_fid

    def _check_library_episode_dedup(
        self,
        origin_name: str,
        target_name: str | None = None,
        *,
        file_size: int | None = None,
        only_after_only: bool = False,
    ) -> tuple[bool, str | None]:
        """F-078 + R2-125: 按「作品 + 季/集/期号」及电影三级退化比对目标媒体库已有条目，并检查 extra.only_after_episode。"""
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        only_after_ep: int | None = None
        only_after_sn: int | None = None
        raw_ep = extra.get("only_after_episode")
        if raw_ep not in (None, "", 0, "0"):
            try:
                val = int(raw_ep)
                if val > 0:
                    only_after_ep = val
            except Exception as exc:
                logger.debug("解析 only_after_episode 失败: %s", exc)
        raw_sn = extra.get("only_after_season")
        if raw_sn not in (None, "", 0, "0"):
            try:
                val = int(raw_sn)
                if val > 0:
                    only_after_sn = val
            except Exception as exc:
                logger.debug("解析 only_after_season 失败: %s", exc)
        existing_keys = set() if only_after_only else self.task_data.get("library_existing_episodes")
        if not existing_keys and only_after_ep is None and only_after_sn is None:
            return False, None
        from app.services.library_episode_dedup import should_skip_by_episode_dedup

        task_tmdb_id = self.task_data.get("tmdb_id")
        media_type = self.task_data.get("tmdb_media_type")
        taskname = str(self.task_data.get("taskname") or "")
        size_int: int | None = None
        if file_size is not None:
            try:
                size_int = int(file_size)
            except (TypeError, ValueError):
                size_int = None

        for cand in (origin_name, target_name):
            if not cand:
                continue
            skip, reason = should_skip_by_episode_dedup(
                cand,
                existing_keys=existing_keys,
                only_after_episode=only_after_ep,
                only_after_season=only_after_sn,
                file_size=size_int,
                task_tmdb_id=task_tmdb_id,
                media_type=media_type,
                taskname=taskname,
            )
            if skip:
                return True, reason
        return False, None
