"""不可变 ParsedMedia IR 与全仓唯一媒体常量（100% 无状态、零 I/O）。"""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
import re

# 全仓唯一视频扩展名集合（单一真相源）
VIDEO_EXTS: frozenset[str] = frozenset(
    {
        ".3g2",
        ".3gp",
        ".asf",
        ".avi",
        ".divx",
        ".f4v",
        ".flv",
        ".iso",
        ".m2t",
        ".m2ts",
        ".m4v",
        ".mk3d",
        ".mkv",
        ".mov",
        ".mp2ts",
        ".mp4",
        ".mpeg",
        ".mpg",
        ".mts",
        ".ogm",
        ".ogv",
        ".qt",
        ".rm",
        ".rmvb",
        ".tp",
        ".trp",
        ".ts",
        ".vob",
        ".webm",
        ".wmv",
        ".xvid",
    }
)

# 含原生 CAS 占位文件扩展名（供追剧预览/快照/同步流共享）
VIDEO_EXTS_WITH_CAS: frozenset[str] = VIDEO_EXTS | frozenset({".cas"})

# 支持自动云解压的归档扩展名
ARCHIVE_EXTS: frozenset[str] = frozenset({".zip", ".rar", ".7z"})

# 唯一外挂字幕扩展名集合
SUBTITLE_EXTS: frozenset[str] = frozenset(
    {
        ".ass",
        ".idx",
        ".lrc",
        ".mks",
        ".pgs",
        ".smi",
        ".srt",
        ".ssa",
        ".sub",
        ".sup",
        ".vtt",
    }
)

# 止步根/分类库目录（永不当作品名，向上提取片名遇此即停）
STOP_ROOT_DIRS: frozenset[str] = frozenset(
    {
        "电影",
        "电视剧",
        "剧集",
        "连续剧",
        "动漫",
        "动画",
        "纪录片",
        "综艺",
        "媒体库",
        "媒体",
        "影视",
        "影音",
        "影片",
        "视频",
        "动画电影",
        "国语电影",
        "外语电影",
        "华语电影",
        "未分类",
        "其他",
        "其它",
        "待整理",
        "未整理",
        "待分类",
        "整理",
        "待入库",
        "收件箱",
        "下载",
        "下载目录",
        "临时",
        "临时目录",
        "转存",
        "转存目录",
        "保存",
        "分享",
        "默认",
        "默认目录",
        "网盘",
        "云盘",
        "本地",
        "根目录",
        "国漫",
        "日番",
        "韩剧",
        "日韩剧",
        "日剧",
        "欧美剧",
        "国产剧",
        "儿童",
        "动画剧集",
        "追剧",
        "连载",
        "剧场",
        "番剧",
        "新番",
        "media",
        "movies",
        "movie",
        "tv",
        "tv shows",
        "shows",
        "series",
        "anime",
        "library",
        "video",
        "videos",
        "drama",
        "dramas",
        "variety",
        "in",
        "out",
        "input",
        "output",
        "inbox",
        "incoming",
        "download",
        "downloads",
        "tmp",
        "temp",
        "staging",
        "misc",
        "other",
        "others",
        "unsorted",
        "pending",
        "share",
        "shares",
        "save",
        "saved",
        "files",
        "root",
        "app",
        "backend",
        "data",
        "mnt",
        "home",
        "var",
        "srv",
        "opt",
        "strm",
        "nas",
        "storage",
        "vol1",
        "vol2",
        "vol3",
        "volume1",
        "volume2",
        "volume3",
        "_selftest",
        "selftest",
    }
)

