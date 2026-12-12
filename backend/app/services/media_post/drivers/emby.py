import logging

from app.services.media_post.drivers.safe_http import safe_media_request


logger = logging.getLogger(__name__)


class Emby:

    default_config = {
        "url": "",  # Emby服务器地址
        "token": "",  # Emby服务器token
        "user_id": "",  # 可选：Emby 可见 UserId（GAP-13 优先走 /Users/{uid}/Items）
    }
    default_task_config = {
        "try_match": True,  # 是否尝试匹配
        "media_id": "",  # 媒体ID，当为0时不刷新
    }
    is_active = False

    def __init__(self, **kwargs):
        self.plugin_name = self.__class__.__name__.lower()
        self.url = ""
        self.token = ""
        self.user_id = ""
        self._cached_user_id = ""
        if kwargs:
            for key, _ in self.default_config.items():
                if key in kwargs:
                    setattr(self, key, kwargs[key])
                elif key in ("url", "token"):
                    logger.warning("%s 模块缺少必要参数: %s", self.plugin_name, key)
            if self.url and self.token:
                if self.get_info():
                    self.is_active = True

    def run(self, task, **kwargs):
        task_config = task.get("addition", {}).get(
            self.plugin_name, self.default_task_config
        )
        if media_id := task_config.get("media_id"):
            if media_id != "0":
                self.refresh(media_id)
        elif task_config.get("try_match"):
            if match_media_id := self.search(task["taskname"]):
                self.refresh(match_media_id)
                task_config["media_id"] = match_media_id
                task.setdefault("addition", {})[self.plugin_name] = task_config
                return task

    def _emby_request(self, method: str, sub_path: str, *, timeout: float | tuple[float, float] = 15, **kwargs):
        """v2.50.0 (M-22): 兼容 Emby（/emby/...）与无前缀 Jellyfin（/...）的 404 自动回退请求（逐跳 SSRF 校验）。"""
        base = str(self.url or "").rstrip("/")
        clean_sub = "/" + str(sub_path or "").lstrip("/")
        resp = safe_media_request(method, f"{base}/emby{clean_sub}", timeout=timeout, **kwargs)
        if resp.status_code == 404:
            resp = safe_media_request(method, f"{base}{clean_sub}", timeout=timeout, **kwargs)
        return resp

    def _auth_headers(self) -> dict[str, str]:
        tok = str(getattr(self, "token", "") or "").strip()
        return {
            "X-Emby-Token": tok,
            "Authorization": f'MediaBrowser Token="{tok}"',
        }

    def get_info(self):
        headers = self._auth_headers()
        querystring = {}
        try:
            response = self._emby_request("GET", "/System/Info", headers=headers, params=querystring, timeout=15)
            ctype = str(response.headers.get("Content-Type") or "")
            if response.status_code == 200 and "application/json" in ctype:
                data = response.json()
                logger.info("Emby/Jellyfin媒体库: %s v%s", data.get("ServerName", ""), data.get("Version", ""))
                return True
            logger.warning("Emby/Jellyfin媒体库: 连接失败 HTTP %s %s", response.status_code, response.text[:200])
        except Exception as e:
            logger.exception("获取Emby/Jellyfin媒体库信息出错: %s", e)
        return False

    def refresh(self, emby_id):
        if not emby_id:
            return False
        headers = self._auth_headers()
        querystring = {
            "Recursive": "true",
            "MetadataRefreshMode": "FullRefresh",
            "ImageRefreshMode": "FullRefresh",
            "ReplaceAllMetadata": "false",
            "ReplaceAllImages": "false",
        }
        try:
            response = self._emby_request(
                "POST", f"/Items/{emby_id}/Refresh", headers=headers, params=querystring, timeout=15
            )
            if response.status_code in (200, 204) and response.text == "":
                logger.info("🎞️ 刷新Emby/Jellyfin媒体库：成功")
                return True
            logger.warning("🎞️ 刷新Emby/Jellyfin媒体库：HTTP %s %s", response.status_code, response.text[:200])
        except Exception as e:
            logger.exception("刷新Emby/Jellyfin媒体库出错: %s", e)
        return False

    def _resolve_visible_user_id(self) -> str:
        """GAP-13: 优先使用显式配置或自动发现 Emby 可见管理员 UserId，避免全局 /Items 权限域漏命中。"""
        explicit = str(getattr(self, "user_id", "") or "").strip()
        if explicit:
            return explicit
        cached = str(getattr(self, "_cached_user_id", "") or "").strip()
        if cached:
            return cached
        try:
            resp = self._emby_request("GET", "/Users", headers=self._auth_headers(), timeout=10)
            ctype = str(resp.headers.get("Content-Type") or "")
            if resp.status_code == 200 and "application/json" in ctype:
                users = resp.json()
                if isinstance(users, list):
                    # 优先选择未禁用的管理员账号，其次首个未禁用账号
                    enabled_users = [
                        u for u in users
                        if isinstance(u, dict)
                        and str(u.get("Id") or "").strip()
                        and not bool((u.get("Policy") or {}).get("IsDisabled"))
                    ]
                    admin = next(
                        (u for u in enabled_users if bool((u.get("Policy") or {}).get("IsAdministrator"))),
                        None,
                    )
                    picked = admin or (enabled_users[0] if enabled_users else None)
                    if picked is not None:
                        uid = str(picked["Id"]).strip()
                        self._cached_user_id = uid
                        return uid
        except Exception as exc:
            logger.debug("Emby _resolve_visible_user_id fallback to /Items: %s", exc)
        return ""

    def search(self, media_name):
        if not media_name:
            return ""
        headers = self._auth_headers()
        querystring = {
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
        uid = self._resolve_visible_user_id()
        endpoints = [f"/Users/{uid}/Items", "/Items"] if uid else ["/Items"]
        for endpoint in endpoints:
            try:
                response = self._emby_request("GET", endpoint, headers=headers, params=querystring, timeout=15)
                ctype = str(response.headers.get("Content-Type") or "")
                if response.status_code == 200 and "application/json" in ctype:
                    data = response.json()
                    items = data.get("Items") if isinstance(data, dict) else None
                    if items:
                        for item in items:
                            if isinstance(item, dict) and item.get("IsFolder"):
                                logger.info("🎞️ 《%s》匹配到Emby/Jellyfin媒体库ID：%s (endpoint=%s)", item.get("Name"), item.get("Id"), endpoint)
                                return item["Id"]
                else:
                    logger.warning("🎞️ 搜索Emby/Jellyfin媒体库(%s)：HTTP %s %s", endpoint, response.status_code, response.text[:200])
            except Exception as e:
                logger.exception("搜索Emby/Jellyfin媒体库(%s)出错: %s", endpoint, e)
        return ""
