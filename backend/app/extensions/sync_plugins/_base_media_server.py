"""同步媒体服务器刷新插件公共基类（Emby / Plex 双胞胎插件共享）。"""

from __future__ import annotations

import logging
from typing import Any

import requests

from app.core.net_safety import validate_outbound_url

logger = logging.getLogger(__name__)


class BaseMediaServerSyncPlugin:
    """共享配置初始化、必填项校验、出站 URL 安全校验、显式 timeout 与容错日志。"""

    default_config: dict[str, Any] = {}
    default_task_config: dict[str, Any] = {}
    required_config_keys: tuple[str, ...] = ("url", "token")
    request_timeout: float = 15.0
    is_active: bool = False

    def __init__(self, **kwargs: Any) -> None:
        self.plugin_name = self.__class__.__name__.lower()
        self.url: str = ""
        self.token: str = ""
        self.is_active = False
        if not kwargs:
            return
        for key in self.default_config:
            if key in kwargs:
                setattr(self, key, kwargs[key])
            else:
                logger.warning("%s 模块缺少必要参数: %s", self.plugin_name, key)
        if all(getattr(self, req_key, None) for req_key in self.required_config_keys):
            if self.get_info():
                self.is_active = True

    def get_task_config(self, task: dict[str, Any]) -> dict[str, Any]:
        addition = task.get("addition") if isinstance(task, dict) else None
        if isinstance(addition, dict) and isinstance(addition.get(self.plugin_name), dict):
            return addition[self.plugin_name]
        return dict(self.default_task_config)

    def _safe_url(self, path: str) -> str:
        base = str(getattr(self, "url", "") or "").strip().rstrip("/")
        full = f"{base}/{path.lstrip('/')}" if path else f"{base}/"
        return validate_outbound_url(full)

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> requests.Response:
        safe_url = self._safe_url(path)
        return requests.request(
            method,
            safe_url,
            headers=headers,
            params=params,
            timeout=self.request_timeout,
        )

    def get_info(self) -> bool:  # pragma: no cover - subclass contract
        raise NotImplementedError
