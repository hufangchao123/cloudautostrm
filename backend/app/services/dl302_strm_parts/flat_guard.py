"""v3.2.1: flat 扁平合并模式增量 STRM 安全护栏（跨网盘同名副本删源保护 + 高优主力盘防篡位覆盖）。"""

from __future__ import annotations

import logging
from pathlib import Path
import posixpath
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.strm_manifest_entry import StrmManifestEntry
from app.services.dl302_strm_parts.manifest_store import compute_rel_path_hash, compute_strm_root_key
from app.services.drive_account_lsdir_cache import _escape_like, _normalize_parent_path

logger = logging.getLogger(__name__)


def _parse_strm_rel_parts(rel_strm_path: str, output_subdir: str) -> tuple[str, str, str]:
    rel_raw = str(rel_strm_path or "").strip().replace("\\", "/").lstrip("/")
    norm_sub = str(output_subdir or "").strip().replace("\\", "/").strip("/")
    if norm_sub:
        if rel_raw == norm_sub:
            rel_unscoped = ""
        elif rel_raw.startswith(norm_sub + "/"):
            rel_unscoped = rel_raw[len(norm_sub) + 1 :]
        else:
            rel_unscoped = rel_raw
    else:
        rel_unscoped = rel_raw

    rel_clean = "/" + rel_unscoped.lstrip("/")
    stem_clean = rel_clean[:-5] if rel_clean.lower().endswith(".strm") else rel_clean
    rel_parent = "/" if "/" not in stem_clean.lstrip("/") else stem_clean.rsplit("/", 1)[0]
    file_stem = stem_clean.rsplit("/", 1)[-1]
    return norm_sub, rel_parent, file_stem


def _account_has_video_replica_for_strm(
    db: Session,
    *,
    candidate_acc: DriveAccount,
    config: dict[str, Any],
    norm_sub: str,
    rel_parent: str,
    file_stem: str,
    ext_allowed_fn: Callable[[str, set[str] | None], bool],
) -> bool:
    """检查指定账号在其 STRM 扫描源的 lsdir_cache 中是否仍持有同相对路径视频副本。"""
    from app.services import dl302_strm as strm

    cand_sub = str(strm.extract_dl302_strm_output_subdir(candidate_acc) or "").strip().replace("\\", "/").strip("/")
    if cand_sub != norm_sub:
        return False
    cand_sources = strm.list_account_strm_sources(config, candidate_acc, include_staging=False)
    if not cand_sources:
        return False
    for csrc in cand_sources:
        cb_norm = _normalize_parent_path(csrc.scan_base_path)
        if cb_norm == "/":
            parent_part = rel_parent
        elif rel_parent == "/":
            parent_part = cb_norm
        else:
            parent_part = _normalize_parent_path(f"{cb_norm}/{rel_parent.lstrip('/')}")
        if parent_part == "/":
            path_cond = (DriveAccountLsdirCache.full_path.like("/%")) & (
                ~DriveAccountLsdirCache.full_path.like("/%/%")
            )
        else:
            esc_p = _escape_like(parent_part)
            path_cond = (DriveAccountLsdirCache.full_path.like(f"{esc_p}/%", escape="\\")) & (
                ~DriveAccountLsdirCache.full_path.like(f"{esc_p}/%/%", escape="\\")
            )
        rows = db.execute(
            select(DriveAccountLsdirCache.full_path).where(
                DriveAccountLsdirCache.account_id == int(candidate_acc.id),
                DriveAccountLsdirCache.is_dir.is_(False),
                path_cond,
            )
        ).all()
        for (fp_val,) in rows:
            fp_norm = _normalize_parent_path(str(fp_val or ""))
            if _normalize_parent_path(posixpath.dirname(fp_norm) or "/") != parent_part:
                continue
            if not ext_allowed_fn(fp_norm, csrc.allowed_exts):
                continue
            fp_name = fp_norm.rsplit("/", 1)[-1]
            fp_stem = fp_name.rsplit(".", 1)[0] if "." in fp_name else fp_name
            if fp_stem == file_stem:
                return True
    return False


