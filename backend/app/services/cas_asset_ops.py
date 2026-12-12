"""WP-3B: CAS 资产孤儿清理、单条主动删除与按目标备盘一键移除运维操作模块。

边界声明：
- 本模块严禁导入受保护 Core 模块（`dl2_redirect` / `native_cas` 等），由 `native_cas.py` 注入锁、缓存驱逐与路径解析回调；
- 绝不触碰主盘原视频文件；远端 `/cas/` 副本删除严格校验落于受管 `cas_root_dir` 内、仅按 `fids` 删除（`paths=None`），
  并自动阻断迅雷/光鸭等无安全回收站网盘的物理强删。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from sqlalchemy import select

from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_replica import MediaReplica, normalize_replica_rel_path
from app.services.dl302_settings import load_dl302_config

logger = logging.getLogger(__name__)

_BLOCKED_REMOTE_DELETE_DRIVES: frozenset[str] = frozenset({"xunlei", "guangya"})


def _is_remote_path_within_cas_root(remote_path: str, cas_root_dir: str) -> bool:
    raw = str(remote_path or "").strip().replace("\\", "/")
    root = str(cas_root_dir or "/cas").strip().replace("\\", "/")
    if not raw or not root:
        return False
    raw_parts = [seg for seg in raw.split("/") if seg]
    root_parts = [seg for seg in root.split("/") if seg]
    if not root_parts or any(seg in (".", "..") for seg in raw_parts) or any(seg in (".", "..") for seg in root_parts):
        return False
    if len(raw_parts) <= len(root_parts):
        return False
    return [s.casefold() for s in raw_parts[: len(root_parts)]] == [s.casefold() for s in root_parts]


def _has_valid_origin_source(sources: list[dict[str, Any]]) -> bool:
    for src in sources:
        if not isinstance(src, dict):
            continue
        role = str(src.get("role") or "").strip().lower()
        if role == "rapid_replica" or bool(src.get("rapid_uploaded")):
            continue
        return True
    return False


def _is_replica_source(src: dict[str, Any]) -> bool:
    return str(src.get("role") or "").strip().lower() == "rapid_replica" or bool(src.get("rapid_uploaded"))


def resolve_safe_cas_target(store_root: Path, rel_path: str | Path) -> Path | None:
    """M-1: 在 resolve() 前逐级校验 store_root 下每个中间目录与叶节点非软链，防根内软链越界删改真实 .cas。"""
    clean_rel = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel:
        return None
    parts = PurePosixPath(clean_rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts) or not clean_rel.lower().endswith(".cas"):
        return None
    try:
        root_real = store_root.resolve()
        cur = store_root
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                return None
        resolved = cur.resolve()
        if not resolved.is_relative_to(root_real) or resolved.suffix.lower() != ".cas":
            return None
        return resolved
    except OSError as exc:
        logger.debug("resolve_safe_cas_target skipped path=%s err=%s", clean_rel, exc)
        return None


def read_cas_excluded_account_ids(cas_path: Path) -> set[int]:
    """读取本地 .cas 清单的 excluded_account_ids（仅用于自动化/全量任务跳过用户已移除备盘）。"""
    if not cas_path.is_file() or cas_path.is_symlink():
        return set()
    try:
        data = json.loads(cas_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {int(x) for x in (data.get("excluded_account_ids") or []) if x is not None and int(x) > 0}
    except Exception as exc:
        logger.debug("read_cas_excluded_account_ids skipped path=%s err=%s", cas_path, exc)
    return set()


def merge_cas_excluded_account_ids(
    existing_data: dict[str, Any] | None,
    new_sources: list[dict[str, Any]],
    *,
    explicit_target_account_ids: set[int] | None = None,
) -> list[int]:
    """合并保留 excluded_account_ids；仅当人工显式指定目标账号且重传成功写入 sources 时才移出排除集。"""
    if not isinstance(existing_data, dict):
        return []
    excluded = {int(x) for x in (existing_data.get("excluded_account_ids") or []) if x is not None and int(x) > 0}
    if excluded and explicit_target_account_ids:
        succeeded_aids = {
            int(s.get("account_id") or 0)
            for s in new_sources
            if isinstance(s, dict) and _is_replica_source(s) and int(s.get("account_id") or 0) > 0
        }
        excluded -= (explicit_target_account_ids & succeeded_aids)
    return sorted(excluded)


def evaluate_remote_replica_for_delete(
    rep: MediaReplica,
    *,
    eff_cas_root: str,
    acc_enabled_map: dict[int, bool],
    reason: str,
    enforce_cas_root_block: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """统一校验远端 CAS 副本删盘安全性（cas_root_dir 边界 + 阻断迅雷/光鸭物理强删 + 绝不触碰主盘原片）。"""
    from app.services import drive_trash

    rep_path = str(rep.replica_path or "").strip()
    rep_dtype = str(rep.replica_drive_type or "").strip().lower()
    if not _is_remote_path_within_cas_root(rep_path, eff_cas_root):
        if enforce_cas_root_block:
            return None, {
                "replica_id": int(rep.id),
                "account_id": int(rep.replica_account_id),
                "drive_type": rep_dtype,
                "replica_path": rep_path,
                "reason": f"安全拦截：副本路径超出受管 cas_root_dir（{eff_cas_root}）范围",
            }
        return None, None
    orig_norm = "/" + normalize_replica_rel_path(rep.origin_rel_path).strip("/")
    rep_norm = "/" + rep_path.replace("\\", "/").strip("/")
    if int(rep.replica_account_id) == int(rep.origin_account_id) and rep_norm.casefold() == orig_norm.casefold():
        return None, {
            "replica_id": int(rep.id),
            "account_id": int(rep.replica_account_id),
            "drive_type": rep_dtype,
            "replica_path": rep_path,
            "reason": "安全拦截：禁止删除主盘原视频文件",
        }
    can_safe, semantics, _supports_move = drive_trash.get_drive_safe_trash_capability(rep_dtype)
    if rep_dtype in _BLOCKED_REMOTE_DELETE_DRIVES or not can_safe:
        return None, {
            "replica_id": int(rep.id),
            "account_id": int(rep.replica_account_id),
            "drive_type": rep_dtype,
            "replica_path": rep_path,
            "reason": f"安全拦截：{rep_dtype}（delete_semantics={semantics}）禁止物理强删",
        }
    rep_fid_clean = str(rep.replica_fid or "").strip()
    if not rep_fid_clean:
        return None, None
    fsize = max(0, int(rep.file_size or 0))
    return {
        "replica_id": int(rep.id),
        "origin_account_id": int(rep.origin_account_id),
        "origin_rel_path": str(rep.origin_rel_path or ""),
        "replica_account_id": int(rep.replica_account_id),
        "replica_account_enabled": bool(acc_enabled_map.get(int(rep.replica_account_id), False)),
        "replica_drive_type": rep_dtype,
        "replica_fid": rep_fid_clean,
        "replica_path": rep_path,
        "file_size": fsize,
        "state": str(rep.state),
        "reason": reason,
    }, None


def _public_candidate(snap: dict[str, Any]) -> dict[str, Any]:
    return {
        k: snap[k]
        for k in (
            "replica_id",
            "origin_account_id",
            "replica_account_id",
            "replica_drive_type",
            "replica_fid",
            "replica_path",
            "file_size",
            "state",
            "reason",
        )
    }


def mark_replica_ids_deleted(db: Any | None, replica_ids: list[int], *, session_bind: Any = None) -> int:
    if not replica_ids:
        return 0
    from app.db.session import session_scope

    now_utc = datetime.now(timezone.utc)

    def _do(wdb: Any) -> int:
        rows = wdb.execute(select(MediaReplica).where(MediaReplica.id.in_(replica_ids))).scalars().all()
        cnt = 0
        for r in rows:
            if str(r.state or "") != "deleted":
                r.state = "deleted"
                r.updated_at = now_utc
                cnt += 1
        return cnt

    if db is not None:
        cnt = _do(db)
        db.commit()
        return cnt
    with session_scope(bind=session_bind, auto_commit=True) as wdb:
        return _do(wdb)


def execute_safe_remote_cas_deletes(
    db: Any | None,
    deletable_snaps: list[dict[str, Any]],
    *,
    trigger: str,
    reason: str,
    eff_cas_root: str,
    scrub_err: Callable[..., str],
    evict_account_path: Callable[[int, str], Any],
    on_remote_deleted: Callable[[dict[str, Any]], None] | None = None,
    session_bind: Any = None,
) -> tuple[int, int, list[str], set[int]]:
    """逐条独立检查活跃引用计数 -> 独立短会话仅按 fids 移入回收站（paths=None）-> 标记 MediaReplica deleted。"""
    from app.db.session import session_scope
    from app.services import drive_trash

    remote_deleted = 0
    remote_reclaimed_bytes = 0
    remote_errors: list[str] = []
    marked_ids: set[int] = set()

    def _has_other_active_ref(rep_id: int, rep_acc_id: int, rep_fid: str) -> bool:
        def _q(sess: Any) -> bool:
            return (
                sess.execute(
                    select(MediaReplica.id)
                    .where(
                        MediaReplica.replica_account_id == rep_acc_id,
                        MediaReplica.replica_fid == rep_fid,
                        MediaReplica.state == "active",
                        MediaReplica.id != rep_id,
                    )
                    .limit(1)
                )
                .scalars()
                .first()
                is not None
            )

        if db is not None:
            return _q(db)
        with session_scope(bind=session_bind, auto_commit=False) as cdb:
            return _q(cdb)

    for snap in deletable_snaps:
        rep_id, rep_acc_id = int(snap["replica_id"]), int(snap["replica_account_id"])
        rep_fid, rep_path = str(snap["replica_fid"]), str(snap["replica_path"])
        rep_size = int(snap["file_size"] or 0)
        if not bool(snap["replica_account_enabled"]):
            remote_errors.append(f"replica_id={rep_id}: 目标账号不可用")
            continue
        try:
            if _has_other_active_ref(rep_id, rep_acc_id, rep_fid):
                mark_replica_ids_deleted(db, [rep_id], session_bind=session_bind)
                marked_ids.add(rep_id)
                remote_deleted += 1
                continue
            call_kw = dict(
                account_id=rep_acc_id,
                fids=[rep_fid],
                paths=None,
                path_hints={rep_fid: rep_path},
                dry_run=False,
                confirm=True,
                require_safe_trash=True,
                sync_strm_delete=False,
                trigger=trigger,
                reason=reason,
            )
            if db is not None:
                trash_res = drive_trash.trash_drive_files(db, **call_kw)
            else:
                with session_scope(bind=session_bind, auto_commit=False) as tdb:
                    trash_res = drive_trash.trash_drive_files(tdb, **call_kw)
            if not isinstance(trash_res, dict) or not trash_res.get("ok"):
                remote_errors.append(scrub_err(f"replica_id={rep_id}: {trash_res}", max_len=240))
                continue
            mark_replica_ids_deleted(db, [rep_id], session_bind=session_bind)
            marked_ids.add(rep_id)
            remote_deleted += 1
            remote_reclaimed_bytes += rep_size
            evict_account_path(rep_acc_id, rep_path)
            if on_remote_deleted is not None:
                on_remote_deleted(snap)
        except Exception as exc:
            safe_exc = scrub_err(exc, max_len=200)
            logger.warning("delete remote cas replica failed id=%s path=%s err=%s", rep_id, rep_path, safe_exc)
            remote_errors.append(f"replica_id={rep_id}: {safe_exc}")
    return remote_deleted, remote_reclaimed_bytes, remote_errors, marked_ids


def run_cleanup_orphan_cas_manifests(
    db: Any | None,
    *,
    dry_run: bool,
    include_remote_replicas: bool,
    store_dir: Path,
    list_orphan_paths: Callable[[Any], list[str]],
    extract_base_paths: Callable[[Any], list[str]],
    lock_for_path: Callable[[Path, str], Any],
    adjust_file_count: Callable[[Path, int], None],
    scrub_err: Callable[..., str],
    evict_account_path: Callable[[int, str], Any],
    prune_after_remote_delete: Callable[[dict[str, Any], str], None],
    session_bind: Any = None,
) -> dict[str, Any]:
    from app.db.session import session_scope

    paths: list[str] = []
    deleted = 0
    remote_candidates: list[dict[str, Any]] = []
    remote_blocked: list[dict[str, Any]] = []
    remote_reclaimable_bytes = 0
    remote_deleted = 0
    remote_reclaimed_bytes = 0
    remote_errors: list[str] = []
    eff_cas_root = "/cas"
    deletable_snaps: list[dict[str, Any]] = []

    def _collect(rdb: Any) -> None:
        nonlocal paths, eff_cas_root, remote_reclaimable_bytes
        if store_dir.exists():
            paths = list_orphan_paths(rdb)
        if not include_remote_replicas:
            return
        from app.services import drive_account_lsdir_refresh_status

        setting_row = rdb.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
        dl_cfg = load_dl302_config(setting_row) if setting_row is not None else {}
        eff_cas_root = str(dl_cfg.get("cas_root_dir") or "/cas").strip() or "/cas"
        accounts = rdb.execute(select(DriveAccount)).scalars().all()
        acc_by_id = {int(a.id): a for a in accounts}
        acc_enabled_map = {int(a.id): bool(a.enabled) for a in accounts}
        origin_base_cache: dict[int, list[str]] = {}
        origin_healthy_cache: dict[int, bool] = {}

        def _is_healthy(origin_acc_id: int) -> bool:
            if origin_acc_id in origin_healthy_cache:
                return origin_healthy_cache[origin_acc_id]
            has_row = rdb.execute(select(DriveAccountLsdirCache.id).where(DriveAccountLsdirCache.account_id == origin_acc_id).limit(1)).scalars().first()
            if not has_row:
                origin_healthy_cache[origin_acc_id] = False
                return False
            st = drive_account_lsdir_refresh_status.get_status(origin_acc_id, refresh_from_disk=True)
            st_code = str(st.get("status") or "").strip().lower()
            st_err = str(st.get("last_error") or "").lower()
            ok = not (st_code in ("running", "queued", "failed", "interrupted") or "断崖" in st_err or "cliff" in st_err)
            origin_healthy_cache[origin_acc_id] = ok
            return ok

        for rep in rdb.execute(select(MediaReplica).where(MediaReplica.state.in_(("active", "orphaned")))).scalars().all():
            orphan_reason = ""
            if str(rep.state or "") == "orphaned":
                orphan_reason = "media_replicas_orphaned"
            else:
                orig_aid = int(rep.origin_account_id)
                orig_acc = acc_by_id.get(orig_aid)
                if orig_acc is None:
                    orphan_reason = "origin_account_deleted"
                elif _is_healthy(orig_aid):
                    if orig_aid not in origin_base_cache:
                        origin_base_cache[orig_aid] = extract_base_paths(orig_acc)
                    norm_rel = normalize_replica_rel_path(rep.origin_rel_path)
                    cand_fulls = ["/" + norm_rel] + [
                        f"/{str(bp).strip().strip('/')}/{norm_rel}" for bp in origin_base_cache[orig_aid] if str(bp or "").strip().strip("/")
                    ]
                    if rdb.execute(select(DriveAccountLsdirCache.id).where(DriveAccountLsdirCache.account_id == orig_aid, DriveAccountLsdirCache.is_dir.is_(False), DriveAccountLsdirCache.full_path.in_(cand_fulls)).limit(1)).scalars().first() is None:
                        orphan_reason = "origin_missing_in_lsdir"
            if not orphan_reason:
                continue
            snap, blocked = evaluate_remote_replica_for_delete(
                rep, eff_cas_root=eff_cas_root, acc_enabled_map=acc_enabled_map, reason=orphan_reason
            )
            if blocked is not None:
                remote_blocked.append(blocked)
            elif snap is not None:
                remote_reclaimable_bytes += int(snap["file_size"])
                remote_candidates.append(_public_candidate(snap))
                deletable_snaps.append(snap)

    if db is not None:
        _collect(db)
    else:
        with session_scope(bind=session_bind, auto_commit=False) as rdb:
            _collect(rdb)

    if not dry_run and store_dir.exists() and not store_dir.is_symlink() and paths:
        for rel in paths:
            target = resolve_safe_cas_target(store_dir, rel)
            if target is None:
                continue
            try:
                if target.is_file():
                    with lock_for_path(target, eff_cas_root):
                        if target.is_file():
                            target.unlink()
                            deleted += 1
                            adjust_file_count(target, -1)
            except OSError as exc:
                logger.warning("delete orphan cas manifest failed path=%s err=%s", rel, exc)

    if not dry_run and include_remote_replicas and deletable_snaps:
        remote_deleted, remote_reclaimed_bytes, remote_errors, _ = execute_safe_remote_cas_deletes(
            db,
            deletable_snaps,
            trigger="cas_orphan_cleanup",
            reason="CAS 孤儿远端副本清理",
            eff_cas_root=eff_cas_root,
            scrub_err=scrub_err,
            evict_account_path=evict_account_path,
            on_remote_deleted=lambda snap: prune_after_remote_delete(snap, eff_cas_root),
            session_bind=session_bind,
        )

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "include_remote_replicas": bool(include_remote_replicas),
        "orphan_count": len(paths),
        "deleted": deleted,
        "paths": paths[:50],
        "remote_candidate_count": len(remote_candidates),
        "remote_reclaimable_bytes": remote_reclaimable_bytes,
        "remote_candidates": remote_candidates[:100],
        "remote_deleted": remote_deleted,
        "remote_reclaimed_bytes": remote_reclaimed_bytes,
        "remote_blocked": remote_blocked[:50],
        "remote_errors": remote_errors[:20],
        "message": (
            f"[预览] 发现 {len(paths)} 份孤儿 .cas 清单"
            + (f"、{len(remote_candidates)} 个可回收远端副本（{remote_reclaimable_bytes} B）" if include_remote_replicas else "")
            if dry_run
            else f"已安全清理 {deleted} / {len(paths)} 份孤儿 .cas 清单"
            + (f"及 {remote_deleted} / {len(remote_candidates)} 个远端副本" if include_remote_replicas else "")
        ),
    }


def run_delete_single_cas_asset(
    db: Any | None,
    *,
    store_rel_path: str,
    delete_remote_replicas: bool,
    dry_run: bool,
    store_dir: Path,
    lock_for_path: Callable[[Path, str], Any],
    adjust_file_count: Callable[[Path, int], None],
    scrub_err: Callable[..., str],
    evict_account_path: Callable[[int, str], Any],
    clear_cooldown: Callable[[], None],
    session_bind: Any = None,
) -> dict[str, Any]:
    from app.db.session import session_scope

    clean_rel = str(store_rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel or ".." in PurePosixPath(clean_rel).parts or not clean_rel.lower().endswith(".cas"):
        raise ValueError("非法的 CAS 清单相对路径")
    if store_dir.is_symlink():
        raise ValueError("非法的 CAS 存储根目录")
    target = resolve_safe_cas_target(store_dir, clean_rel)
    if target is None or not target.is_file():
        raise ValueError("指定的 CAS 清单不存在、为符号链接或越界")

    try:
        manifest = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug("read cas manifest for single delete failed path=%s err=%s", clean_rel, exc)
        manifest = {}
    sources = [s for s in (manifest.get("sources") or []) if isinstance(s, dict)] if isinstance(manifest, dict) else []
    rel_path = str((manifest or {}).get("rel_path") or clean_rel[:-4]) if isinstance(manifest, dict) else clean_rel[:-4]
    name = str((manifest or {}).get("name") or PurePosixPath(rel_path).name) if isinstance(manifest, dict) else target.name
    norm_rel = normalize_replica_rel_path(rel_path)

    replica_ids_all: list[int] = []
    remote_candidates: list[dict[str, Any]] = []
    remote_blocked: list[dict[str, Any]] = []
    deletable_snaps: list[dict[str, Any]] = []
    remote_reclaimable_bytes = 0
    eff_cas_root = "/cas"
    evict_targets: list[tuple[int, str]] = []

    def _collect(rdb: Any) -> None:
        nonlocal eff_cas_root, remote_reclaimable_bytes
        setting_row = rdb.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
        dl_cfg = load_dl302_config(setting_row) if setting_row is not None else {}
        eff_cas_root = str(dl_cfg.get("cas_root_dir") or "/cas").strip() or "/cas"
        acc_enabled_map = {int(a.id): bool(a.enabled) for a in rdb.execute(select(DriveAccount)).scalars().all()}
        rep_source_keys = {
            (int(s.get("account_id") or 0), str(s.get("fid") or "").strip())
            for s in sources
            if _is_replica_source(s) and int(s.get("account_id") or 0) > 0 and str(s.get("fid") or "").strip()
        }
        for s in sources:
            s_aid, s_path = int(s.get("account_id") or 0), str(s.get("path") or "").strip()
            if s_aid > 0 and s_path:
                evict_targets.append((s_aid, s_path))
        for rep in rdb.execute(select(MediaReplica).where(MediaReplica.state.in_(("active", "orphaned")))).scalars().all():
            if not (
                (int(rep.replica_account_id), str(rep.replica_fid or "").strip()) in rep_source_keys
                or normalize_replica_rel_path(rep.origin_rel_path) == norm_rel
            ):
                continue
            replica_ids_all.append(int(rep.id))
            evict_targets.append((int(rep.replica_account_id), str(rep.replica_path or "")))
            if delete_remote_replicas:
                snap, blocked = evaluate_remote_replica_for_delete(
                    rep, eff_cas_root=eff_cas_root, acc_enabled_map=acc_enabled_map,
                    reason="manual_single_cas_delete", enforce_cas_root_block=True,
                )
                if blocked is not None:
                    remote_blocked.append(blocked)
                elif snap is not None:
                    remote_reclaimable_bytes += int(snap["file_size"])
                    remote_candidates.append(_public_candidate(snap))
                    deletable_snaps.append(snap)

    if db is not None:
        _collect(db)
    else:
        with session_scope(bind=session_bind, auto_commit=False) as rdb:
            _collect(rdb)

    deleted_manifest = False
    remote_deleted = 0
    remote_reclaimed_bytes = 0
    remote_errors: list[str] = []
    replicas_marked_deleted = 0
    if not dry_run:
        with lock_for_path(target, eff_cas_root):
            if target.is_file():
                target.unlink()
                adjust_file_count(target, -1)
                deleted_manifest = True
        marked_remote_ids: set[int] = set()
        if delete_remote_replicas and deletable_snaps:
            remote_deleted, remote_reclaimed_bytes, remote_errors, marked_remote_ids = execute_safe_remote_cas_deletes(
                db, deletable_snaps, trigger="cas_asset_delete", reason="主动删除 CAS 秒传副本",
                eff_cas_root=eff_cas_root, scrub_err=scrub_err, evict_account_path=evict_account_path, session_bind=session_bind,
            )
        remaining_ids = [rid for rid in replica_ids_all if rid not in marked_remote_ids]
        replicas_marked_deleted = len(marked_remote_ids) + mark_replica_ids_deleted(db, remaining_ids, session_bind=session_bind)
        for e_aid, e_path in evict_targets:
            evict_account_path(e_aid, e_path)
        evict_account_path(0, norm_rel)
        clear_cooldown()

    return {
        "ok": True, "dry_run": bool(dry_run), "store_rel_path": clean_rel, "rel_path": rel_path, "name": name,
        "delete_remote_replicas": bool(delete_remote_replicas), "deleted_manifest": deleted_manifest,
        "replica_records_count": len(replica_ids_all), "replicas_marked_deleted": replicas_marked_deleted,
        "remote_candidate_count": len(remote_candidates), "remote_reclaimable_bytes": remote_reclaimable_bytes,
        "remote_candidates": remote_candidates[:100], "remote_deleted": remote_deleted,
        "remote_reclaimed_bytes": remote_reclaimed_bytes, "remote_blocked": remote_blocked[:50], "remote_errors": remote_errors[:20],
        "message": (
            f"[预览] 将移除 1 份本地 .cas 清单与 {len(replica_ids_all)} 条备源台账"
            + (f"、回收 {len(remote_candidates)} 个远端 /cas/ 副本" if delete_remote_replicas else "")
            + "（绝不触碰主盘原片）"
            if dry_run
            else f"已移除本地 .cas 清单与 {replicas_marked_deleted} 条备源台账"
            + (f"，并移入回收站 {remote_deleted} 个远端 /cas/ 副本" if delete_remote_replicas else "")
        ),
    }


def run_remove_cas_backup_account_replicas(
    db: Any | None,
    *,
    account_id: int,
    delete_remote_replicas: bool,
    dry_run: bool,
    store_dir: Path,
    lock_for_path: Callable[[Path, str], Any],
    adjust_file_count: Callable[[Path, int], None],
    atomic_write_json: Callable[[Path, dict[str, Any]], None],
    now_iso: Callable[[], str],
    scrub_err: Callable[..., str],
    evict_account: Callable[[int], Any],
    evict_account_path: Callable[[int, str], Any],
    clear_cooldown: Callable[[], None],
    session_bind: Any = None,
) -> dict[str, Any]:
    from app.db.session import session_scope

    aid = int(account_id or 0)
    if aid <= 0:
        raise ValueError("account_id 必须为正整数")
    eff_cas_root = "/cas"
    acc_name = f"#{aid}"
    acc_drive = ""
    manifests_to_update: list[Path] = []
    manifests_to_remove: list[Path] = []
    preview_paths: list[str] = []
    replica_ids_all: list[int] = []
    remote_candidates: list[dict[str, Any]] = []
    remote_blocked: list[dict[str, Any]] = []
    deletable_snaps: list[dict[str, Any]] = []
    remote_reclaimable_bytes = 0

    def _collect(rdb: Any) -> None:
        nonlocal eff_cas_root, acc_name, acc_drive, remote_reclaimable_bytes
        setting_row = rdb.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
        dl_cfg = load_dl302_config(setting_row) if setting_row is not None else {}
        eff_cas_root = str(dl_cfg.get("cas_root_dir") or "/cas").strip() or "/cas"
        accounts = rdb.execute(select(DriveAccount)).scalars().all()
        acc_enabled_map = {int(a.id): bool(a.enabled) for a in accounts}
        for a in accounts:
            if int(a.id) == aid:
                acc_name = str(a.name or f"#{aid}")
                acc_drive = str(a.drive_type or "")
                break
        if store_dir.exists() and not store_dir.is_symlink():
            store_root = store_dir.resolve()
            for cf in sorted(store_root.rglob("*.cas")):
                try:
                    rel_cf = str(cf.relative_to(store_root)).replace("\\", "/")
                except ValueError as exc:
                    logger.debug("cas relative_to skipped path=%s err=%s", cf, exc)
                    continue
                safe_cf = resolve_safe_cas_target(store_dir, rel_cf)
                if safe_cf is None or not safe_cf.is_file():
                    continue
                try:
                    data = json.loads(safe_cf.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.debug("read cas manifest skip path=%s err=%s", safe_cf, exc)
                    continue
                if not isinstance(data, dict):
                    continue
                sources = [s for s in (data.get("sources") or []) if isinstance(s, dict)]
                if not any(int(s.get("account_id") or 0) == aid and _is_replica_source(s) for s in sources):
                    continue
                kept = [s for s in sources if not (int(s.get("account_id") or 0) == aid and _is_replica_source(s))]
                preview_paths.append(rel_cf)
                # B-1: 只要主盘 origin 健康，即使剩余 0 个备盘也必须保留并更新 .cas（写入 excluded_account_ids），
                # 严禁 unlink() 导致 /dl2/cas/ 404 断播及 cas_automation 判定缺失复活！
                if kept and _has_valid_origin_source(kept):
                    manifests_to_update.append(safe_cf)
                else:
                    manifests_to_remove.append(safe_cf)
        rows = rdb.execute(
            select(MediaReplica).where(MediaReplica.replica_account_id == aid, MediaReplica.state.in_(("active", "orphaned")))
        ).scalars().all()
        for rep in rows:
            replica_ids_all.append(int(rep.id))
            if delete_remote_replicas:
                snap, blocked = evaluate_remote_replica_for_delete(
                    rep, eff_cas_root=eff_cas_root, acc_enabled_map=acc_enabled_map,
                    reason="manual_remove_backup_account", enforce_cas_root_block=True,
                )
                if blocked is not None:
                    remote_blocked.append(blocked)
                elif snap is not None:
                    remote_reclaimable_bytes += int(snap["file_size"])
                    remote_candidates.append(_public_candidate(snap))
                    deletable_snaps.append(snap)

    if db is not None:
        _collect(db)
    else:
        with session_scope(bind=session_bind, auto_commit=False) as rdb:
            _collect(rdb)

    updated_cnt = removed_cnt = remote_deleted = remote_reclaimed_bytes = replicas_marked_deleted = 0
    remote_errors: list[str] = []
    if not dry_run:
        for cf in manifests_to_remove:
            with lock_for_path(cf, eff_cas_root):
                if cf.is_file():
                    cf.unlink()
                    adjust_file_count(cf, -1)
                    removed_cnt += 1
        for cf in manifests_to_update:
            with lock_for_path(cf, eff_cas_root):
                if not cf.is_file():
                    continue
                try:
                    data = json.loads(cf.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.debug("reload cas for backup strip skip path=%s err=%s", cf, exc)
                    continue
                if not isinstance(data, dict):
                    continue
                sources = [s for s in (data.get("sources") or []) if isinstance(s, dict)]
                kept = [s for s in sources if not (int(s.get("account_id") or 0) == aid and _is_replica_source(s))]
                if not kept or not _has_valid_origin_source(kept):
                    cf.unlink()
                    adjust_file_count(cf, -1)
                    removed_cnt += 1
                    continue
                data["sources"] = kept
                data["excluded_account_ids"] = sorted({int(x) for x in (data.get("excluded_account_ids") or []) if int(x or 0) > 0} | {aid})
                data["updated_at"] = now_iso()
                atomic_write_json(cf, data)
                updated_cnt += 1
        marked_remote_ids: set[int] = set()
        if delete_remote_replicas and deletable_snaps:
            remote_deleted, remote_reclaimed_bytes, remote_errors, marked_remote_ids = execute_safe_remote_cas_deletes(
                db, deletable_snaps, trigger="cas_remove_backup_account", reason=f"按备盘移除 CAS 副本 ({acc_name})",
                eff_cas_root=eff_cas_root, scrub_err=scrub_err, evict_account_path=evict_account_path, session_bind=session_bind,
            )
        remaining_ids = [rid for rid in replica_ids_all if rid not in marked_remote_ids]
        replicas_marked_deleted = len(marked_remote_ids) + mark_replica_ids_deleted(db, remaining_ids, session_bind=session_bind)
        evict_account(aid)
        clear_cooldown()

    return {
        "ok": True, "dry_run": bool(dry_run), "account_id": aid, "account_name": acc_name, "drive_type": acc_drive,
        "delete_remote_replicas": bool(delete_remote_replicas),
        "manifests_to_update": len(manifests_to_update), "manifests_to_remove": len(manifests_to_remove),
        "manifests_updated": updated_cnt, "manifests_removed": removed_cnt, "paths": preview_paths[:50],
        "replica_records_count": len(replica_ids_all), "replicas_marked_deleted": replicas_marked_deleted,
        "remote_candidate_count": len(remote_candidates), "remote_reclaimable_bytes": remote_reclaimable_bytes,
        "remote_candidates": remote_candidates[:100], "remote_deleted": remote_deleted,
        "remote_reclaimed_bytes": remote_reclaimed_bytes, "remote_blocked": remote_blocked[:50], "remote_errors": remote_errors[:20],
        "message": (
            f"[预览] 备盘 {acc_name}：更新 {len(manifests_to_update)} 份 / 移除 {len(manifests_to_remove)} 份 .cas、清理 {len(replica_ids_all)} 条台账"
            + (f"、回收 {len(remote_candidates)} 个远端 /cas/ 副本" if delete_remote_replicas else "")
            if dry_run
            else f"已移除备盘 {acc_name}：更新 {updated_cnt} 份 / 移除 {removed_cnt} 份 .cas、清理 {replicas_marked_deleted} 条台账"
            + (f"，并移入回收站 {remote_deleted} 个远端 /cas/ 副本" if delete_remote_replicas else "")
        ),
    }


MAX_CAS_BATCH_DELETE = 200


def run_batch_delete_cas_assets(
    db: Any | None,
    *,
    store_rel_paths: list[str],
    delete_remote_replicas: bool,
    dry_run: bool,
    store_dir: Path,
    lock_for_path: Callable[[Path, str], Any],
    adjust_file_count: Callable[[Path, int], None],
    scrub_err: Callable[..., str],
    evict_account_path: Callable[[int, str], Any],
    clear_cooldown: Callable[[], None],
    session_bind: Any = None,
) -> dict[str, Any]:
    """批量删除多条选中 CAS 资产：空数组严格返回 0 条拒全库、上限 200 条、逐条路径穿越/软链校验与迅雷/光鸭物理强删阻断。"""
    raw_list = list(store_rel_paths or [])
    if not raw_list:
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "delete_remote_replicas": bool(delete_remote_replicas),
            "requested_count": 0,
            "matched_count": 0,
            "deleted_manifests": 0,
            "replica_records_count": 0,
            "replicas_marked_deleted": 0,
            "remote_candidate_count": 0,
            "remote_reclaimable_bytes": 0,
            "remote_candidates": [],
            "remote_deleted": 0,
            "remote_reclaimed_bytes": 0,
            "remote_blocked": [],
            "remote_errors": [],
            "skipped": [],
            "paths": [],
            "message": "未选中任何 CAS 资产，已安全跳过（0 条）",
        }

    deduped: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        raw_str = str(item or "").strip()
        if not raw_str:
            continue
        if raw_str.startswith("/") or raw_str.startswith("\\") or "\\" in raw_str:
            raise ValueError(f"非法的 CAS 清单相对路径：{raw_str}")
        clean_rel = raw_str.replace("\\", "/")
        parts = PurePosixPath(clean_rel).parts
        if not parts or any(part in ("", ".", "..") for part in parts) or not clean_rel.lower().endswith(".cas"):
            raise ValueError(f"非法的 CAS 清单相对路径：{raw_str}")
        if clean_rel not in seen:
            seen.add(clean_rel)
            deduped.append(clean_rel)

    if not deduped:
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "delete_remote_replicas": bool(delete_remote_replicas),
            "requested_count": 0,
            "matched_count": 0,
            "deleted_manifests": 0,
            "replica_records_count": 0,
            "replicas_marked_deleted": 0,
            "remote_candidate_count": 0,
            "remote_reclaimable_bytes": 0,
            "remote_candidates": [],
            "remote_deleted": 0,
            "remote_reclaimed_bytes": 0,
            "remote_blocked": [],
            "remote_errors": [],
            "skipped": [],
            "paths": [],
            "message": "未选中任何有效 CAS 资产，已安全跳过（0 条）",
        }

    if len(deduped) > MAX_CAS_BATCH_DELETE:
        raise ValueError(f"单次批量删除上限为 {MAX_CAS_BATCH_DELETE} 条，请分批操作")
    if store_dir.is_symlink():
        raise ValueError("非法的 CAS 存储根目录")

    valid_rels: list[str] = []
    skipped: list[dict[str, str]] = []
    for rel in deduped:
        target = resolve_safe_cas_target(store_dir, rel)
        if target is None:
            raise ValueError(f"指定的 CAS 清单路径为符号链接或越界：{rel}")
        if not target.is_file():
            skipped.append({"store_rel_path": rel, "reason": "清单文件不存在"})
            continue
        valid_rels.append(rel)

    deleted_manifests = 0
    replica_records_count = 0
    replicas_marked_deleted = 0
    remote_candidate_count = 0
    remote_reclaimable_bytes = 0
    remote_candidates: list[dict[str, Any]] = []
    remote_deleted = 0
    remote_reclaimed_bytes = 0
    remote_blocked: list[dict[str, Any]] = []
    remote_errors: list[str] = []

    for rel in valid_rels:
        res = run_delete_single_cas_asset(
            db,
            store_rel_path=rel,
            delete_remote_replicas=bool(delete_remote_replicas),
            dry_run=bool(dry_run),
            store_dir=store_dir,
            lock_for_path=lock_for_path,
            adjust_file_count=adjust_file_count,
            scrub_err=scrub_err,
            evict_account_path=evict_account_path,
            clear_cooldown=clear_cooldown,
            session_bind=session_bind,
        )
        if res.get("deleted_manifest"):
            deleted_manifests += 1
        replica_records_count += int(res.get("replica_records_count") or 0)
        replicas_marked_deleted += int(res.get("replicas_marked_deleted") or 0)
        remote_candidate_count += int(res.get("remote_candidate_count") or 0)
        remote_reclaimable_bytes += int(res.get("remote_reclaimable_bytes") or 0)
        remote_deleted += int(res.get("remote_deleted") or 0)
        remote_reclaimed_bytes += int(res.get("remote_reclaimed_bytes") or 0)
        if len(remote_candidates) < 100:
            remote_candidates.extend((res.get("remote_candidates") or [])[: 100 - len(remote_candidates)])
        if len(remote_blocked) < 50:
            remote_blocked.extend((res.get("remote_blocked") or [])[: 50 - len(remote_blocked)])
        if len(remote_errors) < 30:
            remote_errors.extend((res.get("remote_errors") or [])[: 30 - len(remote_errors)])

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "delete_remote_replicas": bool(delete_remote_replicas),
        "requested_count": len(deduped),
        "matched_count": len(valid_rels),
        "deleted_manifests": deleted_manifests,
        "replica_records_count": replica_records_count,
        "replicas_marked_deleted": replicas_marked_deleted,
        "remote_candidate_count": remote_candidate_count,
        "remote_reclaimable_bytes": remote_reclaimable_bytes,
        "remote_candidates": remote_candidates,
        "remote_deleted": remote_deleted,
        "remote_reclaimed_bytes": remote_reclaimed_bytes,
        "remote_blocked": remote_blocked,
        "remote_errors": remote_errors,
        "skipped": skipped[:50],
        "paths": valid_rels[:50],
        "message": (
            f"[预演] 将移除 {len(valid_rels)} 份本地 .cas 清单与 {replica_records_count} 条备源台账"
            + (f"、回收 {remote_candidate_count} 个远端 /cas/ 副本" if delete_remote_replicas else "")
            + "（绝不触碰主盘原片）"
            if dry_run
            else f"已批量移除 {deleted_manifests} 份本地 .cas 清单与 {replicas_marked_deleted} 条备源台账"
            + (f"，并移入回收站 {remote_deleted} 个远端 /cas/ 副本" if delete_remote_replicas else "")
        ),
    }
