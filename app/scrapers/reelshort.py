# -*- coding: utf-8 -*-
"""ReelShort 适配器（网页端，最佳努力）。

站点结构（2026-12 观察）：
- 首页 / 榜单页 /shelf/{slug}-{id}（如 /shelf/new-release-short-movies-dramas-51008057）；
- 电视剧集播放页 /episodes/episode-{N}-{slug}-{24位hexID}-{suffix}；
- 页面内嵌 Next.js props：pageProps.data 含 chapter_count（总集数）、paid_start（付费起始集）、
  video_url（当前集标准 HLS 地址）、serial_number（当前集号）；
- 全量分集清单（每集 chapter_id）在 /_next/data/{buildId}/en/movie/{slug}.json 的
  pageProps.data.online_base（2026-12-24 实测：分集页 pageProps.data 不含分集清单）；
- 封面 CDN：v-img.crazymaplestudios.com。
说明：ReelShort 网页直连有 CloudFront 区域限制，部分网络环境需配置代理；匿名仅前若干集免费，
付费集在未登录状态下源站不下发播放地址。如账号已购买/已订阅，在平台配置里填入该账号的
Cookie 后即可按账号权益解析付费集播放地址。
"""
from __future__ import annotations

import json
import re

from bs4 import BeautifulSoup

from ..utils import clean_text
from .base import RawDrama, RawEpisode
from .generic import GenericHtmlAdapter


