# -*- coding: utf-8 -*-
"""MoboReels 适配器（网页端 Nuxt SSR，解析 window.__NUXT__ 载荷）。

站点结构（2026-12 实测）：
- 列表页 /dramas，卡片链接 /drama/{slug}-{数字ID}；
- 详情页 /drama/{slug}-{id} 内嵌 window.__NUXT__，其中 data[0] 包含：
  * series：seriesName / coverUrl / description / types / allEpis / lastEpis /
    payEpisFrom / datePublished（上线日期）/ uploadDate；
  * list：全部分集 [{episNum, episId, isFree, isLock, mediaUrl}]；
  * detail：当前集 [{mediaUrl(直链 mp4), m3u8Url, isLock, ...}]；
- 分集页 /episode/{slug}-{id}-{N}，同样带 __NUXT__ 载荷，detail 里是当前集的播放地址；
- 付费/锁定集（episNum >= payEpisFrom）在页面里不带 mediaUrl，需要解锁后才返回。
"""
from __future__ import annotations

import re

from ..js_lite import extract_nuxt_payload
from ..utils import clean_drama_title, clean_multiline, clean_text, normalize_media_url, parse_date
from .base import RawDrama, RawEpisode
from .generic import GenericHtmlAdapter

_EP_PAGE_RE = re.compile(r"/episode/([^/?#]+)-(\d+)-(\d+)/?$")
_DRAMA_PATH_RE = re.compile(r"/drama/([^/?#]+)-(\d+)")


def _nuxt_root(html: str) -> dict:
    """从 __NUXT__ 载荷里找到含 series/list/detail 的那条记录。"""
    data = extract_nuxt_payload(html)
    found: list[dict] = []
    seen: set[int] = set()

    def walk(node, depth: int) -> None:
        if depth > 7 or id(node) in seen:
            return
        if isinstance(node, dict):
            seen.add(id(node))
            if isinstance(node.get("series"), dict) and (
                isinstance(node.get("list"), list) or isinstance(node.get("detail"), dict)
            ):
                found.append(node)
                return
            for val in node.values():
                walk(val, depth + 1)
        elif isinstance(node, list):
            seen.add(id(node))
            for val in node[:60]:
                walk(val, depth + 1)

    walk(data, 0)
    return found[0] if found else {}


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _media_from_detail(detail: dict) -> tuple[str, bool]:
    """返回 (播放地址, 是否 HLS)；优先直链 mp4，其次 m3u8。"""
    for key in ("mediaUrl", "resolvedMediaUrl"):
        url = normalize_media_url(str(detail.get(key) or ""))
        if url.startswith("http"):
            return url, ".m3u8" in url.lower()
    for key in ("m3u8Url", "hlsUrl", "playUrl"):
        url = normalize_media_url(str(detail.get(key) or ""))
        if url.startswith("http"):
            return url, True
    return "", False


