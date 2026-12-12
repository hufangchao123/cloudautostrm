from __future__ import annotations

import logging
import os
import posixpath
from typing import Any

from app.extensions.sync_plugins._base_media_server import BaseMediaServerSyncPlugin

logger = logging.getLogger(__name__)


class Plex(BaseMediaServerSyncPlugin):
    default_config = {
        "url": "",  # Plex服务器URL
        "token": "",  # Plex Token，可F12在请求中抓取
        "openlist_root_path": "",  # 同步目标目录在 Plex 中的路径前缀；如 OpenList /媒体/tv 在 Plex 中是 /quark/媒体/tv，则填 /quark
    }
    default_task_config = {
        "enable": True,  # 任务级开关
    }
    required_config_keys = ("url", "token", "openlist_root_path")
    _libraries: list[dict[str, Any]] | None = None

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "X-Plex-Token": self.token}

    def run(self, task: dict[str, Any], **kwargs: Any):
        task_config = self.get_task_config(task)
        if not bool(task_config.get("enable", True)):
            return
        target = task.get("target") if isinstance(task, dict) else None
        if not isinstance(target, dict):
            return
        target_path = str(target.get("path") or "").strip()
        if not target_path:
            return
        if self._libraries is None:
            self._libraries = self._get_libraries()
        rel = posixpath.normpath("/" + target_path.lstrip("/")).lstrip("/")
        full_path = os.path.normpath(os.path.join(self.openlist_root_path, rel)).replace("\\", "/")
        self.refresh(full_path)

    def get_info(self) -> bool:
        try:
            response = self._request("GET", "/", headers=self._headers())
            if response.status_code == 200:
                info = response.json()["MediaContainer"]
                logger.info("Plex媒体库: %s v%s", info.get("friendlyName", ""), info.get("version", ""))
                return True
            logger.warning("Plex媒体库: 连接失败 状态码：%s", response.status_code)
        except Exception as exc:
            logger.exception("获取Plex媒体库信息出错: %s", exc)
        return False

    def refresh(self, folder_path: str) -> bool:
        if not folder_path:
            return False
        try:
            for library in self._libraries or []:
                for location in library.get("Location", []):
                    if os.path.commonpath([folder_path, location["path"]]) == location["path"]:
                        refresh_response = self._request(
                            "GET",
                            f"/library/sections/{library['key']}/refresh",
                            headers=self._headers(),
                            params={"path": folder_path},
                        )
                        if refresh_response.status_code == 200:
                            logger.info("🎞️ 刷新Plex媒体库：%s [%s] 成功", library.get("title"), folder_path)
                            return True
                        logger.warning("🎞️ 刷新Plex媒体库：刷新请求失败 状态码：%s", refresh_response.status_code)
            logger.warning("🎞️ 刷新Plex媒体库：%s 未找到匹配的媒体库", folder_path)
        except Exception as exc:
            logger.exception("刷新Plex媒体库出错: %s", exc)
        return False

    def _get_libraries(self) -> list[dict[str, Any]]:
        try:
            response = self._request("GET", "/library/sections", headers=self._headers())
            if response.status_code == 200:
                return list(response.json()["MediaContainer"].get("Directory", []))
            logger.warning("🎞️ 获取Plex媒体库信息失败 状态码：%s", response.status_code)
        except Exception as exc:
            logger.exception("获取Plex媒体库信息出错: %s", exc)
        return []
