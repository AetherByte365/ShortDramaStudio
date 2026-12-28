# -*- coding: utf-8 -*-
"""FlickReels 适配器。

数据来源：官网 Nuxt 前端使用的公开 Web 接口 https://apiweb.flickreels.net
请求签名规则（从前端 JS 中还原）：
    params = 过滤空值后按 key 字典序排序，拼成 k=v&k2=v2，末尾追加 &signSalt=nW8GqjbdSYRI
    sign   = md5(params).hexdigest()
    请求头：sign、Web-System: pc、Content-Type: application/json
"""
from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import date, timedelta
from urllib.parse import quote

import httpx

from ..utils import clean_multiline, clean_text, normalize_media_url, parse_date
from .base import BaseAdapter, RawDrama, RawEpisode

SIGN_SALT = "nW8GqjbdSYRI"


class FlickReelsAdapter(BaseAdapter):
    name = "flickreels"
    display_name = "FlickReels"
    default_country = "美国"
    base_url = "https://www.flickreels.net"
    verified = True
    notes = "官网 Web 接口（apiweb.flickreels.net），签名已还原并实测通过；锁定分集只返回解锁引导，不绕过付费。"
    download_level = "partial"
    download_badge = "仅免费集可下·不能下全集"
    can_download_full = False
    download_notice = (
        "【可下出正常画面，但不能下全集】实测（2026-12-23）下载的 MP4 有正常画面和声音（H.264 720×1280 + AAC）；"
        "但网页/接口匿名状态下只有前几集免费可下（实测样本 95 集仅前 10 集免费），后续集需在官方 App 内付费解锁，"
        "源站只返回解锁引导、不下发播放地址。「下载全集」只会下载免费可播集，其余自动标记「未解锁」。"
    )
    download_test_note = "2026-12-23 实测：剧集 95/95 集识别完整；第 1 集 MP4 720×1280 H.264+AAC 校验通过（279s）；第 95 集付费锁定。"
    default_options = {
        "api_base": "https://apiweb.flickreels.net",
        "web_base": "https://www.flickreels.net",
        "language_id": "1",  # 1=English
        "guid": "",
    }

    def __init__(self, client: httpx.AsyncClient, options: dict | None = None):
        super().__init__(client, options)
        self._guid = self.options.get("guid") or str(uuid.uuid4())
        self.options["guid"] = self._guid

    # ------------------------------------------------------------------ 请求
    def _sign_headers(self, params: dict, os_name: str = "pc") -> tuple[dict, dict]:
        cleaned = {k: v for k, v in params.items() if v is not None}
        cleaned = {k: cleaned[k] for k in sorted(cleaned)}
        raw = "&".join(f"{k}={v}" for k, v in cleaned.items()) + f"&signSalt={SIGN_SALT}"
        headers = {
            "sign": hashlib.md5(raw.encode("utf-8")).hexdigest().lower(),
            "Web-System": os_name,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Origin": self.options["web_base"],
            "Referer": self.options["web_base"] + "/",
        }
        return cleaned, headers

    async def _post(self, path: str, payload: dict) -> dict:
        from ..http import request_with_retry

        payload = {**payload, "language_id": self.options.get("language_id", "1")}
        body, headers = self._sign_headers(payload)
        resp = await request_with_retry(
            self.client, "POST", self.options["api_base"] + path, json=body, headers=headers,
            timeout=30, attempts=3, base_delay=0.7,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("status_code") != 1:
            raise RuntimeError(f"FlickReels 接口返回异常：{data.get('msg') or data}")
        return data.get("data") or {}

    # ------------------------------------------------------------------ 发现
    async def fetch_new(self, days: int, limit: int) -> list[RawDrama]:
        candidates: list[str] = []
        seen: set[str] = set()

        def add(pid) -> None:
            pid = str(pid)
            if pid and pid not in seen:
                seen.add(pid)
                candidates.append(pid)

        # 1) 首页各栏目
        try:
            data = await self._post("/web/index/getIndexPlayletList", {"page": 1, "page_size": 30})
            for col in data if isinstance(data, list) else []:
                for item in col.get("playlet_list") or []:
                    add(item.get("playlet_id"))
        except (httpx.HTTPError, RuntimeError, ValueError):
            pass

        # 2) 更多列表分页（与首页栏目不重复）
        page_size = 30
        max_pages = max(1, min(6, (limit + page_size - 1) // 20))
        for page in range(1, max_pages + 1):
            try:
                data = await self._post("/web/playlet/morePlayletList", {"page": page, "page_size": page_size})
            except (httpx.HTTPError, RuntimeError, ValueError):
                break
            items = data.get("playlet_list") or []
            if not items:
                break
            for item in items:
                add(item.get("playlet_id"))

        cutoff = (date.today() - timedelta(days=days)).isoformat() if days and days > 0 else None
        results: list[RawDrama] = []
        concurrency = max(1, min(12, int(self.options.get("concurrency") or 8)))
        sem = asyncio.Semaphore(concurrency)
        batch_size = min(24, concurrency * 2)

        async def inspect(pid: str) -> RawDrama | None:
            async with sem:
                try:
                    chapter_data = await self._post("/web/playlet/chapterList", {"playlet_id": pid})
                except (httpx.HTTPError, RuntimeError, ValueError):
                    return None
                detail = self._build_detail(pid, chapter_data)
                if cutoff and detail.release_date and detail.release_date < cutoff:
                    return None
                return detail

        # 分小批并发查询分集信息（限制并发数，避免触发接口限流），凑够 limit 即停
        for start in range(0, len(candidates), batch_size):
            if len(results) >= limit:
                break
            chunk = candidates[start:start + batch_size]
            found = await asyncio.gather(*(inspect(pid) for pid in chunk))
            for detail in found:
                if detail is not None:
                    results.append(detail)
                    if len(results) >= limit:
                        break
        return results

    async def load_detail(self, drama: RawDrama) -> RawDrama:
        if drama.episodes_loaded:
            return drama
        data = await self._post("/web/playlet/chapterList", {"playlet_id": drama.platform_id})
        detail = self._build_detail(drama.platform_id, data)
        detail.country = drama.country or detail.country
        return detail

    # ------------------------------------------------------------------ 解析
    def _build_detail(self, pid: str, d: dict) -> RawDrama:
        title = clean_text(d.get("title")) or f"FlickReels-{pid}"
        tags_raw = d.get("tag_name") or []
        if isinstance(tags_raw, str):
            tags = [t.strip() for t in tags_raw.replace("，", ",").split(",") if t.strip()]
        else:
            tags = [clean_text(t.get("name")) for t in tags_raw if isinstance(t, dict) and t.get("name")]
        cover = normalize_media_url(d.get("cover") or "")
        synopsis = clean_multiline(d.get("introduce") or "")
        release = parse_date(d.get("upload_date"))
        chapters = d.get("list") or []
        try:
            start_pay = int(d.get("start_pay_num") or 0)
        except (TypeError, ValueError):
            start_pay = 0
        episodes: list[RawEpisode] = []
        for idx, ch in enumerate(chapters):
            try:
                ep_no = int(ch.get("chapter_num") or idx + 1)
            except (TypeError, ValueError):
                ep_no = idx + 1
            is_free = int(ch.get("is_lock") or 0) == 0
            episodes.append(
                RawEpisode(
                    ep_no=ep_no,
                    title=clean_text(ch.get("chapter_title")) or f"{title}-EP.{ep_no}",
                    duration=int(ch["duration"]) if str(ch.get("duration") or "").isdigit() else None,
                    is_free=is_free,
                    page_url=f"{self.options['web_base']}/playlist/{quote(_slug(title))}/{pid}/episode-{ep_no}",
                    extra={"chapter_id": str(ch.get("chapter_id")), "locked": not is_free},
                )
            )
        total = len(episodes)
        try:
            total = max(total, int(d.get("upload_num") or 0))
        except (TypeError, ValueError):
            pass
        first_url = episodes[0].page_url if episodes else f"{self.options['web_base']}/playlist/{quote(_slug(title))}/{pid}/episode-1"
        return RawDrama(
            platform=self.name,
            platform_id=str(pid),
            title=title,
            source_url=first_url,
            cover_url=cover,
            synopsis=synopsis,
            tags=tags,
            country=self.default_country,
            release_date=release,
            total_episodes=total,
            episodes=episodes,
            episodes_loaded=True,
            extra={"upload_date": d.get("upload_date"), "finish_state": d.get("finish_state"),
                   "lock_begin": start_pay - 1 if start_pay > 0 else 0},
        )

    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        chapter_id = (episode.get("extra") or {}).get("chapter_id")
        if not chapter_id:
            return {"locked": True, "reason": "缺少 chapter_id，无法获取播放地址"}
        payload = {
            "playlet_id": str(drama["platform_id"]),
            "chapter_id": str(chapter_id),
            "guid": self._guid,
            "os": "pc",
        }
        try:
            data = await self._post("/web/playlet/play", payload)
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            return {"locked": False, "error": str(exc)}
        hls = normalize_media_url(data.get("hls_url") or "")
        if hls:
            return {
                "url": hls,
                "locked": False,
                "headers": {"Referer": self.options["web_base"] + "/", "Origin": self.options["web_base"]},
            }
        if str(data.get("is_pay_chapter")) == "1":
            return {"locked": True, "reason": "该集为付费/解锁分集，网页端不提供播放地址（需在官方 App 内解锁）"}
        return {"locked": True, "reason": "接口未返回播放地址（可能已下架或需要登录）"}


def _slug(title: str) -> str:
    from ..utils import slugify

    return slugify(title) or "playlet"
