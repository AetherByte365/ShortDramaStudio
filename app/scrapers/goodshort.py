# -*- coding: utf-8 -*-
"""GoodShort 适配器（网页端）。

站点结构（2026-12 实测，直连被 openresty 403 拦截，通常需要配置可访问海外的代理）：
- 首页 / 内剧集卡片链接 /drama/{slug}-{bookId}；
- 详情页内嵌章节对象 chapterVoList（首屏只含前 11 集），字段：
  chapterName（"001"）、price（0 免费 / >0 金币锁定）、m3u8Path（免费集 HLS 地址）、chapterResourceUrl；
- 全部分集清单在 /episodes/{slug}-{bookId}?page=N（服务端渲染分页，每页 24 集，BookCatalog 里带 total/pages）；
- 分集页 /episode/{slug}-{bookId}/{chapterResourceUrl} 的 BookRead.chapterInfo 里有当前集最新的 m3u8Path；
- 免费集为标准明文 TS m3u8；后续集源站不下发播放地址（金币 / VIP 锁定）。
"""
from __future__ import annotations

import asyncio
import json
import math
import random
import re
import time

from ..utils import clean_text, normalize_media_url, parse_date
from .base import RawDrama, RawEpisode
from .generic import GenericHtmlAdapter

_DRAMA_PATH_RE = re.compile(r"/drama/([^/?#]+)-(\d{6,})/?$")
_FLAT_CHAPTER_RE = re.compile(r"\{[^{}]*chapterName[^{}]*\}")
_JSON_DECODER = json.JSONDecoder()


def _normalize_text(html: str) -> str:
    return (html or "").replace("\\u002F", "/").replace("\\u002f", "/")


def _decode_json_after(text: str, key: str, container: str) -> list | dict | None:
    """在页面文本中定位 `"key":{...}` / `"key":[...]` 并用 JSON 解码器完整解析（支持嵌套）。"""
    out: list | dict | None = None
    pat = re.compile(r'"%s"\s*:\s*%s' % (re.escape(key), re.escape(container)))
    for m in pat.finditer(text):
        start = text.find(container, m.start())
        if start < 0:
            continue
        try:
            obj, _ = _JSON_DECODER.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(obj, (dict, list)) and obj:
            out = obj
            break
    return out


def _extract_chapters(text: str) -> list[dict]:
    """从详情页 / 分集列表页提取全部章节对象（兼容首屏 chapterVoList 与分页 chapterList）。"""
    found: dict[int, dict] = {}

    def take(items) -> None:
        if not isinstance(items, list):
            return
        for ch in items:
            if not isinstance(ch, dict):
                continue
            name = str(ch.get("chapterName") or "").strip()
            if not name.isdigit():
                continue
            ep_no = int(name)
            if ep_no <= 0 or ep_no > 5000:
                continue
            prev = found.get(ep_no) or {}
            merged = {**prev, **{k: v for k, v in ch.items() if v not in (None, "")}}
            # m3u8Path / price 等字段以非空值为准（分页页可能不带 m3u8Path）
            for k in ("m3u8Path", "price", "chapterResourceUrl", "id", "playTime", "publishTime", "seoChapterName", "wordNum"):
                if ch.get(k) not in (None, ""):
                    merged[k] = ch[k]
            found[ep_no] = merged

    for key in ("chapterVoList", "chapterList"):
        arr = _decode_json_after(text, key, "[")
        take(arr)
    catalog = _decode_json_after(text, "BookCatalog", "{")
    if isinstance(catalog, dict):
        take(catalog.get("chapterList"))
    if not found:
        # 兜底：没有嵌套对象时退回扁平对象正则
        for obj in _FLAT_CHAPTER_RE.findall(text):
            try:
                take([json.loads(obj)])
            except ValueError:
                continue
    return [found[k] for k in sorted(found)]


def _extract_catalog_pages(text: str) -> tuple[int, int]:
    """从 /episodes 页取 (total, pages)。"""
    catalog = _decode_json_after(text, "BookCatalog", "{")
    total = pages = 0
    if isinstance(catalog, dict):
        try:
            total = int(catalog.get("total") or 0)
        except (TypeError, ValueError):
            total = 0
        try:
            pages = int(catalog.get("pages") or 0)
        except (TypeError, ValueError):
            pages = 0
    if not total:
        m = re.search(r'"chapterCount"\s*:\s*"?(\d{1,4})', text)
        if m:
            total = int(m.group(1))
    if not pages and total:
        pages = max(1, math.ceil(total / 24))
    return total, pages


