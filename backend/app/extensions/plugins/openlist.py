import time
import random
import threading
import posixpath
import re
import logging
from urllib.parse import urljoin
import requests
from cachetools import TTLCache

from app.core.net_safety import is_same_origin, validate_outbound_url


logger = logging.getLogger(__name__)


def validate_openlist_outbound_url(raw_url: str) -> str:
    """校验 OpenList 外发地址：允许用户局域网/本机 OpenList，开启 DNS 校验严禁域名解析至云元数据 IP 与非法协议。"""
    return validate_outbound_url(
        raw_url,
        allow_private_networks=True,
        allow_loopback=True,
        resolve_dns=True,
    )


class Openlist:
    plugin_name = "openlist"
    plugin_version = "0.1.0"

    default_config = {
        "url": "",
        "token": "",
        "storage_id": "",
        "root_dir": "",
    }

    default_task_config = {
        "enable": False,
        "driver": "",
        "mount_path": "",
        "root_dir": "",
        "password": "",
        "refresh": True,
    }

    is_active = False

    def __init__(self, **kwargs):
        self.url = ""
        self.token = ""
        self.storage_id = ""
        self.root_dir = ""

        self.timeout_seconds = 10
        self.max_retries = 3
        self.backoff_seconds = 0.5
        self.cache_ttl_seconds = 20
        self.cache_max_entries = 2048
        self.stale_ttl_seconds = 3600

        self.drivers = {}
        self.storage_mount_path = None

        self._cache_lock = threading.RLock()
        self._cache = TTLCache(maxsize=self.cache_max_entries, ttl=self.cache_ttl_seconds)
        self._stale_cache = {}
        self._last_discover_ts = 0.0

        if kwargs:
            for key in self.default_config:
                if key in kwargs:
                    setattr(self, key, kwargs[key])
            for key in (
                "timeout_seconds",
                "max_retries",
                "backoff_seconds",
                "cache_ttl_seconds",
                "cache_max_entries",
                "stale_ttl_seconds",
            ):
                if key in kwargs:
                    setattr(self, key, kwargs[key])

        self._rebuild_caches()

        if self.url and self.storage_id:
            if self._check_connection():
                ok, resolved = self.storage_id_to_path(self.storage_id, root_dir=self.root_dir)
                if ok:
                    mount_path, root_dir = resolved
                    self.storage_mount_path = mount_path
                    self.root_dir = root_dir
                    self.register_driver(
                        str(self.storage_id),
                        mount_path=self.storage_mount_path,
                        root_dir=self.root_dir,
                    )
                    self.is_active = True

    def _rebuild_caches(self):
        with self._cache_lock:
            max_entries = int(self.cache_max_entries) if self.cache_max_entries else 1
            max_entries = max(1, max_entries)
            ttl = float(self.cache_ttl_seconds) if self.cache_ttl_seconds else 0.0
            ttl = ttl if ttl > 0 else 0.001
            self._cache = TTLCache(
                maxsize=max_entries,
                ttl=ttl,
            )
            self._stale_cache = {}

    def _headers(self):
        headers = {}
        if self.token:
            headers["Authorization"] = self.token
        return headers

    def _request_json(self, method, url, *, params=None, json=None):
        safe_url = validate_openlist_outbound_url(url)
        last_exc = None
        for attempt in range(int(self.max_retries) + 1):
            try:
                cur_url = safe_url
                cur_headers = dict(self._headers())
                resp = None
                for _hop in range(6):
                    resp = requests.request(
                        method,
                        cur_url,
                        headers=cur_headers,
                        params=params if _hop == 0 else None,
                        json=json if _hop == 0 else None,
                        timeout=float(self.timeout_seconds),
                        allow_redirects=False,
                    )
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = str(resp.headers.get("Location") or "").strip()
                        if not loc:
                            break
                        next_url = validate_openlist_outbound_url(urljoin(cur_url, loc))
                        if not is_same_origin(cur_url, next_url):
                            cur_headers.pop("Authorization", None)
                            cur_headers.pop("authorization", None)
                            cur_headers.pop("Cookie", None)
                        cur_url = next_url
                        continue
                    break
                assert resp is not None
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise requests.exceptions.HTTPError(f"status={resp.status_code}", response=resp)
                resp.raise_for_status()
                return resp.json()
            except ValueError:
                raise
            except Exception as e:
                last_exc = e
                if attempt >= int(self.max_retries):
                    break
                sleep_s = float(self.backoff_seconds) * (2**attempt)
                sleep_s = sleep_s + random.random() * max(0.0, sleep_s / 5)
                time.sleep(sleep_s)
        raise last_exc

    def get_file_download_spec(
        self,
        path: str,
        *,
        driver: str | None = None,
        password: str = "",
    ) -> dict | None:
        """API-7 只读播放取链：通过 `/api/fs/get` 获取直链与透传请求头，返回标准 DownloadSpec（零写操作）。"""
        resolved_path, driver_password = self.resolve_path(driver=driver, path=path)
        eff_password = password or driver_password or ""
        data = self._request_json(
            "POST",
            self._join("/api/fs/get"),
            json={"path": resolved_path, "password": eff_password},
        )
        if not isinstance(data, dict) or data.get("code") != 200:
            return None
        payload = data.get("data")
        if not isinstance(payload, dict) or payload.get("is_dir"):
            return None
        raw_url = str(payload.get("raw_url") or "").strip()
        if not raw_url:
            return None
        safe_direct_url = validate_openlist_outbound_url(raw_url)
        raw_headers = payload.get("header") if isinstance(payload.get("header"), dict) else {}
        headers: dict[str, str] = {}
        for hk, hv in raw_headers.items():
            k = str(hk or "").strip()
            if not k:
                continue
            if isinstance(hv, list) and hv:
                headers[k] = str(hv[0])
            elif hv is not None:
                headers[k] = str(hv)
        return {
            "url": safe_direct_url,
            "headers": headers,
            "size": int(payload.get("size") or 0),
            "name": str(payload.get("name") or posixpath.basename(resolved_path) or ""),
            "path": resolved_path,
            "provider": str(payload.get("provider") or "openlist"),
            "sign": str(payload.get("sign") or ""),
            "source": "openlist_escape_hatch",
            "readonly": True,
        }

    def _check_connection(self):
        try:
            data = self.list_dir("/", page=1, per_page=1, refresh=False)
            return data.get("code") == 200
        except Exception as e:
            logger.warning("%s: 连接失败 %s", self.plugin_name, e)
            return False

    def register_driver(self, key, *, mount_path, root_dir="/", password=""):
        if not key:
            raise ValueError("driver key required")
        if not mount_path:
            raise ValueError("mount_path required")
        mount_path = self._norm_path(mount_path)
        root_dir = root_dir or "/"
        root_dir = self._norm_path(root_dir)
        self.drivers[str(key)] = {
            "mount_path": mount_path,
            "root_dir": root_dir,
            "password": password or "",
            "source": "manual",
        }
        return self.drivers[str(key)]

    def storage_id_to_path(self, storage_id, *, root_dir=""):
        storage_id = str(storage_id or "").strip()
        root_dir = str(root_dir or "").strip()
        if match := re.match(r"^(\/[^:]*):(\/[^:]*)$", storage_id):
            mount_path = self._norm_path(match.group(1))
            root = self._norm_path(root_dir) if root_dir else self._norm_path(match.group(2))
            data = self.list_dir(mount_path, refresh=False, page=1, per_page=1)
            if data.get("code") != 200:
                return False, (None, None)
            return True, (mount_path, root)

        if re.match(r"^\d+$", storage_id):
            info = self.get_storage_info(storage_id)
            mount_path = info.get("mount_path") or info.get("mountPath") or info.get("mount")
            if mount_path:
                root = self._norm_path(root_dir) if root_dir else "/"
                return True, (self._norm_path(mount_path), root)
            return False, (None, None)

        mount_path = self._norm_path(storage_id)
        root = self._norm_path(root_dir) if root_dir else "/"
        data = self.list_dir(mount_path, refresh=False, page=1, per_page=1)
        if data.get("code") != 200:
            return False, (None, None)
        return True, (mount_path, root)

    def get_storage_info(self, storage_id):
        try:
            url = self._join("/api/admin/storage/get")
            data = self._request_json("GET", url, params={"id": str(storage_id)})
            if isinstance(data, dict) and data.get("code") == 200 and isinstance(data.get("data"), dict):
                return data["data"]
        except Exception as _exc:
            logger.warning("handled exception at extensions/plugins/openlist.py:187: %s", _exc)
            return {}
        return {}

    def discover_drivers(self, *, force=False):
        now = time.time()
        discover_refresh_seconds = getattr(self, "discover_refresh_seconds", 300)
        if not force and (now - float(self._last_discover_ts)) < float(discover_refresh_seconds):
            return self.drivers

        candidates = [
            "/api/admin/storage/list",
            "/api/admin/storage/get",
        ]
        discovered = {}
        for ep in candidates:
            try:
                url = self._join(ep)
                if ep.endswith("/list"):
                    data = self._request_json("GET", url)
                    if data.get("code") != 200:
                        continue
                    items = data.get("data") or []
                    for item in items:
                        key = item.get("id")
                        mount_path = item.get("mount_path") or item.get("mountPath") or item.get("mount")
                        if key is None or not mount_path:
                            continue
                        discovered[str(key)] = {
                            "mount_path": self._norm_path(mount_path),
                            "root_dir": "/",
                            "password": "",
                            "source": "discover",
                            "raw": item,
                        }
                    break
                if ep.endswith("/get"):
                    break
            except Exception as _exc:
                logger.debug("handled exception at extensions/plugins/openlist.py:225: %s", _exc)
                continue

        if discovered:
            self.drivers.update(discovered)
            self._last_discover_ts = now
        return self.drivers

    def resolve_path(self, *, driver=None, path="/"):
        path = self._norm_path(path)
        if not driver:
            return path, ""
        info = self.drivers.get(str(driver)) or {}
        mount_path = info.get("mount_path") or ""
        password = info.get("password") or ""
        if mount_path:
            return self._norm_path(posixpath.join(mount_path, path.lstrip("/"))), password
        return path, password

    def list_dir(
        self,
        path,
        *,
        driver=None,
        password="",
        refresh=False,
        page=1,
        per_page=30,
    ):
        page = int(page) if page else 1
        per_page = int(per_page) if per_page else 30
        per_page = max(1, min(100, per_page))
        resolved_path, driver_password = self.resolve_path(driver=driver, path=path)
        password = password or driver_password or ""

        cache_key = (driver or "", resolved_path, password, page, per_page)
        if not refresh:
            with self._cache_lock:
                cached = self._cache.get(cache_key)
            if cached is not None:
                out = dict(cached)
                out["cached"] = True
                out["degraded"] = False
                return out

        endpoints = ["/api/fs/listGet", "/api/fs/list"]
        payload = {
            "path": resolved_path,
            "password": password,
            "refresh": bool(refresh),
            "page": page,
            "per_page": per_page,
        }

        last_error = None
        for ep in endpoints:
            try:
                data = self._request_json("POST", self._join(ep), json=payload)
                if isinstance(data, dict) and data.get("code") == 200:
                    out = {
                        "code": 200,
                        "message": data.get("message") or "success",
                        "data": self._normalize_list_data(data.get("data") or {}),
                        "driver": str(driver) if driver else "",
                        "path": resolved_path,
                        "page": page,
                        "per_page": per_page,
                        "cached": False,
                        "degraded": False,
                    }
                    with self._cache_lock:
                        self._cache[cache_key] = out
                        self._stale_cache[cache_key] = (time.time(), out)
                    return out
                last_error = data
            except Exception as e:
                last_error = e

        degraded = self._get_stale(cache_key)
        if degraded is not None:
            out = dict(degraded)
            out["cached"] = False
            out["degraded"] = True
            return out

        if isinstance(last_error, dict):
            return {
                "code": int(last_error.get("code") or 500),
                "message": str(last_error.get("message") or "request failed"),
                "data": {},
                "driver": str(driver) if driver else "",
                "path": resolved_path,
                "page": page,
                "per_page": per_page,
                "cached": False,
                "degraded": False,
            }
        return {
            "code": 500,
            "message": str(last_error or "request failed"),
            "data": {},
            "driver": str(driver) if driver else "",
            "path": resolved_path,
            "page": page,
            "per_page": per_page,
            "cached": False,
            "degraded": False,
        }

    def refresh_dir(self, path, *, driver=None, password=""):
        path = self._norm_path(path)
        data = self.list_dir(path, driver=driver, password=password, refresh=True, page=1, per_page=1)
        if data.get("code") == 200:
            return True
        msg = str(data.get("message") or "")
        if "object not found" in msg or "not found" in msg:
            if path in ("/", ""):
                return False
            parent = self._norm_path(posixpath.dirname(path) or "/")
            if parent == path:
                return False
            return self.refresh_dir(parent, driver=driver, password=password)
        return False

    def run(self, task, **kwargs):
        try:
            addition = task.get("addition", {}).get(self.plugin_name, self.default_task_config) or {}
            savepath = task.get("savepath") or ""
            if not addition.get("enable", True):
                return task

            driver = addition.get("driver") or str(self.storage_id or "")
            mount_path = addition.get("mount_path") or self.storage_mount_path or ""
            root_dir = addition.get("root_dir") or self.root_dir or ""
            password = addition.get("password") or ""
            do_refresh = bool(addition.get("refresh", True))

            if do_refresh and savepath and mount_path and root_dir and savepath.startswith(root_dir):
                rel = savepath.replace(root_dir, "", 1).lstrip("/")
                target = self._norm_path(posixpath.join(mount_path, rel))
                ok = self.refresh_dir(target, driver=driver or None, password=password)
                if ok:
                    logger.info("%s: 刷新目录成功 %s", self.plugin_name, target)
                else:
                    logger.warning("%s: 刷新目录失败 %s", self.plugin_name, target)
            return task
        except Exception as e:
            logger.exception("%s: 运行出错 %s", self.plugin_name, e)
            return task

    def _get_stale(self, cache_key):
        with self._cache_lock:
            ts_out = self._stale_cache.get(cache_key)
        if not ts_out:
            return None
        ts, out = ts_out
        if (time.time() - float(ts)) > float(self.stale_ttl_seconds):
            return None
        return out

    def _normalize_list_data(self, data):
        content = data.get("content") or data.get("items") or []
        total = data.get("total")
        if total is None:
            total = len(content) if isinstance(content, list) else 0
        return {
            "content": content if isinstance(content, list) else [],
            "total": int(total) if isinstance(total, int) or str(total).isdigit() else total,
            "readme": data.get("readme") or "",
            "header": data.get("header") or "",
            "write": bool(data.get("write")) if "write" in data else None,
            "provider": data.get("provider") or "",
        }

    def _join(self, endpoint):
        base = (self.url or "").rstrip("/")
        endpoint = "/" + str(endpoint or "").lstrip("/")
        return base + endpoint

    def _norm_path(self, p):
        p = str(p or "").strip()
        if not p:
            return "/"
        p = p.replace("\\", "/")
        if not p.startswith("/"):
            p = "/" + p
        p = posixpath.normpath(p)
        if p == ".":
            return "/"
        return p


class OpenListEdgeReadonlyDriver:
    """API-7 独立 `openlist` 边缘盘只读驱动（物理隔离，绝不写/污染原生盘 lsdir_cache 或 fid）。"""

    drive_type = "openlist"
    readonly = True
    writes_native_lsdir_cache = False

    def __init__(self, *, url: str, token: str = "", timeout_seconds: float = 10.0) -> None:
        safe_base = validate_openlist_outbound_url(url)
        self._client = Openlist(
            url=safe_base,
            token=str(token or "").strip(),
            timeout_seconds=float(timeout_seconds),
        )

    def list_dir(
        self,
        path: str = "/",
        *,
        password: str = "",
        refresh: bool = False,
        page: int = 1,
        per_page: int = 100,
    ) -> dict:
        return self._client.list_dir(
            path,
            password=password,
            refresh=refresh,
            page=page,
            per_page=per_page,
        )

    def get_download_spec(self, path: str, *, password: str = "") -> dict | None:
        return self._client.get_file_download_spec(path, password=password)
