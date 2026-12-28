# -*- coding: utf-8 -*-
"""ShortMax / ShortTV 适配器（网页端，最佳努力）。

站点结构（2026-12 观察，www.shortmax.com 会 301 到 www.shorttv.live）：
- 首页按分类平铺剧集；
- 详情页 /drama/{slug}-{id}，标签 /genres/{name}-{id}；
- 分集页 /episode/{slug}-{id}-{N}，全部剧集 /episodes/{slug}-{id}。
说明：官方 App 的 api.shorttv.app 需要设备证明签名（RSA/ECDSA + AES-GCM），
网页端不需要签名，因此这里走网页端。
"""
from __future__ import annotations

import json
import re

from bs4 import BeautifulSoup

from ..utils import clean_text, parse_date
from .base import RawDrama, RawEpisode
from .generic import GenericHtmlAdapter, _episodes_from_json, extract_cover_date


def _parse_nuxt_payload(html: str) -> list:
    """读取 Nuxt 3 的 __NUXT_DATA__ 数组。"""
    soup = BeautifulSoup(html, "lxml")
    tag = soup.find("script", id="__NUXT_DATA__")
    if not tag:
        return []
    raw = (tag.string or tag.get_text() or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _nuxt_resolve(data: list, idx, depth: int = 0, seen: frozenset = frozenset()):
    """按索引解析 Nuxt devalue 数据（带深度与循环保护）。"""
    if not isinstance(idx, int) or idx < 0 or idx >= len(data):
        return idx
    if depth > 6 or idx in seen:
        return None
    v = data[idx]
    if isinstance(v, dict):
        seen = seen | {idx}
        return {k: _nuxt_resolve(data, sub, depth + 1, seen) for k, sub in v.items()}
    if isinstance(v, list):
        seen = seen | {idx}
        return [_nuxt_resolve(data, sub, depth + 1, seen) for sub in v]
    return v


def parse_shortmax_nuxt(html: str) -> tuple[dict | None, list[dict]]:
    """从 ShortTV/ShortMax 页面 __NUXT_DATA__ 中提取剧集主对象与完整 episodeList。

    实测页面 episodeList 内嵌了全集（如 100 集，含 episodeNum），即使 HTML 只渲染 50 个 <a> 链接。
    lockBegin 为最后一个免费集号（实测 lockBegin=8 时 1..8 集有地址、第 9 集起为空）。
    """
    data = _parse_nuxt_payload(html)
    if not data:
        return None, []
    for i, item in enumerate(data):
        if not isinstance(item, dict) or "shortPlayId" not in item or "episodeList" not in item:
            continue
        resolved = _nuxt_resolve(data, i, depth=0)
        if isinstance(resolved, dict):
            ep_list = resolved.get("episodeList")
            return resolved, ep_list if isinstance(ep_list, list) else []
    return None, []


def _parse_encrypted_video_urls(raw) -> dict[str, str]:
    """解析 encryptedVideoUrl 字段：它是 JSON 字符串，如 {"video_720": "...", "video_1080": "..."}。"""
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = {}
    elif isinstance(raw, dict):
        obj = raw
    else:
        obj = {}
    out: dict[str, str] = {}
    for k, v in (obj or {}).items():
        if isinstance(v, str) and v.startswith("http") and k.startswith("video_"):
            out[k.removeprefix("video_")] = v
    return out


class ShortMaxAdapter(GenericHtmlAdapter):
    name = "shortmax"
    display_name = "ShortMax"
    default_country = "美国"
    base_url = "https://www.shorttv.live"
    verified = False
    notes = "按 ShortTV/ShortMax 网页端结构解析（/drama、/episode、/episodes）；不依赖 App 端设备签名接口。"
    download_level = "broken"
    download_badge = "下载无有效视频·勿下"
    can_download_full = False
    download_notice = (
        "【下载无有效画面，建议只用来抓剧名信息、不要下载】ShortMax（ShortTV）网页端播放流使用私有加密分片"
        "（hls-encrypted，分片头为 shortmax 私有格式，非标准 AES-128 HLS，且无公开直链 MP4），程序无法解密其视频流。"
        "此前版本曾因此把私有分片误合成为 65 个一模一样的纯音频假 mp4（已拦截并重置数据库记录）。"
        "现在程序已主动拒绝下载该平台分片并提示本原因，不会再生成坏 mp4。想要可正常播放的下载结果，请改用 MoboReels / NetShort / FlickReels 等片源。"
    )
    download_test_note = "2026-12-23 实测：分集清单可完整识别（200/200 集），但第 1 集流为私有加密 hls-encrypted，无法生成有效视频 MP4。"
    entry_urls = [
        "https://www.shorttv.live/",
        "https://www.shortmax.com/",
    ]
    detail_re = r"^/drama/[^/]+-\d+$"
    detail_exclude_re = r"(?!x)x"
    id_re = r"-(\d+)$"
    episode_re = r"/episode/[^/]+-\d+-(\d+)/?$"
    tag_re = r"/genres/[^/]+$"
    locked_hint_re = r"lock|vip|premium"

    EP_RE = re.compile(r"/episode/([^/?#]+)-(\d+)-(\d+)/?$")

    def _collect(self, soup: BeautifulSoup, page_url: str, drama: RawDrama, eps: dict[int, RawEpisode]) -> None:
        for a in soup.find_all("a", href=True):
            absu = self._normalize_page_url(self.abs_url(a["href"].strip(), page_url))
            m = self.EP_RE.search(absu)
            if not m:
                continue
            ep_no = int(m.group(3))
            if ep_no <= 0 or ep_no > 5000 or ep_no in eps:
                continue
            label = clean_text(a.get_text(" "))
            title = label if label and not label.isdigit() else f"{drama.title}-EP.{ep_no}"
            eps[ep_no] = RawEpisode(
                ep_no=ep_no,
                title=title,
                is_free=not bool(re.search(self.locked_hint_re, str(a), flags=re.I)),
                page_url=absu,
            )

    def extract_episodes(self, soup: BeautifulSoup, html: str, page_url: str, drama: RawDrama) -> list[RawEpisode]:
        # 先用通用逻辑合并 <a> 链接、脚本中的分集 URL 与内嵌 JSON 分集，再用本站规则补一遍
        eps = {ep.ep_no: ep for ep in super().extract_episodes(soup, html, page_url, drama)}
        self._collect(soup, page_url, drama, eps)
        if not eps:
            eps[1] = RawEpisode(ep_no=1, title=f"{drama.title}-EP.1", is_free=True, page_url=page_url)
        return [eps[k] for k in sorted(eps)]

    def parse_detail(self, html: str, page_url: str, drama: RawDrama) -> RawDrama:
        drama = super().parse_detail(html, page_url, drama)
        nuxt_d, ep_items = parse_shortmax_nuxt(html)
        base = self.base_url.rstrip("/")
        m = re.search(r"/drama/([^/?#]+-\d+)/?$", (page_url or drama.source_url or "").strip())
        slug_id = m.group(1) if m else ""

        eps = {ep.ep_no: ep for ep in drama.episodes}
        if nuxt_d and ep_items and slug_id:
            try:
                lock_begin = int(nuxt_d.get("lockBegin") or 0)
            except (TypeError, ValueError):
                lock_begin = 0
            for it in ep_items:
                if not isinstance(it, dict):
                    continue
                try:
                    ep_no = int(it.get("episodeNum") or 0)
                except (TypeError, ValueError):
                    continue
                if ep_no <= 0 or ep_no > 5000:
                    continue
                video_urls = _parse_encrypted_video_urls(it.get("encryptedVideoUrl"))
                is_free = bool(video_urls) if "encryptedVideoUrl" in it else ((ep_no <= lock_begin) if lock_begin > 0 else True)
                extra: dict = {"lock_begin": lock_begin}
                if video_urls:
                    extra["video_urls"] = video_urls
                eps[ep_no] = RawEpisode(
                    ep_no=ep_no,
                    title=f"{drama.title}-EP.{ep_no}",
                    is_free=is_free,
                    page_url=f"{base}/episode/{slug_id}-{ep_no}",
                    # 不在列表里预填 play_url：旧逻辑会用第一个 m3u8（第1集地址）覆盖所有集
                    extra=extra,
                )
            drama.episodes = [eps[k] for k in sorted(eps)]
            max_ep_no = max((int(e.ep_no) for e in drama.episodes), default=0)
            drama.total_episodes = max(int(drama.total_episodes or 0), len(drama.episodes), max_ep_no)
            drama.extra = {**(drama.extra or {}), "lock_begin": lock_begin}

        # 上线日期：优先接口/页面显式日期字段；若源站未提供（ShortTV 网页端常见），
        # 退回封面 CDN 上传日期目录（/images/cover/YYYY/MM/DD/）。
        explicit = None
        if nuxt_d:
            for key in ("publishTime", "releaseTime", "onlineTime", "putawayTime", "releaseDate"):
                explicit = parse_date(nuxt_d.get(key))
                if explicit:
                    break
        cover_d = extract_cover_date((nuxt_d or {}).get("coverId") or drama.cover_url)
        if explicit:
            drama.release_date = explicit
            drama.extra = {**(drama.extra or {}), "release_date_source": "publish_field"}
        elif not drama.release_date and cover_d:
            drama.release_date = cover_d
            drama.extra = {**(drama.extra or {}), "release_date_source": "cover_upload_date"}
        elif drama.release_date and drama.release_date == cover_d:
            drama.extra = {**(drama.extra or {}), "release_date_source": "cover_upload_date"}
        return drama

    async def load_detail(self, drama: RawDrama) -> RawDrama:
        drama = await super().load_detail(drama)
        m = re.search(r"/drama/([^/?#]+-\d+)/?$", (drama.source_url or "").strip())
        slug_id = m.group(1) if m else ""
        base = self.base_url.rstrip("/")
        eps = {ep.ep_no: ep for ep in drama.episodes}
        total = int(drama.total_episodes or 0)

        # 详情页只渲染前 50 集链接（1-50 / 51-100 为前端 JS 切换按钮），抓「全部剧集」页补充可见链接
        if slug_id and (total > len(eps) or len(eps) <= 1):
            all_url = f"{base}/episodes/{slug_id}"
            try:
                html, final_url = await self._get_text(all_url)
                soup = BeautifulSoup(html, "lxml")
                self._collect(soup, final_url, drama, eps)
                for ep in _episodes_from_json(html, final_url, drama.title):
                    eps.setdefault(ep.ep_no, ep)
            except Exception:  # noqa: BLE001
                # 注意：这里不能提前 return，否则后面按 URL 规则补全的兜底逻辑会被跳过
                pass

        # 按固定 URL 规则（/episode/{slug}-{id}-{N}）补齐 1..total 中未出现在 HTML 里的分集，
        # 使下载前能够完整识别全部可用集数；单集真实可播/锁定状态在下载解析时确定。
        total = max(total, int(drama.total_episodes or 0), max(eps.keys(), default=0))
        lock_begin = int((drama.extra or {}).get("lock_begin") or 0)
        if slug_id and 0 < total <= 2000 and len(eps) < total:
            for n in range(1, total + 1):
                if n not in eps:
                    eps[n] = RawEpisode(
                        ep_no=n, title=f"{drama.title}-EP.{n}",
                        is_free=(lock_begin <= 0 or n <= lock_begin),
                        page_url=f"{base}/episode/{slug_id}-{n}",
                        extra={"lock_begin": lock_begin} if lock_begin else {},
                    )
        drama.episodes = [eps[k] for k in sorted(eps)]
        drama.total_episodes = max(total, len(drama.episodes))
        return drama

    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        """按当前集精确解析 encryptedVideoUrl（绝不抓页面里第一个 m3u8，避免 65 集全下成同一流）。"""
        from .. import db as _db

        ep_no = int(episode.get("ep_no") or 0)
        page_url = episode.get("page_url") or drama.get("source_url") or ""
        extra = episode.get("extra") if isinstance(episode.get("extra"), dict) else {}
        lock_begin = int(extra.get("lock_begin") or 0)

        enc_raw = None
        final_url = page_url
        try:
            html, final_url = await self._get_text(page_url)
            nuxt_d, ep_items = parse_shortmax_nuxt(html)
            if nuxt_d and lock_begin <= 0:
                try:
                    lock_begin = int(nuxt_d.get("lockBegin") or 0)
                except (TypeError, ValueError):
                    pass
            matched = next((it for it in ep_items if isinstance(it, dict) and int(it.get("episodeNum") or 0) == ep_no), None)
            if matched is not None:
                enc_raw = matched.get("encryptedVideoUrl")
            elif ep_items and 1 <= ep_no <= len(ep_items) and isinstance(ep_items[ep_no - 1], dict):
                enc_raw = ep_items[ep_no - 1].get("encryptedVideoUrl")
        except Exception as exc:  # noqa: BLE001
            err = str(exc).strip() or type(exc).__name__
            return {"locked": False, "error": f"打开 ShortMax 分集页失败：{err}"}

        video_urls = _parse_encrypted_video_urls(enc_raw)
        if not video_urls:
            # 兼容历史 extra 里已存地址但页面本次未返回的情况不做盲目复用，锁定状态优先
            reason = f"该集在 ShortMax 为 VIP 锁定集（本剧免费至第 {lock_begin} 集），页面未下发播放地址" if lock_begin else "分集页未下发可用播放地址（可能需要会员/解锁）"
            return {"locked": True, "reason": reason}

        settings = _db.get_settings()
        quality = str(settings.get("quality") or "best")
        order = {
            "1080": ["1080", "720", "480"],
            "720": ["720", "1080", "480"],
            "480": ["480", "720", "1080"],
        }.get(quality, ["1080", "720", "480"])
        chosen = next((video_urls[q] for q in order if q in video_urls), next(iter(video_urls.values())))

        if "/hls-encrypted/" in chosen.lower():
            return {
                "locked": False,
                "error": (
                    "ShortMax 网页端使用私有加密分片（hls-encrypted，文件头为 shortmax 私有格式，非标准 AES-128 HLS），"
                    "本程序无法解密该私有视频流；已拒绝下载，避免生成只有杂音/音频的无画面假 mp4。"
                    "请改用 MoboReels（标准 MP4）等提供非私有加密片源的平台"
                ),
            }
        return {"url": chosen, "hls": ".m3u8" in chosen.lower(), "locked": False, "headers": {"Referer": final_url}}
