# -*- coding: utf-8 -*-
"""通用小工具。"""
from __future__ import annotations

import html
import io
import json
import re
import shutil
import subprocess
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import fileops

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def now_iso() -> str:
    """本地时间的 ISO 字符串（秒级）。"""
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def clean_text(value: Any, limit: int | None = None) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = _TAG_RE.sub(" ", text)
    text = text.replace("\u00a0", " ").replace("\u200b", "")
    text = _WS_RE.sub(" ", text).strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def clean_multiline(value: Any) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = _TAG_RE.sub(" ", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    lines = [_WS_RE.sub(" ", ln).strip() for ln in text.split("\n")]
    return "\n".join([ln for ln in lines if ln]).strip()


def slugify(text: str, max_len: int = 80) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    text = text.lower()
    text = re.sub(r"['\"’]", "", text)
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return text[:max_len].rstrip("-")


def safe_filename(name: str, max_len: int = 100) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name or "").strip(" ._")
    name = re.sub(r"\s+", " ", name)
    return (name[:max_len].rstrip(" ._") or "untitled")


def parse_date(value: Any) -> str | None:
    """把各种日期写法统一成 YYYY-MM-DD；解析不了返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # 毫秒
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    m = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d")
        except ValueError:
            return None
    # 英文日期：Dec 8, 2026 / 8 December 2026
    months = {k: i + 1 for i, k in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
    m = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b", s)
    if m and m.group(1)[:3].lower() in months:
        try:
            return datetime(int(m.group(3)), months[m.group(1)[:3].lower()], int(m.group(2))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(20\d{2})\b", s)
    if m and m.group(2)[:3].lower() in months:
        try:
            return datetime(int(m.group(3)), months[m.group(2)[:3].lower()], int(m.group(1))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    if re.fullmatch(r"\d{10}", s):
        return datetime.fromtimestamp(int(s)).strftime("%Y-%m-%d")
    if re.fullmatch(r"\d{13}", s):
        return datetime.fromtimestamp(int(s) / 1000).strftime("%Y-%m-%d")
    return None


def parse_duration(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return int(float(s))
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", s)
    if m:
        return int(float(m.group(1) or 0) * 3600 + float(m.group(2) or 0) * 60 + float(m.group(3) or 0))
    return None


_TITLE_NOISE_RE = re.compile(
    r"(?:\s*[-|–—]\s*(?:Full Movie|Full Episodes?|Watch Online|Watch Free|All Episodes?|ShortMax|NetShort|"
    r"ReelShort|FlickReels|MoboReels|Free3Drama|DramaBox|GoodShort)\b.*$)"
    r"|\s*[-–—]?\s*\bEP\.?\s*\d+\b\s*$"
    r"|\s*[-–—]?\s*\b\d{1,4}\s*Episodes?\b\s*$"
    r"|\s*\b(?:Full Movie|Full Episodes?|All Episodes?|Watch Online|Watch Free)\b\s*$",
    re.I,
)


def clean_drama_title(title: Any) -> str:
    """清理剧名里的站点后缀 / 集数标注 / 分集编号。"""
    t = clean_text(title)
    for _ in range(3):
        nt = _TITLE_NOISE_RE.sub("", t).strip(" -–—|·")
        if nt == t:
            break
        t = nt
    return t.strip()


def title_key(title: Any) -> str:
    """剧名归一化键：用于跨平台按剧名去重（忽略大小写、标点和集数后缀）。"""
    t = clean_drama_title(title)
    t = unicodedata.normalize("NFKC", t).lower()
    t = re.sub(r"\b(?:full movie|full episodes?|all episodes?)\b", " ", t)
    t = re.sub(r"[^\w]+", "", t).replace("_", "")
    return t


def dedupe_keep_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        key = (it or "").strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def json_loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def normalize_media_url(url: str) -> str:
    """处理 JSON 字符串里转义过的 URL（\\u002F、\\/、&amp;）。"""
    if not url:
        return ""
    url = url.replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/").replace("&amp;", "&")
    url = html.unescape(url).strip().strip('"').strip("'")
    return url


def find_media_urls(text: str) -> list[str]:
    """从 HTML / JSON / JS 字符串中提取 m3u8、mp4 地址（按出现顺序去重）。"""
    if not text:
        return []
    text = text.replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/")
    pattern = re.compile(r"https?://[^\s\"'<>\\]+?\.(?:m3u8|mp4)(?:\?[^\s\"'<>\\]*)?", re.I)
    urls = [html.unescape(m.group(0)).rstrip("),};") for m in pattern.finditer(text)]
    # m3u8 优先
    m3u8 = [u for u in urls if ".m3u8" in u.lower()]
    mp4 = [u for u in urls if ".mp4" in u.lower()]
    return dedupe_keep_order(m3u8 + mp4)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# 图片格式处理（封面）
# Windows 看图程序按文件头识别格式，扩展名与真实内容不一致（如把 WebP 存成 .jpg）
# 会提示“无效的位图文件”。下载封面时按魔数判断格式，并统一转成真正的 JPEG 再写 cover.jpg。
# ---------------------------------------------------------------------------
IMAGE_EXT = {
    "jpeg": ".jpg",
    "png": ".png",
    "webp": ".webp",
    "gif": ".gif",
    "bmp": ".bmp",
    "avif": ".avif",
    "heic": ".heic",
}


def image_kind(data: bytes) -> str:
    """按文件头魔数判断图片格式，无法识别返回空字符串。"""
    if not data:
        return ""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:2] == b"BM":
        return "bmp"
    if data[4:8] == b"ftyp":
        brand = data[8:20]
        if b"avif" in brand or b"avis" in brand:
            return "avif"
        if b"heic" in brand or b"heix" in brand or b"mif1" in brand:
            return "heic"
    return ""


def _find_ffmpeg_bin() -> str | None:
    try:
        from . import config

        for name in ("ffmpeg.exe", "ffmpeg"):
            cand = config.BIN_DIR / name
            if cand.is_file():
                return str(cand)
    except Exception:  # noqa: BLE001
        pass
    return shutil.which("ffmpeg")


def convert_to_jpeg(data: bytes) -> bytes | None:
    """把任意图片字节转为真正的 JPEG 字节；失败返回 None。"""
    if not data:
        return None
    if image_kind(data) == "jpeg":
        return data
    # 优先 Pillow（若环境已安装）
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(data)) as img:
            img.seek(0)
            frame = img.convert("RGB")
            buf = io.BytesIO()
            frame.save(buf, format="JPEG", quality=92)
            out = buf.getvalue()
            if out[:3] == b"\xff\xd8\xff":
                return out
    except Exception:  # noqa: BLE001
        pass
    # 退回 ffmpeg（项目自带 data/bin/ffmpeg.exe）
    ffmpeg = _find_ffmpeg_bin()
    if not ffmpeg:
        return None
    tmp_dir = tempfile.mkdtemp(prefix="cover_")
    try:
        src = Path(tmp_dir) / "in.img"
        dst = Path(tmp_dir) / "out.jpg"
        src.write_bytes(data)
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
             "-frames:v", "1", "-q:v", "2", str(dst)],
            capture_output=True, timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and dst.is_file():
            out = dst.read_bytes()
            if out[:3] == b"\xff\xd8\xff":
                return out
    except Exception:  # noqa: BLE001
        return None
    finally:
        fileops.remove_tree(tmp_dir, ignore_errors=True)
    return None


def ensure_cover_jpeg(path: Path) -> bool:
    """确保封面文件是真正的 JPEG；扩展名/内容不符时原位转换修复。"""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if image_kind(data) == "jpeg":
        return True
    converted = convert_to_jpeg(data)
    if not converted:
        return False
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(converted)
        tmp.replace(path)
        return True
    except OSError:
        try:
            fileops.remove_file(tmp)
        except OSError:
            pass
        return False
