# -*- coding: utf-8 -*-
"""Dramagas（dramagas.com）适配器 —— 多平台短剧聚合站（英文站 /en/...）。

站点结构（2026-12-25 实测）：
- 站点有 Cloudflare 指纹校验：普通 Python HTTP 客户端（httpx）请求会被 403 拦下，
  因此本适配器统一使用 curl_cffi 浏览器指纹客户端（app.http.BrowserClient）。
- 发现新剧：GET /en/browse/new?sayfa=N（每页 64 条），页面内嵌
  <script type="application/json">{"type":"yeni","page":..,"pages":..,"total":..,
  "listing":{"items":[{id,slug,title,cover,platform,platform_name,language,
  total_episodes,pending,dubbed},...]}}；"new" 列表按新收录排序（无逐条日期）。
- 详情：GET /en/series/{slug}（或 /en/series/{slug}/episode-1）内嵌
  <script id="dg-series-metadata" type="application/json">：id/slug/title/description/cover/
  platform/total_episodes/available_episodes/genre/tags/episodes[{number,id}]。
  封面为站内代理地址 /bridge/reference-cover/<base64>（取图需带浏览器指纹 + Accept: image/*）。
- 播放（前端 app.js / playback-session.js 的真实流程）：
  1) GET 分集页 /en/series/{slug}/episode-{N}（服务端记录观看意图）；
  2) POST /intent  {"id": "<series_id>", "episode": N}；
  3) GET /play/{series_id}/{N} → {"type":"hls","url":"...playlist.m3u8","delivery":"direct",...}；
     源站准备中会返回 202/502/503/504（hata/error=source_preparing 等，retryable），需轮询重试。
"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import quote

from ..http import BrowserClient
from ..utils import clean_multiline, clean_text, json_loads, normalize_media_url, parse_date
from .base import BaseAdapter, RawDrama, RawEpisode

_META_RE = re.compile(r'<script[^>]*id=["\']dg-series-metadata["\'][^>]*>(.*?)</script>', re.S | re.I)
_PAGE_JSON_RE = re.compile(r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>', re.S | re.I)
_PREPARING_REASONS = {
    "source_preparing", "partner_pending", "publication_pending", "stored_expired", "stored_no_url",
    "hazirlaniyor", "yenileniyor", "local_capacity", "local_cache_busy", "local_error",
    "upstream_connection", "upstream_unusable", "upstream_error", "upstream_deadline",
    "upstream_timeout", "source_busy", "server_busy", "near_expiry", "provider_source_unavailable",
    "viewer_request_deadline", "independent_playback_unavailable",
}
_NOT_FOUND_HINTS = ("episode_not_found", "not_found", "no_episode", "bolum_yok", "episode_yok")


def _pick_release_date(meta: dict | None, api: dict | None = None) -> str | None:
    """从 Dramagas 页面元数据 / 元数据接口里取该剧在源平台的上线日期。

    站点前台「Release date / Year」取自 /api/series/{id} 的 release_date 与 metadata；
    多数条目这两个字段为空，取不到时返回 None（绝不拿抓取时间冒充上线时间）。
    """
    for src in (api or {}, meta or {}):
        if not isinstance(src, dict):
            continue
        md = src.get("metadata") if isinstance(src.get("metadata"), dict) else {}
        for v in (src.get("release_date"), src.get("releaseDate"), md.get("release_date"), md.get("releaseDate")):
            d = parse_date(v)
            if d:
                return d
        for v in (md.get("year"), src.get("year")):
            m = re.search(r"(?:19|20)\d{2}", str(v or ""))
            if m:
                return m.group(0)
    return None


class DramagasAdapter(BaseAdapter):
    name = "dramagas"
    display_name = "Dramagas"
    default_country = "美国"
    base_url = "https://dramagas.com"
    verified = True
    source_kind = "repost"
    notes = (
        "多平台短剧聚合站（聚合 Playlet、NetShort、DramaWave、ReelShort 等）。/en/browse/new 分页发现新剧；"
        "详情读 /en/series/{slug} 的 dg-series-metadata（全部分集/简介/封面/源平台）；"
        "上线日期取站点元数据接口 /api/series/{id}?core=1 的 release_date / metadata（站点未公开时为「未知」，绝不填抓取时间）；"
        "播放按页面真实流程：打开分集页 → POST /intent → GET /play/{series_id}/{ep} 拿 HLS 地址，"
        "站点有 Cloudflare 指纹校验，适配器使用 curl_cffi 浏览器指纹客户端。"
    )
    download_level = "ok"
    download_badge = "转载源·实测可下全集"
    can_download_full = True
    download_notice = (
        "【转载源】Dramagas 聚合多个短剧平台的内容（Playlet、NetShort、DramaWave、ReelShort、GoodShort 等），"
        "每部剧会标注「源平台」。播放地址需先打开分集页并提交播放意图（站点自带流程，非广告），"
        "再调用 /play 接口拿 HLS 地址并合并为 MP4。2026-12-25 实测 48 集剧第 1–48 集均可解析，"
        "第 1 集 HLS 分片下载合并后 ffprobe 校验有视频流。"
    )
    download_test_note = (
        "2026-12-25 实测：/en/browse/new?sayfa=2 返回 64 条新剧；/en/series/thirteen-times-i-forgave-you 元数据 48 集；"
        "分集页→intent→play 返回 HLS（playlet 中转，22 个分片，VOD）；封面经 /bridge/reference-cover 下载为 webp。"
    )

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _slug_from_url(url: str) -> str:
        m = re.search(r"/(?:series|dizi)/([^/?#]+)", str(url or ""))
        return m.group(1).strip() if m else ""

    def _series_url(self, slug: str) -> str:
        return f"{self.base_url}/en/series/{quote(str(slug or '').strip(), safe='')}"

    def _episode_url(self, slug: str, ep_no: int) -> str:
        return f"{self.base_url}/en/series/{quote(str(slug or '').strip(), safe='')}/episode-{int(ep_no)}"

    @staticmethod
    def _headers(referer: str = "") -> dict:
        h = {
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        if referer:
            h["Referer"] = referer
        return h

    @staticmethod
    def _abs_url(url: str, base: str) -> str:
        u = str(url or "").strip()
        if not u:
            return ""
        if u.startswith("//"):
            return "https:" + u
        if u.startswith("/"):
            return base.rstrip("/") + u
        return u

    # ------------------------------------------------------------------ 发现新剧
    async def fetch_new(self, days: int, limit: int) -> list[RawDrama]:
        out: list[RawDrama] = []
        seen: set[str] = set()
        async with BrowserClient(headers=self._headers(), timeout=40) as bc:
            for page in range(1, 7):
                if len(out) >= limit:
                    break
                url = f"{self.base_url}/en/browse/new?sayfa={page}"
                try:
                    resp = await bc.get(url, headers={"Referer": self.base_url + "/en"})
                except Exception:  # noqa: BLE001
                    break
                if resp.status_code != 200:
                    break
                items: list[dict] = []
                for m in _PAGE_JSON_RE.finditer(resp.text):
                    raw = m.group(1)
                    if '"listing"' not in raw and '"items"' not in raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    listing = obj.get("listing") if isinstance(obj.get("listing"), dict) else {}
                    its = listing.get("items")
                    if isinstance(its, list) and its:
                        items = [x for x in its if isinstance(x, dict)]
                        break
                if not items:
                    break
                added_on_page = 0
                for it in items:
                    pid = str(it.get("id") or "").strip()
                    slug = str(it.get("slug") or "").strip()
                    if not pid or not slug:
                        continue
                    if it.get("pending"):
                        continue  # 源站尚未上线的条目
                    lang = str(it.get("language") or "").strip().lower()
                    if lang and not lang.startswith("en"):
                        continue
                    if pid in seen:
                        continue
                    seen.add(pid)
                    title = clean_text(it.get("title") or "") or slug
                    platform = str(it.get("platform_name") or it.get("platform") or "").strip()
                    pslug = re.sub(r"[^a-z0-9]+", "", str(it.get("platform") or platform).lower())
                    extra: dict = {"slug": slug, "source_kind": "repost"}
                    if platform or pslug:
                        extra["origin_platform"] = platform or pslug
                        extra["origin_platform_slug"] = pslug
                        extra["platform_archive"] = f"{self.base_url}/en/platform/{quote(platform or pslug, safe='')}"
                    try:
                        total = int(it.get("total_episodes") or 0)
                    except (TypeError, ValueError):
                        total = 0
                    out.append(RawDrama(
                        platform=self.name,
                        platform_id=pid,
                        title=title,
                        source_url=self._series_url(slug),
                        cover_url=normalize_media_url(self._abs_url(str(it.get("cover") or ""), self.base_url)),
                        synopsis="",
                        release_date=None,  # 列表无逐条日期；"new" 页本身按新收录排序
                        total_episodes=total,
                        extra=extra,
                    ))
                    added_on_page += 1
                    if len(out) >= limit:
                        break
                if added_on_page == 0 or len(items) < 32:
                    break
        return out[:limit]

    # ------------------------------------------------------------------ 详情补全
    async def load_detail(self, drama: RawDrama) -> RawDrama:
        raw_extra = drama.extra
        existing_extra = dict(raw_extra) if isinstance(raw_extra, dict) else (json_loads(raw_extra, {}) or {})
        slug = self._slug_from_url(drama.source_url) or str(existing_extra.get("slug") or "").strip()
        if not slug and drama.platform_id and not str(drama.platform_id).isdigit():
            slug = str(drama.platform_id)
        if not slug:
            raise RuntimeError("无法从 Dramagas 链接识别剧集 slug")
        series_url = self._series_url(slug)
        async with BrowserClient(headers=self._headers(), timeout=40) as bc:
            resp = await bc.get(series_url, headers={"Referer": self.base_url + "/en"})
            if resp.status_code != 200:
                # 有些剧只有分集页可访问，退回 /episode-1
                resp = await bc.get(self._episode_url(slug, 1), headers={"Referer": self.base_url + "/en"})
            resp = resp
            html = resp.text if resp.status_code == 200 else ""
        if not html:
            raise RuntimeError(f"Dramagas 剧集页打开失败（HTTP {resp.status_code}）")
        m = _META_RE.search(html)
        if not m:
            raise RuntimeError("Dramagas 剧集页未找到 dg-series-metadata（页面结构可能已改版）")
        try:
            meta = json.loads(m.group(1))
        except ValueError as exc:
            raise RuntimeError(f"Dramagas 剧集元数据解析失败：{exc}") from exc

        title = clean_text(meta.get("title") or "") or drama.title or slug
        synopsis = clean_multiline(meta.get("description") or "") or drama.synopsis or ""
        cover = normalize_media_url(self._abs_url(str(meta.get("cover") or ""), self.base_url)) or drama.cover_url or ""
        platform = str(meta.get("platform_name") or meta.get("platform") or existing_extra.get("origin_platform") or "").strip()
        pslug = re.sub(r"[^a-z0-9]+", "", (str(meta.get("platform") or existing_extra.get("origin_platform_slug") or platform)).lower())
        try:
            declared_total = int(meta.get("total_episodes") or 0)
        except (TypeError, ValueError):
            declared_total = 0
        try:
            available = int(meta.get("available_episodes") or 0)
        except (TypeError, ValueError):
            available = 0

        listed: dict[int, str] = {}
        for it in meta.get("episodes") or []:
            if not isinstance(it, dict):
                continue
            try:
                no = int(it.get("number") or it.get("episode_no") or 0)
            except (TypeError, ValueError):
                continue
            if 0 < no <= 5000 and no not in listed:
                listed[no] = str(it.get("id") or no)
        if not listed and available > 0:
            listed = {n: str(n) for n in range(1, available + 1)}
        total = max(declared_total, available, max(listed) if listed else 0, len(listed))
        if total <= 0:
            raise RuntimeError("未解析到 Dramagas 总集数")
        if total > 5000:
            raise RuntimeError(f"Dramagas 总集数异常（{total}）")

        episodes: list[RawEpisode] = []
        for n in range(1, total + 1):
            present = n in listed
            episodes.append(RawEpisode(
                ep_no=n,
                title=f"{title}-EP.{n}",
                is_free=present,
                page_url=self._episode_url(slug, n),
                play_url="",
                extra={"episode_no": n, "slug": slug} if present else {"slug": slug, "missing": True},
            ))

        tags: list[str] = []
        for key in ("genres", "tags"):
            v = meta.get(key)
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, dict):
                        t = clean_text(str(x.get("name") or x.get("slug") or ""))
                    else:
                        t = clean_text(str(x))
                    if t:
                        tags.append(t)
        if not tags and clean_text(str(meta.get("genre") or "")):
            tags = [clean_text(str(meta.get("genre")))]
        deduped: list[str] = []
        for t in tags:
            if t and t not in deduped:
                deduped.append(t)

        series_id = str(meta.get("id") or "").strip()
        # 上线日期：页面元数据里通常没有，补查站点元数据接口 /api/series/{id}?core=1
        # （前台「Release date / Year」读的就是它；取不到就保持为空，不写入抓取时间）
        api_meta: dict = {}
        if series_id and not _pick_release_date(meta):
            api_url = f"{self.base_url}/api/series/{quote(series_id, safe='')}?core=1"
            try:
                async with BrowserClient(headers={
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "en-US,en;q=0.9",
                }, timeout=25) as bc:
                    for _ in range(2):
                        r_api = await bc.get(api_url, headers={"Referer": series_url})
                        if r_api.status_code == 200:
                            data = r_api.json()
                            api_meta = data if isinstance(data, dict) else {}
                            break
                        if r_api.status_code not in (429, 502, 503, 504):
                            break
                        await asyncio.sleep(1.2)
            except Exception:  # noqa: BLE001 - 元数据接口限流/异常不影响详情解析
                api_meta = {}
        release = _pick_release_date(meta, api_meta)
        drama.title = title
        drama.synopsis = synopsis
        drama.cover_url = cover
        drama.tags = deduped[:12]
        drama.release_date = drama.release_date or release
        drama.total_episodes = total
        drama.episodes = episodes
        drama.episodes_loaded = True
        if series_id:
            drama.platform_id = series_id
        extra = dict(existing_extra)
        extra.update({"slug": slug, "source_kind": "repost"})
        if series_id:
            extra["series_id"] = series_id
        if platform:
            extra["origin_platform"] = platform
        if pslug:
            extra["origin_platform_slug"] = pslug
            extra["platform_archive"] = f"{self.base_url}/en/platform/{quote(platform or pslug, safe='')}"
        extra["available_episodes"] = available or len(listed)
        drama.extra = extra
        if not drama.country:
            drama.country = self.options.get("country") or self.default_country
        return drama

    # ------------------------------------------------------------------ 播放地址
    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        raw_extra = drama.get("extra")
        dextra = raw_extra if isinstance(raw_extra, dict) else (json_loads(raw_extra, {}) or {})
        raw_eextra = episode.get("extra")
        eextra = raw_eextra if isinstance(raw_eextra, dict) else (json_loads(raw_eextra, {}) or {})
        ep_no = int(episode.get("ep_no") or 0)
        slug = str(dextra.get("slug") or self._slug_from_url(str(drama.get("source_url") or "")) or "")
        series_id = str(dextra.get("series_id") or drama.get("platform_id") or "").strip()
        if eextra.get("missing"):
            return {"locked": True, "reason": f"Dramagas 暂未提供第 {ep_no} 集（源站仅上线部分集数）"}
        if not series_id or ep_no <= 0:
            return {"locked": False, "error": "缺少 Dramagas 剧集 ID 或集号，无法解析播放地址"}
        page_url = str(episode.get("page_url") or "") or (self._episode_url(slug, ep_no) if slug else f"{self.base_url}/en")

        last_msg = ""
        async with BrowserClient(headers=self._headers(), timeout=40) as bc:
            # 1) 打开分集页：服务端据此登记本次观看（不做这一步 /play 会返回 403 preview_catalogue_unavailable）
            try:
                pg = await bc.get(page_url, headers={"Referer": self.base_url + "/en",
                                                     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"})
            except Exception as exc:  # noqa: BLE001
                return {"locked": False, "error": f"Dramagas 打开分集页失败：{exc}"}
            if pg.status_code in (404, 410):
                return {"locked": True, "reason": f"源站不存在第 {ep_no} 集（HTTP {pg.status_code}）"}
            if pg.status_code >= 400:
                last_msg = f"打开分集页 HTTP {pg.status_code}"

            # 2) 提交播放意图
            try:
                it = await bc.post(f"{self.base_url}/intent", json_body={"id": series_id, "episode": ep_no},
                                   headers={"Referer": page_url, "Origin": self.base_url, "Accept": "*/*"})
            except Exception as exc:  # noqa: BLE001
                return {"locked": False, "error": f"Dramagas 播放意图提交失败：{exc}"}
            if it.status_code == 200:
                try:
                    ijson = it.json()
                    if isinstance(ijson, dict) and ijson.get("ok") is False:
                        last_msg = str(ijson.get("error") or ijson.get("hata") or "intent 被拒绝")
                except ValueError:
                    pass
            elif it.status_code >= 400:
                last_msg = f"提交播放意图 HTTP {it.status_code}"

            # 3) 取播放地址：源站准备中（202/502/503/504 + retryable/preparing）时轮询
            import asyncio
            import time

            deadline = time.monotonic() + 24.0
            attempts = 0
            while True:
                attempts += 1
                try:
                    r = await bc.get(f"{self.base_url}/play/{quote(series_id)}/{ep_no}",
                                     headers={"Referer": page_url, "Accept": "application/json",
                                              "X-Dramagas-UI": "reference"})
                except Exception as exc:  # noqa: BLE001
                    return {"locked": False, "error": f"Dramagas 播放接口请求失败：{exc}"}
                body: dict = {}
                try:
                    j = r.json()
                    if isinstance(j, dict):
                        body = j
                except ValueError:
                    body = {}
                url = str(body.get("url") or "").strip()
                if r.status_code == 200 and url.startswith("http"):
                    media = normalize_media_url(url)
                    typ = str(body.get("type") or "").lower()
                    return {
                        "url": media,
                        "locked": False,
                        "hls": typ == "hls" or ".m3u8" in media.lower(),
                        "headers": {"Referer": page_url},
                    }
                reason = str(body.get("neden") or body.get("error") or body.get("hata") or "").strip()
                low = reason.lower()
                last_msg = f"HTTP {r.status_code} {reason}".strip()
                if any(k in low for k in _NOT_FOUND_HINTS) or r.status_code in (404, 410):
                    return {"locked": True, "reason": f"源站不存在/未上线第 {ep_no} 集（{last_msg}）"}
                if any(k in low for k in ("premium", "paid", "lock", "purchase", "coin", "vip")):
                    return {"locked": True, "reason": f"源站未开放该集播放源（Dramagas 需登录/付费解锁）：{last_msg[:110]}"}
                retryable = bool(body.get("retryable")) or low in _PREPARING_REASONS
                if r.status_code in (202, 502, 503, 504) and (retryable or r.status_code == 202 or low in _PREPARING_REASONS):
                    if time.monotonic() >= deadline or attempts >= 10:
                        return {"locked": False, "error": f"Dramagas 源站视频准备中，稍后重试（{last_msg[:120]}）"}
                    wait = 2.0
                    ra = body.get("retry_after")
                    if isinstance(ra, (int, float)) and 0 < ra <= 10:
                        wait = float(ra)
                    await asyncio.sleep(max(1.0, wait))
                    continue
                break
        return {"locked": False, "error": f"Dramagas 播放地址解析失败：{last_msg[:160]}"}
