# -*- coding: utf-8 -*-
"""平台适配器注册表。

内置适配器在 BUILTIN 中登记；另外会读取 config/platforms.json，
把「不写代码就能接入」的额外平台（通用 HTML 规则）动态注册进来。
"""
from __future__ import annotations

import json
from typing import Type

from .. import config
from .base import BaseAdapter, RawDrama, RawEpisode
from .flickreels import FlickReelsAdapter
from .dramagas import DramagasAdapter
from .free3drama import Free3DramaAdapter
from .goodshort import GoodShortAdapter
from .moboreels import MoboReelsAdapter
from .netshort import NetShortAdapter
from .onshort import OnShortAdapter
from .reelshort import ReelShortAdapter
from .shortdramatv import ShortDramaTVAdapter
from .shortmax import ShortMaxAdapter
from .ugc import YoutubeAdapter, DailymotionAdapter

BUILTIN: dict[str, Type[BaseAdapter]] = {
    cls.name: cls
    for cls in (
        FlickReelsAdapter,
        NetShortAdapter,
        ReelShortAdapter,
        ShortMaxAdapter,
        Free3DramaAdapter,
        MoboReelsAdapter,
        GoodShortAdapter,
        OnShortAdapter,
        ShortDramaTVAdapter,
        DramagasAdapter,
        YoutubeAdapter,
        DailymotionAdapter,
    )
}

EXTRA_CONFIG_FILE = config.BASE_DIR / "config" / "platforms.json"
_extra_cache: dict[str, Type[BaseAdapter]] | None = None


