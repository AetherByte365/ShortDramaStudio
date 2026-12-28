# -*- coding: utf-8 -*-
"""公开视频平台「转载全集」适配器（YouTube / Dailymotion）。

与 8 个原站适配器不同：这里不解析短剧平台的付费分集，而是检索 YouTube / Dailymotion
上用户自行转载的完整长片（单文件数十分钟），用 yt-dlp 提取公开流并交给下载器。

设计要点：
- source_kind = "repost"（转载源），能力等级单独标注，不与原站免费集混标；
- 入库前预检：yt-dlp extract_info 验流 + 时长过滤，避免把预告/短片/坏条目入库；
- 转载片非官方源，随时可能被下架，版权权属存疑，仅作检索补充。
"""
from __future__ import annotations

import asyncio
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .. import config, db
from ..utils import clean_text, parse_date
from .base import BaseAdapter, RawDrama, RawEpisode

log = logging.getLogger("drama.scrapers.ugc")

# 低于该时长（秒）的视为预告/短片，不入库
DEFAULT_MIN_DURATION = 480
SEARCH_KEYWORDS = "short drama full episode"

_DRAMA_RE = re.compile(
    r"(short\s*drama|micro\s*drama|mini\s*series|full\s*(?:episode|series|movie)|"
    r"reelshort|dramabox|shortmax|goodshort|flextv|微短剧|短剧)", re.I,
)


def _norm_ts(ts: Any) -> Any:
    """YouTube upload_date 为 YYYYMMDD 字符串，规整成 YYYY-MM-DD。"""
    if isinstance(ts, str) and re.fullmatch(r"\d{8}", ts):
        return f"{ts[:4]}-{ts[4:6]}-{ts[6:]}"
    return ts


def _proxy() -> str | None:
    from ..http import resolve_proxy

    return resolve_proxy(db.get_settings())


def _cookiefile() -> str | None:
    p = config.DATA_DIR / "youtube_cookies.txt"
    return str(p) if p.is_file() else None


def _ytdlp_opts(**over: Any) -> dict:
    opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "skip_download": True}
    proxy = _proxy()
    if proxy:
        opts["proxy"] = proxy
    cf = _cookiefile()
    if cf:
        opts["cookiefile"] = cf
    opts.update(over)
    return opts


def _check_playable(url: str, min_duration: int) -> tuple[bool, dict]:
    """同步 yt-dlp 提取：验流 + 时长过滤。返回 (是否可用, info)。"""
    import yt_dlp

    try:
        with yt_dlp.YoutubeDL(_ytdlp_opts()) as y:
            info = y.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001 - 预检失败即视为不可下载
        return False, {"error": str(exc)[:120]}
    dur = int(info.get("duration") or 0)
    if dur and dur < min_duration:
        return False, {"error": f"时长 {dur}s 低于 {min_duration}s"}
    fmts = info.get("formats") or []
    ok = bool(info.get("url")) or any(f.get("url") for f in fmts)
    return ok, info


