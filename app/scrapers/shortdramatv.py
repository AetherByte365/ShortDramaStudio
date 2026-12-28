# -*- coding: utf-8 -*-
"""ShortDramaTV（www.shortdramatv.net）适配器 —— 多平台短剧聚合站（Next.js App Router）。

站点结构（2026-12-25 实测）：
- 发现新剧：GET /explore?sort=latest&page=N（服务端 RSC 流，self.__next_f.push 分片里有
  {"initialParams":...,"result":{"items":[{id,upstream_id,title,slug,description,source,
  cover_cdn_url,total_episodes,updated_at,tags,languages,...}],"totalCount","page","pageSize"}}）；
  第 2 页起按 id 倒序（新增剧集），第 1 页混有置顶推荐。
- 详情：GET /series/{slug} 有 JSON-LD（TVSeries：name/description/numberOfEpisodes/genre/
  productionCompany/image），GET /movie-player?seriesId={slug}&ep=1 的 RSC 流中有
  initialSeries（id/upstream_id/title/slug/description/source/cover_cdn_url/total_episodes）
  与 initialEpisodes（全部集：{id, series_id, episode_no, upstream_episode_id}）。
- 播放：GET https://api.shortdramatv.net/api/v1/episodes/{episode_id}/play?lang=en
  → {"data":{"access":"free","streams":[{quality,codec,protocol:"mp4",url,...}],...}}；
  返回的是上游直链 MP4（video.netshort.com 等），与页面上的「Skip Wait and Play Now」广告遮罩无关
  （广告只是网页播放前的倒计时，不拦截直链）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote, urlsplit

from ..http import request_with_retry
from ..utils import clean_multiline, clean_text, json_loads, normalize_media_url, parse_date
from .base import BaseAdapter, RawDrama, RawEpisode
from .netshort import decode_rsc, find_rsc_object

_JSON_DECODER = json.JSONDecoder()
_JSONLD_RE = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)

_SOURCE_NAMES = {
    "netshort": "NetShort", "reelshort": "ReelShort", "dramabox": "DramaBox",
    "goodshort": "GoodShort", "shortmax": "ShortMax", "moboreels": "MoboReels",
    "pinedrama": "PineDrama", "dreameshort": "DreameShort", "dramashort": "DramaShort",
    "playlet": "Playlet", "dramawave": "DramaWave", "shortswave": "ShortWave",
    "idrama": "iDrama", "freereels": "FreeReels", "stardusttv": "StardustTV",
    "bibitshort": "BibiShort", "tallflix": "TallFlix", "flextv": "FlexTV",
    "vibeshort": "VibeShort", "melolo": "Melolo", "flickreels": "FlickReels",
    "kalostv": "KalosTV", "snapshorts": "SnapShorts",
}


def _origin_name(slug: str) -> str:
    s = (slug or "").strip().lower()
    if not s:
        return ""
    return _SOURCE_NAMES.get(s) or _SOURCE_NAMES.get(s.replace("_", "")) or s


def find_rsc_array(text: str, key: str) -> list:
    """在 RSC 文本中定位 `"key":[...]` 并解析为 list。"""
    if not text:
        return []
    for m in re.finditer(r'"%s"\s*:\s*\[' % re.escape(key), text):
        start = text.find("[", m.start())
        try:
            obj, _ = _JSON_DECODER.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(obj, list):
            return obj
    return []


class ShortDramaTVAdapter(BaseAdapter):
    name = "shortdramatv"
    display_name = "ShortDramaTV"
    default_country = "美国"
    base_url = "https://www.shortdramatv.net"
    api_base = "https://api.shortdramatv.net"
    verified = True
    source_kind = "repost"
    notes = (
        "多平台短剧聚合站（Next.js）。/explore?sort=latest 分页发现新剧并标注源平台（extra.origin_platform / "
        "origin_platform_slug）；详情读取 /series/{slug} 的 JSON-LD 与 /movie-player 播放页 RSC 拿到全部分集 ID；"
        "上线日期取平台自身记录的 updated_at（该剧在 ShortDramaTV 的收录/更新时间，不是抓取时间）；"
        "播放接口 api.shortdramatv.net/api/v1/episodes/{id}/play 返回上游直链 MP4。"
    )
    download_level = "ok"
    download_badge = "转载源·实测可下全集"
    can_download_full = True
    download_notice = (
        "【转载源】ShortDramaTV 聚合多个短剧平台的内容（NetShort、ReelShort、DramaBox、PineDrama、GoodShort 等），"
        "每部剧会标注「源平台」。播放页的「Skip Wait and Play Now」只是网页播放前的倒计时广告遮罩，"
        "下载直接走上游 MP4 直链，无需点击广告。2026-12-25 实测：第 1–48 集均可解析出可下载 MP4 直链。"
    )
    download_test_note = (
        "2026-12-25 实测：/explore?sort=latest 分页可取新剧（含源平台）；/movie-player RSC 取到全部 40 集 ID；"
        "play 接口返回 720p/1080p 两个 MP4 直链，Range 请求返回 video/mp4。"
    )

    # ------------------------------------------------------------------ 工具
    def _series_url(self, slug: str) -> str:
        return f"{self.base_url}/series/{quote(unquote(str(slug or '')), safe='')}"

    def _player_url(self, slug: str, ep_no: int = 1) -> str:
        return f"{self.base_url}/movie-player?seriesId={quote(unquote(str(slug or '')), safe='')}&ep={int(ep_no)}"

    @staticmethod
    def _slug_from_url(url: str) -> str:
        try:
            path = urlsplit(url or "").path or ""
        except ValueError:
            return ""
        m = re.match(r"^/series/([^/]+)", path)
        return unquote(m.group(1)).strip() if m else ""

    @staticmethod
    def _parse_dt(value) -> datetime | None:
        s = str(value or "").strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _explore_result(html: str) -> dict:
        rsc = decode_rsc(html)
        if not rsc:
            return {}
        for m in re.finditer(r'"result"\s*:\s*\{', rsc):
            start = rsc.find("{", m.end() - 1)
            try:
                obj, _ = _JSON_DECODER.raw_decode(rsc, start)
            except ValueError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("items"), list):
                return obj
        return {}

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

    @staticmethod
    def _ld_cover(html: str, meta: dict) -> str:
        """JSON-LD 里主图是 {"@id": ".../series/x#primaryimage"}，真正地址在同页 ImageObject 中。"""
        image = meta.get("image")
        url = ""
        if isinstance(image, str):
            url = image
        elif isinstance(image, dict):
            url = str(image.get("url") or image.get("contentUrl") or "")
        if url.startswith("http"):
            return url
        if isinstance(image, dict) and image.get("@id"):
            wanted = str(image["@id"])
            for m in _JSONLD_RE.finditer(html):
                try:
                    data = json.loads(m.group(1))
                except ValueError:
                    continue
                graph = data.get("@graph") if isinstance(data, dict) else None
                items = graph if isinstance(graph, list) else ([data] if isinstance(data, dict) else [])
                for item in items:
                    if isinstance(item, dict) and item.get("@type") == "ImageObject" and str(item.get("@id") or "") == wanted:
                        u = str(item.get("url") or item.get("contentUrl") or "")
                        if u.startswith("http"):
                            return u
        return ""

    # ------------------------------------------------------------------ 发现新剧
    async def fetch_new(self, days: int, limit: int) -> list[RawDrama]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(days or 7)))
        out: list[RawDrama] = []
        seen: set[str] = set()
        for page in range(1, 9):
            if len(out) >= limit:
                break
            url = f"{self.base_url}/explore?sort=latest&page={page}"
            try:
                resp = await request_with_retry(self.client, "GET", url, attempts=3, base_delay=0.7, timeout=40,
                                                headers={"Referer": self.base_url + "/"})
            except Exception:  # noqa: BLE001
                break
            if resp.status_code != 200:
                break
            result = self._explore_result(resp.text)
            items = result.get("items") or []
            if not items:
                break
            page_has_fresh = False
            for it in items:
                if not isinstance(it, dict):
                    continue
                slug = str(it.get("slug") or "").strip()
                pid = str(it.get("id") or "").strip()
                if not slug or not pid:
                    continue
                dt = self._parse_dt(it.get("updated_at"))
                # 时间窗口：第 1 页混有置顶的旧剧（updated_at 早于窗口），与后续页一样按更新时间过滤
                if dt is not None and dt < cutoff:
                    continue
                if dt is None or dt >= cutoff:
                    page_has_fresh = True
                if pid in seen:
                    continue
                seen.add(pid)
                title = clean_text(it.get("title") or "") or slug
                src = str(it.get("source") or "").strip().lower()
                pname = _origin_name(src)
                extra: dict = {"slug": slug, "source_kind": "repost"}
                if src or pname:
                    extra["origin_platform_slug"] = src
                    extra["origin_platform"] = pname or src
                    if src:
                        extra["platform_archive"] = f"{self.base_url}/explore?source={src}"
                tags = [clean_text(t) for t in (it.get("tags") or []) if clean_text(t)]
                try:
                    total = int(it.get("total_episodes") or 0)
                except (TypeError, ValueError):
                    total = 0
                out.append(RawDrama(
                    platform=self.name,
                    platform_id=pid,
                    title=title,
                    source_url=self._series_url(slug),
                    cover_url=normalize_media_url(str(it.get("cover_cdn_url") or "")),
                    synopsis=clean_multiline(it.get("description") or ""),
                    tags=tags[:12],
                    release_date=parse_date(str(it.get("updated_at") or "")) or None,
                    total_episodes=total,
                    extra=extra,
                ))
                if len(out) >= limit:
                    break
            # 第 2 页起按新增倒序：整页都早于时间窗口则停止翻页
            if page >= 2 and not page_has_fresh:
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
            raise RuntimeError("无法从 ShortDramaTV 链接识别剧集 slug")
        referer = self.base_url + "/"

        # ① 剧集页：JSON-LD 补全标题/简介/封面/总集数/源平台
        html = ""
        series_url = self._series_url(slug)
        try:
            resp = await request_with_retry(self.client, "GET", series_url, attempts=3, base_delay=0.7, timeout=40,
                                            headers={"Referer": referer})
            if resp.status_code == 200:
                html = resp.text
        except Exception:  # noqa: BLE001 - 剧集页失败时用播放页 RSC 兜底
            html = ""
        meta = self._jsonld_series(html) if html else {}
        ld_cover = self._ld_cover(html, meta) if html else ""

        # ② 播放页：RSC 里的 initialSeries + initialEpisodes（全部分集的 episode_id）
        rsc = ""
        p_resp = await request_with_retry(self.client, "GET", self._player_url(slug, 1), attempts=3, base_delay=0.7,
                                          timeout=40, headers={"Referer": series_url})
        p_resp.raise_for_status()
        rsc = decode_rsc(p_resp.text)
        series = find_rsc_object(rsc, "initialSeries") if rsc else None
        if not series:
            if not html:
                raise RuntimeError("ShortDramaTV 播放页未解析到剧集数据（页面结构可能已改版）")
            series = {}
        eps_raw = (find_rsc_array(rsc, "initialEpisodes") if rsc else []) or []
        # 播放页在 seriesId 不存在时会回退展示「最新剧集」，必须核对返回的 slug，避免把别的剧当成目标剧
        if series:
            got_slug = str(series.get("slug") or "").strip()
            got_id = str(series.get("id") or "").strip()
            want_slug = unquote(str(slug or "")).strip()
            want_id = str(existing_extra.get("series_id") or drama.platform_id or "").strip()
            if got_slug and want_slug and got_slug.lower() != want_slug.lower() and (not want_id or got_id != want_id):
                raise RuntimeError(
                    f"ShortDramaTV 未找到该剧（{want_slug}），播放页返回的是另一部剧（{got_slug}）"
                )

        # 标题 / 简介 / 封面 / 总集数
        title = (clean_text(meta.get("name") or "") or clean_text(str(series.get("title") or ""))
                 or drama.title or "")
        synopsis = (clean_multiline(meta.get("description") or "") or clean_multiline(str(series.get("description") or ""))
                    or drama.synopsis or "")
        cover = (normalize_media_url(ld_cover) or normalize_media_url(str(series.get("cover_cdn_url") or ""))
                 or drama.cover_url or "")
        try:
            total = int(meta.get("numberOfEpisodes") or 0)
        except (TypeError, ValueError):
            total = 0
        if not total:
            try:
                total = int(series.get("total_episodes") or 0)
            except (TypeError, ValueError):
                total = 0
        if not total:
            total = int(drama.total_episodes or 0)

        # 源平台：RSC 的 source slug 优先，其次 JSON-LD productionCompany.name
        src_slug = str(series.get("source") or existing_extra.get("origin_platform_slug") or "").strip().lower()
        pname = str(existing_extra.get("origin_platform") or "").strip()
        company = meta.get("productionCompany") if isinstance(meta.get("productionCompany"), dict) else {}
        company_name = clean_text(str(company.get("name") or ""))
        if not src_slug and company_name:
            src_slug = company_name.strip().lower()
        if not pname:
            pname = _origin_name(src_slug) or company_name
        if src_slug and not pname:
            pname = src_slug

        # 分集：优先用播放页 RSC 的 initialEpisodes（带 episode_id）
        eid_by_no: dict[int, str] = {}
        for it in eps_raw:
            if not isinstance(it, dict):
                continue
            try:
                no = int(it.get("episode_no") or 0)
            except (TypeError, ValueError):
                continue
            eid = str(it.get("id") or "").strip()
            if 0 < no <= 5000 and eid:
                eid_by_no[no] = eid
        if eid_by_no:
            total = max(total, max(eid_by_no))
        if total <= 0:
            raise RuntimeError("未解析到 ShortDramaTV 总集数")
        if total > 5000:
            raise RuntimeError(f"ShortDramaTV 总集数异常（{total}）")

        episodes: list[RawEpisode] = []
        for n in range(1, total + 1):
            eid = eid_by_no.get(n, "")
            episodes.append(RawEpisode(
                ep_no=n,
                title=f"{title}-EP.{n}",
                is_free=True,
                page_url=self._player_url(slug, n),
                play_url="",
                extra={"episode_id": eid, "slug": slug} if eid else {"slug": slug},
            ))

        drama.title = title or drama.title
        drama.synopsis = synopsis
        drama.cover_url = cover
        drama.tags = [clean_text(t) for t in (meta.get("genre") or []) if clean_text(t)][:12] if isinstance(meta.get("genre"), list) else drama.tags
        if not drama.release_date:
            drama.release_date = parse_date(str(series.get("updated_at") or "")) or None
        drama.total_episodes = total
        drama.episodes = episodes
        drama.episodes_loaded = True
        series_id = str(series.get("id") or "").strip()
        if series_id:
            drama.platform_id = series_id
        extra = dict(existing_extra)
        extra.update({"slug": slug, "source_kind": "repost"})
        if series_id:
            extra["series_id"] = series_id
        if series.get("upstream_id"):
            extra["upstream_id"] = str(series.get("upstream_id"))
        if src_slug:
            extra["origin_platform_slug"] = src_slug
            extra["platform_archive"] = f"{self.base_url}/explore?source={src_slug}"
        if pname:
            extra["origin_platform"] = pname
        # 全部分集的 episode_id 映射留档，便于后续缺分集 ID 时兜底/排查
        if eid_by_no:
            extra["episode_ids"] = {str(k): v for k, v in sorted(eid_by_no.items())}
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
        eid = str(eextra.get("episode_id") or "").strip()
        if not eid:
            ids = dextra.get("episode_ids") if isinstance(dextra.get("episode_ids"), dict) else {}
            eid = str(ids.get(str(ep_no)) or "").strip()
        if not eid and slug and ep_no > 0:
            # 缺分集 ID（如历史数据）时重新打开播放页现查
            try:
                p_resp = await request_with_retry(
                    self.client, "GET", self._player_url(slug, 1), attempts=2, base_delay=0.6, timeout=40,
                    headers={"Referer": self._series_url(slug)},
                )
                rsc = decode_rsc(p_resp.text) if p_resp.status_code == 200 else ""
                for it in find_rsc_array(rsc, "initialEpisodes"):
                    if isinstance(it, dict) and int(it.get("episode_no") or 0) == ep_no:
                        eid = str(it.get("id") or "").strip()
                        break
            except Exception:  # noqa: BLE001
                eid = ""
        if not eid:
            return {"locked": False, "error": f"缺少 ShortDramaTV 第 {ep_no} 集的分集 ID，无法解析播放地址"}

        api_url = f"{self.api_base}/api/v1/episodes/{quote(eid)}/play?lang=en"
        headers = {
            "Accept": "application/json",
            "Origin": self.base_url,
            "Referer": self._player_url(slug, ep_no or 1) if slug else (self.base_url + "/"),
        }
        try:
            resp = await request_with_retry(self.client, "GET", api_url, attempts=3, base_delay=0.6, timeout=30,
                                            headers=headers)
        except Exception as exc:  # noqa: BLE001
            return {"locked": False, "error": f"ShortDramaTV 播放接口请求失败：{exc}"}
        parsed: dict = {}
        try:
            data = resp.json()
            if isinstance(data, dict):
                parsed = data
        except ValueError:
            parsed = {}
        payload = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        if resp.status_code != 200 or not payload:
            msg = str(parsed.get("message") or parsed.get("error") or "").strip() or f"HTTP {resp.status_code}"
            low = msg.lower()
            if resp.status_code in (402, 403) or any(k in low for k in ("lock", "premium", "paid", "purchase", "coin")):
                return {"locked": True, "reason": f"源站未开放该集播放源（ShortDramaTV 需登录/付费解锁或授权失效）：{msg[:110]}"}
            return {"locked": False, "error": f"ShortDramaTV 播放接口暂未返回播放地址：{msg[:160]}"}

        streams = [s for s in (payload.get("streams") or []) if isinstance(s, dict) and str(s.get("url") or "").startswith("http")]
        selected = payload.get("selected") if isinstance(payload.get("selected"), dict) else {}
        if selected.get("url", "").startswith("http") and not any(s.get("url") == selected.get("url") for s in streams):
            streams.insert(0, selected)
        if not streams:
            access = str(payload.get("access") or "").strip().lower()
            if access and access not in ("free", "open", "public"):
                return {"locked": True, "reason": f"源站未开放该集播放源（access={access}，需登录/付费解锁）"}
            return {"locked": False, "error": f"ShortDramaTV 第 {ep_no} 集未返回可下载的视频流"}

        def rank(s: dict) -> tuple:
            proto = str(s.get("protocol") or "").lower()
            q = str(s.get("quality") or "").lower()
            m = re.search(r"(\d{3,4})", q)
            res = int(m.group(1)) if m else 0
            # 直链 MP4 优先（下载最快且不依赖 HLS 合并），其次按清晰度取高
            return (1 if (proto == "mp4" or ".mp4" in str(s.get("url") or "").lower()) else 0, res)

        # ShortDramaTV 的 broker 会缓存直链；部分剧的缓存已过期（stream.stale=true / expire_at 已过），
        # CDN 对过期签名返回 403「time expire」。优先选未过期流；全部过期则明确报错（下载器会刷新重试）。
        def _stream_expired(s: dict) -> bool:
            if s.get("stale") is True:
                return True
            exp = str(s.get("expire_at") or "").strip()
            if exp:
                try:
                    dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt <= datetime.now(timezone.utc)
                except ValueError:
                    return False
            return False

        fresh = [s for s in streams if not _stream_expired(s)]
        if not fresh:
            return {
                "locked": False,
                "error": f"ShortDramaTV 播放接口返回的第 {ep_no} 集直链已过期（站点缓存未刷新，stale），暂时无法下载",
            }
        best = max(fresh, key=rank)
        url = normalize_media_url(str(best.get("url") or "").strip())
        if not url.startswith("http"):
            return {"locked": False, "error": f"ShortDramaTV 第 {ep_no} 集播放地址无效"}
        return {
            "url": url,
            "locked": False,
            "hls": str(best.get("protocol") or "").lower() == "hls" or ".m3u8" in url.lower(),
            "headers": {"Referer": headers["Referer"]},
        }