class ReelShortAdapter(GenericHtmlAdapter):
    name = "reelshort"
    display_name = "ReelShort"
    default_country = "美国"
    base_url = "https://www.reelshort.com"
    verified = False
    notes = (
        "按 ReelShort 网页端结构解析（/episodes 播放页内嵌 Next.js 数据 + movie data API 分集清单）；"
        "CloudFront 有区域限制，受限网络请在设置里配置代理；付费集需在平台配置里填入自己已解锁账号的 Cookie。"
    )
    download_level = "partial"
    download_badge = "免费集可下·会员 Cookie 可下全集·需代理"
    can_download_full = None
    download_notice = (
        "【匿名仅免费集可下载】实测（2026-12-23，经本机代理）：匿名访问付费集时源站不下发播放地址。"
        "如你的账号已购买/已订阅该剧：在「定时与平台」的 ReelShort 平台配置「Cookie」里填入你自己"
        "已登录浏览器复制的 Cookie，再点「重试未解锁集」即可按账号权益下载付费集。"
        "直连被 CloudFront 403 拦截时，需在「定时与平台 → 下载与网络 → HTTP 代理」配置可访问海外的代理。"
    )
    download_test_note = (
        "2026-12-23 实测（代理 127.0.0.1:10808）：首页 108 个第 1 集链接可解析；样本《After the Charm Breaks》"
        "chapter_count=50、paid_start=11；第 1 集 m3u8 下载校验通过（720×1280 H.264+AAC，38.4MB）；锁定集未下发地址。"
        "2026-12-24 补测：分集页 pageProps.data 不含分集清单，全量 chapter_id 在 /_next/data/{buildId}/en/movie/"
        "{slug}.json 的 pageProps.data.online_base；按 chapter_id 拼出的分集页地址有效（免费集匿名返回 m3u8，"
        "付费集匿名无播放地址）。"
    )
    entry_urls = [
        "https://www.reelshort.com/",
        "https://www.reelshort.com/shelf/new-release-short-movies-dramas-51008057",
        "https://www.reelshort.com/shelf/top-short-movies-dramas-51008058",
    ]
    # 只接受 /movie/... 或第 1 集播放页，避免把每一集都当成一部剧
    detail_re = r"^/(?:movie/[^/]+|episodes/episode-1-[^/]+)$"
    detail_exclude_re = r"(?!x)x"
    id_re = r"([0-9a-f]{24})"
    episode_re = r"/episodes/episode-(\d+)-[^/?#]+-[0-9a-f]{24}-[a-z0-9]+"
    tag_re = r"/(?:genres?|tags?|themes?)/[^/]+$"
    locked_hint_re = r"lock|vip|premium"

    # 按剧目 slug 缓存 online_base（serial_number -> chapter 信息），避免每集都拉一次清单
    _online_base_cache: dict[str, dict[int, dict]] = {}

    @staticmethod
    def _next_data(html: str) -> dict:
        """从 Next.js 内嵌脚本里取 pageProps.data。"""
        for m in re.finditer(r"<script[^>]*>(.*?)</script>", html, re.S):
            raw = m.group(1).strip()
            if not raw or raw[0] not in "{[":
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            data = (d.get("props") or {}).get("pageProps", {}).get("data", {})
            if isinstance(data, dict) and ("chapter_count" in data or "video_url" in data or "online_base" in data):
                return data
        return {}

    @staticmethod
    def _movie_slug(url: str) -> str:
        """从 /movie/{slug} 或 /episodes/episode-{N}-{slug}-{suffix} 地址取剧目 slug。"""
        url = (url or "").split("#")[0].split("?")[0]
        m = re.search(r"/movie/([^/]+)", url)
        if m:
            return m.group(1)
        m = re.search(r"/episodes/episode-\d+-(.+)-[^-]+$", url)
        return m.group(1) if m else ""

    def _ep_page_url(self, slug: str, ep_no: int, chapter_id: str) -> str:
        return f"{self.base_url}/episodes/episode-{ep_no}-{slug}-{chapter_id}" if slug else ""

    async def _fetch_online_base(self, page_url: str, html: str | None = None) -> dict[int, dict]:
        """从 /_next/data/{buildId}/en/movie/{slug}.json 取 online_base（serial_number -> chapter 信息）。

        分集页 pageProps.data 只有当前集信息，全量分集清单（每集 chapter_id）
        只在 movie data API 里；拿不到就返回空 dict，由调用方回退旧行为。
        """
        slug = self._movie_slug(page_url)
        if not slug:
            return {}
        cached = self._online_base_cache.get(slug)
        if cached:
            return cached
        if html is None:
            try:
                html, _ = await self._get_text(page_url)
            except Exception:  # noqa: BLE001
                return {}
        m = re.search(r'"buildId"\s*:\s*"([^"]+)"', html or "")
        if not m:
            return {}
        api_url = f"{self.base_url}/_next/data/{m.group(1)}/en/movie/{slug}.json?slug={slug}"
        try:
            text, _ = await self._get_text(api_url)
            payload = json.loads(text)
        except Exception:  # noqa: BLE001
            return {}
        online_base = ((payload.get("pageProps") or {}).get("data") or {}).get("online_base") or []
        chapters: dict[int, dict] = {}
        for it in online_base:
            if not isinstance(it, dict):
                continue
            try:
                n = int(it.get("serial_number") or 0)
                chapter_type = int(it.get("chapter_type") or 0)
            except (TypeError, ValueError):
                continue
            if n <= 0 or chapter_type != 1 or not it.get("chapter_id"):
                continue  # 跳过预告（serial 0）与非正片
            chapters[n] = it
        if chapters:
            self._online_base_cache[slug] = chapters
        return chapters

    def extract_episodes(self, soup: BeautifulSoup, html: str, page_url: str, drama: RawDrama) -> list[RawEpisode]:
        data = self._next_data(html)
        if data:
            total = int(data.get("chapter_count") or 0)
            try:
                paid_start = int(data.get("paid_start") or 0)
            except (TypeError, ValueError):
                paid_start = 0
            cur = int(data.get("serial_number") or 1)
            video = str(data.get("video_url") or "").replace("\\u002F", "/").replace("\\/", "/").strip()
            drama.total_episodes = total
            drama.extra["paid_start"] = paid_start
            if paid_start > 0:
                drama.extra["lock_begin"] = paid_start - 1

            def is_free(n: int) -> bool:
                return paid_start <= 0 or n < paid_start

            slug = self._movie_slug(page_url)
            eps: dict[int, RawEpisode] = {}
            if video:
                eps[cur] = RawEpisode(
                    ep_no=cur,
                    title=f"{drama.title}-EP.{cur}",
                    is_free=is_free(cur),
                    page_url=page_url.split("?")[0],
                    play_url=video,
                )
            # 部分渲染路径 pageProps.data 自带 online_base：直接拼出全量分集页地址
            for it in (data.get("online_base") or []):
                if not isinstance(it, dict):
                    continue
                try:
                    n = int(it.get("serial_number") or 0)
                    chapter_type = int(it.get("chapter_type") or 0)
                except (TypeError, ValueError):
                    continue
                if n <= 0 or n in eps or chapter_type != 1 or not it.get("chapter_id"):
                    continue
                eps[n] = RawEpisode(
                    ep_no=n, title=f"{drama.title}-EP.{n}", is_free=is_free(n),
                    page_url=self._ep_page_url(slug, n, str(it.get("chapter_id"))),
                )
            for n in range(1, total + 1):
                if n in eps:
                    continue
                # 地址未知的集先留空 page_url，由 load_detail 用 movie data API 补全
                eps[n] = RawEpisode(ep_no=n, title=f"{drama.title}-EP.{n}", is_free=is_free(n), page_url="")
            return [eps[k] for k in sorted(eps)]

        # 兜底：页面锚点里出现的分集链接
        eps: dict[int, RawEpisode] = {}
        ep_re = re.compile(self.episode_re)
        for a in soup.find_all("a", href=True):
            absu = self.abs_url(a["href"].strip(), page_url)
            m = ep_re.search(absu)
            if not m:
                continue
            ep_no = int(m.group(1))
            if ep_no <= 0 or ep_no > 5000 or ep_no in eps:
                continue
            label = clean_text(a.get_text(" "))
            eps[ep_no] = RawEpisode(
                ep_no=ep_no,
                title=label if label and not label.isdigit() else f"{drama.title}-EP.{ep_no}",
                is_free=not bool(re.search(self.locked_hint_re, str(a), flags=re.I)),
                page_url=absu.split("?")[0],
            )
        if 1 not in eps and "/episodes/episode-1-" in page_url:
            eps[1] = RawEpisode(ep_no=1, title=f"{drama.title}-EP.1", is_free=True,
                                 page_url=page_url.split("?")[0])
        if not eps:
            eps[1] = RawEpisode(ep_no=1, title=f"{drama.title}-EP.1", is_free=True,
                                 page_url=page_url.split("?")[0])
        return [eps[k] for k in sorted(eps)]

    async def load_detail(self, drama: RawDrama) -> RawDrama:
        """通用解析后，用 movie data API 的 online_base 补全每集页面地址。

        2026-12-24 之前：分集页 pageProps.data 只有当前集 video_url，其余集 page_url
        全部留空，导致除当前集外一律被判「付费锁定」——其实只是没有地址可解析。
        """
        drama = await super().load_detail(drama)
        if len(drama.episodes) <= 1:
            return drama
        missing = [e for e in drama.episodes if not e.page_url and not e.play_url]
        if not missing:
            return drama
        chapters = await self._fetch_online_base(drama.source_url)
        if not chapters:
            return drama
        slug = self._movie_slug(drama.source_url)
        paid_start = int(drama.extra.get("paid_start") or 0)

        def is_free(n: int) -> bool:
            return paid_start <= 0 or n < paid_start

        for e in missing:
            it = chapters.get(int(e.ep_no))
            if it:
                e.page_url = self._ep_page_url(slug, int(e.ep_no), str(it.get("chapter_id")))
                e.is_free = is_free(int(e.ep_no))
        known = {int(e.ep_no) for e in drama.episodes}
        for n in sorted(chapters):
            if n in known:
                continue
            drama.episodes.append(RawEpisode(
                ep_no=n, title=f"{drama.title}-EP.{n}", is_free=is_free(n),
                page_url=self._ep_page_url(slug, n, str(chapters[n].get("chapter_id"))),
            ))
        drama.episodes.sort(key=lambda e: int(e.ep_no))
        drama.total_episodes = max(int(drama.total_episodes or 0), max(chapters))
        return drama

    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        ref = {"Referer": self.base_url + "/"}
        ep_no = int(episode.get("ep_no") or 0)
        page_url = str(episode.get("page_url") or "").strip()
        if not page_url and ep_no > 0:
            # 旧数据没存 page_url：按 online_base 现拼，保证「重试未解锁集」也能解析
            source_url = str(drama.get("source_url") or "")
            chapters = await self._fetch_online_base(source_url)
            it = chapters.get(ep_no)
            if it:
                page_url = self._ep_page_url(self._movie_slug(source_url), ep_no, str(it.get("chapter_id")))
        fetch_err = ""
        if page_url:
            try:
                html, _ = await self._get_text(page_url)
                data = self._next_data(html)
                video = str(data.get("video_url") or "").replace("\\u002F", "/").replace("\\/", "/").strip()
                if video.startswith("http"):
                    return {"url": video, "locked": False, "headers": ref, "hls": True}
            except Exception as exc:  # noqa: BLE001 - 网络失败按解析失败处理，让下载器重试
                fetch_err = str(exc)
        if episode.get("play_url"):
            return {"url": episode["play_url"], "locked": False, "headers": ref, "hls": True}
        if fetch_err:
            return {"locked": False, "error": f"打开分集页失败：{fetch_err}"}
        has_cookie = bool(str(self.options.get("cookies") or "").strip())
        if has_cookie:
            reason = (f"第{ep_no}集已带 Cookie 解析仍未返回播放地址：Cookie 可能已过期，"
                      "或该集不在当前账号的已购/已订阅范围内。")
        else:
            reason = (f"第{ep_no}集未返回播放地址（付费/会员集，匿名仅免费集可看）。"
                      "如你的账号已购买/已订阅：在「定时与平台」的 ReelShort 平台配置里填入该账号的 Cookie 后重试。")
        return {"locked": True, "reason": reason}


def _total_from_html(html: str) -> int:
    for pat in (
        r'"(?:total_episodes?|episode_count|episodeCount|totalEpisode|episodeTotal|episodes_count)"\s*:\s*"?(\d{1,4})',
        r'"(?:chapterCount|chapter_count)"\s*:\s*"?(\d{1,4})',
    ):
        m = re.search(pat, html)
        if m:
            return int(m.group(1))
    return 0
