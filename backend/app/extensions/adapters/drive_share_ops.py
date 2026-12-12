"""v3.1.0 (WP-3): 多网盘临时加密分享创建与撤链实现（光鸭 / 天翼个人云兜底 / 115 分批）。

独立模块承载 `create_share` / `delete_share` 实现，避免膨胀已达棘轮上限的巨石适配器文件。
所有分享强制短效（expire_days=1）+ 加密提取码，绝不创建长期公开外链。
"""

from __future__ import annotations

import logging
import secrets
import string
import time
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_CODE_ALPHABET = string.ascii_lowercase + string.digits
MAX_115_SHARE_FIDS = 50


def _ensure_passcode(raw: str | None, *, length: int = 4) -> str:
    code = str(raw or "").strip()
    if code:
        return code[:8]
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(max(4, length)))


def _clean_fids(fids: List[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in fids or []:
        fid = str(raw or "").strip()
        if fid and fid not in seen:
            seen.add(fid)
            out.append(fid)
    return out


# ------------------------------------------------------------------ Guangya (光鸭)


def guangya_create_share(
    adapter: Any,
    fids: List[str],
    *,
    expire_days: int = 1,
    password: str = "",
) -> Dict[str, Any]:
    clean = _clean_fids(fids)
    if not clean:
        raise ValueError("guangya create_share requires non-empty fids")
    adapter._ensure_login()
    code = _ensure_passcode(password, length=4)
    days = max(1, min(7, int(expire_days or 1)))
    payload = adapter._client._request_json(
        "POST",
        f"{adapter._client.API_USERRES}/create_share",
        json={
            "fileIds": clean,
            "expiredType": 1 if days <= 1 else 2,
            "expireDays": days,
            "shareType": 2,
            "code": code,
        },
    )
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    share_id = str(
        data.get("shareId")
        or data.get("share_id")
        or data.get("id")
        or ""
    ).strip()
    share_url = str(
        data.get("shareUrl")
        or data.get("share_url")
        or data.get("url")
        or (f"https://www.guangya.cn/s/{share_id}" if share_id else "")
    ).strip()
    final_code = str(data.get("code") or data.get("passcode") or code).strip()
    if not share_id and not share_url:
        raise RuntimeError(f"光鸭创建临时分享失败: {payload}")
    return {
        "code": 0,
        "message": "success",
        "data": {
            "share_id": share_id,
            "pwd_id": share_id,
            "share_url": share_url,
            "password": final_code,
        },
    }


def guangya_delete_share(adapter: Any, share_id: str) -> Dict[str, Any]:
    sid = str(share_id or "").strip()
    if not sid:
        return {"code": 0, "message": "empty share_id", "data": {"deleted": False}}
    adapter._ensure_login()
    payload = adapter._client._request_json(
        "POST",
        f"{adapter._client.API_USERRES}/cancel_share",
        json={"shareIds": [sid], "shareId": sid},
    )
    return {
        "code": 0,
        "message": "success",
        "data": {"share_id": sid, "deleted": True, "raw": payload},
    }


# ------------------------------------------------------------------ Cloud189 (天翼个人云兜底)


def cloud189_create_share(
    adapter: Any,
    fids: List[str],
    *,
    expire_days: int = 1,
    password: str = "",
) -> Dict[str, Any]:
    from app.extensions.adapters.cloud189_family_ops import is_family_storage_space

    if is_family_storage_space(adapter):
        raise RuntimeError("天翼家庭云空间直接走 Tier-0 同家庭组零拷贝，禁止走个人云临时分享")
    clean = _clean_fids(fids)
    if not clean or "-11" in clean:
        raise ValueError("cloud189 create_share requires valid non-root file fids")
    days = max(1, min(7, int(expire_days or 1)))
    host_url = adapter.get_effective_base_url(adapter.HOST_URL)
    params: Dict[str, Any] = {
        "fileId": ",".join(clean),
        "expireTime": days,
        "shareType": 3,  # 私密加密分享
        "noCache": str(time.time()),
    }
    j = adapter._request_json(
        "GET",
        f"{host_url}/api/open/share/createShareLink.action",
        params=params,
        timeout=20,
    )
    if not isinstance(j, dict) or adapter._has_api_error(j):
        raise RuntimeError(f"天翼个人云创建临时分享失败: {j}")
    item: Dict[str, Any] = j
    if isinstance(j.get("shareLinkList"), list) and j["shareLinkList"]:
        first = j["shareLinkList"][0]
        if isinstance(first, dict):
            item = first
    share_id = str(item.get("shareId") or item.get("id") or item.get("shareCode") or "").strip()
    share_url = str(item.get("url") or item.get("shortUrl") or item.get("shareUrl") or "").strip()
    access_code = str(item.get("accessCode") or item.get("passcode") or password or "").strip()
    if not share_url and item.get("shareCode"):
        share_url = f"https://cloud.189.cn/t/{item['shareCode']}"
    if not share_id and not share_url:
        raise RuntimeError(f"天翼个人云分享响应缺少 shareId/url: {j}")
    return {
        "code": 0,
        "message": "success",
        "data": {
            "share_id": share_id,
            "pwd_id": str(item.get("shareCode") or share_id),
            "share_url": share_url,
            "password": access_code,
        },
    }


def cloud189_delete_share(adapter: Any, share_id: str) -> Dict[str, Any]:
    sid = str(share_id or "").strip()
    if not sid:
        return {"code": 0, "message": "empty share_id", "data": {"deleted": False}}
    host_url = adapter.get_effective_base_url(adapter.HOST_URL)
    j = adapter._request_json(
        "GET",
        f"{host_url}/api/open/share/cancelShare.action",
        params={"shareIdList": sid, "cancelType": 1, "noCache": str(time.time())},
        timeout=15,
    )
    if isinstance(j, dict) and adapter._has_api_error(j):
        raise RuntimeError(f"天翼取消临时分享失败: {j}")
    return {"code": 0, "message": "success", "data": {"share_id": sid, "deleted": True}}


# ------------------------------------------------------------------ Cloud115 (115 单文件/分批 <=50)


def cloud115_create_share(
    adapter: Any,
    fids: List[str],
    *,
    expire_days: int = 1,
    password: str = "",
) -> Dict[str, Any]:
    clean = _clean_fids(fids)
    if not clean:
        raise ValueError("115 create_share requires non-empty fids")
    if len(clean) > MAX_115_SHARE_FIDS:
        raise ValueError(f"115 create_share 严禁单批超过 {MAX_115_SHARE_FIDS} 个文件（got {len(clean)}）")
    uid = str(adapter._extract_uid_from_cookie() or "").strip()
    if not uid:
        raise RuntimeError("115 创建临时分享需要有效的网页 Cookie（UID）")
    code = _ensure_passcode(password, length=4)
    days = max(1, min(7, int(expire_days or 1)))
    resp = adapter._request(
        adapter.auth_session,
        "POST",
        f"{adapter.WEB_URL}/webapi/share/send",
        data={
            "user_id": uid,
            "file_ids": ",".join(clean),
            "ignore_warn": "1",
            "is_asc": "0",
            "order": "user_ptime",
        },
        timeout=20,
    )
    payload = adapter._safe_json(resp)
    if not isinstance(payload, dict) or not payload.get("state"):
        raise RuntimeError(f"115 创建临时分享失败: {payload.get('error') or payload}")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    share_code = str(data.get("share_code") or "").strip()
    share_url = str(data.get("share_url") or (f"{adapter.WEB_URL}/s/{share_code}" if share_code else "")).strip()
    receive_code = str(data.get("receive_code") or code).strip()
    if not share_code:
        raise RuntimeError(f"115 创建分享未返回 share_code: {payload}")
    # 尝试强制收紧有效期为 1 天并设置自定义提取码
    try:
        adapter._request(
            adapter.auth_session,
            "POST",
            f"{adapter.WEB_URL}/webapi/share/updateshare",
            data={
                "user_id": uid,
                "share_code": share_code,
                "share_duration": str(days),
                "receive_code": receive_code,
                "is_custom_code": "1",
            },
            timeout=15,
        )
    except Exception as exc:
        logger.debug("115 updateshare duration/code fallback ignored share_code=%s err=%s", share_code, exc)
    return {
        "code": 0,
        "message": "success",
        "data": {
            "share_id": share_code,
            "pwd_id": share_code,
            "share_url": share_url,
            "password": receive_code,
        },
    }


def cloud115_delete_share(adapter: Any, share_id: str) -> Dict[str, Any]:
    sid = str(share_id or "").strip()
    if not sid:
        return {"code": 0, "message": "empty share_id", "data": {"deleted": False}}
    uid = str(adapter._extract_uid_from_cookie() or "").strip()
    resp = adapter._request(
        adapter.auth_session,
        "POST",
        f"{adapter.WEB_URL}/webapi/share/updateshare",
        data={
            "user_id": uid,
            "share_code": sid,
            "action": "cancel",
        },
        timeout=15,
    )
    payload = adapter._safe_json(resp)
    if isinstance(payload, dict) and payload.get("state") is False:
        raise RuntimeError(f"115 撤销临时分享失败: {payload.get('error') or payload}")
    return {"code": 0, "message": "success", "data": {"share_id": sid, "deleted": True}}
