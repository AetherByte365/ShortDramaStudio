# -*- coding: utf-8 -*-
"""预览支持：本地文件 Range 流式播放 + 远端 HLS 清单改写（经后端代理播放）。"""
from __future__ import annotations

import mimetypes
import re
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote, urljoin

from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

CHUNK = 256 * 1024
_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")

# 常见流媒体扩展名显式映射（部分系统 mimetypes 表缺少 ts / m4s）
_MEDIA_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".ts": "video/mp2t",
    ".m4s": "video/iso.segment",
    ".aac": "audio/aac",
    ".mp3": "audio/mpeg",
    ".m3u8": "application/vnd.apple.mpegurl",
}
_PLAYLIST_TYPES = ("application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl")


def guess_media_type(url_or_path: str) -> str:
    """按扩展名推断媒体类型（m3u8 → HLS 类型，未知则 octet-stream）。"""
    path = str(url_or_path or "").split("?", 1)[0].split("#", 1)[0].lower()
    for ext, mime in _MEDIA_TYPES.items():
        if path.endswith(ext):
            return mime
    guessed = mimetypes.guess_type(path)[0]
    return guessed or "application/octet-stream"


def is_playlist(url: str = "", content_type: str = "") -> bool:
    """判断一个远端响应是否为 HLS 播放列表（.m3u8 后缀或 mpegurl 类型）。"""
    ct = (content_type or "").lower()
    if any(t in ct for t in _PLAYLIST_TYPES):
        return True
    path = str(url or "").split("?", 1)[0].split("#", 1)[0].lower()
    return path.endswith(".m3u8")


def stream_local_file(path: Path, range_header: str | None, method: str = "GET") -> Response:
    """支持 Range / HEAD 的本地文件流，供 <video> 拖动播放与秒开。"""
    if not path.is_file():
        raise HTTPException(status_code=404, detail="视频文件不存在")
    stat = path.stat()
    size = stat.st_size
    media_type = guess_media_type(path.name)
    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=0, must-revalidate",
        "ETag": f'W/"{size:x}-{stat.st_mtime_ns:x}"',
        "Last-Modified": formatdate(stat.st_mtime, usegmt=True),
        "X-Content-Type-Options": "nosniff",
    }
    if str(method).upper() == "HEAD":
        return Response(
            status_code=200,
            media_type=media_type,
            headers={**base_headers, "Content-Length": str(size)},
        )

    start, end = 0, size - 1
    status = 200
    headers = dict(base_headers)
    if range_header:
        m = _RANGE_RE.match(range_header.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:  # bytes=-N 取末尾 N 字节
                length = int(m.group(2))
                start = max(0, size - length)
            if start > end or start >= size:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = end - start + 1
    headers["Content-Length"] = str(length)

    def iterator():
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    # StreamingResponse 对同步迭代器会自动放到线程池执行（iterate_in_threadpool），不会阻塞事件循环
    return StreamingResponse(iterator(), status_code=status, media_type=media_type, headers=headers)


def proxy_url(target: str, platform: str = "", base_prefix: str = "") -> str:
    prefix = base_prefix.rstrip("/")
    return f"{prefix}/api/proxy?url={quote(target, safe='')}&p={quote(platform or '', safe='')}"


def rewrite_m3u8(text: str, playlist_url: str, platform: str = "", base_prefix: str = "") -> str:
    """把 m3u8 里的分片、密钥、init 分片地址全部改写成后端代理地址。

    base_prefix 用于把代理地址补成绝对 URL（例如 http://127.0.0.1:8000）：
    前端把 m3u8 以 Blob 方式交给 hls.js 时，相对地址无法基于 blob: 解析，必须用绝对地址。
    """
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    out_lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            out_lines.append("")
            continue
        if line.startswith("#"):
            def repl(m: re.Match) -> str:
                return f'URI="{proxy_url(urljoin(playlist_url, m.group(1)), platform, base_prefix)}"'

            out_lines.append(_URI_ATTR_RE.sub(repl, line))
        else:
            out_lines.append(proxy_url(urljoin(playlist_url, line), platform, base_prefix))
    return "\n".join(out_lines)