# 透明包装目录（穿透向上继续提片名，永不当作品名）
TRANSPARENT_WRAPPER_DIRS: frozenset[str] = frozenset(
    {
        "合集",
        "全集",
        "新建文件夹",
        "新文件",
        "新建",
        "杜比视界",
        "高码率",
        "高码",
        "蓝光原盘",
        "蓝光",
        "原盘",
        "4k",
        "8k",
        "2160p",
        "1080p",
        "720p",
        "uhd",
        "hdr",
        "hdr10",
        "hdr10+",
        "dv",
        "dovi",
        "sdr",
        "remux",
        "bluray",
        "blu-ray",
        "web-dl",
        "webrip",
        "臻彩",
        "臻彩max",
        "4k臻彩",
        "4k臻彩max",
        "高清",
        "超清",
        "无水印",
        "资源",
        "打包",
        "全部",
        "之前所有",
        "正片",
        "完结",
        "国语",
        "粤语",
        "双语",
        "国粤双语",
        "中字",
        "简繁",
        "中文字幕",
        "内封字幕",
        "new folder",
        "new",
        "pack",
        "packs",
        "complete",
        "completed",
        "collection",
        "collections",
        "bdmv",
        "stream",
    }
)

# 路径强先验目录 → 媒体类型映射
PATH_TYPE_HINTS: tuple[tuple[str, str], ...] = (
    ("综艺", "tv"),
    ("电视剧", "tv"),
    ("剧集", "tv"),
    ("连续剧", "tv"),
    ("国漫", "tv"),
    ("日番", "tv"),
    ("动漫", "tv"),
    ("纪录片", "tv"),
    ("儿童", "tv"),
    ("韩剧", "tv"),
    ("日剧", "tv"),
    ("欧美剧", "tv"),
    ("国产剧", "tv"),
    ("电影", "movie"),
    ("影片", "movie"),
)

_RE_TRANSPARENT_TECH_DIR = re.compile(
    r"^(?:(?:4k|8k|2160p|1080p|720p|uhd|hdr10\+?|hdr|dv|dovi|sdr|hlg|remux|blu[\s._\-]*ray|"
    r"web[\s._\-]*dl|webrip|hevc|h\.?26[45]|x26[45]|10bit|60fps|atmos|ddp|aac|flac|"
    r"杜比视界|杜比全景声|高码率?|蓝光原盘|蓝光|原盘|臻彩(?:max)?|高清|超清|合集|全集|无水印|国语|粤语|双语|中字)"
    r"[\s._\-/+&]*)+$",
    re.I,
)


# 可剥离的真实文件扩展名（避免 os.path.splitext 误切无扩展名标题中的 `.加更版` / `. 第 05 集` / `.4K`）
STRIPPABLE_FILE_EXTS: frozenset[str] = (
    VIDEO_EXTS_WITH_CAS
    | SUBTITLE_EXTS
    | ARCHIVE_EXTS
    | frozenset({".strm", ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".part", ".tmp", ".crdownload"})
)


def strip_known_media_ext(name: str | None) -> str:
    """仅当末尾后缀属于已知媒体/字幕/归档/STRM/NFO 扩展名时才剥离，绝不误切标题里的点号段。"""
    raw = str(name or "")
    if not raw or "." not in raw:
        return raw
    base, ext = os.path.splitext(raw)
    if base and ext and ext.lower() in STRIPPABLE_FILE_EXTS:
        return base
    return raw


def is_video_ext(ext: str | None, *, include_cas: bool = False) -> bool:
    low = str(ext or "").strip().lower()
    if not low:
        return False
    if not low.startswith("."):
        low = "." + low
    return low in (VIDEO_EXTS_WITH_CAS if include_cas else VIDEO_EXTS)


def is_video_filename(name: str | None, *, include_cas: bool = False) -> bool:
    raw = str(name or "").strip()
    if not raw:
        return False
    _base, ext = os.path.splitext(raw)
    return bool(ext) and is_video_ext(ext, include_cas=include_cas)


def is_subtitle_filename(name: str | None) -> bool:
    raw = str(name or "").strip()
    if not raw:
        return False
    _base, ext = os.path.splitext(raw)
    return bool(ext) and ext.lower() in SUBTITLE_EXTS


