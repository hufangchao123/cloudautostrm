"""v3.3.0 WP-2: 剪辑版本、蓝光原盘路径锚定、8位CRC32安全剥离与短数字片名白名单（100% 无状态纯函数，守 INV-30）。"""

from __future__ import annotations

import re
from typing import Sequence

from app.services.media_parser._video_markers import is_valid_mmdd

KNOWN_NUMERIC_SHORT_TITLES: frozenset[str] = frozenset({"86", "24"})

_DISC_MARKER_DIRS: frozenset[str] = frozenset({"bdmv", "video_ts"})
_DISC_INNER_DIRS: frozenset[str] = frozenset({"stream", "playlist", "clipinf", "backup", "auxdata", "meta", "jar"})
_RE_M2TS_SERIAL = re.compile(r"^(?:\d{4,6}|vts_\d+_\d+)$", re.I)

_RE_CRC32_BRACKET = re.compile(r"([\[【(（])\s*([0-9A-Fa-f]{8})\s*([\]】)）])")
_RE_EXPLICIT_EDITION = re.compile(r"[\{\[]\s*edition\s*[-:=]\s*([^\]\}]{1,48})\s*[\}\]]", re.I)

# 仅在有效片名或年份之后才剥离的英文剪辑/放映版本词
_TRAILING_EDITION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])(Director'?s[\s._\-]+Cut)(?![A-Za-z0-9])", re.I), "Director's Cut"),
    (re.compile(r"(?<![A-Za-z0-9])(Extended[\s._\-]+Cut)(?![A-Za-z0-9])", re.I), "Extended Cut"),
    (re.compile(r"(?<![A-Za-z0-9])(Extended[\s._\-]+Edition)(?![A-Za-z0-9])", re.I), "Extended Edition"),
    (re.compile(r"(?<![A-Za-z0-9])(Theatrical[\s._\-]+Cut)(?![A-Za-z0-9])", re.I), "Theatrical Cut"),
    (re.compile(r"(?<![A-Za-z0-9])(Ultimate[\s._\-]+Edition)(?![A-Za-z0-9])", re.I), "Ultimate Edition"),
    (re.compile(r"(?<![A-Za-z0-9])(Special[\s._\-]+Edition)(?![A-Za-z0-9])", re.I), "Special Edition"),
    (re.compile(r"(?<![A-Za-z0-9])(IMAX[\s._\-]+Enhanced)(?![A-Za-z0-9])", re.I), "IMAX Enhanced"),
    (re.compile(r"(?<![A-Za-z0-9])(Final[\s._\-]+Cut)(?![A-Za-z0-9])", re.I), "Final Cut"),
    (re.compile(r"(?<![A-Za-z0-9])(Unrated)(?![A-Za-z0-9])", re.I), "Unrated"),
    (re.compile(r"(?<![A-Za-z0-9])(Remastered)(?![A-Za-z0-9])", re.I), "Remastered"),
    (re.compile(r"(?<![A-Za-z0-9])(IMAX)(?![A-Za-z0-9])", re.I), "IMAX"),
)

_TITLE_ARTICLES: frozenset[str] = frozenset({"the", "a", "an", "le", "la", "les", "el", "der", "die", "das"})
_RE_YEAR_BEFORE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_RE_CJK = re.compile(r"[\u4e00-\u9fff]")


def _is_valid_date8(token: str) -> bool:
    if len(token) != 8 or not token.isdigit():
        return False
    yyyy = int(token[:4])
    mm = int(token[4:6])
    dd = int(token[6:8])
    return 2000 <= yyyy <= 2099 and is_valid_mmdd(mm, dd)


def strip_crc32_brackets(text: str) -> str:
    """剥离括号内 8 位十六进制 CRC32（如 `[A1B2C3D4]`），严格放行合法 `20YYMMDD` 综艺日期（如 `[20240815]`）。"""
    src = str(text or "")
    if not src:
        return src

    def _repl(match: re.Match[str]) -> str:
        val = match.group(2)
        if _is_valid_date8(val):
            return match.group(0)
        return " "

    return _RE_CRC32_BRACKET.sub(_repl, src)


def extract_explicit_edition(text: str) -> tuple[str, str]:
    """提取显式 `{edition-Director's Cut}` / `[edition-IMAX]` 并从主干剥离。"""
    src = str(text or "")
    m = _RE_EXPLICIT_EDITION.search(src)
    if not m:
        return src, ""
    raw_ed = re.sub(r"\s+", " ", m.group(1)).strip(" -_.")
    cleaned = f"{src[:m.start()]} {src[m.end():]}"
    return cleaned, raw_ed


def _has_real_title_prefix(prefix: str) -> bool:
    """校验剪辑版词前缀是否已包含有效片名主干或年份（严防 *The Final Cut* / *IMAX 纪录片* 被截断）。"""
    trimmed = prefix.strip(" ._-[]【】()（）")
    if not trimmed:
        return False
    if _RE_YEAR_BEFORE.search(trimmed):
        return True
    toks = [t.strip(" ._-[]【】()（）'\"") for t in re.split(r"[\s._\-]+", trimmed) if t.strip(" ._-[]【】()（）'\"")]
    if not toks:
        return False
    real_toks = [t for t in toks if t.lower() not in _TITLE_ARTICLES]
    if not real_toks:
        return False
    # 含中文主干或至少 2 个有效词（避免单个冠词/前缀被误切）
    if any(_RE_CJK.search(t) for t in real_toks):
        return True
    return len(real_toks) >= 2


