"""v2.66.0: 追剧转存后重命名执行、二次校验与重命名落地后历史记录回写。"""

from __future__ import annotations

import logging
from typing import Any

from app.extensions.runtime.magic_rename import MagicRename

from app.extensions.runtime.drama_orchestrator.common import (
    DramaPlanItem,
    _get_fid,
    _get_name,
    _is_dir,
    _validate_code_status,
)

logger = logging.getLogger(__name__)


class DramaRenameStageMixin:
    def _rename_one(self, *, fid: str, origin: str, target: str) -> bool:
        fid = str(fid or "").strip()
        origin = str(origin or "")
        target = str(target or "")
        self._last_renamed_fid = fid
        if not fid or not origin or not target or origin == target:
            return True
        try:
            resp = self._retry(
                action="rename",
                fn=lambda: self.adapter.rename(fid, target),
                validate=lambda r: _validate_code_status("rename", r),
            )
            if isinstance(resp, dict):
                data_obj = resp.get("data")
                if isinstance(data_obj, dict):
                    new_fid = str(data_obj.get("fid") or data_obj.get("file_id") or "").strip()
                    if new_fid:
                        self._last_renamed_fid = new_fid
                        self._renamed_fids_map[fid] = new_fid
            return True
        except Exception as exc:
            self._line(f"FAIL: 重命名失败 {origin} → {target} err={str(exc).strip() or type(exc).__name__}")
            return False

    def _rename_by_fids(self, *, saved_fids: list[str], plan: list[DramaPlanItem], dest_root_fid: str) -> None:
        dest_root_fid = str(dest_root_fid or "").strip()
        attempted: list[tuple[str, str, str]] = []
        failed: set[str] = set()

        limit = min(len(saved_fids), len(plan))
        for i in range(limit):
            fid = str(saved_fids[i] or "").strip()
            if not fid:
                continue
            origin = str(plan[i].origin_name or "")
            target = str(plan[i].target_name or "")
            if not origin or not target or origin == target:
                continue
            attempted.append((fid, origin, target))
            self._line(f"重命名：{origin} → {target}")
            if not self._rename_one(fid=fid, origin=origin, target=target):
                failed.add(fid)

        if not attempted or not dest_root_fid:
            return

        def _snapshot_dest() -> tuple[dict[str, str], dict[str, str]]:
            by_fid: dict[str, str] = {}
            by_name: dict[str, str] = {}
            listing = self._ls_dir(dest_root_fid)
            items = (((listing or {}).get("data") or {}).get("list")) or []
            for raw in items:
                if _is_dir(raw):
                    continue
                fid = str(_get_fid(raw) or "").strip()
                if not fid:
                    continue
                name = str(_get_name(raw) or "")
                by_fid[fid] = name
                if name:
                    by_name.setdefault(name, fid)
            return by_fid, by_name

        def _is_renamed(fid: str, origin: str, target: str, by_fid: dict[str, str], by_name: dict[str, str]) -> bool:
            if by_fid.get(fid) == target:
                return True
            if fid not in by_fid and target in by_name and origin not in by_name:
                return True
            return False

        fid_name: dict[str, str] = {}
        name_fid: dict[str, str] = {}
        try:
            fid_name, name_fid = _snapshot_dest()
        except Exception as exc:
            self._line(f"INFO: 重命名校验失败，无法读取目标目录 err={str(exc).strip() or type(exc).__name__}")
            fid_name = {}
            name_fid = {}

        need_retry: list[tuple[str, str, str]] = []
        for fid, origin, target in attempted:
            if _is_renamed(fid, origin, target, fid_name, name_fid):
                continue
            need_retry.append((fid, origin, target))

        retry_success = 0
        retry_failed = 0
        if need_retry:
            self._line(f"二次校验：待重试 {len(need_retry)}/{len(attempted)}")
            for fid, origin, target in need_retry:
                self._line(f"重试重命名：{origin} → {target}")
                # 优先用当前目录中按原始名查到的 fid（path 型 fid 重命名失败后仍有效）
                retry_fid = name_fid.get(origin) or fid
                if self._rename_one(fid=retry_fid, origin=origin, target=target):
                    retry_success += 1
                else:
                    retry_failed += 1

        final_ok = 0
        final_failed = 0
        try:
            fid_name, name_fid = _snapshot_dest()
            for fid, origin, target in attempted:
                if _is_renamed(fid, origin, target, fid_name, name_fid):
                    final_ok += 1
                else:
                    final_failed += 1
        except Exception:
            final_ok = len(attempted) - len(failed)
            final_failed = len(failed)

        self._line(
            f"重命名摘要: total={len(attempted)} ok={final_ok} failed={final_failed} retry_ok={retry_success} retry_failed={retry_failed}"
        )

    def _build_subdir_rename_config(self) -> dict[str, Any]:
        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(str(self.task_data.get("taskname") or ""))
        conv_pattern, conv_replace = mr.magic_regex_conv(
            str(self.task_data.get("pattern") or ""),
            str(self.task_data.get("replace") or ""),
        )
        filter_only_mode = bool(conv_pattern.strip()) and not bool(conv_replace.strip())
        disable_guessit_fallback = bool(self.task_data.get("disable_guessit_tmdb_fallback_rename") or False)
        tmdb_series_title = str(self.task_data.get("tmdb_series_title") or "").strip() or None
        raw_year = self.task_data.get("tmdb_year")
        tmdb_year = int(raw_year) if isinstance(raw_year, int) else None
        return {
            "conv_pattern": conv_pattern,
            "can_tmdb_rename": (
                (not filter_only_mode)
                and (not disable_guessit_fallback)
                and (not conv_pattern.strip())
                and (not conv_replace.strip())
                and bool(tmdb_series_title)
            ),
            "tmdb_series_title": tmdb_series_title,
            "tmdb_media_type": str(self.task_data.get("tmdb_media_type") or "").strip().lower(),
            "tmdb_year": tmdb_year,
            "tmdb_tv_seasons": self.task_data.get("tmdb_tv_seasons") if isinstance(self.task_data.get("tmdb_tv_seasons"), list) else None,
            "tmdb_tv_seasons_full": (
                self.task_data.get("tmdb_tv_seasons_full")
                if isinstance(self.task_data.get("tmdb_tv_seasons_full"), list)
                else None
            ),
            "tv_tpl": str(self.task_data.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
            "movie_tpl": str(self.task_data.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
            "variety_episode_mode": str(self.task_data.get("variety_episode_mode") or "").strip() or None,
            "variety_extra_policy": str(self.task_data.get("variety_extra_policy") or "").strip().lower(),
            "variety_extra_keywords": (
                self.task_data.get("variety_extra_keywords")
                if isinstance(self.task_data.get("variety_extra_keywords"), (list, tuple))
                else None
            ),
            "global_identify_rules": (
                self.task_data.get("global_identify_rules")
                if isinstance(self.task_data.get("global_identify_rules"), list)
                else None
            ),
            "ai_fallback_enabled": bool((self.task_data.get("extra") or {}).get("ai_fallback_enabled")),
        }

    def _resolve_subdir_target_name(self, origin_name: str, *, cfg: dict[str, Any], sibling_names: list[str], parent_dir: str = "", dir_summary: DirEpisodeSummary | None = None, existing_dest_episodes: frozenset[tuple[int, int]] | None = None) -> str:
        if not cfg.get("can_tmdb_rename"):
            return origin_name
        try:
            from app.extensions.runtime.guessit_fallback import guessit_media_target, resolve_drama_ai_fallback_target

            target = guessit_media_target(
                origin_name, media_type=cfg["tmdb_media_type"], tmdb_title=cfg["tmdb_series_title"], tmdb_year=cfg["tmdb_year"],
                tv_seasons=cfg["tmdb_tv_seasons"], tv_seasons_full=cfg["tmdb_tv_seasons_full"],
                tv_rename_template=cfg["tv_tpl"], movie_rename_template=cfg["movie_tpl"],
                variety_episode_mode=cfg["variety_episode_mode"], variety_extra_policy=cfg["variety_extra_policy"] or None,
                variety_extra_keywords=cfg["variety_extra_keywords"], global_identify_rules=cfg["global_identify_rules"],
                trace_tag="drama_subdir", parent_dir=parent_dir, sibling_names=sibling_names, dir_summary=dir_summary, existing_dest_episodes=existing_dest_episodes,
            )
            if not target and cfg.get("ai_fallback_enabled"):
                ai_circuit = self.task_data.setdefault("_drama_ai_circuit", {"failures": 0})
                target = resolve_drama_ai_fallback_target(
                    origin_name,
                    media_type=cfg["tmdb_media_type"],
                    tmdb_id=self.task_data.get("tmdb_id"),
                    tmdb_title=cfg["tmdb_series_title"],
                    tmdb_year=cfg["tmdb_year"],
                    parent_dir=parent_dir or str(self.task_data.get("taskname") or ""),
                    tv_rename_template=cfg["tv_tpl"],
                    movie_rename_template=cfg["movie_tpl"],
                    sibling_names=sibling_names[:8],
                    circuit_state=ai_circuit,
                )
                if target:
                    self._line(f"AI 兜底识别: {origin_name} → {target}")
            return target or origin_name
        except Exception as exc:
            logger.debug("drama subdir guessit/AI target skipped %s: %s", origin_name, exc)
            return origin_name
