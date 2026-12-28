# -*- coding: utf-8 -*-
"""通用 HTML 适配器：按「列表页 → 详情页 → 分集页 → m3u8/mp4」的通用规则解析。

适用于服务端渲染（Next.js / Nuxt / 传统模板）的短剧站点：
- fetch_new: 抓入口页，按 detail_re 收集剧集详情链接；
- load_detail: 从详情页提取标题/封面/简介/标签/上线日期/分集清单（JSON-LD、meta、链接、内嵌 JSON 多重兜底）；
- resolve_play_url: 打开分集页，从页面或内嵌 JSON 中提取 m3u8 / mp4 地址。

站点改版时，只需要在子类里改几个正则，或在平台设置里覆盖 options。
"""
from __future__ import annotations

import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..utils import (
    clean_multiline,
    clean_text,
    dedupe_keep_order,
    find_media_urls,
    normalize_media_url,
    parse_date,
    slugify,
)
from .base import BaseAdapter, RawDrama, RawEpisode

_GENERIC_TITLE_SUFFIXES = [
    r"\s*[-|–—]\s*(?:Watch Online|Watch Free|Full Episodes?|ShortMax|NetShort|ReelShort|FlickReels|MoboReels|Free3Drama|DramaBox|GoodShort)\b.*$",
    r"\s*(?:Full Episodes?|Watch Online|Watch Free)\b.*$",
    r"\s*\|\s*[A-Za-z0-9 .&'-]{2,30}$",
]