def flat_other_replica_exists(
    db: Session,
    *,
    account: DriveAccount,
    config: dict[str, Any],
    output_subdir: str,
    rel_strm_path: str,
    ext_allowed_fn: Callable[[str, set[str] | None], bool],
) -> bool:
    """flat 跨网盘融合副本保护：检查全部已启用其他账号（不限 drive_type）是否存在同相对路径视频副本。"""
    try:
        other_accs = list(
            db.scalars(
                select(DriveAccount).where(
                    DriveAccount.enabled.is_(True),
                    DriveAccount.id != int(account.id),
                )
            ).all()
        )
        if not other_accs:
            return False

        norm_sub, rel_parent, file_stem = _parse_strm_rel_parts(rel_strm_path, output_subdir)
        for other_acc in other_accs:
            if _account_has_video_replica_for_strm(
                db,
                candidate_acc=other_acc,
                config=config,
                norm_sub=norm_sub,
                rel_parent=rel_parent,
                file_stem=file_stem,
                ext_allowed_fn=ext_allowed_fn,
            ):
                return True
    except Exception as rep_exc:
        logger.warning("flat replica check failed (fail-closed keep) path=%s err=%s", rel_strm_path, rep_exc)
        return True
    return False


def _extract_aid_from_strm_file(target: Path) -> int | None:
    try:
        disk_url = target.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        logger.debug("flat priority guard read failed path=%s err=%s", target, exc)
        return None
    if not disk_url or "?" not in disk_url:
        return None
    qs = parse_qs(urlparse(disk_url).query)
    raw_aid = (qs.get("aid") or [""])[0].strip()
    if raw_aid.isdigit():
        val = int(raw_aid)
        return val if val > 0 else None
    return None


def _lookup_manifest_account_id(db: Session, *, root: Path, mode: str, safe_rel: str) -> int | None:
    try:
        rkey = compute_strm_root_key(root)
        phash = compute_rel_path_hash(safe_rel)
        val = db.scalar(
            select(StrmManifestEntry.account_id).where(
                StrmManifestEntry.root_key == rkey,
                StrmManifestEntry.mode == str(mode or "independent"),
                StrmManifestEntry.rel_path_hash == phash,
            )
        )
        return int(val) if val is not None and int(val) > 0 else None
    except Exception as exc:
        logger.debug("flat priority guard manifest lookup failed path=%s err=%s", safe_rel, exc)
        return None


def _priority_tuple(acc: DriveAccount) -> tuple[int, int]:
    prio = int(acc.priority) if getattr(acc, "priority", None) is not None else 100
    return (prio, int(acc.id))


def should_skip_flat_overwrite_by_priority(
    db: Session,
    *,
    account: DriveAccount,
    target: Path,
    root: Path,
    mode: str,
    safe_rel: str,
    config: dict[str, Any],
    output_subdir: str,
    ext_allowed_fn: Callable[[str, set[str] | None], bool],
) -> bool:
    """flat 写入防篡位：若目标 .strm 已存在且归属更高优先级已启用主力盘（且该主力盘仍持有视频副本），则低优账号跳过覆盖。"""
    if not target.is_file():
        return False

    owner_id = _extract_aid_from_strm_file(target)
    if owner_id is None:
        owner_id = _lookup_manifest_account_id(db, root=root, mode=mode, safe_rel=safe_rel)
    if owner_id is None or owner_id == int(account.id):
        return False

    owner = db.get(DriveAccount, owner_id)
    if owner is None or not bool(owner.enabled):
        return False
    if not (_priority_tuple(owner) < _priority_tuple(account)):
        return False

    try:
        norm_sub, rel_parent, file_stem = _parse_strm_rel_parts(safe_rel, output_subdir)
        return _account_has_video_replica_for_strm(
            db,
            candidate_acc=owner,
            config=config,
            norm_sub=norm_sub,
            rel_parent=rel_parent,
            file_stem=file_stem,
            ext_allowed_fn=ext_allowed_fn,
        )
    except Exception as exc:
        logger.warning("flat priority owner replica check failed (fail-closed skip) path=%s err=%s", safe_rel, exc)
        return True
