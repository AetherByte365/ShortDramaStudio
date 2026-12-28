# -*- coding: utf-8 -*-
"""NetShort 适配器（网页端 web.netshort.com，解析 Next.js RSC 流）。

站点结构（2026-12 实测，netshort.com 会被 Cloudflare 403，实际可访问域名为 web.netshort.com）：
- 首页 / 榜单页 /toplist/... 列出 /episode/{slug}-{19位ID} 剧集卡片；
- 详情页 /episode/{slug}-{id}（第 1 集），分集页 /episode/{slug}-{id}-ep-{N}；
- 页面为 Next.js App Router，剧集数据在 self.__next_f.push 的 RSC 流中：
  * shortPlayDetailVo：shortPlayName / shortPlayCover / shotIntroduce / shortPlayLabels /
    publishTime / languageDetail / videoEpisodeInfos（全部分集，含 isLock）
  * initialCurrentEpisodeInfo：当前集的 playVoucher（可直接下载的播放地址）与 isLock。
"""
from __future__ import annotations

import json
import re

from ..utils import clean_multiline, clean_text, dedupe_keep_order, normalize_media_url, parse_date
from .base import RawDrama, RawEpisode
from .generic import GenericHtmlAdapter

_NEXT_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.S)
_EP_PATH_RE = re.compile(r"/episode/([^/?#]+)-(\d{10,})")
_JSON_DECODER = json.JSONDecoder()


def decode_rsc(html: str) -> str:
    """把 Next.js 的 self.__next_f.push 分片拼回完整 RSC 文本。"""
    if not html or "self.__next_f.push" not in html:
        return ""
    parts: list[str] = []
    for m in _NEXT_PUSH_RE.finditer(html):
        try:
            parts.append(json.loads(m.group(1)))
        except ValueError:
            continue
    return "".join(parts)


def find_rsc_object(text: str, key: str) -> dict | None:
    """在 RSC 文本中定位 `"key":{...}` 并解析为 dict。"""
    if not text:
        return None
    for m in re.finditer(r'"%s"\s*:\s*\{' % re.escape(key), text):
        start = text.find("{", m.start())
        try:
            obj, _ = _JSON_DECODER.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


