"""外部媒体库目标查询与草稿态安全探测辅助服务。"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

logger = logging.getLogger(__name__)
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import (
    is_masked_secret_placeholder,
    is_same_origin,
    is_secret_key,
    mask_secrets,
    merge_preserved_secrets,
    validate_outbound_url,
)
from app.models.media_post import ExternalMediaTarget
from app.schemas.media_post import MASKED_TOKEN
from app.services.media_post import refresh as refresh_service


def list_external_media_targets(db: Session) -> list[ExternalMediaTarget]:
    return list(db.execute(select(ExternalMediaTarget).order_by(ExternalMediaTarget.id.asc())).scalars().all())


def _clean_secret(val: str | None) -> str:
    text = str(val or "").strip()
    if not text or text == MASKED_TOKEN or is_masked_secret_placeholder(text) or "****" in text:
        return ""
    return text


def _decode_extra_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError) as exc:
        logger.debug("decode extra_config_json skipped: %s", exc)
        return {}


def _strip_masked_nested_secrets(obj: Any) -> Any:
    """递归移除 extra_config 中残留的脱敏占位符密钥，防止占位符被当作明文凭据发出。"""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                cleaned[k] = _strip_masked_nested_secrets(v)
            elif is_secret_key(str(k)) and isinstance(v, str) and not _clean_secret(v):
                continue
            else:
                cleaned[k] = v
        return cleaned
    if isinstance(obj, list):
        return [_strip_masked_nested_secrets(x) for x in obj]
    return obj


def _assert_no_cross_origin_nested_secrets(
    prev_obj: Any,
    in_obj: Any,
    *,
    has_in_container: bool,
) -> None:
    """递归检查嵌套 extra_config 中的所有敏感键，禁止跨源改 URL 时省略或凭占位符继承旧密钥。"""
    if isinstance(prev_obj, dict):
        for ek, ev in prev_obj.items():
            if isinstance(ev, (dict, list)):
                child_has = has_in_container and isinstance(in_obj, dict) and (ek in in_obj)
                _assert_no_cross_origin_nested_secrets(
                    ev,
                    in_obj.get(ek) if child_has else None,
                    has_in_container=child_has,
                )
                continue
            if not (is_secret_key(str(ek)) and str(ev or "").strip()):
                continue
            iv = in_obj.get(ek) if (has_in_container and isinstance(in_obj, dict)) else None
            iv_text = "" if iv is None else str(iv).strip()
            if (
                not has_in_container
                or not isinstance(in_obj, dict)
                or ek not in in_obj
                or not _clean_secret(iv_text)
            ):
                raise bad_request(
                    "MEDIA_TARGET_URL_INVALID",
                    "更换媒体库地址后必须重新填写认证凭据（安全策略禁止将已保存密钥发往其他主机）",
                )
    elif isinstance(prev_obj, list):
        for idx, ev in enumerate(prev_obj):
            if isinstance(ev, (dict, list)):
                child_has = has_in_container and isinstance(in_obj, list) and idx < len(in_obj)
                _assert_no_cross_origin_nested_secrets(
                    ev,
                    in_obj[idx] if child_has else None,
                    has_in_container=child_has,
                )


def probe_draft_media_target(
    *,
    kind: str,
    url: str,
    token: str | None = None,
    username: str | None = None,
    password: str | None = None,
    secret: str | None = None,
    api_key: str | None = None,
    path_prefix: str | None = None,
    extra_config: dict[str, Any] | None = None,
    target_id: int | None = None,
) -> dict[str, Any]:
    """新建/编辑草稿态安全探测连接并拉取远端媒体库列表：严格 SSRF 校验、零落库、零覆写存量凭据。"""
    clean_kind = str(kind or "").strip().lower()
    if clean_kind not in ("emby", "plex", "fnv"):
        raise bad_request("media_target_kind_invalid", f"不支持的媒体库类型：{clean_kind}")

    clean_url = str(url or "").strip()
    try:
        validate_outbound_url(clean_url)
    except ValueError as exc:
        raise bad_request("MEDIA_TARGET_URL_INVALID", str(exc)) from exc

    eff_token = _clean_secret(token)
    eff_username = str(username or "").strip()
    eff_password = _clean_secret(password)
    eff_secret = _clean_secret(secret)
    eff_api_key = _clean_secret(api_key)
    eff_extra = dict(extra_config) if isinstance(extra_config, dict) else {}

    # 仅在编辑已有目标且同源（is_same_origin）时只读借用已落库密钥；跨源严禁借用旧密钥（含嵌套 extra_config），且全程只读零写库
    if target_id is not None:
        from app.db.session import session_scope

        with session_scope(auto_commit=False) as db:
            saved = db.get(ExternalMediaTarget, int(target_id))
            if saved is None:
                raise not_found("media_target_not_found", f"媒体库目标不存在：{target_id}")
            saved_extra = _decode_extra_json(getattr(saved, "extra_config_json", None))
            same_origin = bool(saved.url and is_same_origin(clean_url, saved.url))
            if not same_origin:
                if (
                    (not eff_token and saved.token)
                    or (not eff_password and getattr(saved, "password", None))
                    or (not eff_secret and getattr(saved, "secret", None))
                    or (not eff_api_key and getattr(saved, "api_key", None))
                ):
                    raise bad_request(
                        "MEDIA_TARGET_URL_INVALID",
                        "更换媒体库地址后必须重新填写认证凭据（安全策略禁止将已保存密钥发往其他主机）",
                    )
                _assert_no_cross_origin_nested_secrets(
                    saved_extra,
                    eff_extra if isinstance(extra_config, dict) else None,
                    has_in_container=isinstance(extra_config, dict),
                )
                eff_extra = _strip_masked_nested_secrets(eff_extra)
            else:
                if not eff_token and saved.token:
                    eff_token = str(saved.token)
                if not eff_username and getattr(saved, "username", None):
                    eff_username = str(saved.username)
                if not eff_password and getattr(saved, "password", None):
                    eff_password = str(saved.password)
                if not eff_secret and getattr(saved, "secret", None):
                    eff_secret = str(saved.secret)
                if not eff_api_key and getattr(saved, "api_key", None):
                    eff_api_key = str(saved.api_key)
                if saved_extra:
                    merged_base = dict(saved_extra)
                    if eff_extra:
                        merged_base.update(merge_preserved_secrets(eff_extra, saved_extra))
                    eff_extra = merged_base
                else:
                    eff_extra = _strip_masked_nested_secrets(eff_extra)
    else:
        eff_extra = _strip_masked_nested_secrets(eff_extra)

    ephemeral = SimpleNamespace(
        id=0,
        name="draft-probe",
        kind=clean_kind,
        url=clean_url,
        token=eff_token or None,
        username=eff_username or None,
        password=eff_password or None,
        secret=eff_secret or None,
        api_key=eff_api_key or None,
        path_prefix=str(path_prefix or "").strip() or None,
        library_id_or_path=None,
        extra_config_json=json.dumps(eff_extra, ensure_ascii=False) if eff_extra else None,
    )

    probe_res = refresh_service.probe_target(ephemeral)  # type: ignore[arg-type]
    if not probe_res.get("ok"):
        return {
            "ok": False,
            "kind": clean_kind,
            "message": mask_secrets(str(probe_res.get("message") or "连接测试失败")),
            "libraries": [],
            "detail": probe_res.get("detail"),
        }

    lib_res = refresh_service.list_remote_libraries(ephemeral)  # type: ignore[arg-type]
    libraries = lib_res.get("libraries") or []
    msg = lib_res.get("message") if lib_res.get("ok") else probe_res.get("message")
    if lib_res.get("ok") and not msg:
        msg = f"连接成功，已拉取 {len(libraries)} 个远端媒体库"
    return {
        "ok": True,
        "kind": clean_kind,
        "message": mask_secrets(str(msg or "连接成功")),
        "libraries": libraries,
        "detail": probe_res.get("detail"),
    }