def is_archive_filename(name: str | None) -> bool:
    raw = str(name or "").strip()
    if not raw:
        return False
    _base, ext = os.path.splitext(raw)
    return bool(ext) and ext.lower() in ARCHIVE_EXTS


def is_stop_root_dir(name: str | None) -> bool:
    low = str(name or "").strip().lower()
    if not low:
        return True
    return low in STOP_ROOT_DIRS


def is_transparent_wrapper_dir(name: str | None) -> bool:
    raw = str(name or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if low in TRANSPARENT_WRAPPER_DIRS:
        return True
    if _RE_TRANSPARENT_TECH_DIR.fullmatch(raw):
        return True
    # 如 `新建文件夹 (2)` / `新建文件夹2`
    if re.fullmatch(r"新建文件夹[\s._\-()（）\d]*", raw):
        return True
    return False


@dataclass(frozen=True, slots=True)
class ParsedMedia:
    """统一不可变媒体解析中间表示（IR），供全仓解析、定季、分组与重命名共享。"""

    raw_name: str = ""
    clean_title: str = ""
    alt_title: str = ""
    normalized_key: str = ""
    media_type_hint: str | None = None  # "movie" | "tv" | None
    year: int | None = None
    season: int | None = None
    ep_start: int | None = None
    ep_end: int | None = None
    abs_ep: int | None = None
    is_special: bool = False
    content_variant: str = ""
    variety_date: int | None = None
    variety_tag: str = ""
    quality_tier: str = ""
    quality_score: int = 0
    codec: str = ""
    hdr: str = ""
    audio: str = ""
    source_tag: str = ""
    is_transparent_dir: bool = False
    embedded_tmdb_id: int | None = None
    episode_group_id: str | None = None
    # 扩展结构字段（不可变，保持与下游兼容且支持 5 级定季与防误伤守卫）
    embedded_media_type: str | None = None
    embedded_season: int | None = None
    embedded_episode: int | None = None
    part: str = ""
    period_no: int | None = None
    special_tag: str = ""
    edit_version: str = ""
    edition: str = ""
    episode_fraction: str = ""
    is_pack: bool = False
    is_variety: bool = False
    is_extra: bool = False
    is_split: bool = False
    has_explicit_episode: bool = False
    has_explicit_season: bool = False
    season_from_dir: bool = False
    year_from_root_dir: bool = False
    title_from: str = "name"  # "name" | "dir" | "task" | "none"
    channel: str = "video"  # "video" | "anime" | "path"
    arc_key: str = ""
    cleaned_name: str = ""
    needs_confirm: bool = False
    reason: str = ""

    @property
    def episode(self) -> int | None:
        return self.ep_start

    @property
    def episode_range(self) -> str | None:
        if self.ep_start is not None and self.ep_end is not None and self.ep_end > self.ep_start:
            return f"{self.ep_start}-{self.ep_end}"
        return None

    @property
    def episode_set(self) -> frozenset[int]:
        if self.ep_start is None:
            return frozenset()
        end = self.ep_end if (self.ep_end is not None and self.ep_end >= self.ep_start) else self.ep_start
        if end - self.ep_start > 200:
            return frozenset({self.ep_start})
        return frozenset(range(self.ep_start, end + 1))

    def with_updates(self, **kwargs: object) -> ParsedMedia:
        return replace(self, **kwargs)


__all__ = [
    "ARCHIVE_EXTS",
    "PATH_TYPE_HINTS",
    "ParsedMedia",
    "STOP_ROOT_DIRS",
    "SUBTITLE_EXTS",
    "TRANSPARENT_WRAPPER_DIRS",
    "VIDEO_EXTS",
    "VIDEO_EXTS_WITH_CAS",
    "is_archive_filename",
    "is_stop_root_dir",
    "is_subtitle_filename",
    "is_transparent_wrapper_dir",
    "is_video_ext",
    "is_video_filename",
]