class GenericHtmlAdapter(BaseAdapter):
    # ---- 可按站点覆盖的规则 -------------------------------------------------
    entry_urls: list[str] = []
    # 详情页路径必须匹配 detail_re，且不匹配 detail_exclude_re
    detail_re: str = r"/(?:drama|episode|episodes|movie|playlet|show|detail|video|series|watch|short)s?/[^/?#]+"
    detail_exclude_re: str = r"(?:-ep-|[-/]ep[-_]?\d+|episode[-_]?\d+)"
    # 从 URL 中提取剧集 ID
    id_re: str = r"(\d{4,}|[0-9a-f]{24})"
    # 分集号：匹配分集链接
    episode_re: str = r"(?:-ep-|episode[-_]?|/ep[-_]?)(\d+)(?:$|[?#/&])"
    # 标签链接
    tag_re: str = r"/(?:genres?|tags?|categor(?:y|ies)|classify|theme)s?/[^/?#]+"
    # 判断是否为分集链接（默认同一 episode_re）
    locked_hint_re: str = r"lock|vip|premium"

    def __init__(self, client, options: dict | None = None):
        super().__init__(client, options)
        self.base_url = (self.options.get("base_url") or self.base_url or "").rstrip("/")

    # ------------------------------------------------------------------ 工具
    def _entries(self) -> list[str]:
        urls = self.options.get("entry_urls") or self.entry_urls
        base = self.base_url
        out: list[str] = []
        for u in urls:
            out.append(urljoin(base + "/", u) if base else u)
        return dedupe_keep_order(out)

    def _same_site(self, url: str) -> bool:
        if not self.base_url:
            return True
        try:
            host_a = urlsplit(url).netloc.lower().replace("www.", "")
            host_b = urlsplit(self.base_url).netloc.lower().replace("www.", "")
        except ValueError:
            return False
        return host_a == host_b or host_a.endswith("." + host_b) or host_b.endswith("." + host_a)

    def _extract_id(self, url: str) -> str | None:
        path = urlsplit(url).path
        matches = re.findall(self.id_re, path)
        if matches:
            return matches[-1]
        seg = path.rstrip("/").split("/")[-1]
        seg = re.sub(r"[?#].*$", "", seg)
        return seg or None

    def _clean_title(self, title: str) -> str:
        t = clean_text(title)
        for pat in _GENERIC_TITLE_SUFFIXES:
            t = re.sub(pat, "", t, flags=re.I).strip()
        return t

    def _normalize_page_url(self, url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}{parts.path}"

    async def _get_text(self, url: str) -> tuple[str, str]:
        from ..http import request_with_retry

        resp = await request_with_retry(self.client, "GET", url, attempts=3, base_delay=0.7)
        resp.raise_for_status()
        return resp.text, str(resp.url)

    # ------------------------------------------------------------------ 发现
    async def fetch_new(self, days: int, limit: int) -> list[RawDrama]:
        found: dict[str, RawDrama] = {}
        for entry in self._entries():
            if len(found) >= limit:
                break
            try:
                html, final_url = await self._get_text(entry)
            except Exception:  # noqa: BLE001 - 单个入口失败不影响其他入口
                continue
            soup = BeautifulSoup(html, "lxml")
            for a in soup.find_all("a", href=True):
                href = (a.get("href") or "").strip()
                if not href or href.startswith(("javascript:", "mailto:", "#", "tel:")):
                    continue
                absu = urljoin(final_url, href)
                if not absu.startswith(("http://", "https://")):
                    continue
                path = urlsplit(absu).path
                if not re.search(self.detail_re, path) or re.search(self.detail_exclude_re, path):
                    continue
                if not self._same_site(absu):
                    continue
                pid = self._extract_id(absu)
                if not pid:
                    continue
                page_url = self._normalize_page_url(absu)
                text = clean_text(a.get_text(" "))
                if text and (len(text) > 60 or text.lower() in ("play", "play now", "watch now", "watch", "view more")):
                    text = ""
                existing = found.get(pid)
                if existing is None:
                    title = text or self._clean_title(page_url.rstrip("/").split("/")[-1].rsplit("-", 1)[0].replace("-", " ").title())
                    found[pid] = RawDrama(
                        platform=self.name,
                        platform_id=pid,
                        title=title or f"{self.display_name}-{pid}",
                        source_url=page_url,
                        country=self.options.get("country") or self.default_country,
                        release_date=_card_release_date(a, text),
                    )
                elif text and (not existing.title or existing.title == page_url.rstrip("/").split("/")[-1].replace("-", " ").title()):
                    existing.title = text
        return list(found.values())[:limit]

    # ------------------------------------------------------------------ 详情
    async def load_detail(self, drama: RawDrama) -> RawDrama:
        if drama.episodes_loaded:
            return drama
        try:
            html, final_url = await self._get_text(drama.source_url)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"打开详情页失败：{exc}") from exc
        return self.parse_detail(html, final_url, drama)

    def parse_detail(self, html: str, page_url: str, drama: RawDrama) -> RawDrama:
        soup = BeautifulSoup(html, "lxml")
        ld = _pick_json_ld(soup)
        meta = _meta_map(soup)

        title = ""
        if ld.get("name"):
            title = clean_text(ld["name"])
        if not title:
            title = self._clean_title(meta.get("og:title") or meta.get("twitter:title") or "")
        if not title:
            h1 = soup.find("h1")
            title = self._clean_title(h1.get_text(" ")) if h1 else ""
        if not title:
            title = drama.title
        title = self._clean_title(title) or drama.title

        cover = _ld_image(ld.get("image")) or meta.get("og:image") or meta.get("twitter:image") or drama.cover_url
        cover = normalize_media_url(cover)
        if cover.startswith("//"):
            cover = "https:" + cover

        synopsis = ""
        for candidate in (ld.get("description"), meta.get("og:description"), meta.get("description")):
            if candidate and len(clean_text(candidate)) > 20:
                synopsis = clean_multiline(candidate)
                break
        if not synopsis:
            synopsis = _find_synopsis_block(soup, html)

        tags: list[str] = []
        genre = ld.get("genre")
        if isinstance(genre, str):
            tags.extend([g.strip() for g in genre.split(",") if g.strip()])
        elif isinstance(genre, (list, tuple)):
            tags.extend([clean_text(g) for g in genre if isinstance(g, str)])
        for a in soup.find_all("a", href=True):
            if re.search(self.tag_re, a["href"]):
                t = clean_text(a.get_text(" "))
                if 1 < len(t) <= 30 and not t.lower().startswith(("view", "more", "see ")):
                    tags.append(t)
        tags = dedupe_keep_order(tags)[:12]

        release = _extract_release_date(html, ld, meta, soup) or drama.release_date

        # 先写入页面声明的总集数，供子类 extract_episodes 判断是否需要补全/翻页
        drama.total_episodes = max(int(drama.total_episodes or 0), _extract_total_episodes(html, soup))
        episodes = self.extract_episodes(soup, html, page_url, drama)

        # 标题里若带 "EP 1" 之类，去掉
        title = re.sub(r"\s*[-–—]?\s*EP\.?\s*\d+\s*$", "", title, flags=re.I).strip() or title

        drama.title = title
        drama.cover_url = cover
        drama.synopsis = synopsis
        drama.tags = tags
        drama.release_date = release
        drama.episodes = episodes
        drama.episodes_loaded = True
        max_ep_no = max((int(e.ep_no) for e in episodes), default=0)
        drama.total_episodes = max(len(episodes), max_ep_no, int(drama.total_episodes or 0))
        if not drama.country:
            drama.country = self.options.get("country") or self.default_country
        return drama

    # 分集解析：子类可覆盖
    def extract_episodes(self, soup: BeautifulSoup, html: str, page_url: str, drama: RawDrama) -> list[RawEpisode]:
        eps: dict[int, RawEpisode] = {}
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith(("javascript:", "#")):
                continue
            absu = urljoin(page_url, href)
            m = re.search(self.episode_re, absu, flags=re.I)
            if not m:
                continue
            try:
                ep_no = int(m.group(1))
            except (ValueError, IndexError):
                continue
            if ep_no <= 0 or ep_no > 5000:
                continue
            label = clean_text(a.get_text(" "))
            title = label if label and not label.isdigit() else f"{drama.title}-EP.{ep_no}"
            is_free = not bool(re.search(self.locked_hint_re, str(a), flags=re.I))
            eps.setdefault(
                ep_no,
                RawEpisode(
                    ep_no=ep_no, title=title, is_free=is_free, page_url=self._normalize_page_url(absu)
                ),
            )
        # 兜底一：页面脚本 / RSC / 内嵌数据里出现但未渲染成 <a> 的分集 URL
        for url, ep_no in self._episode_urls_in_text(html, page_url):
            if ep_no not in eps:
                eps[ep_no] = RawEpisode(
                    ep_no=ep_no, title=f"{drama.title}-EP.{ep_no}", is_free=True, page_url=url,
                )
        # 兜底二：内嵌 JSON 中的分集数组（即使 HTML 已解析出前几十集也合并，避免只拿到首屏分集）
        for ep in _episodes_from_json(html, page_url, drama.title):
            if ep.ep_no not in eps:
                eps[ep.ep_no] = ep
            elif not eps[ep.ep_no].play_url and ep.play_url:
                eps[ep.ep_no].play_url = ep.play_url
        if not eps:
            # 再兜底：详情页本身作为第 1 集
            eps[1] = RawEpisode(ep_no=1, title=f"{drama.title}-EP.1", is_free=True, page_url=page_url)
        return [eps[k] for k in sorted(eps)]

    def _episode_urls_in_text(self, html: str, page_url: str) -> list[tuple[str, int]]:
        """从转义过的 JS/JSON 文本里提取匹配 episode_re 的 URL 及集号。"""
        if not html:
            return []
        text = html.replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/")
        out: dict[str, int] = {}
        for raw in re.findall(r"https?://[^\s\"'<>\\)]+|/(?:[^\s\"'<>\\()/]+/)*[^\s\"'<>\\()/]+", text):
            u = raw.rstrip(").,;]}")
            m = re.search(self.episode_re, u, flags=re.I)
            if not m:
                continue
            try:
                ep_no = int(m.group(1))
            except (ValueError, IndexError):
                continue
            if 0 < ep_no <= 5000:
                out.setdefault(self._normalize_page_url(urljoin(page_url, u)), ep_no)
        return [(u, n) for u, n in out.items()]

    # ------------------------------------------------------------------ 播放
    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        if episode.get("play_url"):
            return {"url": episode["play_url"], "locked": False}
        page_url = episode.get("page_url") or drama.get("source_url")
        if not page_url:
            return {"locked": True, "reason": "缺少分集页面地址"}
        try:
            html, final_url = await self._get_text(page_url)
        except Exception as exc:  # noqa: BLE001
            return {"locked": False, "error": f"打开分集页失败：{exc}"}
        url = extract_media_url(html)
        if url:
            url = urljoin(final_url, url)
            return {
                "url": url,
                "locked": False,
                "headers": {"Referer": final_url},
            }
        return {"locked": True, "reason": "分集页面中没有找到可播放的视频地址（可能需要登录/付费解锁，或站点结构已变化）"}


