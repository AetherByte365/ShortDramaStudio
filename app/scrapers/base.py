# -*- coding: utf-8 -*-
"""抓取适配器基类与数据结构。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass
class RawEpisode:
    ep_no: int
    title: str = ""
    duration: int | None = None
    is_free: bool = True
    page_url: str = ""
    play_url: str = ""
    extra: dict = field(default_factory=dict)

    def to_db(self) -> dict:
        return {
            "ep_no": self.ep_no,
            "title": self.title,
            "duration": self.duration,
            "is_free": self.is_free,
            "page_url": self.page_url,
            "play_url": self.play_url,
            "extra": self.extra,
        }


@dataclass
class RawDrama:
    platform: str
    platform_id: str
    title: str
    source_url: str
    cover_url: str = ""
    synopsis: str = ""
    tags: list[str] = field(default_factory=list)
    country: str = ""
    release_date: str | None = None
    total_episodes: int = 0
    episodes: list[RawEpisode] = field(default_factory=list)
    episodes_loaded: bool = False
    extra: dict = field(default_factory=dict)

    def to_db(self) -> dict:
        return {
            "platform": self.platform,
            "platform_id": self.platform_id,
            "title": self.title,
            "country": self.country,
            "source_url": self.source_url,
            "release_date": self.release_date,
            "tags": self.tags,
            "synopsis": self.synopsis,
            "cover_url": self.cover_url,
            "total_episodes": self.total_episodes,
            "extra": self.extra,
        }


class BaseAdapter:
    """平台适配器基类。

    子类需要实现 fetch_new()（发现近期新剧）与 load_detail()（补全详情与分集清单）。
    resolve_play_url() 负责把某一集解析成可直接下载的 m3u8 / mp4 地址。
    """

    name: str = ""
    display_name: str = ""
    default_country: str = "美国"
    base_url: str = ""
    verified: bool = False       # 是否已在当前代码库里做过真实接口验证
    notes: str = ""
    default_options: dict = {}

    # 下载能力元数据（实测后标注，供前端展示提示，防止用户误以为都能下全集/都能出有效 MP4）
    # download_level: ok=实测可正常下载（有画面有声音）；partial=仅部分免费集可下、不能下全集；
    #                 broken=下载无有效视频/私有加密不支持；unverified=模板或当前网络爬取失败、未验证可用
    download_level: str = "unverified"
    download_badge: str = ""
    download_notice: str = ""
    can_download_full: bool | None = None
    download_test_note: str = ""

    def __init__(self, client: httpx.AsyncClient, options: dict | None = None):
        self.client = client
        self.options: dict = {**self.default_options, **(options or {})}

    async def fetch_new(self, days: int, limit: int) -> list[RawDrama]:  # pragma: no cover - 抽象方法
        raise NotImplementedError

    async def load_detail(self, drama: RawDrama) -> RawDrama:  # pragma: no cover - 抽象方法
        raise NotImplementedError

    async def resolve_play_url(self, drama: dict, episode: dict) -> dict:
        """返回 {"url": "...", "locked": False} 或 {"locked": True, "reason": "..."}。"""
        if episode.get("play_url"):
            return {"url": episode["play_url"], "locked": False}
        return {"locked": True, "reason": "该集暂无可用的播放地址"}

    def is_complete(self, drama: RawDrama) -> tuple[bool, str]:
        """校验是否抓到了全集：至少 2 集、编号从 1 连续到总集数，且没有缺集。

        平台适配器如对自己的数据有更准确的「总集数」口径，可覆盖本方法。
        """
        eps = sorted({int(e.ep_no) for e in drama.episodes if int(e.ep_no) > 0})
        if not eps:
            return False, "没有解析到任何分集"
        total = max(int(drama.total_episodes or 0), eps[-1])
        if total < 2:
            return False, "只找到 1 集，不是全集"
        if total > 5000:
            return False, f"总集数异常（{total}）"
        missing = [n for n in range(1, total + 1) if n not in set(eps)]
        if missing:
            if len(missing) <= 6:
                lack = "、".join(str(n) for n in missing)
                return False, f"分集不全：共 {total} 集，缺第 {lack} 集（现有 {len(eps)} 集）"
            return False, f"分集不全：共 {total} 集，仅解析到 {len(eps)} 集"
        return True, f"全集 {total} 集"

    # -- 辅助 -----------------------------------------------------------------
    def abs_url(self, url: str, base: str | None = None) -> str:
        from urllib.parse import urljoin

        if not url:
            return ""
        base = base or self.base_url or self.options.get("base_url") or ""
        return urljoin(base, url) if base else url
