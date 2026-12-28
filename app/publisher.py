# -*- coding: utf-8 -*-
"""发布到目标平台（DramaTV 多国家站点）。

两种工作模式（在设置 → 发布接口 里切换）：
1. export（默认）：为每部剧生成可直接上传的发布包（metadata.json + 封面 + 全部分集 + payload.json），
   并在发布清单里把对应的国家站点标记为「待发布」；人工上传或在目标平台后台批量导入。
2. http：若目标平台提供发布接口，填好 api_base_url / publish_endpoint / api_token 后，
   每天抓取完会自动按国家逐个 POST，成功后标记为「已发布」。

发布包结构（data/exports/DramaTV/<platform>_<id>_<title>/）：
    metadata.json        剧目信息（平台/剧名/国家/原网址/上线时间/标签/简介/集数）
    publish_payload.json 单国家发布请求体模板（http 模式直接发送）
    cover.jpg            封面
    episodes/EP01.mp4 …  已下载的分集
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path

import httpx

from . import config, db
from .http import make_client
from .utils import clean_text, json_dumps, now_iso, safe_filename

log = logging.getLogger("drama.publisher")


def export_drama(drama_id: int) -> Path:
    """生成（或刷新）一部剧的发布包，返回目录。"""
    drama = db.get_drama_with_episodes(drama_id)
    if not drama:
        raise ValueError("剧目不存在")
    folder = config.EXPORTS_DIR / config.PUBLISH_TARGET / (
        f"{drama['platform']}_{safe_filename(str(drama['platform_id']), 40)}_{safe_filename(drama['title'], 60)}"
    )
    ep_dir = folder / "episodes"
    ep_dir.mkdir(parents=True, exist_ok=True)

    cover_name = ""
    if drama.get("cover_path"):
        src = config.DATA_DIR / drama["cover_path"]
        if src.is_file():
            cover_name = "cover" + src.suffix.lower()
            dest = folder / cover_name
            if not dest.exists() or dest.stat().st_size != src.stat().st_size:
                shutil.copy2(src, dest)

    episodes_meta = []
    for ep in drama["episodes"]:
        file_name = ""
        size = 0
        if ep["download_status"] == "done" and ep.get("file_path"):
            src = config.resolve_stored_file(ep["file_path"])
            if src.is_file():
                file_name = f"EP{int(ep['ep_no']):02d}{src.suffix.lower()}"
                dest = ep_dir / file_name
                if not dest.exists() or dest.stat().st_size != src.stat().st_size:
                    shutil.copy2(src, dest)
                size = dest.stat().st_size
        episodes_meta.append({
            "episode_no": ep["ep_no"],
            "title": ep["title"],
            "duration": ep["duration"],
            "is_free": ep["is_free"],
            "download_status": ep["download_status"],
            "file": f"episodes/{file_name}" if file_name else "",
            "size": size,
        })

    meta = {
        "target_platform": config.PUBLISH_TARGET,
        "platform": drama["platform"],
        "platform_drama_id": drama["platform_id"],
        "title": drama["title"],
        "country": drama["country"],
        "source_url": drama["source_url"],
        "release_date": drama["release_date"],
        "tags": drama["tags"],
        "synopsis": drama["synopsis"],
        "cover_url": drama["cover_url"],
        "cover_file": cover_name,
        "total_episodes": drama["total_episodes"],
        "downloaded_episodes": sum(1 for e in episodes_meta if e["file"]),
        "episodes": episodes_meta,
        "exported_at": now_iso(),
    }
    (folder / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    payload = {
        "title": drama["title"],
        "description": difficulty_text(drama["synopsis"]),
        "cover_url": drama["cover_url"],
        "tags": drama["tags"],
        "release_date": drama["release_date"],
        "language": "en",
        "source_platform": drama["platform"],
        "source_url": drama["source_url"],
        "episode_count": len([e for e in episodes_meta if e["file"]]),
        "episodes": [
            {"episode_no": e["episode_no"], "title": e["title"], "file": e["file"]}
            for e in episodes_meta if e["file"]
        ],
    }
    (folder / "publish_payload.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return folder


def difficulty_text(text: str) -> str:
    return clean_text(text, 2000)


def _record(drama_id: int, c: dict, status: str, message: str = "", file_path: str = "", remote_id: str = "") -> None:
    db.upsert_publish_record(
        drama_id=drama_id, country_code=c["code"], country_name=c["name"],
        status=status, message=message[:500], file_path=file_path, remote_id=remote_id,
    )


async def _push_http(client: httpx.AsyncClient, pub: dict, drama: dict, payload: dict, country: dict) -> dict:
    base = (pub.get("api_base_url") or "").rstrip("/")
    endpoint = pub.get("publish_endpoint") or "/api/content/publish"
    url = base + (endpoint if endpoint.startswith("/") else "/" + endpoint)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = (pub.get("api_token") or "").strip()
    if token:
        header = pub.get("token_header") or "Authorization"
        if header.lower() == "authorization" and not token.lower().startswith("bearer "):
            token = f"Bearer {token}"
        headers[header] = token
    body = {
        "country_code": country["code"],
        "country_name": country["name"],
        "drama": {**payload, "country": drama["country"]},
    }
    resp = await client.post(url, json=body, headers=headers, timeout=float(pub.get("timeout") or 30))
    text = resp.text[:300]
    if 200 <= resp.status_code < 300:
        remote_id = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                remote_id = str(data.get("id") or data.get("data", {}).get("id") or data.get("content_id") or "")
        except ValueError:
            pass
        return {"ok": True, "remote_id": remote_id, "message": text or "published"}
    return {"ok": False, "message": f"HTTP {resp.status_code}: {text}"}


async def publish_dramas(
    drama_ids: list[int] | None = None,
    country_codes: list[str] | None = None,
    transport: str | None = None,
) -> dict:
    """把指定剧目发布到目标平台的国家站点；drama_ids 为空时发布全部剧目。"""
    settings = db.get_settings()
    pub = settings.get("publisher") or {}
    mode = (transport or pub.get("mode") or "export").lower()
    countries = [c for c in config.PUBLISH_COUNTRIES if not country_codes or c["code"] in country_codes]
    if drama_ids is None:
        drama_ids = [d["id"] for d in db.list_dramas(page_size=100, page=1)["items"]]
        # 数量超过一页时补全
        total = db.list_dramas(page_size=1)["total"]
        if total > len(drama_ids):
            all_ids: list[int] = []
            page = 1
            while len(all_ids) < total:
                chunk = db.list_dramas(page_size=100, page=page)["items"]
                if not chunk:
                    break
                all_ids.extend(x["id"] for x in chunk)
                page += 1
            drama_ids = all_ids

    published = pending = failed = 0
    results: list[dict] = []
    client = make_client(settings, timeout=60)
    try:
        for did in drama_ids:
            drama = db.get_drama_with_episodes(did)
            if not drama:
                continue
            try:
                folder = await asyncio.to_thread(export_drama, did)
            except Exception as exc:  # noqa: BLE001
                log.exception("导出发布包失败")
                for c in countries:
                    failed += 1
                    _record(did, c, "failed", f"导出失败：{exc}")
                results.append({"drama_id": did, "status": "failed", "message": str(exc)})
                continue
            rel_folder = str(folder.relative_to(config.DATA_DIR)).replace("\\", "/")
            payload = json.loads((folder / "publish_payload.json").read_text(encoding="utf-8"))
            for c in countries:
                if mode == "http" and (pub.get("api_base_url") or "").strip():
                    try:
                        res = await _push_http(client, pub, drama, payload, c)
                    except Exception as exc:  # noqa: BLE001
                        res = {"ok": False, "message": f"请求异常：{exc}"}
                    if res["ok"]:
                        published += 1
                        _record(did, c, "published", res.get("message") or "发布成功", rel_folder, res.get("remote_id") or "")
                    else:
                        failed += 1
                        _record(did, c, "failed", res.get("message") or "发布失败", rel_folder)
                        results.append({"drama_id": did, "country": c["code"], "status": "failed", "message": res.get("message")})
                else:
                    pending += 1
                    _record(did, c, "pending", "已生成发布包，待上传到目标平台", rel_folder)
            results.append({"drama_id": did, "title": drama["title"], "folder": rel_folder, "status": "exported" if mode != "http" else "pushed"})
    finally:
        await client.aclose()
    return {
        "mode": mode, "dramas": len(drama_ids), "countries": len(countries),
        "published": published, "pending": pending, "failed": failed,
        "summary": db.publish_summary(), "results": results[:50],
    }


def mark_manual_published(drama_id: int, country_code: str, status: str = "published") -> None:
    c = next((x for x in config.PUBLISH_COUNTRIES if x["code"] == country_code), None)
    if not c:
        raise ValueError("未知国家代码")
    if status == "pending":
        _record(drama_id, c, "pending", "人工改回待发布")
    elif status == "published":
        _record(drama_id, c, "published", "人工确认已发布")
    else:
        raise ValueError("status 只能是 published 或 pending")
