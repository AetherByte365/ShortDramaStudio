# -*- coding: utf-8 -*-
"""FastAPI 应用：管理接口 + 静态控制台页面。"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, config, crawler, db, downloader, fileops, link_parser, preview, publisher, scheduler, scrapers
from .http import close_shared_clients, get_shared_client, make_client, shared_client_key
from .utils import now_iso

log = logging.getLogger("drama.api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.ensure_dirs()
    db.init_db()
    interrupted_ids = db.mark_interrupted_tasks()
    # 会员/付费/锁定类分集不再叫「未解锁」，统一改记为 failed（无法下载）
    try:
        moved = db.migrate_locked_to_failed()
        if moved:
            log.info("启动迁移：%s 集原「未解锁」已改记为无法下载（失败）", moved)
    except Exception:  # noqa: BLE001
        log.exception("迁移未解锁分集状态失败")
    # 启动自检：把「标记完成但本地文件已丢失/为空」的分集复位为待下载，避免状态漂移误判已完成
    try:
        missing = db.reset_missing_done_episodes()
        if missing:
            log.warning("启动自检：%s 集标记为已完成但本地文件不存在，已重置为待下载（涉及 %s 部剧）",
                        len(missing), len({m["drama_id"] for m in missing}))
    except Exception:  # noqa: BLE001
        log.exception("启动自检文件状态失败")
    # 清洗孤儿下载任务（剧目已被删除）与一次性升级旧库下载并发默认值
    try:
        orphans = db.cleanup_orphan_tasks()
        if orphans:
            log.info("启动清理：移除 %s 条剧目已删除的孤儿下载任务记录", orphans)
    except Exception:  # noqa: BLE001
        log.exception("清理孤儿下载任务失败")
    try:
        tuning = db.migrate_download_tuning()
        if tuning.get("migrated"):
            log.info("启动升级下载并发默认值：%s", {k: v for k, v in tuning.items() if k != "migrated"})
    except Exception:  # noqa: BLE001
        log.exception("升级下载并发设置失败")
    # 启动对账：只有「全集 + 简介 + 封面」全部下载成功才算已完成，否则一律归为失败项目（写明未完成集数）
    try:
        rec = downloader.reconcile_finished_tasks()
        if rec["total"]:
            log.info("启动对账：%s 个历史任务按「全集+简介+封面」规则重新标记为失败项目/已完成", rec["total"])
    except Exception:  # noqa: BLE001
        log.exception("启动对账历史任务失败")
    downloader.cleanup_stale_tmp()
    try:
        downloader.manager.apply_settings(db.get_settings())
    except Exception:  # noqa: BLE001
        log.exception("应用下载并发设置失败")
    for pdef in scrapers.platform_defs():
        db.ensure_platform_state(pdef["name"], enabled=pdef["builtin"])
    scheduler.service.start()
    # 服务重启前排队/运行中的下载任务自动恢复，避免整队任务被标失败
    try:
        resumed = downloader.manager.resume_after_restart(interrupted_ids)
        if resumed or interrupted_ids:
            log.info("服务重启恢复：原中断任务 %s 个，已自动恢复 %s 个", len(interrupted_ids), resumed)
    except Exception:  # noqa: BLE001
        log.exception("恢复中断下载任务失败")
    log.info("%s v%s 已启动：http://127.0.0.1:8000", config.APP_NAME, __version__)
    try:
        yield
    finally:
        scheduler.service.shutdown()
        try:
            await close_shared_clients()
        except Exception:  # noqa: BLE001
            log.exception("关闭共享 HTTP 连接池失败")


app = FastAPI(title=config.APP_NAME, version=__version__, lifespan=lifespan)


# ----------------------------------------------------------------------------
# 基础信息
# ----------------------------------------------------------------------------
@app.get("/api/health")
async def health() -> dict:
    return {"ok": True, "name": config.APP_NAME, "version": __version__, "time": now_iso()}


@app.get("/api/stats")
async def stats() -> dict:
    total = db.list_dramas(page_size=1)["total"]
    by_platform: dict[str, int] = {}
    todo = {"pending": 0, "downloading": 0, "done": 0, "failed": 0, "locked": 0}
    with db.session() as conn:
        for r in conn.execute("SELECT platform, COUNT(*) AS c FROM dramas GROUP BY platform"):
            by_platform[r["platform"]] = r["c"]
        for r in conn.execute("SELECT download_status AS s, COUNT(*) AS c FROM episodes GROUP BY download_status"):
            if r["s"] in todo:
                todo[r["s"]] = r["c"]
        # 统一口径：原 locked（未解锁）计入「无法下载/失败」，界面不再单独显示未解锁
        todo["failed"] = todo["failed"] + todo["locked"]
        todo["locked"] = 0
        new_today = conn.execute(
            "SELECT COUNT(*) AS c FROM dramas WHERE first_seen_at >= ?", (now_iso()[:10],)
        ).fetchone()["c"]
    runs = db.list_crawl_runs(1)
    with db.session() as conn:
        active_tasks = conn.execute(
            "SELECT COUNT(*) AS c FROM download_tasks WHERE status IN ('queued','running')"
        ).fetchone()["c"]
    return {
        "total_dramas": total,
        "by_platform": by_platform,
        "new_today": new_today,
        "episodes": todo,
        "downloading": crawler.manager.running_run_id is not None,
        "active_tasks": int(active_tasks),
        "downloads_paused": bool(downloader.manager.paused),
        "last_crawl": runs[0] if runs else None,
        "next_run": scheduler.service.next_run(),
        "ffmpeg": bool(downloader.find_ffmpeg()),
    }


# ----------------------------------------------------------------------------
# 剧库
# ----------------------------------------------------------------------------
@app.get("/api/dramas")
async def api_list_dramas(
    platform: str | None = None,
    country: str | None = None,
    q: str | None = None,
    new_days: int | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 24,
    origin_platform: str | None = None,
) -> dict:
    result = db.list_dramas(
        platform=platform or None, country=country or None, q=(q or "").strip() or None,
        only_new_days=new_days, sort=sort, page=page, page_size=page_size,
        origin_platform=(origin_platform or "").strip() or None,
    )
    # 补上发布状态概览
    for item in result["items"]:
        recs = db.list_publish_records(item["id"])
        item["published_count"] = sum(1 for r in recs if r["status"] == "published")
    return result


@app.get("/api/dramas/{drama_id}")
async def api_get_drama(drama_id: int) -> dict:
    drama = db.get_drama_with_episodes(drama_id)
    if not drama:
        raise HTTPException(404, "剧目不存在")
    drama["publish_records"] = db.list_publish_records(drama_id)
    drama["resolved_download_dir"] = str(downloader.resolve_drama_folder(drama))
    drama["download_capability"] = scrapers.drama_download_capability(drama, drama.get("episodes") or [])
    return drama


@app.patch("/api/dramas/{drama_id}")
async def api_update_drama(drama_id: int, payload: dict = Body(...)) -> dict:
    if not db.get_drama(drama_id):
        raise HTTPException(404, "剧目不存在")
    allowed = {k: v for k, v in payload.items() if k in ("title", "country", "release_date", "tags", "synopsis", "download_dir")}
    if not allowed:
        raise HTTPException(400, "没有可更新的字段")
    if "download_dir" in allowed:
        try:
            allowed["download_dir"] = downloader.validate_download_dir(allowed["download_dir"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    db.update_drama(drama_id, allowed)
    fresh = db.get_drama(drama_id) or {}
    return {
        "ok": True,
        "download_dir": fresh.get("download_dir") or "",
        "resolved_download_dir": str(downloader.resolve_drama_folder(fresh)),
    }


@app.delete("/api/dramas/{drama_id}")
async def api_delete_drama(drama_id: int) -> dict:
    drama = db.get_drama(drama_id)
    if not drama:
        raise HTTPException(404, "剧目不存在")
    # 先取消该剧进行中的下载任务，避免删除后后台任务继续跑并写出孤儿文件
    active = db.get_active_task_for_drama(drama_id)
    if active:
        downloader.manager.cancel(active["id"])
        await downloader.manager.wait_tasks([int(active["id"])], timeout=2.0)
    db.delete_drama(drama_id)
    _remove_cover_cache(drama.get("cover_path") or "")
    return {"ok": True}


@app.get("/api/filters")
async def api_filters() -> dict:
    countries: dict[str, int] = {}
    origin_platforms: dict[str, int] = {}
    with db.session() as conn:
        for r in conn.execute("SELECT country, COUNT(*) AS c FROM dramas GROUP BY country"):
            if r["country"]:
                countries[r["country"]] = r["c"]
        for r in conn.execute(
            "SELECT json_extract(CASE WHEN json_valid(extra) THEN extra ELSE '{}' END, '$.origin_platform') AS op,"
            " COUNT(*) AS c FROM dramas GROUP BY op"
        ):
            if r["op"]:
                origin_platforms[str(r["op"])] = int(r["c"])
    return {
        "countries": countries,
        "platforms": scrapers.platform_defs(),
        "publish_countries": config.PUBLISH_COUNTRIES,
        "origin_platforms": origin_platforms,
    }


@app.get("/api/library/clear-preview")
async def api_library_clear_preview(
    platform: str | None = None,
    country: str | None = None,
    q: str | None = None,
    new_days: int | None = None,
    origin_platform: str | None = None,
) -> dict:
    """「清除剧目」预览：当前筛选结果 / 未下载任何分集的剧 / 全部剧目的数量。"""
    counts = db.count_clear_scopes(
        platform=platform or None, country=country or None, q=(q or "").strip() or None,
        only_new_days=new_days, origin_platform=(origin_platform or "").strip() or None,
    )
    return {"ok": True, **counts}


def _remove_cover_cache(cover_path: str) -> bool:
    """只允许删除 data/covers 目录内的封面缓存文件。"""
    cp = str(cover_path or "").strip()
    if not cp or cp.startswith(("http://", "https://")):
        return False
    try:
        root = config.COVERS_DIR.resolve()
        cand = (config.DATA_DIR / cp).resolve() if not Path(cp).is_absolute() else Path(cp).resolve()
        if cand.parent != root:
            cand = (root / Path(cp).name).resolve()
        if cand.parent == root and cand.is_file():
            # 用应用自带的系统级删除，避免宿主对 unlink 的批量保护劫持整批清除（见 fileops）
            return fileops.remove_file(cand)
    except OSError:
        return False
    return False


@app.post("/api/library/clear")
async def api_library_clear(payload: dict = Body(default={})) -> dict:
    """清除当前爬取的剧目：批量删除剧库记录（分集/发布记录/下载任务），可选删除封面缓存与本地剧文件夹。"""
    payload = payload or {}
    scope = str(payload.get("scope") or "filtered").strip()
    if scope not in ("filtered", "undownloaded", "all"):
        raise HTTPException(400, "scope 只能是 filtered / undownloaded / all")
    delete_files = bool(payload.get("delete_files"))
    delete_covers = bool(payload.get("delete_covers", True))
    try:
        new_days = int(payload["new_days"]) if payload.get("new_days") not in (None, "") else None
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "new_days 无效") from exc
    targets = db.list_clear_targets(
        scope=scope,
        platform=(payload.get("platform") or "").strip() or None,
        country=(payload.get("country") or "").strip() or None,
        q=(payload.get("q") or "").strip() or None,
        only_new_days=new_days,
        origin_platform=(payload.get("origin_platform") or "").strip() or None,
    )
    if not targets:
        return {"ok": True, "removed": 0, "episodes": 0, "tasks": 0, "publish_records": 0,
                "covers_deleted": 0, "folders_deleted": 0, "kept_shared": 0, "errors": []}
    ids = [int(t["id"]) for t in targets]
    id_set = set(ids)
    # 1) 取消相关进行中任务，给它们一点时间退出，避免删除目录时文件正被写入
    active = [t for t in db.list_active_tasks() if int(t.get("drama_id") or 0) in id_set]
    active_ids = [int(t["id"]) for t in active]
    for tid in active_ids:
        try:
            downloader.manager.cancel(tid)
        except Exception:  # noqa: BLE001
            pass
    if active_ids:
        await downloader.manager.wait_tasks(active_ids, timeout=3.0)

    errors: list[dict] = []
    covers_deleted = 0
    if delete_covers:
        for t in targets:
            try:
                if _remove_cover_cache(t.get("cover_path") or ""):
                    covers_deleted += 1
            except Exception as exc:  # noqa: BLE001 单个封面删不掉不应中断整批清除
                errors.append({"cover": str(t.get("cover_path") or ""), "error": str(exc)})

    folders_deleted = 0
    kept_shared = 0
    if delete_files:
        settings = db.get_settings()
        # 收集目标剧目可能落盘的文件夹；被非目标剧目占用的目录（共用）保留，避免误删别的剧
        target_folders: dict[str, Path] = {}
        target_dramas: list[dict] = []
        for did in ids:
            drama = db.get_drama(did)
            if not drama:
                continue
            target_dramas.append(drama)
            try:
                folder = downloader.resolve_drama_folder(drama, settings=settings)
                target_folders[downloader._norm_path_key(folder)] = folder
            except OSError:
                pass
            for ep in db.list_episodes(did):
                fp = str(ep.get("file_path") or "").strip()
                if not fp:
                    continue
                try:
                    parent = config.resolve_stored_file(fp).parent
                    target_folders[downloader._norm_path_key(parent)] = parent
                except OSError:
                    continue
        used_by_other: set[str] = set()
        marks = ",".join("?" for _ in ids)
        with db.session() as conn:
            for r in conn.execute(
                f"SELECT DISTINCT file_path FROM episodes WHERE drama_id NOT IN ({marks}) AND TRIM(file_path)<>''",
                ids,
            ):
                try:
                    used_by_other.add(downloader._norm_path_key(config.resolve_stored_file(r["file_path"]).parent))
                except OSError:
                    continue
            for r in conn.execute(
                f"SELECT DISTINCT download_dir FROM download_tasks WHERE drama_id NOT IN ({marks}) "
                "AND download_dir IS NOT NULL AND TRIM(download_dir)<>''",
                ids,
            ):
                try:
                    used_by_other.add(downloader._norm_path_key(r["download_dir"]))
                except OSError:
                    continue
        for key, folder in target_folders.items():
            if key in used_by_other:
                kept_shared += 1
                continue
            try:
                ok, deleted, msg = downloader._delete_drama_folder(folder)
            except Exception as exc:  # noqa: BLE001 单个目录异常不应中断整批清除
                ok, deleted, msg = False, False, str(exc)
            if not ok:
                errors.append({"folder": str(folder), "error": msg})
            elif deleted:
                folders_deleted += 1

    counts = db.delete_dramas(ids)
    log.info("清除剧目（scope=%s）：删除 %s 部、分集 %s 集、任务 %s 条、封面 %s 张、本地剧文件夹 %s 个",
             scope, counts["dramas"], counts["episodes"], counts["tasks"], covers_deleted, folders_deleted)
    return {
        "ok": True, "scope": scope, **counts, "removed": counts["dramas"],
        "covers_deleted": covers_deleted,
        "folders_deleted": folders_deleted,
        "kept_shared": kept_shared,
        "canceled_tasks": len(active_ids),
        "errors": errors[:20],
        "sample_titles": [str(t.get("title") or "") for t in targets[:5]],
    }


# ----------------------------------------------------------------------------
# 抓取
# ----------------------------------------------------------------------------
@app.post("/api/crawl")
async def api_crawl(payload: dict = Body(default={})) -> dict:
    platforms = payload.get("platforms") or None
    if platforms is not None:
        known = set(scrapers.all_adapters().keys())
        platforms = [p for p in platforms if p in known]
        if not platforms:
            raise HTTPException(400, "没有有效的平台")
    days = payload.get("days")
    limit = payload.get("limit")
    try:
        run_id = crawler.manager.start_crawl(
            platforms=platforms,
            days=int(days) if days is not None else None,
            limit=int(limit) if limit is not None else None,
            trigger=str(payload.get("trigger") or "manual"),
            refresh_existing=bool(payload.get("refresh_existing")),
        )
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "run_id": run_id}


@app.get("/api/crawl/runs")
async def api_crawl_runs(limit: int = 20) -> dict:
    return {"items": db.list_crawl_runs(min(100, limit)), "running_run_id": crawler.manager.running_run_id}


@app.get("/api/crawl/runs/{run_id}")
async def api_crawl_run(run_id: int) -> dict:
    run = db.get_crawl_run(run_id)
    if not run:
        raise HTTPException(404, "记录不存在")
    return run


# ----------------------------------------------------------------------------
# 平台配置
# ----------------------------------------------------------------------------
@app.get("/api/platforms")
async def api_platforms() -> dict:
    states = db.get_platform_states()
    out = []
    for pdef in scrapers.platform_defs():
        name = pdef["name"]
        st = states.get(name) or db.ensure_platform_state(name, enabled=pdef["builtin"])
        out.append({**pdef, **{
            "enabled": st["enabled"],
            "config": st["config"],
            "last_crawl_at": st["last_crawl_at"],
            "last_status": st["last_status"],
            "last_message": st["last_message"],
        }})
    return {"items": out}


@app.patch("/api/platforms/{name}")
async def api_update_platform(name: str, payload: dict = Body(...)) -> dict:
    if name not in scrapers.all_adapters():
        raise HTTPException(404, "未知平台")
    state = db.get_platform_state_safe(name)
    fields: dict[str, Any] = {}
    if "enabled" in payload:
        fields["enabled"] = bool(payload["enabled"])
    if isinstance(payload.get("config"), dict):
        cfg = dict(state.get("config") or {})
        for k, v in payload["config"].items():
            if v in (None, ""):
                cfg.pop(k, None)
            else:
                cfg[k] = v
        fields["config"] = cfg
    db.update_platform_state(name, fields)
    return {"ok": True, "platform": db.get_platform_state_safe(name)}


@app.delete("/api/platforms/{name}/config")
async def api_reset_platform_config(name: str) -> dict:
    if name not in scrapers.all_adapters():
        raise HTTPException(404, "未知平台")
    db.update_platform_state(name, {"config": {}})
    return {"ok": True}


# ----------------------------------------------------------------------------
# 设置 & 定时
# ----------------------------------------------------------------------------
ALLOWED_SETTINGS = {
    "daily_time", "timezone", "crawl_days", "per_platform_limit", "auto_publish", "auto_download",
    "crawl_concurrency", "crawl_item_concurrency", "crawl_cover_concurrency",
    "download_concurrency", "episode_concurrency", "segment_concurrency", "quality", "download_dir",
    "ffmpeg_path", "http_proxy", "publisher",
}


@app.get("/api/settings")
async def api_get_settings() -> dict:
    settings = db.get_settings()
    settings["_scheduler"] = scheduler.service.status()
    settings["_ffmpeg_found"] = downloader.find_ffmpeg(settings)
    return settings


@app.put("/api/settings")
async def api_save_settings(payload: dict = Body(...)) -> dict:
    patch = {k: v for k, v in payload.items() if k in ALLOWED_SETTINGS}
    if not patch:
        raise HTTPException(400, "没有可保存的设置")
    if "daily_time" in patch:
        try:
            scheduler.parse_hhmm(patch["daily_time"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if "timezone" in patch and patch["timezone"]:
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(str(patch["timezone"]))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"时区无效：{exc}") from exc
    bounds = {
        "crawl_days": (0, 3650), "per_platform_limit": (1, 500),
        "crawl_concurrency": (1, 12), "crawl_item_concurrency": (1, 16), "crawl_cover_concurrency": (1, 16),
        "download_concurrency": (1, 16), "episode_concurrency": (1, 12), "segment_concurrency": (1, 64),
    }
    for key, (lo, hi) in bounds.items():
        if key in patch:
            try:
                val = int(patch[key])
            except (TypeError, ValueError) as exc:
                raise HTTPException(400, f"{key} 需要是数字") from exc
            if val < lo or val > hi:
                raise HTTPException(400, f"{key} 需要在 {lo}–{hi} 之间")
            patch[key] = val
    if "quality" in patch and patch["quality"] not in ("best", "1080", "720", "480", "360"):
        raise HTTPException(400, "quality 只能是 best / 1080 / 720 / 480 / 360")
    if "download_dir" in patch:
        try:
            patch["download_dir"] = downloader.validate_download_dir(patch["download_dir"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    saved = db.save_settings(patch)
    if "daily_time" in patch or "timezone" in patch:
        scheduler.service.reschedule(saved.get("daily_time"), saved.get("timezone"))
    # 下载并发类设置立即生效（正在排队的任务/正在运行的任务立刻按新数量调度）
    try:
        downloader.manager.apply_settings(saved)
    except Exception:  # noqa: BLE001
        log.exception("应用下载并发设置失败")
    settings = dict(saved)
    settings["_scheduler"] = scheduler.service.status()
    settings["_ffmpeg_found"] = downloader.find_ffmpeg(settings)
    return settings


# ----------------------------------------------------------------------------
# 单链接解析 / 直接下载（含 ONShort 等）
# ----------------------------------------------------------------------------
@app.post("/api/link/parse")
async def api_link_parse(payload: dict = Body(...)) -> dict:
    payload = payload or {}
    link = str(payload.get("url") or payload.get("link") or "").strip()
    if not link:
        raise HTTPException(400, "请填写剧集链接")
    download_dir = payload.get("download_dir") if "download_dir" in payload else None
    try:
        result = await link_parser.parse_link(link, download_dir=download_dir, save=True)
    except link_parser.LinkParseError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        log.exception("链接解析失败 %s", link)
        raise HTTPException(502, f"链接解析失败：{exc}") from exc
    return {"ok": True, **result}


@app.post("/api/link/download")
async def api_link_download(payload: dict = Body(default={})) -> dict:
    payload = payload or {}
    link = str(payload.get("url") or payload.get("link") or "").strip()
    if not link:
        raise HTTPException(400, "请填写剧集链接")
    download_dir = payload.get("download_dir") if "download_dir" in payload else None
    include_all = bool(payload.get("include_all"))
    try:
        result = await link_parser.enqueue_link_download(
            link, download_dir=download_dir, include_all=include_all,
        )
    except link_parser.LinkParseError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        log.exception("链接解析下载失败 %s", link)
        raise HTTPException(502, f"链接解析下载失败：{exc}") from exc
    return {"ok": True, **result}


# ----------------------------------------------------------------------------
# 下载
# ----------------------------------------------------------------------------
@app.post("/api/maintenance/verify-files")
async def api_verify_files(payload: dict = Body(default={})) -> dict:
    """清理状态漂移：把标记完成但本地文件缺失/为空的分集重置为待下载。"""
    payload = payload or {}
    drama_id = payload.get("drama_id")
    try:
        missing = db.reset_missing_done_episodes(int(drama_id) if drama_id else None)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "drama_id 无效") from exc
    drama_ids = sorted({m["drama_id"] for m in missing})
    return {"ok": True, "reset": len(missing), "dramas": drama_ids, "items": missing[:200]}


@app.post("/api/dramas/backfill-release-dates")
async def api_backfill_release_dates(payload: dict = Body(default={})) -> dict:
    payload = payload or {}
    platform = payload.get("platform") or None
    try:
        return await crawler.backfill_missing_release_dates(platform=platform)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"补全上线日期失败：{exc}") from exc


@app.post("/api/dramas/{drama_id}/download")
async def api_download_drama(drama_id: int, payload: dict = Body(default={})) -> dict:
    payload = payload or {}
    ep_ids = payload.get("ep_ids")
    include_all = bool(payload.get("include_all"))
    download_dir = payload.get("download_dir") if "download_dir" in payload else None
    refresh_raw = payload.get("refresh_episodes")
    refresh_episodes = bool(refresh_raw) if refresh_raw is not None else None
    retry_locked = bool(payload.get("retry_locked")) or include_all
    try:
        task_id = await downloader.manager.enqueue_drama(
            drama_id, ep_ids=[int(x) for x in ep_ids] if ep_ids else None, include_all=include_all,
            download_dir=download_dir, refresh_episodes=refresh_episodes, retry_locked=retry_locked,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    task = db.get_task(task_id) or {}
    return {"ok": True, "task_id": task_id, "download_dir": task.get("download_dir") or ""}


@app.post("/api/episodes/{ep_id}/download")
async def api_download_episode(ep_id: int) -> dict:
    ep = db.get_episode(ep_id)
    if not ep:
        raise HTTPException(404, "分集不存在")
    try:
        task_id = await downloader.manager.enqueue_drama(ep["drama_id"], ep_ids=[ep_id])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "task_id": task_id}


@app.get("/api/downloads")
async def api_downloads(limit: int = 50) -> dict:
    items = db.list_tasks(min(200, limit))
    # 失败项目补充「哪一集无法下载 / 封面简介是否缺失」明细（兼容旧任务未写入 failed_eps 的历史数据）
    for t in items:
        if t.get("status") in ("failed", "partial") and not t.get("failed_eps"):
            eps = downloader.task_incomplete_details(t)
            if eps:
                t["failed_eps"] = eps
                t["message"] = downloader.format_failure_message(
                    eps, int(t.get("done") or 0), int(t.get("total") or 0))
    return {
        "items": items,
        "paused": bool(downloader.manager.paused),
        "failed_count": db.count_failed_tasks(),
    }


@app.post("/api/downloads/retry-failed")
async def api_downloads_retry_failed() -> dict:
    """重试失败项目：重新下载失败分集；仍无法下载会再次标记为失败项目并写明集数。"""
    return {"ok": True, **downloader.manager.retry_failed()}


@app.post("/api/downloads/clear-failed")
async def api_downloads_clear_failed() -> dict:
    """清除失败项目：从下载任务列表移除，并删除本地剧名文件夹（含已下载分集、简介、封面）。"""
    return {"ok": True, **downloader.manager.clear_failed()}


@app.post("/api/downloads/pause")
async def api_downloads_pause() -> dict:
    """暂停全部下载：正在下载的任务停在当前分集并保留进度。"""
    return {"ok": True, **downloader.manager.pause_all()}


@app.post("/api/downloads/resume")
async def api_downloads_resume() -> dict:
    """重启/恢复全部下载任务（暂停后再次点击按钮触发）。"""
    return {"ok": True, **downloader.manager.resume_all()}


@app.post("/api/downloads/cancel-duplicates")
async def api_downloads_cancel_duplicates() -> dict:
    """取消并清理重复的下载任务记录；被移除的重复任务若独占本地剧名文件夹会一并删除（与保留任务共用的目录保留）。"""
    return {"ok": True, **downloader.manager.cancel_duplicates()}


@app.get("/api/downloads/{task_id}")
async def api_download_task(task_id: int) -> dict:
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return task


@app.post("/api/downloads/{task_id}/cancel")
async def api_cancel_task(task_id: int) -> dict:
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    ok = downloader.manager.cancel(task_id)
    if not ok and task["status"] in ("queued", "running"):
        db.update_task(task_id, {"status": "canceled", "message": "已取消", "finished_at": now_iso()})
    return {"ok": True}


# ----------------------------------------------------------------------------
# 预览：本地 Range 流 + 远端 HLS 代理
# ----------------------------------------------------------------------------
# 解析结果与播放列表短缓存：播放地址一般带签名 token（数分钟有效），
# 重复点击分集 / 刷新页面时复用几秒，减少上游请求与被限流风险。
_PLAY_CACHE: dict[tuple, tuple[float, dict]] = {}
_PLAYLIST_CACHE: dict[tuple, tuple[float, str]] = {}
_PLAY_TTL = 30.0
_PLAYLIST_TTL = 20.0
_PROXY_SEMS: dict[int, asyncio.Semaphore] = {}
_PROXY_CONCURRENCY = 48


def _cache_get(cache: dict, key, ttl: float):
    item = cache.get(key)
    if item is None:
        return None
    if time.monotonic() - item[0] > ttl:
        cache.pop(key, None)
        return None
    return item[1]


def _cache_put(cache: dict, key, value, max_size: int = 256) -> None:
    if len(cache) >= max_size:
        cache.clear()
    cache[key] = (time.monotonic(), value)


def _proxy_sem() -> asyncio.Semaphore:
    """每个事件循环一个代理并发信号量，限制同时打开的上游流数量。"""
    loop_id = id(asyncio.get_running_loop())
    sem = _PROXY_SEMS.get(loop_id)
    if sem is None:
        sem = asyncio.Semaphore(_PROXY_CONCURRENCY)
        _PROXY_SEMS[loop_id] = sem
    return sem


@app.api_route("/api/episodes/{ep_id}/stream", methods=["GET", "HEAD"])
async def api_stream_episode(ep_id: int, request: Request):
    ep = db.get_episode(ep_id)
    if not ep:
        raise HTTPException(404, "分集不存在")
    if ep["download_status"] != "done" or not ep.get("file_path"):
        raise HTTPException(404, "该集尚未下载到本地")
    raw_path = Path(str(ep["file_path"]))
    path = config.resolve_stored_file(ep["file_path"]).resolve()
    data_root = config.DATA_DIR.resolve()
    if raw_path.is_absolute():
        # 自定义下载目录下的绝对路径：仅允许常见视频文件且必须真实存在
        if path.suffix.lower() not in (".mp4", ".ts", ".m4v", ".mkv", ".mov", ".webm") or not path.is_file():
            raise HTTPException(404, "本地视频文件不存在或路径无效")
    elif data_root not in path.parents:
        raise HTTPException(400, "非法路径")
    return preview.stream_local_file(path, request.headers.get("range"), method=request.method)


async def _resolve_episode_play(drama: dict, episode: dict) -> dict:
    """解析播放地址：本地已下载直接返回标记；否则调用适配器。"""
    settings = db.get_settings()
    state = db.get_platform_states().get(drama["platform"], {})
    cfg = state.get("config") or {}
    options = dict(cfg.get("options") or {}) if isinstance(cfg.get("options"), dict) else {}
    for k in ("base_url", "entry_urls", "language_id", "cookies", "headers"):
        if k in cfg:
            options[k] = cfg[k]
    headers = downloader.DownloadManager._state_headers(cfg)
    client = make_client(settings, headers=headers)
    try:
        adapter = scrapers.get_adapter(drama["platform"], client, options)
        return await adapter.resolve_play_url(drama, episode)
    finally:
        await client.aclose()


async def _resolve_episode_play_cached(drama: dict, episode: dict) -> dict:
    key = (int(episode["id"]), str(episode.get("play_url") or ""), drama["platform"])
    cached = _cache_get(_PLAY_CACHE, key, _PLAY_TTL)
    if cached is not None:
        return cached
    resolved = await _resolve_episode_play(drama, episode)
    if isinstance(resolved, dict) and resolved.get("url") and not resolved.get("locked"):
        _cache_put(_PLAY_CACHE, key, resolved)
    return resolved


def _platform_preview_headers(cfg: dict, platform: str) -> dict:
    """远端播放所需的平台请求头（Cookie / 自定义头 / 兜底 Referer）。"""
    headers = downloader.DownloadManager._state_headers(cfg)
    if not headers.get("Referer"):
        base = cfg.get("base_url") or ""
        if not base and platform:
            adapter_cls = scrapers.all_adapters().get(platform)
            base = str(getattr(adapter_cls, "base_url", "") or "") if adapter_cls else ""
        if base:
            headers["Referer"] = str(base).rstrip("/") + "/"
    return headers


def _is_private_host(host: str) -> bool:
    """拒绝把代理当跳板访问本机/内网地址（SSRF 防护，只看字面主机名与 IP）。"""
    h = (host or "").strip().lower().strip("[]").rstrip(".")
    if not h:
        return True
    if h == "localhost" or h.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified)


@app.get("/api/episodes/{ep_id}/preview.m3u8")
async def api_preview_m3u8(ep_id: int, request: Request):
    ep = db.get_episode(ep_id)
    if not ep:
        raise HTTPException(404, "分集不存在")
    drama = db.get_drama(ep["drama_id"])
    if not drama:
        raise HTTPException(404, "剧目不存在")
    # 本地已有文件时直接返回本地流地址（文件已被移动/删除则回退到远端预览）
    if ep["download_status"] == "done" and ep.get("file_path") and config.resolve_stored_file(ep["file_path"]).is_file():
        return JSONResponse({"local": True, "stream_url": f"/api/episodes/{ep_id}/stream"})

    settings = db.get_settings()
    quality = str(settings.get("quality") or "best")
    base_prefix = str(request.base_url).rstrip("/")
    cache_key = (ep_id, quality, base_prefix)
    cached_text = _cache_get(_PLAYLIST_CACHE, cache_key, _PLAYLIST_TTL)
    if cached_text is not None:
        return PlainTextResponse(cached_text, media_type="application/vnd.apple.mpegurl",
                                 headers={"Cache-Control": "no-cache"})

    resolved = await _resolve_episode_play_cached(drama, ep)
    if resolved.get("locked"):
        raise HTTPException(409, resolved.get("reason") or "该集无法预览（需要解锁）")
    url = str(resolved.get("url") or "").strip()
    if not url:
        raise HTTPException(502, resolved.get("error") or "未获取到播放地址")
    if url.startswith("//"):
        url = "https:" + url

    state = db.get_platform_states().get(drama["platform"], {})
    cfg = state.get("config") or {}
    headers = {**_platform_preview_headers(cfg, drama["platform"]), **(resolved.get("headers") or {})}
    timeout = 30.0
    client = await get_shared_client(
        shared_client_key(headers, settings, timeout=timeout, namespace="preview"),
        headers=headers, settings=settings, timeout=timeout, max_connections=16,
    )
    is_hls = resolved.get("hls")
    if is_hls is None:
        is_hls = ".m3u8" in url.lower()
    if not is_hls and "." not in urlsplit(url).path.rsplit("/", 1)[-1]:
        is_hls = await downloader._looks_like_hls(client, url, headers)
    if not is_hls:
        # 直链 mp4：交给 /api/proxy 透传播放（浏览器原生支持）
        return JSONResponse({
            "local": False, "direct": True,
            "stream_url": preview.proxy_url(url, drama["platform"], base_prefix),
        })
    resp = await client.get(url, timeout=timeout)
    if resp.status_code != 200:
        raise HTTPException(502, f"上游播放列表返回 HTTP {resp.status_code}")
    text = resp.text
    playlist_url = str(resp.url)
    if "#EXT-X-STREAM-INF" in text:
        # 主清单：选中清晰度后再取媒体清单
        media_url = downloader._choose_variant(text, url, quality)
        if media_url and media_url != url:
            resp2 = await client.get(media_url, timeout=timeout)
            if resp2.status_code == 200:
                text, playlist_url = resp2.text, str(resp2.url)
    rewritten = preview.rewrite_m3u8(text, playlist_url, drama["platform"], base_prefix=base_prefix)
    _cache_put(_PLAYLIST_CACHE, cache_key, rewritten)
    return PlainTextResponse(rewritten, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-cache"})


@app.api_route("/api/proxy", methods=["GET", "HEAD"])
async def api_proxy(request: Request, url: str = Query(...), p: str = Query("")):
    """HLS 预览代理：只透传 http/https，按平台附加 Referer/Cookie。

    - 复用共享长连接客户端，避免每个分片重新 TLS 握手；
    - 若目标本身是 m3u8（主清单 / 嵌套清单），直接拉取并改写所有子地址后再返回；
    - 分片响应透传 Range / Content-Range，并允许浏览器短期缓存。
    """
    target = str(url or "").strip()
    parts = urlsplit(target)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise HTTPException(400, "只支持代理 http/https 地址")
    if _is_private_host(parts.hostname or ""):
        raise HTTPException(400, "不允许代理本机或内网地址")
    settings = db.get_settings()
    state = db.get_platform_states().get(p, {}) if p else {}
    cfg = state.get("config") or {}
    base_headers = _platform_preview_headers(cfg, p)
    timeout = 60.0
    client = await get_shared_client(
        shared_client_key(base_headers, settings, timeout=timeout, namespace="proxy"),
        headers=base_headers, settings=settings, timeout=timeout, max_connections=32,
    )
    req_headers: dict[str, str] = {}
    if request.headers.get("range"):
        req_headers["Range"] = request.headers["range"]
    if request.headers.get("if-range"):
        req_headers["If-Range"] = request.headers["if-range"]

    sem = _proxy_sem()
    await sem.acquire()
    try:
        upstream_req = client.build_request(request.method, target, headers=req_headers)
        resp = await client.send(upstream_req, stream=True)
    except Exception as exc:  # noqa: BLE001
        sem.release()
        raise HTTPException(502, f"代理请求失败：{exc}") from exc

    state_flags = {"released": False, "closed": False}

    async def release_resources() -> None:
        if not state_flags["closed"]:
            state_flags["closed"] = True
            try:
                await resp.aclose()
            except Exception:  # noqa: BLE001
                pass
        if not state_flags["released"]:
            state_flags["released"] = True
            sem.release()

    handed_over = False
    try:
        ctype = resp.headers.get("content-type", "") or ""
        final_url = str(resp.url)
        # 播放列表（含嵌套主清单）：拉取全文改写为代理地址后再返回，避免相对路径失效
        if request.method != "HEAD" and resp.status_code < 400 and preview.is_playlist(final_url, ctype):
            raw = await resp.aread()
            text = raw.decode("utf-8", "ignore")
            base_prefix = str(request.base_url).rstrip("/")
            rewritten = preview.rewrite_m3u8(text, final_url, p, base_prefix=base_prefix)
            return PlainTextResponse(rewritten, media_type="application/vnd.apple.mpegurl",
                                     headers={"Cache-Control": "no-cache"})

        passthrough: dict[str, str] = {}
        for h in ("content-length", "content-range", "accept-ranges", "content-encoding",
                  "last-modified", "etag"):
            if resp.headers.get(h):
                passthrough[h] = resp.headers[h]
        passthrough["Cache-Control"] = (
            "public, max-age=3600" if resp.status_code in (200, 206) else "no-store"
        )
        media = ctype.strip() or preview.guess_media_type(final_url)
        if request.method == "HEAD":
            return Response(status_code=resp.status_code, media_type=media, headers=passthrough)

        status_code = resp.status_code
        body_iterator = resp

        async def streamer():
            try:
                # 必须用 aiter_raw 原样透传上游字节：aiter_bytes 会自动解压 gzip/br 响应，
                # 解压后的长度与透传的 content-length（压缩后长度）不一致，
                # uvicorn 会抛出 RuntimeError: Response content longer than Content-Length。
                async for chunk in body_iterator.aiter_raw(128 * 1024):
                    yield chunk
            finally:
                await release_resources()

        response = StreamingResponse(streamer(), status_code=status_code, media_type=media, headers=passthrough)
        handed_over = True
        return response
    finally:
        if not handed_over:
            await release_resources()


# ----------------------------------------------------------------------------
# 发布
# ----------------------------------------------------------------------------
@app.get("/api/publish/summary")
async def api_publish_summary() -> dict:
    settings = db.get_settings()
    return {**db.publish_summary(), "publisher": settings.get("publisher"), "exports_dir": str(config.EXPORTS_DIR / config.PUBLISH_TARGET)}


@app.get("/api/publish/records")
async def api_publish_records(drama_id: int | None = None) -> dict:
    return {"items": db.list_publish_records(drama_id)}


@app.post("/api/publish")
async def api_publish(payload: dict = Body(default={})) -> dict:
    drama_ids = payload.get("drama_ids")
    if drama_ids:
        drama_ids = [int(x) for x in drama_ids]
    countries = payload.get("countries") or None
    transport = payload.get("transport") or None
    result = await publisher.publish_dramas(drama_ids=drama_ids, country_codes=countries, transport=transport)
    return {"ok": True, **result}


@app.post("/api/publish/mark")
async def api_publish_mark(payload: dict = Body(...)) -> dict:
    code = payload.get("country") or payload.get("country_code")
    try:
        if not code:
            raise ValueError("缺少 country")
        publisher.mark_manual_published(
            int(payload["drama_id"]), str(code).upper(), str(payload.get("status") or "published"),
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


# ----------------------------------------------------------------------------
# 静态页面与封面
# ----------------------------------------------------------------------------
class _NoCacheStaticFiles(StaticFiles):
    """对 HTML/JS/CSS 禁用强缓存，避免浏览器一直用旧脚本导致新按钮不显示。"""

    async def get_response(self, path: str, scope: dict) -> Any:  # type: ignore[override]
        resp = await super().get_response(path, scope)
        if str(path).endswith((".html", ".js", ".css")):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp


app.mount("/static", _NoCacheStaticFiles(directory=str(config.WEB_DIR)), name="static")
(config.COVERS_DIR).mkdir(parents=True, exist_ok=True)
app.mount("/media/covers", StaticFiles(directory=str(config.COVERS_DIR)), name="covers")


@app.get("/")
async def index():
    return FileResponse(str(config.WEB_DIR / "index.html"), headers={"Cache-Control": "no-cache, must-revalidate"})