class UgcBaseAdapter(BaseAdapter):
    """转载源适配器公共逻辑。子类只需提供检索实现。"""

    source_kind = "repost"
    use_ytdlp_download = True
    download_level = "ok"
    download_badge = "可下载·转载源"
    can_download_full = True
    default_country = "美国"
    verified = False

    # 子类覆盖
    base_url = ""

    def min_duration(self) -> int:
        try:
            return int(self.options.get("min_duration") or DEFAULT_MIN_DURATION)
        except (TypeError, ValueError):
            return DEFAULT_MIN_DURATION

    async def _run_sync(self, fn: Any, *args: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, fn, *args)

    # ------------------------------------------------------------------ 构造
    def _build(self, video_id: str, url: str, title: str, cover: str, synopsis: str,
               channel: str, duration: int | None, ts: Any, extra: dict | None = None) -> RawDrama:
        ep = RawEpisode(
            ep_no=1,
            title=clean_text(title)[:120],
            duration=duration,
            is_free=True,
            page_url=url,
            play_url="",
            extra={"channel": channel, "source_kind": "repost"},
        )
        ex = {"source_kind": "repost", "channel": channel, "duration": duration}
        ex.update(extra or {})
        return RawDrama(
            platform=self.name,
            platform_id=str(video_id),
            title=clean_text(title) or str(video_id),
            source_url=url,
            cover_url=cover,
            synopsis=synopsis,
            country=self.default_country,
            release_date=parse_date(_norm_ts(ts)),
            total_episodes=1,
            episodes=[ep],
            episodes_loaded=True,
            extra=ex,
        )

    async def _validate(self, candidates: list[tuple]) -> list[RawDrama]:
        """并行预检（8 线程）：验流 + 时长过滤，通过后才构造入库条目。"""
        if not candidates:
            return []
        min_dur = self.min_duration()
        loop = asyncio.get_running_loop()

        def check(item: tuple) -> tuple[tuple, bool, dict]:
            ok, info = _check_playable(item[1], min_dur)
            return item, ok, info

        validated: list[RawDrama] = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = await loop.run_in_executor(None, list, ex.map(check, candidates))
        for item, ok, info in results:
            if not ok:
                continue
            vid, url, title, cover, channel, dur, ts, _raw = item
            dur = int(info.get("duration") or dur or 0)
            title = clean_text(info.get("title") or title)
            cover = info.get("thumbnail") or cover
            channel = info.get("channel") or info.get("uploader") or channel
            mins = dur // 60 if dur else 0
            synopsis = f"时长 {mins} 分钟 · 频道 {channel} · 转载完整长片"
            validated.append(self._build(vid, url, title, cover, synopsis, channel, dur, ts))
        return validated

    # ------------------------------------------------------------------ 基类接口
    async def load_detail(self, drama: RawDrama) -> RawDrama:
        # 单集转载片：地址与封面沿用目录，不再二次解析
        return self._build(
            drama.platform_id, drama.source_url, drama.title, drama.cover_url,
            drama.synopsis, "", None, None,
        )

    def is_complete(self, drama: RawDrama) -> tuple[bool, str]:
        # 转载源是单文件完整长片，不按原站多集连续编号校验
        return True, "转载单集完整长片"

    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        url = drama.get("source_url") or episode.get("page_url") or ""
        if not url:
            return {"locked": True, "reason": "缺少转载源地址"}

        def _extract() -> dict:
            import yt_dlp

            with yt_dlp.YoutubeDL(_ytdlp_opts()) as y:
                return y.extract_info(url, download=False)

        try:
            info = await self._run_sync(_extract)
        except Exception as exc:  # noqa: BLE001
            return {"locked": True, "reason": f"yt-dlp 解析失败：{str(exc)[:120]}"}

        direct = info.get("url") or ""
        if not direct:
            fmts = [f for f in (info.get("formats") or []) if f.get("url") and f.get("vcodec") != "none"]
            if fmts:
                mp4 = [f for f in fmts if (f.get("ext") or "") == "mp4"]
                fmt = mp4[-1] if mp4 else fmts[-1]
                direct = fmt["url"]
        if not direct:
            return {"locked": True, "reason": "未能提取到公开流地址（视频可能受限或已下架）"}

        proto = str(info.get("protocol") or "")
        hls = "m3u8" in proto or ".m3u8" in direct
        return {
            "url": direct,
            "locked": False,
            "headers": {"Referer": self.base_url.rstrip("/") + "/"},
            "hls": hls,
        }


