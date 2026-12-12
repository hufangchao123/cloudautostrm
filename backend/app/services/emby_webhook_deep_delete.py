"""v3.3.0 WP-3: Emby + 神医助手（StrmAssistant）`deep.delete` 三端回收站联动引擎。

严守 INV-48 与 NO_SHELL_IMPORT_CORE = 0：
1. 7 元 HMAC 锚点验签（drive + clean_path + aid + fid + pc + sz + url_token），篡改或验签失败一律 Fail-Closed；
2. 经 `DriveAccountLsdirCache.full_path` 反查云盘真实绝对路径（单扫描根相对路径不 404）；
3. 强制固定传参 `require_safe_trash=True, permanent=False, confirm=(not dry_run), sync_strm_delete=False`；
4. 线程锁原子去抖防并发双删，单集删单集、事件 <= 200、O(1) 清理（零 rglob / 零全量重建）；
5. 经白名单桥接 `playback_sync.evict_playback_path_cache()` 驱逐 Go 缓存，绝不直引 Core 内部模块。
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import logging
from pathlib import Path
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.core.net_safety import is_path_within
from app.core.path_utils import escape_like as _escape_like
from app.core.playback_contract import (
    _STRM_DL_RE,
    normalize_dl2_path,
    resolve_dl2_drive_key,
    verify_dl2_anchor,
)
from app.db.session import session_scope
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.strm_manifest_entry import StrmManifestEntry
from app.models.strm_scrape import StrmScrapeItem
from app.services import core_client, drive_trash, operation_logs, playback_sync
from app.services.dl302_strm_parts import manifest_store as mstore
from app.services.storage_mutation_bus import emit_simple_mutation

logger = logging.getLogger(__name__)

MAX_DEEP_DELETE_TARGETS_PER_EVENT = 200
_LOCAL_SIDECAR_SUFFIXES = (".nfo", "-thumb.jpg", "-mediainfo.json", ".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup")
_MOUNT_HEADER_RE_TOKENS = frozenset({"mount paths", "mount paths:", "mount path", "mount path:"})

_RECENT_DELETED_LOCK = threading.Lock()
_RECENT_DELETED: dict[str, float] = {}
_RECENT_EVENTS_LOCK = threading.Lock()
_RECENT_EVENTS: deque[dict[str, Any]] = deque(maxlen=20)


def record_webhook_event(*, event: str, action: str, detail: str, work_path: str = "") -> dict[str, Any]:
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "event": str(event or ""),
        "action": str(action or ""),
        "detail": str(detail or "")[:300],
        "work_path": str(work_path or ""),
    }
    with _RECENT_EVENTS_LOCK:
        _RECENT_EVENTS.appendleft(entry)
    return entry


def list_recent_webhook_events(limit: int = 10) -> list[dict[str, Any]]:
    with _RECENT_EVENTS_LOCK:
        return [dict(x) for x in list(_RECENT_EVENTS)[: max(1, int(limit or 10))]]


def reset_deep_delete_state_for_tests() -> None:
    with _RECENT_DELETED_LOCK:
        _RECENT_DELETED.clear()
    with _RECENT_EVENTS_LOCK:
        _RECENT_EVENTS.clear()


def try_acquire_delete_debounce(key: str, window_seconds: int) -> bool:
    """原子加锁检查并占位去抖键；返回 True 表示获得执行权，False 表示去抖命中应跳过。"""
    if window_seconds <= 0:
        return True
    now = time.time()
    with _RECENT_DELETED_LOCK:
        last = _RECENT_DELETED.get(key, 0.0)
        if now - last < window_seconds:
            return False
        _RECENT_DELETED[key] = now
        if len(_RECENT_DELETED) > 1024:
            cutoff = now - max(window_seconds, 3600)
            for k, ts in list(_RECENT_DELETED.items()):
                if ts < cutoff:
                    _RECENT_DELETED.pop(k, None)
    return True


def _norm_slash(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text


def resolve_emby_webhook_strm_root(db: Session | None) -> Path | None:
    if db is None:
        return None
    from app.services.dl302_strm import load_effective_strm_config

    cfg_strm = load_effective_strm_config(db)
    return Path(str(cfg_strm.get("strm_root_dir") or "/strm"))


def validate_emby_webhook_config_dict(
    payload: dict[str, Any],
    *,
    strm_root: Path | None = None,
) -> dict[str, Any]:
    """严格校验 `emby_webhook` 配置字段（强制 `isinstance(v, bool)` + `path_mappings` 沙箱边界）。"""
    if not isinstance(payload, dict):
        raise ValueError("emby_webhook 配置必须为 JSON 对象")
    out = dict(payload)
    for bkey in ("enabled", "dry_run"):
        if bkey in out and out[bkey] is not None:
            if not isinstance(out[bkey], bool):
                raise ValueError(f"emby_webhook.{bkey} 必须为严格布尔值（true/false），收到：{out[bkey]!r}")

    if "mode" in out and out["mode"] is not None:
        m = str(out["mode"]).strip().lower()
        if m not in ("clean_cache_only", "trash_drive"):
            raise ValueError(f"emby_webhook.mode 不支持的值：{m!r}")
        out["mode"] = m

    if "debounce_seconds" in out and out["debounce_seconds"] is not None:
        ds = out["debounce_seconds"]
        if isinstance(ds, bool) or not isinstance(ds, int) or ds < 0 or ds > 86400:
            raise ValueError(f"emby_webhook.debounce_seconds 必须为 0-86400 整数：{ds!r}")

    if "path_mappings" in out and out["path_mappings"] is not None:
        raw_maps = out["path_mappings"]
        if not isinstance(raw_maps, list):
            raise ValueError("emby_webhook.path_mappings 必须为数组")
        resolved_root = strm_root.resolve() if strm_root is not None else None
        cleaned_maps: list[dict[str, str]] = []
        for idx, row in enumerate(raw_maps):
            if not isinstance(row, dict):
                raise ValueError(f"emby_webhook.path_mappings[{idx}] 必须为对象")
            emby_pre = _norm_slash(str(row.get("emby_prefix") or "")).rstrip("/")
            local_pre = _norm_slash(str(row.get("local_prefix") or "")).rstrip("/")
            if not emby_pre or not local_pre:
                raise ValueError(f"emby_webhook.path_mappings[{idx}] 的 emby_prefix 与 local_prefix 均不能为空")
            if ".." in Path(local_pre).parts:
                raise ValueError(f"emby_webhook.path_mappings[{idx}].local_prefix 禁止包含路径穿越段 '..'")
            if resolved_root is not None:
                cand_resolved = Path(local_pre).resolve()
                if not is_path_within(cand_resolved, resolved_root, strict_child=False):
                    raise ValueError(
                        f"emby_webhook.path_mappings[{idx}].local_prefix（{local_pre}）越界于 STRM 根目录（{resolved_root}）之外"
                    )
            cleaned_maps.append({"emby_prefix": emby_pre, "local_prefix": local_pre})
        out["path_mappings"] = cleaned_maps
    return out


def parse_deep_delete_targets(payload: dict[str, Any]) -> list[str]:
    """从神医助手 `deep.delete` 回调提取全部待删目标（Mount Paths + Item.Path + MediaSources[].Path），上限 200。"""
    targets: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        s = str(val or "").strip()
        if not s or s in seen or len(targets) >= MAX_DEEP_DELETE_TARGETS_PER_EVENT:
            return
        seen.add(s)
        targets.append(s)

    desc = str((payload or {}).get("Description") or "").strip()
    if desc:
        in_mount_section = False
        for raw_line in desc.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            low = line.lower().rstrip("：:")
            if low in ("mount paths", "mount path", "挂载路径", "路径"):
                in_mount_section = True
                continue
            if line.lower().startswith(("mount paths:", "mount path:")):
                in_mount_section = True
                rest = line.split(":", 1)[1].strip()
                if rest:
                    _add(rest)
                continue
            if in_mount_section or line.lower().startswith(("http://", "https://")) or "/dl2/" in line or line.lower().endswith(".strm"):
                # 跳过明显的其他标题行（如 `Delete Paths:` 无路径内容）
                if line.endswith(":") and "://" not in line:
                    continue
                _add(line)

    item = (payload or {}).get("Item")
    if isinstance(item, dict):
        for ms in item.get("MediaSources") or []:
            if isinstance(ms, dict) and ms.get("Path"):
                _add(ms.get("Path"))
        if item.get("Path"):
            _add(item.get("Path"))
    if (payload or {}).get("Path"):
        _add(payload.get("Path"))
    return targets


def verify_and_extract_dl2_anchor(url: str, *, url_token: str | None) -> dict[str, Any] | None:
    """从 `/dl2/` 或 `/dl/` URL 解析并恒定时间校验 7 元 HMAC 锚点；篡改或缺失一律 Fail-Closed 返回 None。"""
    raw = str(url or "").strip()
    if not raw:
        return None
    m = _STRM_DL_RE.search(raw)
    if not m:
        return None
    drive_key = resolve_dl2_drive_key(m.group(1))
    encoded_path = m.group(2)
    clean_path = normalize_dl2_path(unquote(encoded_path), decode=False)
    if not drive_key or not clean_path:
        return None

    parsed = urlparse(raw)
    qs = parse_qs(parsed.query or "", keep_blank_values=False)

    def _q(name: str) -> str | None:
        vals = qs.get(name)
        return str(vals[0]).strip() if vals else None

    vfid, vpc, vaid, vsz, verified_ok = verify_dl2_anchor(
        drive_key=drive_key,
        clean_path=clean_path,
        fid=_q("fid"),
        pick_code=_q("pc"),
        account_id=_q("aid"),  # type: ignore[arg-type]
        file_size=_q("sz"),  # type: ignore[arg-type]
        sig=_q("sig"),
        url_token=url_token,
    )
    if not verified_ok or not vfid or not vaid:
        return None
    return {
        "drive_key": drive_key,
        "clean_path": clean_path,
        "fid": vfid,
        "pick_code": vpc,
        "account_id": int(vaid),
        "file_size": int(vsz),
    }


def _path_suffix_matches(full_path: str, clean_path: str) -> bool:
    fp = "/" + _norm_slash(full_path).strip("/")
    cp = "/" + _norm_slash(clean_path).strip("/")
    return fp == cp or fp.endswith(cp)


def resolve_cloud_full_path_from_cache(
    db: Session,
    *,
    account_id: int,
    fid: str,
    clean_path: str,
) -> tuple[str, str, str] | None:
    """按 `(account_id, fid)` 反查 `DriveAccountLsdirCache.full_path` 并校验非目录与后缀一致（未命中 Fail-Closed）。"""
    row = db.execute(
        select(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.fid == str(fid),
            DriveAccountLsdirCache.is_dir.is_(False),
        )
    ).scalars().first()
    if row is None or not row.full_path:
        return None
    if not _path_suffix_matches(str(row.full_path), clean_path):
        return None
    acc = db.get(DriveAccount, int(account_id))
    if acc is None:
        return None
    return str(row.full_path), str(acc.name or ""), str(acc.drive_type or "")


def _map_local_strm_path(raw_path: str, *, strm_root: Path, path_mappings: list[dict[str, Any]]) -> Path | None:
    resolved_root = strm_root.resolve()
    norm_raw = _norm_slash(raw_path)
    if not norm_raw:
        return None
    for m in path_mappings or ():
        if not isinstance(m, dict):
            continue
        emby_pre = _norm_slash(str(m.get("emby_prefix") or "")).rstrip("/")
        local_pre = _norm_slash(str(m.get("local_prefix") or "")).rstrip("/")
        if emby_pre and local_pre and (norm_raw == emby_pre or norm_raw.startswith(emby_pre + "/")):
            tail = norm_raw[len(emby_pre) :].lstrip("/")
            cand = (Path(local_pre) / tail).resolve()
            if is_path_within(cand, resolved_root, strict_child=True):
                return cand
    try:
        cand = Path(raw_path).resolve()
        if is_path_within(cand, resolved_root, strict_child=True):
            return cand
    except OSError as exc:
        logger.debug("emby_webhook map local strm path skipped raw=%s err=%s", raw_path, exc)
        return None
    return None


def _resolve_target_via_db_manifest(
    db: Session,
    *,
    rel_strm_path: str,
    strm_root: Path,
    strm_mode: str,
) -> dict[str, Any] | None:
    """神医已先删本地 `.strm` 时，通过 `StrmManifestEntry` + `DriveAccountLsdirCache` 唯一匹配反查（>1 条歧义跳过）。"""
    rel_norm = _norm_slash(rel_strm_path).lstrip("/")
    if not rel_norm.lower().endswith(".strm"):
        return None
    root_key = mstore.compute_strm_root_key(strm_root)
    rhash = mstore.compute_rel_path_hash(rel_norm)
    entry = db.execute(
        select(StrmManifestEntry).where(
            StrmManifestEntry.root_key == root_key,
            StrmManifestEntry.mode == str(strm_mode or "independent").strip().lower(),
            StrmManifestEntry.rel_path_hash == rhash,
        )
    ).scalars().first()
    if entry is None:
        return None

    rel_stem = "/" + rel_norm[:-5].lstrip("/")
    esc = _escape_like(rel_stem)
    rows = (
        db.execute(
            select(DriveAccountLsdirCache)
            .where(
                DriveAccountLsdirCache.is_dir.is_(False),
                DriveAccountLsdirCache.full_path.like(f"%{esc}.%", escape="\\"),
            )
            .limit(10)
        )
        .scalars()
        .all()
    )
    matched = [r for r in rows if Path(str(r.full_path or "")).with_suffix("").as_posix().lower().endswith(rel_stem.lower())]
    if len(matched) != 1:
        return {"ambiguous": len(matched) > 1, "rel_strm": rel_norm}
    row = matched[0]
    acc = db.get(DriveAccount, int(row.account_id))
    if acc is None:
        return None
    return {
        "account_id": int(row.account_id),
        "account_name": str(acc.name or ""),
        "drive_type": str(acc.drive_type or ""),
        "drive_key": resolve_dl2_drive_key(str(acc.drive_type or "")),
        "fid": str(row.fid or ""),
        "cloud_full_path": str(row.full_path),
        "clean_path": str(row.full_path).lstrip("/"),
        "rel_strm": rel_norm,
    }


def _cleanup_local_strm_and_empty_parents(strm_path: Path | None, *, strm_root: Path) -> int:
    """O(1) 清理单个 `.strm` + 同 stem 侧车并向上清理空季/空作品目录（严守 `strict_child=True`，零 rglob）。"""
    if strm_path is None:
        return 0
    resolved_root = strm_root.resolve()
    try:
        resolved_strm = strm_path.resolve()
    except OSError as exc:
        logger.debug("emby_webhook resolve local strm skipped path=%s err=%s", strm_path, exc)
        return 0
    if not is_path_within(resolved_strm, resolved_root, strict_child=True):
        return 0
    removed = 0
    try:
        if resolved_strm.is_file() and not resolved_strm.is_symlink():
            resolved_strm.unlink()
            removed = 1
        stem = resolved_strm.stem
        parent = resolved_strm.parent
        for suf in _LOCAL_SIDECAR_SUFFIXES:
            side = parent / f"{stem}{suf}"
            if side.is_file() and not side.is_symlink():
                side.unlink()
        cur = parent
        for _ in range(4):
            if not is_path_within(cur, resolved_root, strict_child=True):
                break
            try:
                if any(cur.iterdir()):
                    break
                cur.rmdir()
            except OSError as exc:
                logger.debug("emby_webhook rmdir skipped dir=%s err=%s", cur, exc)
                break
            cur = cur.parent
    except OSError as exc:
        logger.debug("deep.delete local strm cleanup skipped path=%s err=%s", strm_path, exc)
    return removed


def _cleanup_db_for_target(
    db: Session,
    *,
    strm_root: Path,
    strm_mode: str,
    rel_strm: str | None,
    account_id: int | None,
    fid: str | None,
    cloud_full_path: str | None,
) -> dict[str, int]:
    counts = {"manifest": 0, "lsdir": 0, "monitor": 0, "scrape": 0, "replicas": 0}
    if rel_strm:
        counts["manifest"] = mstore.delete_manifest_entries(
            db, root_dir=strm_root, mode=strm_mode, rel_paths=[rel_strm]
        )
        rel_clean = _norm_slash(rel_strm).lstrip("/")
        sc_conds = [StrmScrapeItem.rel_path == rel_clean]
        if fid:
            sc_conds.append(StrmScrapeItem.source_fid == str(fid))
        res_sc = db.execute(delete(StrmScrapeItem).where(or_(*sc_conds)))
        counts["scrape"] = int(getattr(res_sc, "rowcount", 0) or 0)
    elif fid:
        res_sc = db.execute(delete(StrmScrapeItem).where(StrmScrapeItem.source_fid == str(fid)))
        counts["scrape"] = int(getattr(res_sc, "rowcount", 0) or 0)
    if account_id and fid:
        res_ls = db.execute(
            delete(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.fid == str(fid),
            )
        )
        counts["lsdir"] = int(getattr(res_ls, "rowcount", 0) or 0)
        res_mf = db.execute(delete(MonitorFileRecord).where(MonitorFileRecord.fid == str(fid)))
        counts["monitor"] = int(getattr(res_mf, "rowcount", 0) or 0)
    if account_id and cloud_full_path:
        counts["replicas"] = core_client.mark_media_replicas_orphaned(
            db, account_id=int(account_id), rel_paths=[cloud_full_path]
        )
    return counts


def _inspect_single_target(
    db: Session,
    raw_target: str,
    *,
    strm_root: Path,
    strm_mode: str,
    path_mappings: list[dict[str, Any]],
    url_token: str | None,
) -> dict[str, Any]:
    target = str(raw_target or "").strip()
    if _STRM_DL_RE.search(target):
        anchor = verify_and_extract_dl2_anchor(target, url_token=url_token)
        if anchor is None:
            return {"status": "anchor_missing_or_unmapped", "raw": target}
        resolved = resolve_cloud_full_path_from_cache(
            db,
            account_id=anchor["account_id"],
            fid=anchor["fid"],
            clean_path=anchor["clean_path"],
        )
        if resolved is None:
            return {"status": "anchor_missing_or_unmapped", "raw": target, "drive_key": anchor["drive_key"], "clean_path": anchor["clean_path"]}
        cloud_full_path, account_name, drive_type = resolved
        return {
            "status": "resolved",
            "raw": target,
            "account_id": anchor["account_id"],
            "account_name": account_name,
            "drive_type": drive_type,
            "drive_key": anchor["drive_key"],
            "fid": anchor["fid"],
            "clean_path": anchor["clean_path"],
            "cloud_full_path": cloud_full_path,
            "local_strm": None,
            "rel_strm": None,
        }

    # Channel B: 本地路径
    local_cand = _map_local_strm_path(target, strm_root=strm_root, path_mappings=path_mappings)
    if local_cand is None:
        return {"status": "outside_strm_root", "raw": target}
    rel_strm = local_cand.relative_to(strm_root.resolve()).as_posix()
    if local_cand.is_file() and not local_cand.is_symlink() and local_cand.suffix.lower() == ".strm":
        first_url = ""
        try:
            with open(local_cand, "r", encoding="utf-8", errors="ignore") as fp:
                for line in fp:
                    s = line.strip()
                    if s:
                        first_url = s
                        break
        except OSError:
            first_url = ""
        if first_url and _STRM_DL_RE.search(first_url):
            anchor = verify_and_extract_dl2_anchor(first_url, url_token=url_token)
            if anchor is not None:
                resolved = resolve_cloud_full_path_from_cache(
                    db, account_id=anchor["account_id"], fid=anchor["fid"], clean_path=anchor["clean_path"]
                )
                if resolved is not None:
                    cloud_full_path, account_name, drive_type = resolved
                    return {
                        "status": "resolved",
                        "raw": target,
                        "account_id": anchor["account_id"],
                        "account_name": account_name,
                        "drive_type": drive_type,
                        "drive_key": anchor["drive_key"],
                        "fid": anchor["fid"],
                        "clean_path": anchor["clean_path"],
                        "cloud_full_path": cloud_full_path,
                        "local_strm": local_cand,
                        "rel_strm": rel_strm,
                    }
        return {"status": "anchor_missing_or_unmapped", "raw": target, "local_strm": local_cand, "rel_strm": rel_strm}

    # .strm 已被神医提前删掉：通过 manifest + lsdir 唯一匹配
    via_db = _resolve_target_via_db_manifest(db, rel_strm_path=rel_strm, strm_root=strm_root, strm_mode=strm_mode)
    if via_db is None or via_db.get("ambiguous"):
        return {
            "status": "ambiguous_skip" if (via_db and via_db.get("ambiguous")) else "anchor_missing_or_unmapped",
            "raw": target,
            "local_strm": local_cand,
            "rel_strm": rel_strm,
        }
    return {**via_db, "status": "resolved", "raw": target, "local_strm": local_cand}


def _write_deep_delete_op_log(
    db: Session | None,
    *,
    action: str,
    total_targets: int,
    summary: str,
    mode: str,
    dry_run: bool,
    processed_details: list[dict[str, Any]],
    skipped_reasons: list[str],
) -> None:
    try:
        def _log_op(sess: Session) -> None:
            operation_logs.write_operation_log(
                sess,
                module="emby_webhook",
                action="deep.delete",
                status="success" if action != "skipped" else "skipped",
                trigger="emby_webhook",
                target_type="emby_deep_delete",
                target_id=str(total_targets),
                target_name="Emby deep.delete",
                summary=summary,
                detail={"mode": mode, "dry_run": dry_run, "items": processed_details[:20], "skipped": skipped_reasons[:20]},
            )
            sess.commit()

        if db is not None:
            _log_op(db)
        else:
            with session_scope() as s_log:
                _log_op(s_log)
    except Exception as exc:
        logger.debug("deep.delete operation log skipped: %s", exc)


def _execute_target_cleanup_stage3(
    db: Session | None,
    *,
    info: dict[str, Any],
    strm_root: Path,
    strm_mode: str,
) -> int:
    cleaned = _cleanup_local_strm_and_empty_parents(info.get("local_strm"), strm_root=strm_root)
    st = info.get("status")
    aid = info.get("account_id")
    fid = info.get("fid")
    cloud_path = info.get("cloud_full_path")
    drive_key = str(info.get("drive_key") or "")
    clean_path = str(info.get("clean_path") or "")

    def _stage3_db(sess: Session) -> dict[str, int]:
        return _cleanup_db_for_target(
            sess,
            strm_root=strm_root,
            strm_mode=strm_mode,
            rel_strm=info.get("rel_strm"),
            account_id=aid if st == "resolved" else None,
            fid=fid if st == "resolved" else None,
            cloud_full_path=cloud_path if st == "resolved" else None,
        )

    if db is not None:
        _stage3_db(db)
        db.commit()
    else:
        with session_scope() as s3:
            _stage3_db(s3)
            s3.commit()

    if st == "resolved" and aid and cloud_path:
        core_client.notify_cas_source_lifecycle_change(event="delete", account_id=int(aid), rel_paths=[str(cloud_path)])
        if drive_key and clean_path:
            playback_sync.evict_playback_path_cache(drive_key=drive_key, clean_path=clean_path)
        emit_simple_mutation(
            source="emby_webhook",
            ops=["delete"],
            paths=[str(cloud_path)],
            strm_rel_paths=[str(info["rel_strm"])] if info.get("rel_strm") else [],
            account_id=int(aid),
            account_name=str(info.get("account_name") or ""),
            drive_type=str(info.get("drive_type") or ""),
            rebuild_strm=False,
            refresh_media=False,
            wake_monitor=False,
        )
    return cleaned


def _reverse_lookup_local_strm_for_channel_a(
    db: Session,
    *,
    strm_root: Path,
    strm_mode: str,
    account_id: int | None,
    fid: str | None,
    clean_path: str,
    cloud_full_path: str,
) -> tuple[Path | None, str | None]:
    """纯通道 A（`/dl2/` URL 回调）O(1) 反查对应本地 `.strm` 与 `rel_strm`（严守 `strict_child=True`）。"""
    resolved_root = strm_root.resolve()
    mode_norm = str(strm_mode or "independent").strip().lower()
    root_key = mstore.compute_strm_root_key(strm_root)

    def _safe_local(rel_path: str) -> tuple[Path, str] | None:
        rel_norm = _norm_slash(rel_path).lstrip("/")
        if not rel_norm or not rel_norm.lower().endswith(".strm"):
            return None
        if ".." in Path(rel_norm).parts:
            return None
        try:
            cand = (resolved_root / rel_norm).resolve()
        except OSError as exc:
            logger.debug("emby_webhook channel_a resolve skipped rel=%s err=%s", rel_norm, exc)
            return None
        if not is_path_within(cand, resolved_root, strict_child=True):
            return None
        return cand, rel_norm

    candidates: list[str] = []
    for raw_p in (clean_path, cloud_full_path):
        norm_p = _norm_slash(raw_p).lstrip("/")
        if not norm_p:
            continue
        rel_strm = Path(norm_p).with_suffix(".strm").as_posix().lstrip("/")
        if rel_strm and rel_strm not in candidates:
            candidates.append(rel_strm)

    # 1) O(1) 哈希精确查 StrmManifestEntry
    for rel_cand in candidates:
        rhash = mstore.compute_rel_path_hash(rel_cand)
        entry = db.execute(
            select(StrmManifestEntry).where(
                StrmManifestEntry.root_key == root_key,
                StrmManifestEntry.mode == mode_norm,
                StrmManifestEntry.rel_path_hash == rhash,
            )
        ).scalars().first()
        if entry is not None:
            safe = _safe_local(str(entry.rel_path or rel_cand))
            if safe is not None:
                return safe

    # 2) 按 source_fid O(1) 反查 StrmScrapeItem
    if fid:
        scrape_rows = (
            db.execute(
                select(StrmScrapeItem.rel_path)
                .where(StrmScrapeItem.source_fid == str(fid))
                .limit(5)
            )
            .scalars()
            .all()
        )
        valid_scrape = [res for rp in scrape_rows if rp and (res := _safe_local(str(rp))) is not None]
        if len(valid_scrape) == 1:
            return valid_scrape[0]

    # 3) 带盘/账号前缀的 STRM：按 account_id + 后缀唯一匹配 StrmManifestEntry（>1 条歧义 Fail-Closed）
    if account_id and candidates:
        base_rel = candidates[0]
        esc = _escape_like(base_rel)
        m_rows = (
            db.execute(
                select(StrmManifestEntry.rel_path)
                .where(
                    StrmManifestEntry.root_key == root_key,
                    StrmManifestEntry.mode == mode_norm,
                    StrmManifestEntry.account_id == int(account_id),
                    StrmManifestEntry.rel_path.like(f"%{esc}", escape="\\"),
                )
                .limit(10)
            )
            .scalars()
            .all()
        )
        matched_m: list[tuple[Path, str]] = []
        suffix_l = "/" + base_rel.lower()
        for rp in m_rows:
            norm_rp = _norm_slash(str(rp or "")).lstrip("/")
            if norm_rp.lower() == base_rel.lower() or ("/" + norm_rp.lower()).endswith(suffix_l):
                safe = _safe_local(norm_rp)
                if safe is not None:
                    matched_m.append(safe)
        if len(matched_m) == 1:
            return matched_m[0]

    # 4) O(1) 磁盘直查候选路径（兼容无 manifest 场景）
    for rel_cand in candidates:
        safe = _safe_local(rel_cand)
        if safe is not None and safe[0].is_file() and not safe[0].is_symlink():
            return safe

    return None, None


def _coalesce_inspected_targets(
    db: Session,
    inspected: list[dict[str, Any]],
    *,
    strm_root: Path,
    strm_mode: str,
) -> list[dict[str, Any]]:
    """单事件内归并同源 `(account_id, fid or cloud_full_path)` 目标，合并通道 B 的本地 `.strm` 并为纯通道 A 反查本地路径。"""
    coalesced: list[dict[str, Any]] = []
    by_cloud_key: dict[tuple[int, str], dict[str, Any]] = {}

    for item in inspected:
        st = item.get("status")
        aid = item.get("account_id")
        cloud_ident = str(item.get("fid") or item.get("cloud_full_path") or "").strip()
        if st == "resolved" and aid and cloud_ident:
            ckey = (int(aid), cloud_ident)
            existing = by_cloud_key.get(ckey)
            if existing is not None:
                if existing.get("local_strm") is None and item.get("local_strm") is not None:
                    existing["local_strm"] = item["local_strm"]
                if not existing.get("rel_strm") and item.get("rel_strm"):
                    existing["rel_strm"] = item["rel_strm"]
                continue
            merged = dict(item)
            by_cloud_key[ckey] = merged
            coalesced.append(merged)
        else:
            coalesced.append(item)

    for entry in coalesced:
        if entry.get("status") != "resolved":
            continue
        if entry.get("local_strm") is not None and entry.get("rel_strm"):
            continue
        found_local, found_rel = _reverse_lookup_local_strm_for_channel_a(
            db,
            strm_root=strm_root,
            strm_mode=strm_mode,
            account_id=entry.get("account_id"),
            fid=entry.get("fid"),
            clean_path=str(entry.get("clean_path") or ""),
            cloud_full_path=str(entry.get("cloud_full_path") or ""),
        )
        if found_local is not None and entry.get("local_strm") is None:
            entry["local_strm"] = found_local
        if found_rel and not entry.get("rel_strm"):
            entry["rel_strm"] = found_rel
    return coalesced


def handle_deep_delete_event(
    db: Session | None,
    payload: dict[str, Any],
    *,
    cfg: dict[str, Any],
    strm_root: Path,
    strm_mode: str,
    url_token: str | None,
) -> dict[str, Any]:
    """三段短会话执行 `deep.delete`（单集删单集、O(1) 清理、永不做物理强删）。"""
    raw_targets = parse_deep_delete_targets(payload)
    if not raw_targets:
        record_webhook_event(event="deep.delete", action="ignored", detail="deep.delete 回调缺少可解析目标路径")
        return {"ok": True, "action": "ignored", "reason": "deep.delete 回调缺少可解析目标路径"}

    mode = str(cfg.get("mode") or "clean_cache_only").strip().lower()
    dry_run = bool(cfg.get("dry_run", False))
    debounce_s = int(cfg.get("debounce_seconds") or 0)
    path_mappings = cfg.get("path_mappings") if isinstance(cfg.get("path_mappings"), list) else []

    def _stage1_inspect(sess: Session) -> list[dict[str, Any]]:
        raw_inspected = [
            _inspect_single_target(
                sess, t, strm_root=strm_root, strm_mode=strm_mode, path_mappings=path_mappings, url_token=url_token
            )
            for t in raw_targets
        ]
        return _coalesce_inspected_targets(sess, raw_inspected, strm_root=strm_root, strm_mode=strm_mode)

    if db is not None:
        inspected = _stage1_inspect(db)
    else:
        with session_scope() as s1:
            inspected = _stage1_inspect(s1)

    trashed_count = cleaned_local = debounced_count = 0
    skipped_reasons: list[str] = []
    processed_details: list[dict[str, Any]] = []

    for info in inspected:
        st = info.get("status")
        aid = info.get("account_id")
        fid = info.get("fid")
        cloud_path = info.get("cloud_full_path")

        if st == "resolved" and aid:
            if not try_acquire_delete_debounce(f"file:{aid}:{fid or cloud_path}", debounce_s):
                debounced_count += 1
                processed_details.append({"target": info.get("raw"), "action": "debounced"})
                continue

        cloud_trashed = False
        if mode == "trash_drive":
            if st != "resolved" or not aid or not cloud_path:
                skipped_reasons.append(str(st or "anchor_missing_or_unmapped"))
                processed_details.append({"target": info.get("raw"), "action": "skipped_cloud", "reason": st})
            else:
                try:
                    def _do_trash(sess: Session) -> dict[str, Any]:
                        return drive_trash.trash_drive_files(
                            sess,
                            account_id=int(aid),
                            paths=[str(cloud_path)],
                            dry_run=dry_run,
                            permanent=False,
                            confirm=(not dry_run),
                            require_safe_trash=True,
                            sync_strm_delete=False,
                            deleted_by="emby_webhook",
                            reason="Emby deep.delete 三端回收站联动",
                            trigger="emby_webhook",
                        )

                    if db is not None:
                        _do_trash(db)
                    else:
                        with session_scope() as s2:
                            _do_trash(s2)
                    cloud_trashed = True
                    trashed_count += 1
                except Exception as exc:
                    skipped_reasons.append(f"cloud_trash_error:{exc}")
                    processed_details.append({"target": cloud_path, "action": "cloud_failed", "reason": str(exc)[:200]})
                    continue

        if not dry_run:
            cleaned_local += _execute_target_cleanup_stage3(db, info=info, strm_root=strm_root, strm_mode=strm_mode)
        processed_details.append(
            {"target": cloud_path or info.get("raw"), "action": "trashed" if cloud_trashed else "cleaned_local"}
        )

    action = (
        "debounced"
        if debounced_count == len(inspected)
        else ("deleted" if trashed_count > 0 else ("cleaned_local" if cleaned_local > 0 or mode == "clean_cache_only" else "skipped"))
    )
    summary = (
        f"deep.delete({'预演' if dry_run else mode})：总目标 {len(inspected)}，"
        f"云盘回收站 {trashed_count}，本地清 {cleaned_local}，去抖 {debounced_count}"
        + (f"，跳过 {len(skipped_reasons)}" if skipped_reasons else "")
    )
    record_webhook_event(event="deep.delete", action=action, detail=summary)
    _write_deep_delete_op_log(
        db, action=action, total_targets=len(inspected), summary=summary, mode=mode,
        dry_run=dry_run, processed_details=processed_details, skipped_reasons=skipped_reasons,
    )
    return {
        "ok": True, "action": action, "event": "deep.delete", "mode": mode, "dry_run": dry_run,
        "total_targets": len(inspected), "trashed_count": trashed_count, "removed_strm": cleaned_local,
        "debounced_count": debounced_count, "skipped_reasons": skipped_reasons, "message": summary,
    }