# ----------------------------------------------------------------------------
# HTML / JSON 解析辅助
# ----------------------------------------------------------------------------
def _pick_json_ld(soup: BeautifulSoup) -> dict:
    candidates: list[dict] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                if "@graph" in item:
                    stack.append(item["@graph"])
                candidates.append(item)
    wanted = ("Movie", "TVSeries", "TVShow", "VideoObject", "CreativeWork", "Episode", "Product")
    for c in candidates:
        t = c.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(x in wanted for x in types) and (c.get("name") or c.get("description")):
            return c
    for c in candidates:
        if c.get("name"):
            return c
    return {}


def _ld_image(value) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("url") or value.get("contentUrl") or ""
    if isinstance(value, list) and value:
        return _ld_image(value[0])
    return ""


def _meta_map(soup: BeautifulSoup) -> dict:
    out: dict[str, str] = {}
    for m in soup.find_all("meta"):
        key = m.get("property") or m.get("name") or m.get("itemprop")
        if key and m.get("content") and key not in out:
            out[key.lower()] = m["content"]
    return out


def _find_synopsis_block(soup: BeautifulSoup, html: str) -> str:
    # 1) 常见 class/id
    for kw in ("synopsis", "introduce", "intro", "summary", "description", "desc"):
        for el in soup.find_all(attrs={"class": re.compile(kw, re.I)}):
            text = clean_multiline(el.get_text(" "))
            if 40 <= len(text) <= 3000:
                return text
    # 2) 内嵌 JSON 里的介绍字段
    m = re.search(
        r'"(?:introduce|introduction|synopsis|summary|description|desc|intro|plot)"\s*:\s*"((?:[^"\\]|\\.){40,3000})"',
        html,
    )
    if m:
        try:
            return clean_multiline(json.loads('"' + m.group(1) + '"'))
        except ValueError:
            return clean_multiline(m.group(1))
    return ""


