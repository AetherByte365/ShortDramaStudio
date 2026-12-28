# -*- coding: utf-8 -*-
"""ONShort（onshort.net）适配器 —— 多平台短剧聚合镜像站。

站点结构（2026-12-25 复测）：
- WordPress 聚合站：每部剧是一篇 post，页面路径 /{slug}/；
- 列表：GET /wp-json/wp/v2/posts?per_page=100&page=N
  &_fields=id,date,modified,slug,link,title,onshort_platform,class_list（按发布日期倒序，5 万+ 部）；
- 源平台标记：每部剧归属一个源平台（NetShort / ShortMax / DramaBox / ReelShort / DramaWave ...），
  由 WP 分类法 onshort_platform 标记：
  * 列表接口返回 onshort_platform: [term_id]，class_list 里带 onshort_platform-{slug}；
  * /wp-json/wp/v2/onshort_platform?per_page=100&_fields=id,slug,name,count 给出 term_id → slug/name；
  * 详情页内嵌 currentSeries.platform={slug,name,logo,archive}、面包屑 JSON-LD、platform-badge。
  抓取平台仍记为 onshort（转载源），源平台写入 extra.origin_platform / origin_platform_slug / platform_archive。
- 详情：JSON-LD（TVSeries：numberOfEpisodes / image / datePublished）解析总集数；
  播放器壳（data-transport）有两种取播放地址的方式：
  1) runtime：data-runtime=".../wp-json/onshort-{slug}/v1/series/{id}/runtime"，
     单集 GET {runtime 去掉 /runtime}/episode/{N} → {"url": "...签名直链 MP4", "expires_at": ...}；
  2) rest-get：GET /wp-json/onshort-player/v1/episode?post={id}&episode={N}&_t={ms}
     请求头 X-ONShort-Player: 1、X-ONShort-Ticket: <data-player-ticket>（口令前缀为到期时间戳，过期需重抓详情页刷新），
     返回 {"ok": true, "url": "...", "sources": {...}, ...}。
- 能力说明：source_kind = "repost"（转载源），与原站平台分开标注，不混标。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from html import unescape as html_unescape

from ..http import request_with_retry
from ..utils import clean_text, json_loads, normalize_media_url, parse_date
from .base import BaseAdapter, RawDrama, RawEpisode

_JSONLD_RE = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
_EP_RANGE_RE = re.compile(r'data-episode-range[^>]*>\s*(\d+)\s*-\s*(\d+)')
_CURRENT_SERIES_RE = re.compile(r'"currentSeries"\s*:\s*(\{.*?\})\s*,\s*"strings"', re.S)
# JSON-LD BreadcrumbList：{"@type":"ListItem","position":2,"name":"NetShort","item":"https://onshort.net/platform/netshort/"}
_CRUMB_NAME_FIRST_RE = re.compile(
    r'"name"\s*:\s*"([^"]+)"\s*,\s*"item"\s*:\s*"https?://[^"/]+/platform/([^/"]+)/?"'
)
_CRUMB_ITEM_FIRST_RE = re.compile(
    r'"item"\s*:\s*"https?://[^"/]+/platform/([^/"]+)/?"\s*,\s*"name"\s*:\s*"([^"]+)"'
)
_RUNTIME_NS_RE = re.compile(r"/wp-json/onshort-([a-z0-9_\-]+)/v1/series/")
_TICKET_PREFIX_RE = re.compile(r"^(\d{9,})")
# 源站「无可用播放源 / 需解锁」类返回（GoodShort 救援接口的 424、源站令牌 401 等），据此判定为未解锁而非下载失败
_LOCKED_HINT_RE = re.compile(
    r"no playable media|invalid or expired code|returned no episodes|returned no books"
    r"|not purchased|need\s*(login|unlock)|coin|paid|付费|解锁|金币",
    re.I,
)


def _looks_locked(msg: str) -> bool:
    return bool(msg and _LOCKED_HINT_RE.search(msg))


def _locked_result(pname: str, msg: str) -> dict:
    reason = (msg or "").strip()
    return {"locked": True, "reason": f"源站未开放该集播放源（{pname} 需登录/付费解锁，或源站授权已失效）：{reason[:110]}"}

# 站点已知源平台 slug → 展示名（分类法接口不可用时的兜底）
_KNOWN_PLATFORM_NAMES = {
    "netshort": "NetShort", "shortmax": "ShortMax", "dramabox": "DramaBox",
    "reelshort": "ReelShort", "dramawave": "DramaWave", "shortswave": "ShortsWave",
    "idrama": "iDrama", "moborels": "MoboRels", "freereels": "FreeReels",
    "stardusttv": "StardustTV", "goodshort": "GoodShort", "flextv": "FlexTV",
    "storyreel": "StoryReel", "dramabite": "DramaBite", "microdrama": "MicroDrama",
    "vibeshort-goodbos": "VibeShort", "vibeshort_goodbos": "vibeshort_goodbos",
    "dotdrama": "DotDrama", "dotdrama_goodbos": "dotdrama_goodbos",
}


class OnShortAdapter(BaseAdapter):
    name = "onshort"
    display_name = "ONShort"
    default_country = "美国"
    base_url = "https://onshort.net"
    verified = True
    source_kind = "repost"
    notes = (
        "多平台短剧聚合镜像站（WordPress）。用 WP REST 列表发现新剧（含源平台标记 onshort_platform / class_list），"
        "详情页解析 JSON-LD 与播放器壳：自动识别该剧收录自哪个平台（extra.origin_platform / origin_platform_slug），"
        "并按播放器类型（runtime / rest-get）取源站签名直链 MP4。"
    )
    download_level = "ok"
    download_badge = "转载源·多平台实测可下全集"
    can_download_full = True
    download_notice = (
        "【转载源】ONShort 是聚合多个短剧平台内容的第三方镜像站（收录 NetShort、ShortMax、DramaBox、ReelShort、DramaWave 等），"
        "每部剧会标注「源平台」（extra.origin_platform / origin_platform_slug，前端卡片与详情可见），与各原站平台分开标注。"
        "播放地址按详情页播放器类型自动解析：NetShort/ShortMax 走 runtime 接口，DramaBox/ReelShort/DramaWave 等走 onshort-player 通用接口"
        "（口令带时效，过期会自动重抓详情页刷新）。2026-12-25 实测：NetShort、DramaBox、ReelShort、DramaWave 可取到可下载直链；"
        "ShortMax、FlexTV、MoboRels 当前上游返回 401，暂无法取到地址，遇到时按单集错误记录。"
    )
    download_test_note = (
        "2026-12-25 实测：列表接口 5 万+ 部按日期倒序，onshort_platform 标记可区分 NetShort / ShortMax / DramaBox 等源平台；"
        "NetShort（runtime 接口）与 DramaBox / ReelShort / DramaWave（通用 player 接口）第 1 集均返回可下载 MP4 直链。"
    )

    def __init__(self, client, options: dict | None = None):
        super().__init__(client, options)
        self._terms_by_id: dict[int, dict] | None = None
        self._names_by_slug: dict[str, str] = {}

    # ------------------------------------------------------------------ 源平台映射
    async def _ensure_platform_terms(self) -> None:
        """加载 ONShort 源平台分类法（id/slug/name），一次抓取期间缓存。"""
        if self._terms_by_id is not None:
            return
        self._terms_by_id = {}
        self._names_by_slug = {}
        url = f"{self.base_url}/wp-json/wp/v2/onshort_platform?per_page=100&_fields=id,slug,name,count"
        try:
            resp = await request_with_retry(self.client, "GET", url, attempts=2, base_delay=0.6, timeout=25)
            if resp.status_code != 200:
                return
            terms = resp.json()
        except Exception:  # noqa: BLE001 - 分类法失败时由 class_list / 详情页兜底
            return
        for t in terms if isinstance(terms, list) else []:
            if not isinstance(t, dict):
                continue
            try:
                tid = int(t.get("id"))
            except (TypeError, ValueError):
                continue
            slug = str(t.get("slug") or "").strip().lower()
            pname = clean_text(str(t.get("name") or "")) or self._known_name(slug)
            if not slug:
                continue
            self._terms_by_id[tid] = {"slug": slug, "name": pname}
            self._names_by_slug[slug] = pname

    def _name_for_slug(self, slug: str) -> str:
        slug = (slug or "").strip().lower()
        if not slug:
            return ""
        return self._names_by_slug.get(slug) or self._known_name(slug) or slug

    @staticmethod
    def _known_name(slug: str) -> str:
        return _KNOWN_PLATFORM_NAMES.get((slug or "").strip().lower(), "")

    def _platform_from_post(self, p: dict) -> tuple[str, str]:
        """从 WP posts 列表项解析源平台：优先 onshort_platform term_id，其次 class_list。"""
        terms = self._terms_by_id or {}
        for tid in p.get("onshort_platform") or []:
            try:
                t = terms.get(int(tid))
            except (TypeError, ValueError):
                t = None
            if t:
                return t["slug"], t["name"]
        for cls in p.get("class_list") or []:
            s = str(cls or "")
            if s.startswith("onshort_platform-"):
                slug = s[len("onshort_platform-"):].strip().lower()
                if slug:
                    return slug, self._name_for_slug(slug)
        return "", ""

    # ------------------------------------------------------------------ 发现新剧
    async def fetch_new(self, days: int, limit: int) -> list[RawDrama]:
        await self._ensure_platform_terms()
        cutoff = datetime.now() - timedelta(days=max(1, days))
        out: list[RawDrama] = []
        page = 1
        per_page = 50
        while len(out) < limit and page <= 40:
            url = (
                f"{self.base_url}/wp-json/wp/v2/posts"
                f"?per_page={per_page}&page={page}"
                f"&_fields=id,date,modified,slug,link,title,onshort_platform,class_list"
            )
            resp = await request_with_retry(self.client, "GET", url, attempts=3, base_delay=0.7, timeout=30)
            if resp.status_code == 400:
                break  # 页码越界
            resp.raise_for_status()
            try:
                posts = resp.json()
            except ValueError:
                break
            if not isinstance(posts, list) or not posts:
                break
            stop = False
            for p in posts:
                try:
                    pid = int(p.get("id"))
                except (TypeError, ValueError):
                    continue
                title = clean_text(re.sub(r"<[^>]+>", "", str((p.get("title") or {}).get("rendered") or "")))
                link = str(p.get("link") or "").strip()
                dt_str = str(p.get("date") or "")
                release = parse_date(dt_str)
                try:
                    dt = datetime.fromisoformat(dt_str)
                except ValueError:
                    dt = None
                if dt is not None and dt < cutoff:
                    stop = True  # 列表按日期倒序，之后的都更旧
                    continue
                if not link or not title:
                    continue
                slug, pname = self._platform_from_post(p)
                extra: dict = {"modified": str(p.get("modified") or "")}
                if slug or pname:
                    pname = pname or self._name_for_slug(slug)
                    extra["origin_platform"] = pname
                    extra["origin_platform_slug"] = slug
                    if slug:
                        extra["platform_archive"] = f"{self.base_url}/platform/{slug}/"
                out.append(RawDrama(
                    platform=self.name,
                    platform_id=str(pid),
                    title=title,
                    source_url=link,
                    release_date=release or None,
                    extra=extra,
                ))
                if len(out) >= limit:
                    break
            if stop or len(out) >= limit:
                break
            page += 1
        return out[:limit]

    # ------------------------------------------------------------------ 详情补全
    async def load_detail(self, drama: RawDrama) -> RawDrama:
        url = drama.source_url or f"{self.base_url}/?p={drama.platform_id}"
        resp = await request_with_retry(self.client, "GET", url, attempts=3, base_delay=0.7, timeout=40,
                                        headers={"Referer": self.base_url + "/"})
        resp.raise_for_status()
        html = resp.text
        # WordPress 短链（/?p=ID）可能 301 到固定链接：统一把详页地址存成最终地址，便于后续解析/展示
        final_url = str(resp.url or "").split("#")[0]
        if final_url.startswith("http") and "/wp-json" not in final_url and final_url.rstrip("/") != self.base_url:
            drama.source_url = final_url.split("?")[0]
        existing_extra = dict(drama.extra or {})
        shell = self._player_shell(html)
        plat = self._detect_platform(html, shell, existing_extra)

        # 标题 / 简介 / 封面 / 总集数：优先 JSON-LD
        meta = self._jsonld_series(html)
        if meta.get("name") and not drama.title:
            drama.title = clean_text(meta["name"])
        if meta.get("description") and not drama.synopsis:
            drama.synopsis = clean_text(meta["description"])
        if meta.get("image") and not drama.cover_url:
            drama.cover_url = str(meta["image"])
        total = 0
        try:
            total = int(meta.get("numberOfEpisodes") or 0)
        except (TypeError, ValueError):
            total = 0
        if not total:
            m = _EP_RANGE_RE.search(html)
            if m:
                total = int(m.group(2))
        if not drama.release_date and meta.get("datePublished"):
            drama.release_date = parse_date(str(meta["datePublished"])) or None

        # series id（runtime / player 接口用）
        series_id = drama.platform_id
        runtime_url = str(shell.get("runtime_url") or "")
        if shell.get("series_id"):
            series_id = shell["series_id"]
        elif runtime_url:
            mid = re.search(r"/series/(\d+)/runtime", runtime_url)
            if mid:
                series_id = mid.group(1)

        if total <= 0:
            total = int(drama.total_episodes or 0)
        if total <= 0:
            raise RuntimeError("未解析到总集数")

        drama.platform_id = str(series_id)
        drama.total_episodes = total
        drama.episodes = [
            RawEpisode(
                ep_no=n,
                title=f"{drama.title}-EP.{n}",
                is_free=True,  # 镜像站实测全部集数均下发直链
                page_url=drama.source_url,
                play_url="",  # 签名地址带时效，统一下载时现取
                extra={"series_id": str(series_id)},
            )
            for n in range(1, total + 1)
        ]
        drama.episodes_loaded = True

        extra = dict(existing_extra)
        extra.update({
            "series_id": str(series_id),
            "source_kind": "repost",
        })
        if plat.get("slug"):
            extra["origin_platform_slug"] = plat["slug"]
        if plat.get("name"):
            extra["origin_platform"] = plat["name"]
        if plat.get("archive"):
            extra["platform_archive"] = plat["archive"]
        elif plat.get("slug"):
            extra["platform_archive"] = f"{self.base_url}/platform/{plat['slug']}/"
        transport = str(shell.get("transport") or "").strip().lower()
        if not transport and (shell.get("player_endpoint") or shell.get("player_ticket")):
            transport = "rest-get"
        if not transport and runtime_url:
            transport = "runtime"
        if transport:
            extra["player_transport"] = transport
        if runtime_url:
            extra["runtime_url"] = runtime_url
        if shell.get("player_endpoint"):
            extra["player_endpoint"] = shell["player_endpoint"]
        if shell.get("player_ticket"):
            extra["player_ticket"] = shell["player_ticket"]
            exp = self._ticket_expiry(shell["player_ticket"])
            if exp:
                extra["player_ticket_exp"] = exp
        if shell.get("post_id"):
            extra["post_id"] = shell["post_id"]
        drama.extra = extra
        return drama

    # ------------------------------------------------------------------ 播放地址
    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        raw_extra = drama.get("extra")
        dextra = raw_extra if isinstance(raw_extra, dict) else json_loads(raw_extra, {})
        raw_eextra = episode.get("extra")
        eextra = raw_eextra if isinstance(raw_eextra, dict) else json_loads(raw_eextra, {})
        series_id = str(eextra.get("series_id") or dextra.get("series_id") or drama.get("platform_id") or "")
        ep_no = int(episode.get("ep_no") or 0)
        slug = str(dextra.get("origin_platform_slug") or "").strip().lower()
        pname = str(dextra.get("origin_platform") or "").strip() or self._name_for_slug(slug) or "未知源平台"
        page_url = str(drama.get("source_url") or (self.base_url + "/"))
        if not series_id:
            return {"locked": False, "error": f"缺少 series_id，无法解析 ONShort（{pname}）播放地址"}
        transport = str(dextra.get("player_transport") or "").strip().lower()
        if transport == "rest-get" or (not transport and dextra.get("player_endpoint")):
            return await self._resolve_via_player(dextra, series_id, ep_no, page_url, pname)
        return await self._resolve_via_runtime(dextra, series_id, ep_no, page_url, pname, slug)

    async def _resolve_via_runtime(self, dextra: dict, series_id: str, ep_no: int,
                                   page_url: str, pname: str, slug: str) -> dict:
        runtime_url = str(dextra.get("runtime_url") or "").strip()
        base = runtime_url[:-len("/runtime")] if runtime_url.endswith("/runtime") else runtime_url
        if not base:
            ns = f"onshort-{slug}" if slug else "onshort-netshort"
            base = f"{self.base_url}/wp-json/{ns}/v1/series/{series_id}"
        url = f"{base}/episode/{ep_no}"
        try:
            resp = await request_with_retry(self.client, "GET", url, attempts=3, base_delay=0.7, timeout=30,
                                            headers={"Referer": page_url})
        except Exception as exc:  # noqa: BLE001
            return {"locked": False, "error": f"请求 ONShort（{pname}）分集接口失败：{exc}"}
        data: dict = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                data = parsed
        except ValueError:
            data = {}
        media = normalize_media_url(str(data.get("url") or "").strip())
        if resp.status_code != 200 or not media.startswith("http"):
            msg = str(data.get("message") or "").strip() or f"HTTP {resp.status_code}"
            if _looks_locked(msg):
                return _locked_result(pname, msg)
            return {"locked": False, "error": f"ONShort（{pname}）暂未返回播放地址：{msg}"}
        return {
            "url": media,
            "locked": False,
            "hls": ".m3u8" in media.lower(),
            "headers": {"Referer": page_url},
        }

    async def _resolve_via_player(self, dextra: dict, series_id: str, ep_no: int,
                                  page_url: str, pname: str) -> dict:
        endpoint = str(dextra.get("player_endpoint") or "").strip() or f"{self.base_url}/wp-json/onshort-player/v1/episode"
        post_id = str(dextra.get("post_id") or series_id)
        ticket = str(dextra.get("player_ticket") or "")
        refreshed = False
        if not ticket or self._ticket_expired(ticket):
            fresh = await self._refresh_player_session(page_url)
            if fresh.get("player_ticket"):
                ticket = fresh["player_ticket"]
                endpoint = fresh.get("player_endpoint") or endpoint
                post_id = fresh.get("post_id") or post_id
                refreshed = True
        last_err = ""
        for attempt in range(3):
            status, data = await self._player_get(endpoint, post_id, ep_no, ticket, page_url)
            media = normalize_media_url(str((data or {}).get("url") or "").strip())
            if media.startswith("http") and data.get("ok", True) is not False:
                return {
                    "url": media,
                    "locked": False,
                    "hls": ".m3u8" in media.lower(),
                    "headers": {"Referer": page_url},
                }
            last_err = str(data.get("message") or "").strip() or f"HTTP {status}"
            # 源站明确无可用播放源（付费/登录限制或源站令牌失效）：重试无意义，直接按未解锁返回
            if _looks_locked(last_err):
                return _locked_result(pname, last_err)
            # 接口可能随响应下发刷新后的口令
            new_ticket = str(data.get("ticket") or "")
            if attempt < 2 and new_ticket and new_ticket != ticket:
                ticket = new_ticket
                continue
            # 口令过期 / 鉴权失败：重抓详情页拿新口令再试一次
            if attempt < 1 and not refreshed:
                fresh = await self._refresh_player_session(page_url)
                refreshed = True
                fresh_ticket = str(fresh.get("player_ticket") or "")
                if fresh_ticket and (fresh_ticket != ticket or status in (401, 403)):
                    ticket = fresh_ticket
                    endpoint = fresh.get("player_endpoint") or endpoint
                    post_id = fresh.get("post_id") or post_id
                    continue
            break
        if _looks_locked(last_err):
            return _locked_result(pname, last_err)
        return {"locked": False, "error": f"ONShort（{pname}）播放地址解析失败：{last_err}"}

    async def _player_get(self, endpoint: str, post_id: str, ep_no: int, ticket: str,
                          page_url: str) -> tuple[int, dict]:
        sep = "&" if "?" in endpoint else "?"
        url = f"{endpoint}{sep}post={post_id}&episode={ep_no}&_t={int(time.time() * 1000)}"
        headers = {
            "Referer": page_url,
            "Accept": "application/json",
            "X-ONShort-Player": "1",
            "X-ONShort-Ticket": ticket,
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        try:
            resp = await request_with_retry(self.client, "GET", url, attempts=2, base_delay=0.6, timeout=30,
                                            headers=headers)
        except Exception as exc:  # noqa: BLE001
            return 0, {"ok": False, "message": str(exc)}
        try:
            parsed = resp.json()
            data = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            data = {}
        return resp.status_code, data

    async def _refresh_player_session(self, page_url: str) -> dict:
        """重新打开详情页，解析最新的通用播放器口令（ticket 带时效）。"""
        try:
            resp = await request_with_retry(self.client, "GET", page_url, attempts=2, base_delay=0.7, timeout=30,
                                            headers={"Referer": self.base_url + "/"})
            if resp.status_code == 200:
                return self._player_shell(resp.text)
        except Exception:  # noqa: BLE001
            pass
        return {}

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _attr(html: str, name: str) -> str:
        m = re.search(rf'\b{re.escape(name)}="([^"]*)"', html)
        return html_unescape(m.group(1)).strip() if m else ""

    @classmethod
    def _player_shell(cls, html: str) -> dict:
        transport = cls._attr(html, "data-transport").lower()
        return {
            "transport": transport,
            "runtime_url": cls._attr(html, "data-runtime"),
            "player_ticket": cls._attr(html, "data-player-ticket"),
            "player_endpoint": cls._attr(html, "data-player-endpoint"),
            "post_id": cls._attr(html, "data-series-id") or cls._attr(html, "data-post"),
            "series_id": cls._attr(html, "data-series-id"),
        }

    @staticmethod
    def _ticket_expiry(ticket: str) -> int:
        """口令形如 "<到期时间戳>.<签名>"，解析出到期时间戳（秒）。"""
        m = _TICKET_PREFIX_RE.match(str(ticket or "").strip())
        return int(m.group(1)) if m else 0

    @classmethod
    def _ticket_expired(cls, ticket: str) -> bool:
        exp = cls._ticket_expiry(ticket)
        return bool(exp and exp < time.time() + 60)

    @staticmethod
    def _current_series(html: str) -> dict:
        m = _CURRENT_SERIES_RE.search(html)
        if not m:
            return {}
        try:
            data = json.loads(m.group(1))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _detect_platform(self, html: str, shell: dict, existing_extra: dict) -> dict:
        """识别该剧在 ONShort 收录自哪个源平台：currentSeries.platform → 面包屑 → runtime 命名空间 → 列表 extra。"""
        slug = ""
        pname = ""
        archive = ""
        cs = self._current_series(html)
        p = cs.get("platform") if isinstance(cs.get("platform"), dict) else {}
        if p:
            slug = str(p.get("slug") or "").strip().lower()
            pname = clean_text(str(p.get("name") or ""))
            archive = str(p.get("archive") or "").strip()
        if not slug:
            m = _CRUMB_NAME_FIRST_RE.search(html)
            if m:
                pname = pname or clean_text(html_unescape(m.group(1)))
                slug = m.group(2).strip().lower()
            else:
                m = _CRUMB_ITEM_FIRST_RE.search(html)
                if m:
                    slug = m.group(1).strip().lower()
                    pname = pname or clean_text(html_unescape(m.group(2)))
        if not slug:
            runtime_url = str(shell.get("runtime_url") or "")
            m = _RUNTIME_NS_RE.search(runtime_url)
            if m:
                slug = m.group(1).strip().lower()
        if not slug and not pname:
            # 列表页已写入的源平台（用于详情页结构变化时兜底）
            slug = str(existing_extra.get("origin_platform_slug") or "").strip().lower()
            pname = str(existing_extra.get("origin_platform") or "").strip()
            archive = str(existing_extra.get("platform_archive") or "").strip()
        if slug and not pname:
            pname = self._name_for_slug(slug)
        if pname and not slug:
            # 展示名反查 slug（历史数据兜底）
            low = pname.strip().lower()
            if low in _KNOWN_PLATFORM_NAMES:
                slug = low
        if slug and not archive:
            archive = f"{self.base_url}/platform/{slug}/"
        return {"slug": slug, "name": pname, "archive": archive}

    @staticmethod
    def _jsonld_series(html: str) -> dict:
        for m in _JSONLD_RE.finditer(html):
            try:
                data = json.loads(m.group(1))
            except ValueError:
                continue
            graph = data.get("@graph") if isinstance(data, dict) else None
            items = graph if isinstance(graph, list) else ([data] if isinstance(data, dict) else [])
            for item in items:
                if isinstance(item, dict) and item.get("@type") == "TVSeries":
                    return item
        return {}
