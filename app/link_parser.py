# -*- coding: utf-8 -*-
"""单链接解析下载：粘贴一部剧的详情页链接 → 识别平台 → 解析剧集/分集 → 入库 → 可直接排队下载到指定路径。

支持的平台（按链接域名自动识别）：
- ONShort（onshort.net，聚合镜像站；自动标注 extra.origin_platform 源平台）
- NetShort（netshort.com / web.netshort.com）
- ShortMax（shorttv.live / shortmax.com）
- ReelShort（reelshort.com）
- GoodShort（goodshort.com）
- MoboRels（moboreels.com）
- FlickReels（flickreels.net）
- ShortDramaTV（shortdramatv.net，聚合镜像站；标注 extra.origin_platform 源平台）
- Dramagas（dramagas.com，聚合镜像站；标注 extra.origin_platform 源平台）

下载路径语义与项目既有约定一致：填的是「保存根目录」，实际每部剧保存到 `<根目录>/<剧名>/`。
"""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from . import config, crawler, db, downloader, scrapers
from .http import make_client
from .scrapers.base import RawDrama
from .utils import clean_drama_title, json_loads, now_iso

log = logging.getLogger("drama.link")

# 域名后缀 → 平台适配器 name（长后缀优先）
_HOST_RULES: list[tuple[str, str]] = [
    ("onshort.net", "onshort"),
    ("netshort.com", "netshort"),
    ("shorttv.live", "shortmax"),
    ("shortmax.com", "shortmax"),
    ("reelshort.com", "reelshort"),
    ("goodshort.com", "goodshort"),
    ("moboreels.com", "moboreels"),
    ("flickreels.net", "flickreels"),
    ("shortdramatv.net", "shortdramatv"),
    ("dramagas.com", "dramagas"),
]

SUPPORTED_HINT = (
    "目前支持链接解析的平台：ONShort（onshort.net）、NetShort（netshort.com）、"
    "ShortMax（shorttv.live / shortmax.com）、ReelShort（reelshort.com）、GoodShort（goodshort.com）、"
    "MoboRels（moboreels.com）、FlickReels（flickreels.net）、"
    "ShortDramaTV（shortdramatv.net）、Dramagas（dramagas.com）"
)


class LinkParseError(ValueError):
    """链接不合法 / 无法识别平台 / 页面解析失败（返回 400 给前端）。"""


def extract_url(raw: str) -> str:
    """从用户输入（可能是分享文案）中提取 http/https 链接；没写协议时补 https://。"""
    s = str(raw or "").strip().strip("<>\"'")
    if not s:
        raise LinkParseError("请填写剧集链接")
    m = re.search(r"https?://[^\s<>\"'）)】]+", s)
    if m:
        s = m.group(0).rstrip(".,;，。；、")
    else:
        if re.match(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}(/.*)?$", s):
            s = "https://" + s
        else:
            raise LinkParseError("链接格式无效，请粘贴 http(s):// 开头的剧集详情页链接")
    parts = urlsplit(s)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise LinkParseError("链接格式无效，请粘贴 http(s):// 开头的剧集详情页链接")
    return s


