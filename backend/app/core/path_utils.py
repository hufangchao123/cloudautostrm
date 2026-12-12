"""通用路径规范化与 SQL LIKE 转义公共工具（位于 app/core，禁止反向依赖 services/extensions/api）。"""

from __future__ import annotations


def escape_like(text: str | None) -> str:
    """统一转义 SQL LIKE 通配符（`\\` / `%` / `_`），配合 `.like(..., escape="\\\\")` 使用。"""
    return str(text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_parent_path(parent_path: str | None) -> str:
    """规范化云盘 POSIX 目录/文件路径为前导 `/`、无连续 `//` 且无尾部 `/`（根路径保留 `/`）。"""
    text = str(parent_path or "").strip() or "/"
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    if text != "/":
        text = text.rstrip("/")
    return text or "/"


__all__ = [
    "escape_like",
    "normalize_parent_path",
]