class YoutubeAdapter(UgcBaseAdapter):
    name = "youtube"
    display_name = "YouTube（转载全集）"
    base_url = "https://www.youtube.com"
    notes = "检索 YouTube 上用户转载的短剧完整长片（yt-dlp 提取公开流）；非原站分集，转载片可能随时下架。"
    download_level = "unverified"
    download_badge = "转载源·需 Cookie"
    can_download_full = False
    download_notice = (
        "【转载源·当前被人机验证拦截】目录搜索可用；但实测当前代理出口访问 YouTube 视频流触发人机验证，"
        "未登录 Cookie 时 yt-dlp 提取不到分片（2026-12-23）。可在 data/youtube_cookies.txt 放入已登录 YouTube 账号的 "
        "Netscape 格式 Cookie 后重试。条目为用户转载长片、非原站分集，权属存疑，仅作检索补充。"
    )

    async def fetch_new(self, days: int, limit: int) -> list[RawDrama]:
        import yt_dlp

        limit = max(1, min(int(limit or 20), 30))
        prefix = f"ytsearch{limit}:"
        opts = _ytdlp_opts(extract_flat="in_playlist")

        def _search() -> list[dict]:
            with yt_dlp.YoutubeDL(opts) as y:
                info = y.extract_info(prefix + SEARCH_KEYWORDS, download=False)
            return list(info.get("entries") or [])

        try:
            entries = await self._run_sync(_search)
        except Exception as exc:  # noqa: BLE001
            log.warning("YouTube 搜索失败：%s", exc)
            return []

        candidates: list[tuple] = []
        seen: set[str] = set()
        for e in entries:
            vid = e.get("id") or e.get("video_id")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            url = e.get("url") or ("https://www.youtube.com/watch?v=" + str(vid))
            if not str(url).startswith("http"):
                url = "https://www.youtube.com/" + str(url).lstrip("/")
            title = clean_text(e.get("title") or "")
            dur = int(e.get("duration") or 0)
            cover = e.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            channel = e.get("channel") or e.get("uploader") or e.get("owner") or ""
            ts = e.get("timestamp") or e.get("upload_date") or ""
            candidates.append((vid, url, title, cover, channel, dur, ts, e))
        return await self._validate(candidates)


class DailymotionAdapter(UgcBaseAdapter):
    name = "dailymotion"
    display_name = "Dailymotion（转载全集）"
    base_url = "https://www.dailymotion.com"
    notes = "检索 Dailymotion 公开 API 中的短剧完整转载长片（yt-dlp 验流下载）；非原站分集，转载片可能随时下架。"
    download_level = "unverified"
    download_badge = "转载源·当前代理被拦"
    can_download_full = False
    download_notice = (
        "【转载源·暂不可下】目录检索走 Dailymotion 公开 API 正常；但实测当前代理出口被 DM CDN 拦截："
        "播放清单 manifest 返回 403，yt-dlp 提取不到分片（2026-12-23）。更换可访问 Dailymotion 的网络/代理后可重试。"
        "条目为用户转载长片、非原站分集，权属存疑，仅作检索补充。"
    )

    async def fetch_new(self, days: int, limit: int) -> list[RawDrama]:
        limit = max(1, min(int(limit or 20), 30))
        params: dict[str, Any] = {
            "search": SEARCH_KEYWORDS,
            "limit": limit,
            "fields": "id,title,thumbnail_720_url,duration,owner.screenname,created_time,url,language",
        }
        if days and days > 0:
            params["sort"] = "recent"
        try:
            resp = await self.client.get("https://api.dailymotion.com/videos", params=params, timeout=20)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            log.warning("Dailymotion 搜索失败：%s", exc)
            return []

        candidates: list[tuple] = []
        seen: set[str] = set()
        for v in data.get("list") or []:
            vid = v.get("id")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            url = v.get("url") or ("https://www.dailymotion.com/video/" + str(vid))
            title = clean_text(v.get("title") or "")
            dur = int(v.get("duration") or 0)
            cover = v.get("thumbnail_720_url") or f"https://www.dailymotion.com/thumbnail/video/{vid}"
            owner = v.get("owner") or {}
            channel = (v.get("owner.screenname") or (owner.get("screenname") if isinstance(owner, dict) else "")) or ""
            ts = v.get("created_time") or ""
            candidates.append((vid, url, title, cover, channel, dur, ts, v))
        return await self._validate(candidates)