def detect_platform(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    for suffix, platform in _HOST_RULES:
        if host == suffix or host.endswith("." + suffix):
            return platform
    raise LinkParseError(f"暂不支持该链接的网站（{host or '未知域名'}）。{SUPPORTED_HINT}")


def _clean(path: str) -> str:
    return re.sub(r"/{2,}", "/", path.strip())


def resolve_link(raw: str) -> tuple[str, str, str]:
    """返回 (platform, 规范化后的详情页 URL, 预提取的 platform_id)。"""
    url = extract_url(raw)
    platform = detect_platform(url)
    parts = urlsplit(url)
    path = _clean(parts.path or "/")
    query = parts.query or ""

    if platform == "onshort":
        if path.startswith("/platform/"):
            raise LinkParseError("这是 ONShort 的源平台归档页，请粘贴具体某部剧的详情页链接（形如 https://onshort.net/剧名-slug/）")
        if path in ("/", "/platforms/", "/platforms") or path.startswith(("/wp-json", "/wp-admin", "/wp-login")):
            if not (path == "/" and re.search(r"(?:^|&)p=\d+", query)):
                raise LinkParseError("这是 ONShort 的首页/列表页，请粘贴具体某部剧的详情页链接（形如 https://onshort.net/剧名-slug/）")
        pid = ""
        m = re.search(r"(?:^|&)p=(\d+)", query)
        if m:
            pid = m.group(1)
            return platform, f"https://onshort.net/?p={pid}", pid
        slug = path.strip("/").split("/")[0]
        if not slug:
            raise LinkParseError("无法从该 ONShort 链接识别剧目，请粘贴具体某部剧的详情页链接")
        return platform, f"https://onshort.net/{slug}/", ""

    if platform == "netshort":
        m = re.search(r"/episode/([^/?#]+?)-(\d{10,})(?:-ep-\d+)?/?$", path)
        if not m:
            m2 = re.search(r"/(?:drama|shortPlay|play)/([^/?#]+?)-(\d{10,})/?$", path)
            if m2:
                m = m2
        if not m:
            raise LinkParseError("无法从该 NetShort 链接识别剧集（需形如 https://netshort.com/episode/剧名-数字ID）")
        slug_id, pid = f"{m.group(1)}-{m.group(2)}", m.group(2)
        return platform, f"https://web.netshort.com/episode/{slug_id}", pid

    if platform == "shortmax":
        m = re.search(r"/(?:drama|episodes)/([^/?#]+?)-(\d+)/?$", path)
        if not m:
            m = re.search(r"/episode/([^/?#]+?)-(\d+)(?:-\d+)?/?$", path)
        if not m:
            raise LinkParseError("无法从该 ShortMax 链接识别剧集（需形如 https://www.shorttv.live/drama/剧名-slug-数字ID）")
        slug_id, pid = f"{m.group(1)}-{m.group(2)}", m.group(2)
        return platform, f"https://www.shorttv.live/drama/{slug_id}", pid

    if platform == "reelshort":
        if not (path.startswith("/episodes/") or path.startswith("/movie/")):
            raise LinkParseError("无法从该 ReelShort 链接识别剧集（需形如 https://www.reelshort.com/episodes/episode-... 或 /movie/...）")
        m = re.search(r"([0-9a-f]{24})", path)
        if not m:
            raise LinkParseError("无法从该 ReelShort 链接识别剧集 ID（24 位十六进制）")
        clean_url = urlunsplit((parts.scheme, parts.netloc, path, "", ""))
        return platform, clean_url, m.group(1)

    if platform == "goodshort":
        m = re.search(r"/(?:drama|episode)/([^/?#]+?)-(\d{6,})(?:/|$)", path)
        if not m:
            raise LinkParseError("无法从该 GoodShort 链接识别剧集（需形如 https://www.goodshort.com/drama/剧名-slug-数字ID）")
        slug_id, pid = f"{m.group(1)}-{m.group(2)}", m.group(2)
        return platform, f"https://www.goodshort.com/drama/{slug_id}", pid

    if platform == "moboreels":
        m = re.search(r"/(?:drama|episode)/([^/?#]+?)-(\d{6,})(?:-\d+)?/?$", path)
        if not m:
            raise LinkParseError("无法从该 MoboRels 链接识别剧集（需形如 https://www.moboreels.com/drama/剧名-slug-数字ID）")
        slug_id, pid = f"{m.group(1)}-{m.group(2)}", m.group(2)
        return platform, f"https://www.moboreels.com/drama/{slug_id}", pid

    if platform == "flickreels":
        m = re.search(r"/playlist/([^/?#]+)/(\d+)", path)
        if not m:
            raise LinkParseError("无法从该 FlickReels 链接识别剧集（需形如 https://www.flickreels.net/playlist/剧名-slug/数字ID/episode-1）")
        slug, pid = m.group(1), m.group(2)
        return platform, f"https://www.flickreels.net/playlist/{slug}/{pid}/episode-1", pid

    if platform == "shortdramatv":
        # 详情页 /series/{slug}；播放页 /movie-player?seriesId={slug}&ep=N 也接受，统一规范成详情页链接
        slug = ""
        m = re.match(r"^/series/([^/]+)", path)
        if m:
            slug = unquote(m.group(1)).strip()
        elif path.startswith("/movie-player"):
            mq = re.search(r"(?:^|&)seriesId=([^&]+)", query)
            if mq:
                slug = unquote(mq.group(1)).strip()
        if not slug or slug.lower() in ("", "undefined", "null"):
            raise LinkParseError(
                "无法从该 ShortDramaTV 链接识别剧集（需形如 https://www.shortdramatv.net/series/剧名-slug 或 /movie-player?seriesId=剧名-slug&ep=1）"
            )
        return platform, f"https://www.shortdramatv.net/series/{quote(slug, safe='')}", slug

    if platform == "dramagas":
        # 详情页 /en/series/{slug}，分集页 /en/series/{slug}/episode-N；统一规范成 /en/series/{slug}
        m = re.search(r"/series/([^/?#]+)", path)
        if not m:
            raise LinkParseError(
                "无法从该 Dramagas 链接识别剧集（需形如 https://dramagas.com/en/series/剧名-slug 或 .../episode-1）"
            )
        slug = unquote(m.group(1)).strip()
        if not slug:
            raise LinkParseError("无法从该 Dramagas 链接识别剧集 slug")
        return platform, f"https://dramagas.com/en/series/{quote(slug, safe='')}", slug

    raise LinkParseError(SUPPORTED_HINT)


def _state_options(platform: str) -> tuple[dict, dict]:
    state = db.get_platform_states().get(platform, {})
    cfg = state.get("config") or {}
    options = dict(cfg.get("options") or {}) if isinstance(cfg.get("options"), dict) else {}
    for k in ("base_url", "entry_urls", "language_id", "cookies", "headers"):
        if k in cfg:
            options[k] = cfg[k]
    headers: dict[str, str] = {}
    if cfg.get("cookies"):
        headers["Cookie"] = str(cfg["cookies"])
    if isinstance(cfg.get("headers"), dict):
        headers.update({str(k): str(v) for k, v in cfg["headers"].items() if v})
    return options, headers


def _capability(drama: dict, episodes: list[dict]) -> dict:
    try:
        return scrapers.drama_download_capability(drama, episodes)
    except Exception:  # noqa: BLE001
        return {}


async def parse_link(link: str, download_dir: str | None = None, save: bool = True) -> dict:
    """解析单个剧集链接：识别平台 → 抓详情页拿剧目与全集分集 → （默认）写入剧库。

    返回可供前端预览与后续下载使用的结构化结果；解析/入库失败抛 LinkParseError。
    """
    platform, source_url, pid_hint = resolve_link(link)
    settings = db.get_settings()
    options, headers = _state_options(platform)
    client = make_client(settings, headers=headers)
    try:
        adapter = scrapers.get_adapter(platform, client, options)
        raw = RawDrama(
            platform=platform, platform_id=pid_hint or "0", title="", source_url=source_url,
            country=str(adapter.options.get("country") or ""),
        )
        full: RawDrama | None = None
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                full = await asyncio.wait_for(adapter.load_detail(raw), timeout=60)
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.8)
        if full is None:
            raise LinkParseError(f"打开链接/解析详情失败：{last_exc}")

        if not full.title or full.title.startswith(f"{adapter.display_name}-"):
            raise LinkParseError("未解析到剧名，请确认链接是该剧的详情页（不是分集播放页/平台首页）")
        full.title = clean_drama_title(full.title) or full.title
        if not full.country:
            full.country = str(adapter.options.get("country") or adapter.default_country or "")
        if not full.source_url:
            full.source_url = source_url
        if not full.platform_id or str(full.platform_id) in ("0", ""):
            full.platform_id = pid_hint or ""
        if not full.platform_id:
            raise LinkParseError("无法识别该剧的剧集 ID，请确认链接是否正确")
        full.episodes = [e for e in full.episodes if int(e.ep_no) > 0]
        if not full.episodes:
            raise LinkParseError("未解析到任何分集（页面结构可能已改版）")
        full.episodes.sort(key=lambda e: int(e.ep_no))
        max_ep = max(int(e.ep_no) for e in full.episodes)
        full.total_episodes = max(int(full.total_episodes or 0), max_ep, len(full.episodes))
        ok_complete, complete_note = adapter.is_complete(full)

        existing = db.get_drama_by_platform(platform, full.platform_id)
        cover_path = str(existing.get("cover_path") or "") if existing else ""
        if not cover_path and full.cover_url:
            try:
                cover_path = await crawler.manager._save_cover(
                    client, platform, full.platform_id, full.cover_url, adapter.base_url,
                )
            except Exception:  # noqa: BLE001
                cover_path = ""

        data = full.to_db()
        data["cover_path"] = cover_path
        drama_id, created = db.upsert_drama(data)
        db.sync_episodes(drama_id, [e.to_db() for e in full.episodes], prune=ok_complete)

        normalized_dir = None
        if download_dir is not None and str(download_dir).strip():
            normalized_dir = downloader.validate_download_dir(download_dir)
            db.update_drama(drama_id, {"download_dir": normalized_dir})

        drama = db.get_drama(drama_id) or {}
        eps = db.list_episodes(drama_id)
        dextra = drama.get("extra")
        origin = dextra if isinstance(dextra, dict) else json_loads(dextra, {})
        resolved_dir = str(downloader.resolve_drama_folder(drama, settings=settings))
        if normalized_dir:
            resolved_dir = str(downloader.resolve_drama_folder(drama, download_dir=normalized_dir, settings=settings))

        cap = _capability(drama, eps)
        log.info("链接解析成功：%s → %s/%s《%s》共 %s 集（新增=%s）",
                 link, platform, full.platform_id, full.title, len(eps), created)
        return {
            "ok": True,
            "is_new": created,
            "drama_id": drama_id,
            "platform": platform,
            "platform_name": adapter.display_name or platform,
            "origin_platform": origin.get("origin_platform") or "",
            "origin_platform_slug": origin.get("origin_platform_slug") or "",
            "title": drama.get("title") or full.title,
            "country": drama.get("country") or full.country,
            "release_date": drama.get("release_date") or full.release_date,
            "synopsis": drama.get("synopsis") or full.synopsis,
            "tags": full.tags or [],
            "total_episodes": int(drama.get("total_episodes") or full.total_episodes or 0),
            "episode_count": len(eps),
            "parsed_episodes": len(full.episodes),
            "free_episodes": sum(1 for e in eps if e.get("is_free")),
            "done_episodes": sum(1 for e in eps if e.get("download_status") == "done"),
            "complete": bool(ok_complete),
            "complete_note": complete_note,
            "source_url": drama.get("source_url") or full.source_url,
            "cover_path": cover_path,
            "cover_url": full.cover_url,
            "cover_src": (f"/media/{cover_path}" if cover_path else (full.cover_url or "")),
            "download_dir": normalized_dir if normalized_dir is not None else str(drama.get("download_dir") or ""),
            "resolved_download_dir": resolved_dir,
            "download_capability": cap,
        }
    finally:
        await client.aclose()