def _extract_release_date(html: str, ld: dict, meta: dict, soup: BeautifulSoup) -> str | None:
    for key in ("uploadDate", "datePublished", "dateCreated", "releaseDate"):
        d = parse_date(ld.get(key))
        if d:
            return d
    for key in ("article:published_time", "og:updated_time", "og:release_date", "datepublished"):
        d = parse_date(meta.get(key))
        if d:
            return d
    m = re.search(
        r'"(?:upload_date|release_time|releaseTime|online_time|onlineTime|publish_time|publishTime|'
        r'published_at|publishedAt|publish_at|publishAt|create_time|createTime|pub_date|pubDate|add_time|addTime|'
        r'release_date|releaseDate|datePublished|date_published|dateCreate|uploadDate|firstAirDate|'
        r'first_air_date|airedDate|aired_date|premiereDate|premiere_date)"\s*:\s*"?'
        r'([^",}\]]{6,30})',
        html,
    )
    if m:
        d = parse_date(m.group(1))
        if d:
            return d
    # 毫秒时间戳字段
    m = re.search(
        r'"(?:release_time|publish_time|publishTime|online_time|create_time|published_at|datePublished|'
        r'uploadDate|releaseDate|dateCreate|firstAirDate|premiereDate)"\s*:\s*(1[5-9]\d{11})',
        html,
    )
    if m:
        d = parse_date(int(m.group(1)))
        if d:
            return d
    text = clean_text(soup.get_text(" "))
    date_pat = (
        r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}"
        r"|[A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+20\d{2}"
        r"|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\.?,?\s+20\d{2})"
    )
    m = re.search(
        r"(?:Release Date|Released|Published|Premiere(?:d)?|First Aired|上线时间|上线日期|发布日期|更新时间|首播)"
        r"\s*[:：]?\s*" + date_pat,
        text,
    )
    if m:
        return parse_date(m.group(1))
    # 页面 JSON 里直接出现 datePublished（有时在脚本变量里而不是 JSON 字符串键）
    m = re.search(r"datePublished\s*[:=]\s*['\"](20\d{2}[-/]\d{1,2}[-/]\d{1,2})", html)
    if m:
        return parse_date(m.group(1))
    # 兜底：部分站点（如 ShortMax）网页端不下发上线日期字段，但封面 CDN 路径带上传日期 /cover/YYYY/MM/DD/
    cover_url = meta.get("og:image") or meta.get("twitter:image") or ""
    d = extract_cover_date(cover_url)
    if d:
        return d
    # 页面主封面图 <img> 中的日期路径
    for img in soup.find_all("img", src=True):
        src = img["src"]
        if "cover" in src.lower():
            d = extract_cover_date(src)
            if d:
                return d
    return None