def _extract_chapter_m3u8(html: str) -> str:
    text = _normalize_text(html)
    info = _decode_json_after(text, "chapterInfo", "{")
    if isinstance(info, dict):
        url = normalize_media_url(str(info.get("m3u8Path") or ""))
        if url.startswith("http"):
            return url
    m = re.search(r'"m3u8Path"\s*:\s*"(https?://[^"]+)"', text)
    return normalize_media_url(m.group(1)) if m else ""


class GoodShortAdapter(GenericHtmlAdapter):
    name = "goodshort"
    display_name = "GoodShort"
    default_country = "美国"
    base_url = "https://www.goodshort.com"
    verified = False
    notes = "解析 GoodShort 网页端（/drama 详情 + /episodes 分页拿全部分集 + 分集页取最新 m3u8Path）；直连 403，受限网络请配置代理。"
    download_level = "partial"
    download_badge = "仅免费集可下·需代理"
    can_download_full = False
    download_notice = (
        "【仅免费集可下载】实测（2026-12-23，经本机代理）：首页与详情页可打开，免费集为标准明文 HLS（H.264+AAC）；"
        "每部剧通常仅前 6–10 集免费，后续集源站按金币 / VIP 锁定、不下发播放地址，匿名状态下无法下载全集。"
        "直连被 openresty 403 拦截，需在「定时与平台 → 下载与网络 → HTTP 代理」配置可访问海外的代理。"
    )
    download_test_note = (
        "2026-12-23 实测（代理 127.0.0.1:10808）：首页 47 部剧集可解析；抽样 10 部，免费集 m3u8Path 可拉取明文 TS；"
        "price>0 的集无 m3u8Path（金币/VIP 锁定）；全集 30–180 集不等，匿名不可下全集。"
    )
    entry_urls = ["https://www.goodshort.com/"]
    detail_re = r"^/drama/[^/?#]+"
    detail_exclude_re = r"(?!x)x"
    id_re = r"(\d{6,})"
    episode_re = r"/drama/[^/?#]+-(\d{6,})"
    tag_re = r"/(?:genres?|tags?|themes?)/[^/]+$"
    locked_hint_re = r"lock|vip|premium"

    # ------------------------------------------------------------------ 解析
    @staticmethod
    def _slug_parts(source_url: str) -> tuple[str, str]:
        m = _DRAMA_PATH_RE.search(str(source_url or "").split("?")[0])
        if not m:
            return "", ""
        return m.group(1), m.group(2)

    def _to_episode(self, ch: dict, slug: str, book_id: str, drama: RawDrama) -> RawEpisode | None:
        name = str(ch.get("chapterName") or "").strip()
        if not name.isdigit():
            return None
        ep_no = int(name)
        if ep_no <= 0 or ep_no > 5000:
            return None
        try:
            price = int(ch.get("price") or 0)
        except (TypeError, ValueError):
            price = 0
        play = normalize_media_url(str(ch.get("m3u8Path") or "").strip())
        # price>0 一定是锁定集；price==0 但列表没给 m3u8Path 的集仍视为免费，解析时再打开分集页取最新地址
        is_free = price <= 0
        resource = str(ch.get("chapterResourceUrl") or "").strip()
        if not resource and ch.get("id"):
            resource = f"{ep_no:03d}-{ch.get('id')}"
        page_url = ""
        if slug and book_id and resource:
            page_url = f"{self.base_url.rstrip('/')}/episode/{slug}-{book_id}/{resource}"
        duration = ch.get("playTime") or ch.get("wordNum")
        release = parse_date(str(ch.get("publishTime") or ""))
        title = clean_text(ch.get("seoChapterName") or "") or f"{drama.title}-EP.{ep_no}"
        return RawEpisode(
            ep_no=ep_no,
            title=title,
            duration=int(duration) if isinstance(duration, (int, str)) and str(duration).isdigit() else None,
            is_free=is_free,
            page_url=page_url,
            play_url=play if (is_free and play.startswith("http")) else "",
            extra={"price": price, "chapter_id": ch.get("id"), "publishTime": release or ""},
        )

    def extract_episodes(self, soup, html: str, page_url: str, drama: RawDrama) -> list[RawEpisode]:
        slug, book_id = self._slug_parts(page_url) if _DRAMA_PATH_RE.search(page_url or "") else self._slug_parts(drama.source_url)
        chapters = _extract_chapters(_normalize_text(html))
        eps: dict[int, RawEpisode] = {}
        for ch in chapters:
            ep = self._to_episode(ch, slug, book_id, drama)
            if ep is not None:
                eps[ep.ep_no] = ep
        if not eps:
            eps[1] = RawEpisode(ep_no=1, title=f"{drama.title}-EP.1", is_free=True, page_url=page_url)
        return [eps[k] for k in sorted(eps)]

    async def load_detail(self, drama: RawDrama) -> RawDrama:
        if not drama.episodes_loaded:
            drama = await super().load_detail(drama)
        slug, book_id = self._slug_parts(drama.source_url)
        if not slug or not book_id:
            return drama
        base = self.base_url.rstrip("/")
        catalog_url = f"{base}/episodes/{slug}-{book_id}"
        merged: dict[int, RawEpisode] = {ep.ep_no: ep for ep in drama.episodes}
        total = int(drama.total_episodes or 0)
        pages = max(1, math.ceil(total / 24)) if total else 1
        page = 1
        while page <= min(pages, 30):
            base_url = catalog_url if page == 1 else f"{catalog_url}?page={page}"
            chapters: list[dict] = []
            text = ""
            # 站点 CDN 会短暂缓存「空章节」响应：同一 URL 可能第一次有数据、随后返回空。
            # 每次重试追加时间戳参数绕过缓存，直到拿到该页章节（最多 4 次）。
            for attempt in range(4):
                bust = f"_={int(time.time() * 1000)}{random.randint(10, 99)}"
                url = f"{base_url}{'&' if '?' in base_url else '?'}{bust}"
                try:
                    html, _ = await self._get_text(url)
                except Exception:  # noqa: BLE001
                    if attempt < 3:
                        await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                text = _normalize_text(html)
                chapters = _extract_chapters(text)
                expected = page == 1 or any(
                    str(ch.get("chapterName") or "").strip().isdigit()
                    and (page - 1) * 24 < int(str(ch.get("chapterName")).strip()) <= page * 24
                    for ch in chapters
                )
                if chapters and expected:
                    break
                if attempt < 3:
                    await asyncio.sleep(0.6 * (attempt + 1))
            if not text:
                break
            if page == 1:
                t, p = _extract_catalog_pages(text)
                total = max(total, t)
                if p:
                    pages = max(pages, p)
            for ch in chapters:
                ep = self._to_episode(ch, slug, book_id, drama)
                if ep is None:
                    continue
                prev = merged.get(ep.ep_no)
                if prev is not None:
                    # 合并：保留更完整的页面地址 / 更早已知的免费标记
                    if not prev.page_url and ep.page_url:
                        prev.page_url = ep.page_url
                    if ep.ep_no and ep.extra.get("price") == 0 and prev.extra.get("price") in (None, 0):
                        prev.is_free = True
                    if not prev.play_url and ep.play_url:
                        prev.play_url = ep.play_url
                    if not prev.title or prev.title.endswith(f"EP.{ep.ep_no}"):
                        prev.title = ep.title or prev.title
                else:
                    merged[ep.ep_no] = ep
            page += 1
        drama.episodes = [merged[k] for k in sorted(merged)]
        max_ep = max((e.ep_no for e in drama.episodes), default=0)
        drama.total_episodes = max(int(drama.total_episodes or 0), total, max_ep)
        drama.episodes_loaded = True
        drama.extra = {**(drama.extra or {}), "slug_id": f"{slug}-{book_id}"}
        return drama

    # ------------------------------------------------------------------ 播放
    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        ref = {"Referer": self.base_url.rstrip("/") + "/"}
        if not episode.get("is_free", True):
            return {"locked": True,
                    "reason": "该集在 GoodShort 为金币 / VIP 锁定集（源站未下发播放地址），匿名状态下无法下载。"}
        page_url = episode.get("page_url") or ""
        if page_url:
            try:
                html, _ = await self._get_text(page_url)
                url = _extract_chapter_m3u8(html)
                if url:
                    return {"url": url, "locked": False, "hls": ".m3u8" in url.lower(), "headers": ref}
            except Exception as exc:  # noqa: BLE001
                if not episode.get("play_url"):
                    return {"locked": False, "error": f"打开 GoodShort 分集页失败：{exc}"}
        if episode.get("play_url"):
            url = normalize_media_url(episode["play_url"])
            return {"url": url, "locked": False, "hls": ".m3u8" in url.lower(), "headers": ref}
        if page_url:
            return {"locked": False, "error": "GoodShort 分集页未返回 m3u8Path，稍后重试"}
        return {"locked": True,
                "reason": "该集在 GoodShort 为金币 / VIP 锁定集（当前页未下发播放地址），匿名状态下无法下载。"}