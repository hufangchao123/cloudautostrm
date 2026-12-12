from __future__ import annotations

import logging
from typing import Any

from app.extensions.sync_plugins._base_media_server import BaseMediaServerSyncPlugin

logger = logging.getLogger(__name__)


class Emby(BaseMediaServerSyncPlugin):
    default_config = {
        "url": "",  # Emby服务器地址
        "token": "",  # Emby服务器token
    }
    default_task_config = {
        "try_match": True,  # 是否尝试匹配
        "media_id": "",  # 媒体ID，当为0时不刷新
    }
    required_config_keys = ("url", "token")

    def _headers(self) -> dict[str, str]:
        return {"X-Emby-Token": self.token}

    def run(self, task: dict[str, Any], **kwargs: Any):
        task_config = self.get_task_config(task)
        media_name = str(task.get("name") or "").strip()
        if media_id := task_config.get("media_id"):
            if media_id != "0":
                self.refresh(media_id)
        elif task_config.get("try_match"):
            if match_media_id := self.search(media_name):
                self.refresh(match_media_id)
                task_config["media_id"] = match_media_id
                task.setdefault("addition", {})[self.plugin_name] = task_config
                return task
        return None

    def get_info(self) -> bool:
        try:
            response = self._request("GET", "/emby/System/Info", headers=self._headers())
            if "application/json" in str(response.headers.get("Content-Type", "")):
                info = response.json()
                logger.info("Emby媒体库: %s v%s", info.get("ServerName", ""), info.get("Version", ""))
                return True
            logger.warning("Emby媒体库: 连接失败 %s", response.text)
        except Exception as exc:
            logger.exception("获取Emby媒体库信息出错: %s", exc)
        return False

    def refresh(self, emby_id: str) -> bool:
        if not emby_id:
            return False
        params = {
            "Recursive": "true",
            "MetadataRefreshMode": "FullRefresh",
            "ImageRefreshMode": "FullRefresh",
            "ReplaceAllMetadata": "false",
            "ReplaceAllImages": "false",
        }
        try:
            response = self._request("POST", f"/emby/Items/{emby_id}/Refresh", headers=self._headers(), params=params)
            if response.text == "":
                logger.info("🎞️ 刷新Emby媒体库：成功")
                return True
            logger.warning("🎞️ 刷新Emby媒体库：%s", response.text)
        except Exception as exc:
            logger.exception("刷新Emby媒体库出错: %s", exc)
        return False

    def search(self, media_name: str) -> str:
        if not media_name:
            return ""
        params = {
            "IncludeItemTypes": "Series",
            "StartIndex": 0,
            "SortBy": "SortName",
            "SortOrder": "Ascending",
            "ImageTypeLimit": 0,
            "Recursive": "true",
            "SearchTerm": media_name,
            "Limit": 10,
            "IncludeSearchTypes": "false",
        }
        try:
            response = self._request("GET", "/emby/Items", headers=self._headers(), params=params)
            if "application/json" in str(response.headers.get("Content-Type", "")):
                data = response.json()
                for item in data.get("Items") or []:
                    if item.get("IsFolder"):
                        logger.info("🎞️ 《%s》匹配到Emby媒体库ID：%s", item.get("Name"), item.get("Id"))
                        return str(item["Id"])
            else:
                logger.warning("🎞️ 搜索Emby媒体库：%s", response.text)
        except Exception as exc:
            logger.exception("搜索Emby媒体库出错: %s", exc)
        return ""