class NetShortAdapter(GenericHtmlAdapter):
    name = "netshort"
    display_name = "NetShort"
    default_country = "美国"
    base_url = "https://web.netshort.com"
    verified = True
    download_level = "partial"
    download_badge = "仅免费集可下·不能下全集"
    can_download_full = False
    download_notice = (
        "【可下出正常画面，但不能下全集】实测（2026-12-23）下载的 MP4 有正常画面和声音（H.264 720×1280 + AAC）；"
        "但匿名访问下通常只有前 8–10 集免费可下（实测样本 60 集仅前 10 集免费），后续集需金币/会员解锁（源站定价如 50 金币/集），"
        "源站不下发播放地址。「下载全集」只会下载免费集，锁定集自动标记「未解锁」跳过。"
    )
    download_test_note = "2026-12-23 实测：剧集 60/60 集识别完整；第 1 集 MP4 720×1280 H.264+AAC 校验通过（203s）；第 60 集锁定（50 金币）。"
    notes = "解析 web.netshort.com 的 RSC 数据：一次性拿到全部分集/简介/封面/上线时间；分集页的 playVoucher 为播放直链。"
    entry_urls = [
        "https://web.netshort.com/",
        "https://web.netshort.com/toplist/new-short-drama-releases",
        "https://web.netshort.com/toplist/trending-short-dramas",
    ]
    detail_re = r"^/episode/[^/]+-\d{10,}$"
    detail_exclude_re = r"(?!x)x"
    id_re = r"-(\d{10,})$"
    episode_re = r"-ep-(\d+)$"
    tag_re = r"/drama/[^/]+$"
    locked_hint_re = r"lock|locked"

    def _slug_id(self, url: str) -> str:
        m = _EP_PATH_RE.search(url or "")
        return f"{m.group(1)}-{m.group(2)}" if m else ""

    async def _get_text(self, url: str) -> tuple[str, str]:
        # 旧数据里存的是 netshort.com（会被 Cloudflare 403），统一改写为当前可访问域名
        url = re.sub(r"^https?://(?:www\.)?netshort\.com", self.base_url.rstrip("/"), url or "")
        return await super()._get_text(url)

    def _episode_url(self, slug_id: str, ep_no: int) -> str:
        base = self.base_url.rstrip("/")
        if ep_no <= 1:
            return f"{base}/episode/{slug_id}"
        return f"{base}/episode/{slug_id}-ep-{ep_no}"

    # ------------------------------------------------------------------ 详情
    def parse_detail(self, html: str, page_url: str, drama: RawDrama) -> RawDrama:
        rsc = decode_rsc(html)
        info = find_rsc_object(rsc, "shortPlayDetailVo") if rsc else None
        if not info or not info.get("videoEpisodeInfos"):
            return super().parse_detail(html, page_url, drama)

        title = clean_text(info.get("shortPlayName") or drama.title) or drama.title
        cover = normalize_media_url(str(info.get("shortPlayCover") or "")) or drama.cover_url
        synopsis = clean_multiline(info.get("shotIntroduce") or info.get("introduce") or "")
        labels = info.get("shortPlayLabels")
        tags = dedupe_keep_order([clean_text(k) for k in labels.keys()])[:12] if isinstance(labels, dict) else []
        release = parse_date(info.get("publishTime")) or drama.release_date

        slug_id = self._slug_id(info.get("shortPlayUrl") or "") or self._slug_id(page_url) or drama.platform_id
        eps: list[RawEpisode] = []
        for it in info.get("videoEpisodeInfos") or []:
            if not isinstance(it, dict):
                continue
            try:
                ep_no = int(it.get("episodeNo") or 0)
            except (TypeError, ValueError):
                continue
            if ep_no <= 0 or ep_no > 5000:
                continue
            locked = _truthy(it.get("isLock"))
            eps.append(
                RawEpisode(
                    ep_no=ep_no,
                    title=f"{title}-EP.{ep_no}",
                    is_free=not locked,
                    page_url=self._episode_url(slug_id, ep_no),
                    extra={"episode_id": str(it.get("episodeId") or ""), "locked": locked},
                )
            )
        eps = sorted({e.ep_no: e for e in eps}.values(), key=lambda e: e.ep_no)

        total = max([len(eps), eps[-1].ep_no] if eps else [0])
        lang = info.get("language")
        lang_detail = info.get("languageDetail")
        if isinstance(lang_detail, dict):
            lang_info = lang_detail.get(lang) if isinstance(lang_detail.get(lang), dict) else None
            if lang_info is None:
                for v in lang_detail.values():
                    if isinstance(v, dict) and v.get("value2"):
                        lang_info = v
                        break
            if lang_info:
                try:
                    total = max(total, int(lang_info.get("value2") or 0))
                except (TypeError, ValueError):
                    pass

        # 若 languageDetail / value2 声明的总集数多于 videoEpisodeInfos 返回项，按分集页规则补齐
        if slug_id and 0 < total <= 5000 and len(eps) < total:
            have = {e.ep_no for e in eps}
            for n in range(1, total + 1):
                if n not in have:
                    eps.append(
                        RawEpisode(ep_no=n, title=f"{title}-EP.{n}", is_free=True,
                                   page_url=self._episode_url(slug_id, n))
                    )
            eps = sorted({e.ep_no: e for e in eps}.values(), key=lambda e: e.ep_no)

        drama.title = title
        drama.cover_url = cover
        drama.synopsis = synopsis
        drama.tags = tags
        drama.release_date = release
        drama.episodes = eps
        drama.episodes_loaded = True
        drama.total_episodes = max(total, len(eps))
        drama.extra = {**(drama.extra or {}), "slug_id": slug_id}
        if not drama.country:
            drama.country = self.options.get("country") or self.default_country
        return drama

    # ------------------------------------------------------------------ 播放
    @staticmethod
    def _current_episode(rsc: str) -> dict:
        for key in ("initialCurrentEpisodeInfo", "currentEpisodeInfo", "episodeInfo"):
            obj = find_rsc_object(rsc, key)
            if obj and (obj.get("isLock") is not None or obj.get("playVoucher")):
                return obj
        return {}

    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        ref = {"Referer": self.base_url.rstrip("/") + "/"}
        ep_no = int(episode.get("ep_no") or 1)
        slug_id = self._slug_id(drama.get("source_url") or "")
        if not slug_id and isinstance(drama.get("extra"), dict):
            slug_id = str(drama["extra"].get("slug_id") or "")
        page_url = self._episode_url(slug_id, ep_no) if slug_id else (episode.get("page_url") or "")
        if page_url:
            try:
                html, _ = await self._get_text(page_url)
                cur = self._current_episode(decode_rsc(html))
                if cur:
                    locked = _truthy(cur.get("isLock"))
                    voucher = normalize_media_url(str(cur.get("playVoucher") or ""))
                    if not locked and voucher.startswith("http"):
                        return {
                            "url": voucher,
                            "locked": False,
                            "hls": ".m3u8" in voucher.lower(),
                            "headers": ref,
                        }
                    if locked:
                        try:
                            coins = int(cur.get("episodeGoldCoinPrice") or 0)
                        except (TypeError, ValueError):
                            coins = 0
                        reason = "该集在 NetShort 为锁定集（源站未下发播放地址）"
                        if coins:
                            reason = f"该集在 NetShort 为锁定集（源站定价 {coins} 金币，需 App 看广告/金币或会员解锁；源站未下发播放地址）"
                        return {"locked": True, "reason": reason}
            except Exception as exc:  # noqa: BLE001
                err_detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                # 已确认过的锁定集遇到网络超时/连接失败时保持 locked 状态，不误报为下载失败
                if episode.get("download_status") == "locked" or not episode.get("is_free", True):
                    return {
                        "locked": True,
                        "reason": f"源站付费/锁定集（本次检查页面网络异常 {err_detail}，保持未解锁状态）",
                    }
                if episode.get("play_url"):
                    return {"locked": False, "error": f"打开分集页失败：{err_detail}"}
                return {"locked": False, "error": f"打开分集页失败：{err_detail}"}
        if episode.get("play_url"):
            url = normalize_media_url(episode["play_url"])
            return {"url": url, "locked": False, "hls": ".m3u8" in url.lower(), "headers": ref}
        return {"locked": True, "reason": "该集未找到可播放的视频地址（可能需要解锁）"}