def extract_cover_date(url: str | None) -> str | None:
    """从封面/海报 CDN URL 的上传日期目录（如 /images/cover/2026/09/17/xxx.jpg）提取日期。

    仅接受合理范围内的日期（2018-01-01 ~ 今天+30天），避免误匹配普通数字目录。
    """
    if not url:
        return None
    m = re.search(r"/(?:cover|covers|images/cover)/(\d{4})/(\d{1,2})/(\d{1,2})/", str(url), flags=re.I)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    iso = parse_date(f"{y}-{mo:02d}-{d:02d}")
    if not iso:
        return None
    from datetime import date, timedelta

    today = date.today()
    if date.fromisoformat(iso) < date(2018, 1, 1) or date.fromisoformat(iso) > today + timedelta(days=30):
        return None
    return iso


def _card_release_date(a, card_text: str = "") -> str | None:
    """从列表页单张剧集卡片里提取上线日期：先看卡片文字里的明确日期，再看封面图上传日期目录。"""
    text = clean_text(card_text or "")
    m = re.search(
        r"(?:Release|Released|Published|上线|更新)\s*[:：]?\s*(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2})",
        text, flags=re.I,
    )
    if m:
        d = parse_date(m.group(1))
        if d:
            return d
    img = a.find("img", src=True) if a is not None else None
    if img is None and a is not None and getattr(a, "parent", None) is not None:
        img = a.parent.find("img", src=True)
    if img is not None:
        return extract_cover_date(img.get("src") or img.get("data-src") or "")
    return None


def _extract_total_episodes(html: str, soup: BeautifulSoup) -> int:
    for pat in (
        r'"(?:total_episodes?|episode_count|episodeCount|total_episode|episode_total|episodes_count|chapter_count|chapterCount|totalEpisode|episodeTotal|episTotal|allEpis)"\s*:\s*"?(\d{1,4})',
    ):
        m = re.search(pat, html)
        if m:
            return int(m.group(1))
    text = soup.get_text(" ")
    m = re.search(r"(\d{1,4})\s*(?:Episodes|EPs|集)\b", text, flags=re.I)
    if m:
        n = int(m.group(1))
        if 0 < n < 2000:
            return n
    return 0


