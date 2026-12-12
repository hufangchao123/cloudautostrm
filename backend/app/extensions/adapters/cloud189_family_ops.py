"""v3.1.0 (WP-1.4): 天翼 189 家庭云空间隔离读取与 >1 GB 大文件换链护栏。

硬红线：
1. 仅当账号显式配置 `storage_space == "family"` 且存在非空 `family_id` 时才进入家庭云空间；
2. 严禁拿个人云 `-11` `fileId` 请求家庭云接口，也严禁在家庭云模式下混调个人云写接口；
3. `> 1 GB`（>= 950 MiB）大文件走家庭云 PC/Open-API 换链；不可直出时严格 Fail-Closed 抛 `RuntimeError`，绝不假绿 400。
"""

from __future__ import annotations

import html
import logging
import time
from typing import Any, Dict, Optional

from app.extensions.adapters.base_adapter import AdapterProtocolError

logger = logging.getLogger(__name__)

_LARGE_FILE_THRESHOLD_BYTES = 950 * 1024 * 1024  # 950 MiB (~1 GB guardrail)
_PERSONAL_ROOT_FID = "-11"


def is_family_storage_space(adapter: Any) -> bool:
    """判定天翼 189 适配器是否显式启用家庭云空间（storage_space=family 且 family_id 非空）。"""
    space = str(getattr(adapter, "_storage_space", "personal") or "personal").strip().lower()
    fam_id = str(getattr(adapter, "_family_id", "") or "").strip()
    return space == "family" and bool(fam_id)