def extract_trailing_edition(text: str) -> tuple[str, str]:
    """仅在已消费有效片名/年份之后提取英文剪辑版词，避免误伤 *The Final Cut (2004)* 等片名。"""
    src = str(text or "")
    if not src:
        return src, ""
    for pat, canon in _TRAILING_EDITION_PATTERNS:
        for m in pat.finditer(src):
            prefix = src[: m.start()]
            # 若片名本身是 `The Final Cut (2004)`，年份在后且前缀只有冠词，严禁剥离
            if not _has_real_title_prefix(prefix):
                continue
            # 保护 `Final Cut`：若紧随其后是 4 位年份且前缀不含年份，极可能是片名（如 `My Final Cut (2004)`）
            if canon == "Final Cut" and not _RE_YEAR_BEFORE.search(prefix):
                after = src[m.end() :].lstrip(" ._-(（[【")
                if re.match(r"(?:19|20)\d{2}\b", after):
                    continue
            cleaned = f"{src[:m.start()]} {src[m.end():]}"
            return cleaned, canon
    return src, ""


def detect_disc_structure_anchor(ancestors: Sequence[str], leaf_file: str) -> tuple[bool, list[str], bool]:
    """检测路径是否命中 `BDMV`/`VIDEO_TS` 原盘目录或 `.iso` 镜像。

    返回 `(is_disc_structure, effective_ancestors, is_iso_file)`：
    - 若路径含 `BDMV` / `VIDEO_TS`，`effective_ancestors` 截断至原盘目录之上的作品目录层；
    - 屏蔽 `00001.m2ts` / `VTS_01_1.VOB` 流水号误判为 `S01E01`。
    """
    segs = [str(s or "").strip() for s in ancestors if str(s or "").strip()]
    low_leaf = str(leaf_file or "").strip().lower()
    is_iso = low_leaf.endswith(".iso")

    for idx, seg in enumerate(segs):
        if seg.lower() in _DISC_MARKER_DIRS:
            return True, segs[:idx], is_iso

    # 若末级目录本身是 STREAM/VIDEO_TS 内部目录且文件是 00001.m2ts 流水号
    if segs and segs[-1].lower() in _DISC_INNER_DIRS and _RE_M2TS_SERIAL.match(low_leaf.rsplit(".", 1)[0]):
        cut = len(segs) - 1
        while cut > 0 and segs[cut - 1].lower() in (_DISC_MARKER_DIRS | _DISC_INNER_DIRS):
            cut -= 1
        return True, segs[:cut], is_iso

    return False, segs, is_iso


def rescue_short_numeric_anime_title(work: str) -> tuple[str, int | None] | None:
    """为 `86` / `24` 两位数字片名提供结构上下文救援（如 `[LoliHouse] 86 - 01 [WebRip 1080p].mkv`）。"""
    s = str(work or "").strip()
    if not s:
        return None
    # 去掉前导字幕组方括号
    body = re.sub(r"^(?:\s*[\[【][^\]】]{1,40}[\]】])+", "", s).strip(" ._-")
    m = re.match(r"^(86|24)(?:\s+[-–—]\s+|\s*[.\s_-]+[Ss]\d{1,2}[Ee]|\s*[.\s_-]+[Ee][Pp]?\s*)(\d{1,4})\b", body)
    if m:
        return m.group(1), int(m.group(2))
    m_yr = re.match(r"^(86|24)\s*[\(\[（【]?(?:19|20)\d{2}[\)\]）】]?", body)
    if m_yr:
        return m_yr.group(1), None
    return None


def apply_disc_structure_override(
    file_ir: object,
    *,
    is_disc_struct: bool,
    is_iso_file: bool,
    raw_file_name: str,
    dir_title: str,
    dir_alt_title: str,
    dir_year: int | None,
    merged_title: str,
    merged_alt: str,
    merged_year: int | None,
    merged_media_type: str | None,
    merged_season: int | None,
    saw_transparent: bool,
    merged_tid: int | None,
    merged_emt: str | None,
    merged_gid: str | None,
    title_from: str,
    normalize_fn: object,
) -> tuple[object | None, object, str | None]:
    """对 `BDMV`/`VIDEO_TS` 原盘路径直接锚定上级作品目录；对 `.iso` 屏蔽无显式季时的流水集号。"""
    if is_disc_struct:
        t = dir_title or merged_title
        out = file_ir.with_updates(  # type: ignore[attr-defined]
            raw_name=str(raw_file_name or ""),
            clean_title=t,
            alt_title=dir_alt_title or merged_alt,
            normalized_key=normalize_fn(t),  # type: ignore[operator]
            media_type_hint="movie",
            year=dir_year if dir_year is not None else merged_year,
            season=None, ep_start=None, ep_end=None, abs_ep=None,
            has_explicit_episode=False, has_explicit_season=False, season_from_dir=False,
            is_transparent_dir=saw_transparent, embedded_tmdb_id=merged_tid,
            embedded_media_type=merged_emt, episode_group_id=merged_gid,
            title_from="dir" if dir_title else title_from,
            cleaned_name=dir_title or getattr(file_ir, "cleaned_name", "") or merged_title,
        )
        return out, file_ir, "movie"
    if is_iso_file and not getattr(file_ir, "has_explicit_season", False) and not getattr(file_ir, "is_special", False) and merged_season is None:
        file_ir = file_ir.with_updates(ep_start=None, ep_end=None, abs_ep=None, has_explicit_episode=False)  # type: ignore[attr-defined]
        if merged_media_type == "tv" and not getattr(file_ir, "is_variety", False):
            merged_media_type = "movie"
    return None, file_ir, merged_media_type


__all__ = [
    "KNOWN_NUMERIC_SHORT_TITLES",
    "apply_disc_structure_override",
    "detect_disc_structure_anchor",
    "extract_explicit_edition",
    "extract_trailing_edition",
    "rescue_short_numeric_anime_title",
    "strip_crc32_brackets",
]
