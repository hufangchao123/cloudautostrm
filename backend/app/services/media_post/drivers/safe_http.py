"""媒体库驱动统一安全出网 HTTP 请求辅助模块（逐跳 SSRF 校验 + 跨源剥除认证头）。"""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin

import requests

from app.core.net_safety import is_same_origin, validate_outbound_url

_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-emby-token",
        "x-plex-token",
        "cookie",
        "authx",
    }
)
_REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})


def _strip_sensitive_headers(headers: dict[str, Any] | None) -> dict[str, Any]:
    if not headers:
        return {}
    return {k: v for k, v in headers.items() if str(k).strip().lower() not in _SENSITIVE_REDIRECT_HEADERS}


def safe_media_request(
    method: str,
    url: str,
    *,
    session: requests.Session | None = None,
    headers: dict[str, Any] | None = None,
    params: Any = None,
    data: Any = None,
    json: Any = None,
    timeout: float | tuple[float, float] = 15,
    max_redirects: int = 5,
    **kwargs: Any,
) -> requests.Response:
    """发送媒体库外发 HTTP 请求：严禁 requests 自动重定向，逐跳做 SSRF 校验并在跨源跳转时剥除认证头与会话 Cookie。"""
    cur_method = str(method or "GET").upper()
    cur_url = str(url or "").strip()
    validate_outbound_url(cur_url)

    cur_headers = dict(headers) if headers else {}
    cur_params = params
    cur_data = data
    cur_json = json
    cur_session = session

    req_kwargs = dict(kwargs)
    req_kwargs.pop("allow_redirects", None)

    for _hop in range(max_redirects + 1):
        sender = cur_session.request if cur_session is not None else requests.request
        resp = sender(
            cur_method,
            cur_url,
            headers=cur_headers or None,
            params=cur_params,
            data=cur_data,
            json=cur_json,
            timeout=timeout,
            allow_redirects=False,
            **req_kwargs,
        )
        if resp.status_code not in _REDIRECT_STATUS_CODES:
            return resp

        location = str(resp.headers.get("Location") or "").strip()
        if not location:
            return resp
        if _hop >= max_redirects:
            resp.close()
            raise ValueError(f"媒体库请求重定向超过安全上限（{max_redirects} 跳）")

        next_url = urljoin(cur_url, location)
        resp.close()
        validate_outbound_url(next_url)

        if not is_same_origin(cur_url, next_url):
            cur_headers = _strip_sensitive_headers(cur_headers)
            # 跨源跳转严禁携带原 Session Cookie（例如 Trim-MC-token）
            cur_session = None

        if resp.status_code == 303 or (resp.status_code in (301, 302) and cur_method not in ("GET", "HEAD")):
            cur_method = "GET"
            cur_data = None
            cur_json = None

        cur_url = next_url
        cur_params = None

    raise ValueError(f"媒体库请求重定向超过安全上限（{max_redirects} 跳）")