def _extract_189_download_url(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    u = str(payload.get("fileDownloadUrl") or payload.get("downloadUrl") or payload.get("url") or "").strip()
    if not u:
        vo = payload.get("fileDownloadVO") if isinstance(payload.get("fileDownloadVO"), dict) else {}
        u = str(vo.get("fileDownloadUrl") or vo.get("downloadUrl") or vo.get("url") or "").strip()
    if not u:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        u = str(data.get("fileDownloadUrl") or data.get("downloadUrl") or data.get("url") or "").strip()
    if u:
        u = html.unescape(u).strip()
        if u.startswith("//"):
            u = f"https:{u}"
        elif u.startswith("http://"):
            u = f"https://{u[7:]}"
    return u


def _format_api_error(payload: Any, default_msg: str) -> str:
    if not isinstance(payload, dict):
        return default_msg
    return str(
        payload.get("errorMsg")
        or payload.get("res_message")
        or payload.get("msg")
        or payload.get("message")
        or f"{default_msg}(errorCode={payload.get('errorCode')}, res_code={payload.get('res_code')})"
    )


def list_family_dir(adapter: Any, pdir_fid: str, *, max_items: int = 0) -> Dict[str, Any]:
    """天翼家庭云目录列举（严格空间隔离，拒收个人云 -11 fileId）。"""
    fam_id = str(getattr(adapter, "_family_id", "") or "").strip()
    if not fam_id:
        raise RuntimeError("天翼家庭云空间缺少 family_id，无法列举家庭云目录")
    raw_fid = str(pdir_fid or "").strip()
    if raw_fid == _PERSONAL_ROOT_FID:
        raise RuntimeError("天翼家庭云空间隔离：严禁使用个人云根目录 -11 查询家庭云目录")
    folder_id = "" if raw_fid in ("", "0", "/") else raw_fid
    host_url = adapter.get_effective_base_url(adapter.HOST_URL)
    url = f"{host_url}/api/open/family/file/listFiles.action"
    page_size = adapter.get_effective_page_size(200, max_size=500)

    def _fetch_page(page: int, size: int) -> tuple[list[Any], Optional[int], Optional[bool]]:
        params: Dict[str, Any] = {
            "familyId": fam_id,
            "folderId": folder_id,
            "pageNum": page,
            "pageSize": size,
            "fileType": 0,
            "mediaAttr": 0,
            "iconOption": 5,
            "orderBy": "lastOpTime",
            "descending": "true",
            "noCache": str(time.time()),
        }
        j = adapter._request_json("GET", url, params=params, timeout=15)
        if not isinstance(j, dict) or adapter._has_api_error(j):
            raise RuntimeError(f"获取天翼家庭云目录失败: {_format_api_error(j, 'family listFiles error')}")
        fl = j.get("fileListAO")
        if not isinstance(fl, dict):
            raise AdapterProtocolError(
                "protocol_drift: 天翼家庭云列表响应缺少 fileListAO",
                reason="missing_family_fileListAO",
                protocol_drift=True,
            )
        folders = fl.get("folderList") if isinstance(fl.get("folderList"), list) else []
        files = fl.get("fileList") if isinstance(fl.get("fileList"), list) else []
        merged_raw: list[Any] = []
        for fo in folders:
            if isinstance(fo, dict):
                item = dict(fo)
                item["isFolder"] = True
                merged_raw.append(item)
        for fi in files:
            if isinstance(fi, dict):
                item = dict(fi)
                item["isFolder"] = False
                merged_raw.append(item)
        rc = fl.get("count")
        total_hint = int(rc) if isinstance(rc, int) and rc >= 0 else None
        return merged_raw, total_hint, (len(merged_raw) >= size if total_hint is None else None)

    merged = adapter._paginate_by_page(
        _fetch_page,
        convert_item=lambda it: adapter._convert_cloud189_entry(it, is_root=False) if isinstance(it, dict) else None,
        page_size=page_size,
        max_pages=100,
        max_items=max_items,
        drive_label="天翼家庭云目录",
    )
    return {"code": 0, "message": "success", "data": {"list": merged}}


def get_family_download_url(
    adapter: Any,
    file_id: str,
    *,
    user_agent: str = "",
    file_size: int = 0,
) -> str:
    """天翼家庭云直链换取（含空间隔离守卫与 >1 GB PC/Open-API 大文件换链和 Fail-Closed 保护）。"""
    fam_id = str(getattr(adapter, "_family_id", "") or "").strip()
    fid = str(file_id or "").strip()
    if not fam_id:
        raise RuntimeError("天翼家庭云空间缺少 family_id")
    if not fid or fid == _PERSONAL_ROOT_FID:
        raise RuntimeError("天翼家庭云空间隔离：拒绝使用空 fileId 或个人云 -11 查询家庭云直链")

    headers: Dict[str, str] = {}
    if str(user_agent or "").strip():
        headers["User-Agent"] = str(user_agent).strip()

    host_url = adapter.get_effective_base_url(adapter.HOST_URL)
    api_url = getattr(adapter, "API_URL", "https://api.cloud.189.cn")
    is_large = int(file_size or 0) >= _LARGE_FILE_THRESHOLD_BYTES

    def _try_pc_open_family_download() -> tuple[str, str]:
        """PC/Open-API 家庭云大文件换链尝试（支持 >1 GB，绝不混调个人云接口）。"""
        pc_params = {
            "familyId": fam_id,
            "fileId": fid,
            "dt": "1",
            "clientType": getattr(adapter, "OPEN_PC_CLIENT_TYPE", "TELEPC"),
            "version": getattr(adapter, "OPEN_VERSION", "6.2"),
            "channelId": getattr(adapter, "OPEN_CHANNEL_ID", "web_cloud.189.cn"),
            "noCache": str(time.time()),
        }
        try:
            j_pc = adapter._request_json(
                "GET",
                f"{api_url}/open/family/file/getFileDownloadUrl.action",
                params=pc_params,
                headers=headers,
                timeout=20,
            )
            if isinstance(j_pc, dict) and not adapter._has_api_error(j_pc):
                u = _extract_189_download_url(j_pc)
                if u:
                    return u, ""
            return "", _format_api_error(j_pc, "家庭云 PC/Open-API 换链返回空地址")
        except Exception as exc:
            return "", str(exc)

    def _try_web_family_download() -> tuple[str, str]:
        web_params = {
            "familyId": fam_id,
            "fileId": fid,
            "noCache": str(time.time()),
        }
        try:
            j_web = adapter._request_json(
                "GET",
                f"{host_url}/api/open/family/file/getFileDownloadUrl.action",
                params=web_params,
                headers=headers,
                timeout=20,
            )
            if isinstance(j_web, dict) and not adapter._has_api_error(j_web):
                u = _extract_189_download_url(j_web)
                if u:
                    return u, ""
            return "", _format_api_error(j_web, "家庭云 Web 换链失败")
        except Exception as exc:
            return "", str(exc)

    if is_large:
        pc_url, pc_err = _try_pc_open_family_download()
        if pc_url:
            return pc_url
        logger.info("cloud189 家庭云 >1GB PC/Open-API 换链未直接命中，尝试家庭云标准换链 fid=%s err=%s", fid, pc_err)
        web_url, web_err = _try_web_family_download()
        if web_url:
            return web_url
        raise RuntimeError(
            f"天翼家庭云大文件（>=1GB）直链不可用，已按安全策略拒绝假绿回退（pc={pc_err}; web={web_err}）"
        )

    web_url, web_err = _try_web_family_download()
    if web_url:
        return web_url
    # 若因 >1GB 未传 file_size 触发 FileTooLarge/400，再尝试一次 PC/Open-API 家庭云换链
    pc_url, pc_err = _try_pc_open_family_download()
    if pc_url:
        return pc_url
    raise RuntimeError(f"天翼家庭云换链失败（web={web_err}; pc={pc_err}）")