def _load_extra() -> dict[str, Type[BaseAdapter]]:
    global _extra_cache
    if _extra_cache is not None:
        return _extra_cache
    extra: dict[str, Type[BaseAdapter]] = {}
    if EXTRA_CONFIG_FILE.exists():
        try:
            data = json.loads(EXTRA_CONFIG_FILE.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            data = []
        for item in data if isinstance(data, list) else []:
            try:
                key = str(item["key"]).strip().lower()
                if not key or key in BUILTIN or key in extra:
                    continue
                options = dict(item.get("options") or {})
                attrs = {
                    "name": key,
                    "display_name": item.get("display_name") or key,
                    "default_country": item.get("country") or "美国",
                    "base_url": item.get("base_url") or options.get("base_url") or "",
                    "verified": bool(item.get("verified", False)),
                    "notes": item.get("notes") or "通过 config/platforms.json 接入的通用 HTML 平台",
                    "default_options": options,
                    "__doc__": f"用户配置平台：{key}",
                }
                for attr in ("entry_urls", "detail_re", "detail_exclude_re", "id_re", "episode_re",
                             "tag_re", "locked_hint_re", "download_level", "download_badge",
                             "download_notice", "can_download_full", "download_test_note"):
                    if attr in item:
                        attrs[attr] = item[attr]
                attrs["entry_urls"] = list(item.get("entry_urls") or options.get("entry_urls") or [])
                extra[key] = type(f"{key.title().replace('-', '')}Adapter", (GenericHtmlAdapter,), attrs)
            except Exception:  # noqa: BLE001 - 跳过配置错误的条目
                continue
    _extra_cache = extra
    return extra


def reload_extra() -> None:
    global _extra_cache
    _extra_cache = None


def all_adapters() -> dict[str, Type[BaseAdapter]]:
    return {**BUILTIN, **_load_extra()}


def get_adapter(name: str, client, options: dict | None = None) -> BaseAdapter:
    adapters = all_adapters()
    if name not in adapters:
        raise KeyError(f"未知平台：{name}")
    return adapters[name](client, options or {})


_LEVEL_DEFAULT_BADGE = {
    "ok": "可正常下载",
    "partial": "仅部分集可下",
    "broken": "下载异常勿下",
    "unverified": "未验证/不可达",
}


def download_capability_for(name: str) -> dict:
    """返回某平台下载能力元数据（供 API 与前端横幅使用）。"""
    cls = all_adapters().get(name)
    if cls is None:
        return {"level": "unverified", "badge": "未知平台", "notice": "未知平台。", "can_download_full": None, "test_note": ""}
    level = getattr(cls, "download_level", "unverified") or "unverified"
    return {
        "level": level,
        "badge": getattr(cls, "download_badge", "") or _LEVEL_DEFAULT_BADGE.get(level, level),
        "notice": getattr(cls, "download_notice", "") or "",
        "can_download_full": getattr(cls, "can_download_full", None),
        "test_note": getattr(cls, "download_test_note", "") or "",
        "source_kind": getattr(cls, "source_kind", "original"),
    }


def drama_download_capability(drama: dict, episodes: list[dict]) -> dict:
    """平台级能力 + 结合当前这部剧实际分集数/锁定情况生成的动态提示。"""
    cap = download_capability_for(str(drama.get("platform") or ""))
    level = cap["level"]
    total_db = len(episodes)
    total = max(int(drama.get("total_episodes") or 0), total_db, max((int(e.get("ep_no") or 0) for e in episodes), default=0))
    free_db = sum(1 for e in episodes if e.get("is_free") and e.get("download_status") != "locked")
    blocked_status = sum(
        1 for e in episodes
        if e.get("download_status") == "locked" or "会员/付费" in str(e.get("error") or "")
    )
    extra = drama.get("extra") if isinstance(drama.get("extra"), dict) else {}
    try:
        lock_begin = int(extra.get("lock_begin") or 0)
    except (TypeError, ValueError):
        lock_begin = 0

    parts: list[str] = []
    if cap["notice"]:
        parts.append(cap["notice"])
    if cap["level"] == "partial" or (lock_begin and 0 < lock_begin < total):
        if lock_begin and lock_begin < total:
            if level == "broken":
                parts.append(f"本剧共 {total} 集（其中第 {lock_begin + 1}–{total} 集为 VIP 锁定）；并且因上述私有加密限制，免费集同样无法下载出有效视频。")
            else:
                parts.append(f"本剧共 {total} 集：源站免费到第 {lock_begin} 集（第 1–{lock_begin} 集可尝试下载），第 {lock_begin + 1}–{total} 集为 VIP/付费锁定集，匿名状态下无法下载全集。")
        elif total_db and free_db and free_db < total_db:
            parts.append(f"本剧共识别 {total_db} 集，其中约 {free_db} 集可免费下载，其余 {total_db - free_db} 集源站锁定，无法下载全集。")
        else:
            parts.append(f"本剧共 {total} 集，源站后续集数为 VIP/付费锁定，未配置自己已开通会员的 Cookie 前无法下载全集。")
    if blocked_status > 0 and not any("会员/付费" in p or "锁定" in p for p in parts[-1:]):
        parts.append(f"库内当前已有 {blocked_status} 集为会员/付费或源站不提供播放源，下载时会自动跳过；未下齐全集的剧目会标记为「失败项目」。")

    # 单剧若锁集很多（不论平台标注如何）也给出明确“不能下全集”提示
    can_full = cap["can_download_full"]
    if lock_begin and lock_begin < total:
        can_full = False
    return {**cap, "level": level, "can_download_full": can_full, "drama_notice": "\n".join(p for p in parts if p)}


def platform_defs() -> list[dict]:
    """给 API / 前端用的平台元信息列表（保持稳定顺序）。"""
    adapters = all_adapters()
    out: list[dict] = []
    for name, cls in adapters.items():
        cap = download_capability_for(name)
        out.append(
            {
                "name": name,
                "display_name": cls.display_name or name,
                "country": cls.default_country,
                "base_url": cls.base_url,
                "verified": bool(cls.verified),
                "notes": cls.notes or "",
                "builtin": name in BUILTIN,
                "entry_urls": list(getattr(cls, "entry_urls", []) or []),
                "download_level": cap["level"],
                "download_badge": cap["badge"],
                "download_notice": cap["notice"],
                "can_download_full": cap["can_download_full"],
                "download_test_note": cap["test_note"],
                "source_kind": cap["source_kind"],
            }
        )
    return out


# 延迟导入避免循环依赖
from .generic import GenericHtmlAdapter  # noqa: E402

__all__ = [
    "BaseAdapter", "RawDrama", "RawEpisode", "all_adapters", "get_adapter",
    "platform_defs", "reload_extra", "BUILTIN", "EXTRA_CONFIG_FILE",
]