class MoboReelsAdapter(GenericHtmlAdapter):
    name = "moboreels"
    display_name = "MoboReels"
    default_country = "美国"
    base_url = "https://www.moboreels.com"
    verified = True
    notes = "解析 MoboReels 详情页/分集页的 __NUXT__ 数据：一次性拿到全部分集、简介、封面、上线日期；分集页取当前集播放地址。"
    download_level = "partial"
    download_badge = "仅免费集可下·不能下全集"
    can_download_full = False
    download_notice = (
        "【可下出正常画面，但不能下全集】实测（2026-12-23）下载的 MP4 有正常画面和声音（H.264 1080×1920 + AAC），清晰度较好；"
        "但匿名访问下每部剧通常只有前几集免费可下（实测样本 61 集仅前 7 集免费），后续为付费解锁集，源站不下发视频地址，"
        "因此「下载全集」实际只会下载免费可播集，锁定集会标记为「未解锁」自动跳过。如需下载其余集，只能使用你自己已开通会员的 Cookie。"
    )
    download_test_note = "2026-12-23 实测：剧集 61/61 集识别完整；第 1 集 MP4 1080×1920 H.264+AAC 校验通过（134s）；第 61 集返回付费锁定。"
    entry_urls = ["https://www.moboreels.com/dramas", "https://www.moboreels.com/"]
    detail_re = r"^/drama/[^/]+-\d+$"
    detail_exclude_re = r"(?!x)x"
    id_re = r"-(\d+)$"
    episode_re = r"/episode/[^/]+-\d+-(\d+)/?$"
    tag_re = r"/(?:genres?|tags?|categories|category)/[^/]+$"

    # ------------------------------------------------------------------ 详情
    def parse_detail(self, html: str, page_url: str, drama: RawDrama) -> RawDrama:
        root = _nuxt_root(html)
        series = root.get("series") if isinstance(root.get("series"), dict) else {}
        if not series:
            # 页面结构变了就退回通用解析（不会崩溃，只是可能抓不全 → 由全集校验拦截）
            return super().parse_detail(html, page_url, drama)

        title = clean_drama_title(series.get("seriesName") or drama.title) or clean_drama_title(drama.title)
        cover = normalize_media_url(str(series.get("coverUrl") or drama.cover_url or ""))
        synopsis = clean_multiline(series.get("description") or "")
        tags: list[str] = []
        for item in series.get("types") or []:
            if isinstance(item, str) and item.strip():
                tags.append(clean_text(item))
            elif isinstance(item, dict):
                val = item.get("name") or item.get("typeName") or item.get("title")
                if val:
                    tags.append(clean_text(val))
        release = parse_date(series.get("datePublished")) or parse_date(series.get("uploadDate")) or drama.release_date

        # /drama/{slug}-{id} 或 /episode/{slug}-{id}-{N}
        m = _DRAMA_PATH_RE.search(page_url) or _DRAMA_PATH_RE.search(drama.source_url)
        if not m:
            return super().parse_detail(html, page_url, drama)
        slug_id = f"{m.group(1)}-{m.group(2)}"
        base = self.base_url.rstrip("/")

        eps: list[RawEpisode] = []
        for item in root.get("list") or []:
            if not isinstance(item, dict):
                continue
            try:
                ep_no = int(item.get("episNum") or 0)
            except (TypeError, ValueError):
                continue
            if ep_no <= 0 or ep_no > 5000:
                continue
            media = normalize_media_url(str(item.get("mediaUrl") or ""))
            locked = _truthy(item.get("isLock"))
            is_free = _truthy(item.get("isFree")) and not locked
            eps.append(
                RawEpisode(
                    ep_no=ep_no,
                    title=f"{title}-EP.{ep_no}",
                    is_free=is_free,
                    page_url=f"{base}/episode/{slug_id}-{ep_no}",
                    # 列表页的 mediaUrl 是未签名的旧地址（实测 403），不能直接用于下载；
                    # 统一在 resolve_play_url 里打开分集页取带 __token__ 的最新地址。
                    play_url="",
                    extra={"epis_id": str(item.get("episId") or ""), "locked": locked},
                )
            )
        eps = sorted({e.ep_no: e for e in eps}.values(), key=lambda e: e.ep_no)

        total = 0
        for key in ("allEpis", "lastEpis", "totalEpis", "episTotal"):
            try:
                total = max(total, int(series.get(key) or 0))
            except (TypeError, ValueError):
                pass
        if eps:
            total = max(total, eps[-1].ep_no, len(eps))
        # 若 series 声明的总集数多于列表返回项，按固定分集页规则补齐（下载时再解析各集真实可播状态）
        if 0 < total <= 5000 and len(eps) < total:
            have = {e.ep_no for e in eps}
            for n in range(1, total + 1):
                if n not in have:
                    eps.append(
                        RawEpisode(ep_no=n, title=f"{title}-EP.{n}", is_free=True,
                                   page_url=f"{base}/episode/{slug_id}-{n}")
                    )
            eps = sorted({e.ep_no: e for e in eps}.values(), key=lambda e: e.ep_no)

        drama.title = title or drama.title
        drama.cover_url = cover
        drama.synopsis = synopsis
        drama.tags = tags
        drama.release_date = release
        drama.episodes = eps
        drama.episodes_loaded = True
        drama.total_episodes = total
        drama.extra = {**(drama.extra or {}), "slug_id": slug_id, "pay_from": series.get("payEpisFrom")}
        if not drama.country:
            drama.country = self.options.get("country") or self.default_country
        return drama

    # 全集口径：以 series.allEpis 为准（列表必须覆盖 1..allEpis）
    def is_complete(self, drama: RawDrama) -> tuple[bool, str]:
        return super().is_complete(drama)

    # ------------------------------------------------------------------ 播放
    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        ref = {"Referer": self.base_url.rstrip("/") + "/"}
        page_url = episode.get("page_url") or ""
        if not page_url:
            slug_id = (drama.get("extra") or {}).get("slug_id") if isinstance(drama.get("extra"), dict) else ""
            if not slug_id:
                m = _DRAMA_PATH_RE.search(drama.get("source_url") or "")
                slug_id = f"{m.group(1)}-{m.group(2)}" if m else ""
            if slug_id:
                page_url = f"{self.base_url.rstrip('/')}/episode/{slug_id}-{int(episode['ep_no'])}"
        if not page_url:
            return {"locked": True, "reason": "该集缺少分集页地址（可能需要在 MoboReels 解锁）"}
        # 分集页的 __NUXT__ 里 detail 带最新签名直链（__token__），这是唯一可靠的播放地址来源；
        # 列表里的旧地址未签名会 403，因此页面打开失败时返回 error 交给下载器重试（重新解析），不回退旧地址。
        try:
            html, _ = await self._get_text(page_url)
        except Exception as exc:  # noqa: BLE001
            return {"locked": False, "error": f"打开 MoboReels 分集页失败：{exc}"}
        root = _nuxt_root(html)
        detail = root.get("detail") if isinstance(root.get("detail"), dict) else {}
        url, is_hls = _media_from_detail(detail)
        if url:
            return {"url": url, "locked": False, "hls": is_hls, "headers": ref}
        if detail and (_truthy(detail.get("isLock")) or str(detail.get("isFree")).strip().lower() == "false"):
            return {
                "locked": True,
                "reason": "该集在 MoboReels 为付费解锁集（页面未返回视频地址）",
            }
        return {"locked": False, "error": "MoboReels 分集页未返回视频地址，稍后重试"}