def _iter_json_blobs(html: str):
    """解析页面里可被标准 JSON 解析的内嵌数据块。"""
    # <script type="application/json"> / __NEXT_DATA__
    for m in re.finditer(r'<script[^>]*type=["\']application/(?:ld\+)?json["\'][^>]*>(.*?)</script>', html, flags=re.S | re.I):
        raw = m.group(1).strip()
        if len(raw) < 20:
            continue
        try:
            yield json.loads(raw)
        except ValueError:
            continue
    m = re.search(r"<script[^>]*id=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>", html, flags=re.S | re.I)
    if m:
        try:
            yield json.loads(m.group(1))
        except ValueError:
            pass


_EP_NUM_KEYS = ("episode_num", "episode_number", "episodeNumber", "episode_no", "episodeNo", "ep_no",
                "episode", "ep_num", "epNum", "chapter_num", "chapterNum", "chapter_no", "chapterNo")
_EP_URL_KEYS = ("play_url", "playUrl", "video_url", "videoUrl", "url", "episode_url", "episodeUrl",
                "chapter_url", "chapterUrl", "hls_url", "hlsUrl", "m3u8_url", "m3u8Url", "link")


def _episodes_from_json(html: str, page_url: str, drama_title: str) -> list[RawEpisode]:
    blob_eps: dict[int, RawEpisode] = {}

    def walk(obj, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, dict):
            ep_no = None
            for k in _EP_NUM_KEYS:
                if k in obj and isinstance(obj[k], (int, str)) and str(obj[k]).isdigit():
                    ep_no = int(obj[k])
                    break
            if ep_no and 0 < ep_no <= 5000:
                url = ""
                for k in _EP_URL_KEYS:
                    v = obj.get(k)
                    if isinstance(v, str) and v:
                        url = v
                        break
                if url or any(k.startswith(("episode", "chapter")) for k in obj):
                    play = ""
                    for k in ("play_url", "playUrl", "video_url", "videoUrl", "hls_url", "hlsUrl", "m3u8_url", "m3u8Url"):
                        if isinstance(obj.get(k), str) and obj[k]:
                            play = normalize_media_url(obj[k])
                            break
                    blob_eps.setdefault(
                        ep_no,
                        RawEpisode(
                            ep_no=ep_no,
                            title=clean_text(obj.get("title") or obj.get("name") or f"{drama_title}-EP.{ep_no}"),
                            page_url=urljoin(page_url, normalize_media_url(url)) if url else "",
                            play_url=play if re.search(r"\.(m3u8|mp4)", play, re.I) else "",
                            is_free=not bool(obj.get("is_lock") or obj.get("isLock") or obj.get("locked")),
                        ),
                    )
            for k, v in obj.items():
                if isinstance(v, str) and len(v) > 200 and v[:1] in "[{":
                    try:
                        walk(json.loads(v), depth + 1)
                    except ValueError:
                        pass
                else:
                    walk(v, depth + 1)
        elif isinstance(obj, list):
            for it in obj:
                walk(it, depth + 1)

    for blob in _iter_json_blobs(html):
        walk(blob)
    return [blob_eps[k] for k in sorted(blob_eps)]


def extract_media_url(html: str) -> str:
    """从分集页 HTML 中提取播放地址，优先 m3u8。"""
    if not html:
        return ""
    text = html.replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/")
    urls = find_media_urls(text)
    # 过滤明显的广告/统计/预览素材
    bad = re.compile(r"(?:\.css|\.js|ads?/|doubleclick|googletag|preview|trailer|poster|cover|\.ts(?:\?|$))", re.I)
    for u in urls:
        if not bad.search(urlsplit(u).path.lower()):
            return u
    return urls[0] if urls else ""