async def enqueue_link_download(link: str, download_dir: str | None = None,
                                include_all: bool = False) -> dict:
    """单链接解析并直接加入下载队列（可指定保存根目录）。"""
    result = await parse_link(link, download_dir=download_dir, save=True)
    drama_id = int(result["drama_id"])
    reset_done = 0
    if download_dir is not None and str(download_dir).strip():
        normalized = downloader.validate_download_dir(download_dir)
        drama = db.get_drama(drama_id) or {}
        target = downloader.resolve_drama_folder({**drama, "download_dir": normalized})
        try:
            target_resolved = target.resolve()
        except OSError:
            target_resolved = target
        for ep in db.list_episodes(drama_id):
            if ep.get("download_status") != "done":
                continue
            fp = str(ep.get("file_path") or "")
            in_target = False
            if fp:
                try:
                    in_target = config.resolve_stored_file(fp).resolve().parent == target_resolved
                except OSError:
                    in_target = False
            if not in_target:
                # 指定了新路径：已下载到他处的分集重置为待下载，真正下到新目录
                db.update_episode(ep["id"], {
                    "download_status": "pending", "file_path": "", "file_size": 0,
                    "downloaded_at": None, "error": "",
                })
                reset_done += 1
        db.update_drama(drama_id, {"download_dir": normalized})
    task_id = await downloader.manager.enqueue_drama(
        drama_id, download_dir=(download_dir if (download_dir is not None and str(download_dir).strip()) else None),
        include_all=bool(include_all),
    )
    task = db.get_task(task_id) or {}
    result.update({
        "task_id": task_id,
        "task_status": task.get("status") or "queued",
        "task_download_dir": task.get("download_dir") or result.get("resolved_download_dir") or "",
        "resolved_download_dir": task.get("download_dir") or result.get("resolved_download_dir") or "",
        "reset_done_episodes": reset_done,
        "queued_at": now_iso(),
    })
    return result
