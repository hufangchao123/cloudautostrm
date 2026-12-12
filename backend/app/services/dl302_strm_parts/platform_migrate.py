"""Auto-split <800L facade for app.services.dl302_strm_parts.platform_migrate_parts (100% backward-compatible symbol re-exports)."""

from __future__ import annotations

import sys
import threading
import types

from app.db.session import SessionLocal

from app.services.dl302_strm_parts.platform_migrate_parts.matching import (
    _BACKUP_NAME_RE,
    _BACKUP_META_MEMBER,
    _BATCH_SIZE,
    _MAX_BROWSE_CHILDREN,
    _MAX_RETAINED_JOBS,
    _MAX_RETAINED_PREVIEW_JOBS,
    _SAMPLE_ALIGN_LIMIT,
    _ALIGN_META_SAMPLE_LIMIT,
    _MAX_PREVIEW_SAMPLES,
    _MAX_UNMATCHED_SAMPLES,
    _MAX_UNMATCHED_PREFIXES,
    _METADATA_IMAGE_EXTS,
    _METADATA_SUBTITLE_EXTS,
    _METADATA_COMPANION_SUBDIRS,
    _SKIP_DIR_NAMES,
    _VIDEO_SKIP_EXTS,
    _PICKCODE_QUERY_KEYS,
    _FID_QUERY_KEYS,
    _MIGRATE_JOBS_LOCK,
    _MIGRATE_JOBS,
    _MIGRATE_CANCEL_EVENTS,
    _PREVIEW_JOBS_LOCK,
    _PREVIEW_JOBS,
    _PREVIEW_CANCEL_EVENTS,
    _PreviewCancelledError,
    _norm_dir_key,
    _validate_safe_mapped_rel,
    _resolve_rel_to_strm_root,
    _join_root_rel,
    _facade,
    _now_utc_z,
    _atomic_write_text,
    _atomic_write_bytes,
    _atomic_copy_file,
    _check_dir_writable,
    _check_dir_writable_readonly,
    _validate_allowed_dir,
    _quick_dir_hints,
    browse_migration_dirs,
    classify_strm_source_url,
    _SOURCE_PLATFORM_LABELS,
    _strip_media_ext,
    _normalize_prefix_seg,
    _extract_id_hints_from_url,
    _extract_url_tail_candidates,
    _CachedMediaRef,
    _CacheMatchIndex,
    _build_cache_match_index,
    _render_target_url,
)
from app.services.dl302_strm_parts.platform_migrate_parts.scanning import (
    _iter_disk_strm_files,
    _detect_best_strm_alignment,
    _match_single_strm,
    _is_importable_metadata_name,
    _is_importable_metadata_file,
    _SEASON_SUBDIR_RE,
    _is_season_subdir_name,
    _TargetStrmSnapshot,
    _scan_target_strm_tree,
    _collect_strm_parent_dirs,
    _is_allowed_metadata_target_dir,
    _resolve_canonical_target_rel,
    posixpath_dirname,
    _iter_importable_metadata_files_fast,
    _iter_importable_metadata_files,
    _stratified_sample_dirs,
    _detect_best_metadata_dir_alignment,
    _map_rel_path,
    _extract_unmatched_prefix_bucket,
)
from app.services.dl302_strm_parts.platform_migrate_parts.metadata_plan import (
    list_platform_migrate_backups,
    _is_tmdb_configured_for_backfill,
    _check_orphan_prune_guard,
    _compute_missing_nfo_from_snapshot,
    _collect_missing_nfo_strm_dirs,
    _estimate_orphan_empty_dirs,
    _find_orphan_strm_targets,
    _prune_orphan_strms_with_backup,
    _queue_missing_nfo_tmdb_backfill,
    _plan_import_metadata_items,
    _smooth_stage_percent,
)
from app.services.dl302_strm_parts.platform_migrate_parts.preview_ops import (
    preview_platform_strm_migration,
    _public_preview_job,
    _update_preview_job,
    _prune_old_preview_jobs_locked,
    submit_platform_strm_preview_job,
)
from app.services.dl302_strm_parts.platform_migrate_parts.jobs_submit import (
    _run_platform_preview_job,
    get_platform_strm_preview_job,
    get_active_platform_strm_preview_job,
    cancel_platform_strm_preview_job,
    _public_job,
    _update_job,
    _prune_old_jobs_locked,
    get_active_platform_migrate_job,
    pause_platform_migrate_job,
    submit_platform_strm_migrate_job,
    _run_platform_migrate_job,
    _write_migrate_oplog,
)
from app.services.dl302_strm_parts.platform_migrate_parts.jobs_exec import (
    _execute_rewrite_strm_job,
    _execute_import_metadata_job,
    rollback_platform_strm_migration,
)

from app.services.dl302_strm_parts.platform_migrate_parts import (  # noqa: E402
    jobs_exec as _jobs_exec_mod,
    jobs_submit as _jobs_submit_mod,
    matching as _matching_mod,
    metadata_plan as _metadata_plan_mod,
    preview_ops as _preview_ops_mod,
    scanning as _scanning_mod,
)

_PARTS_MODULES = (
    _matching_mod,
    _scanning_mod,
    _metadata_plan_mod,
    _preview_ops_mod,
    _jobs_submit_mod,
    _jobs_exec_mod,
)


class _PlatformMigrateFacade(types.ModuleType):
    """Propagate facade monkeypatches (e.g. SessionLocal / hooks) to split submodules and undo cleanly."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        for mod in _PARTS_MODULES:
            if hasattr(mod, name):
                setattr(mod, name, value)


sys.modules[__name__].__class__ = _PlatformMigrateFacade
