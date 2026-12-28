# -*- coding: utf-8 -*-
"""抓取编排：发现新剧 → 补全详情 → 下载封面 → 入库 → （可选）发布 / 下载。"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from . import config, db, scrapers
from .http import make_client
from .utils import clean_drama_title, image_kind, IMAGE_EXT, now_iso, parse_date, safe_filename, title_key
from .scrapers.base import RawDrama

log = logging.getLogger("drama.crawler")

# 单次抓取的默认并发上限（可在 settings 中覆盖，见 config.DEFAULT_SETTINGS）
PLATFORM_TIMEOUT = 300.0   # 单平台 fetch_new 最长耗时（秒）
ITEM_TIMEOUT = 75.0        # 单部候选剧（详情补全 + 入库）最长耗时（秒）


class CrawlManager:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.running_run_id: int | None = None
        self._inflight_titles: set[str] = set()

    @staticmethod
    def _cfg_int(settings: dict, key: str, default: int, lo: int, hi: int) -> int:
        try:
            raw = settings.get(key)
            val = int(default if raw is None else raw)
        except (TypeError, ValueError):
            val = default
        return max(lo, min(hi, val))

    # ------------------------------------------------------------------ 平台状态
    @staticmethod
    def _platforms_with_state() -> dict[str, dict]:
        states = db.get_platform_states()
        out: dict[str, dict] = {}
        for pdef in scrapers.platform_defs():
            name = pdef["name"]
            if name in states:
                out[name] = states[name]
            else:
                out[name] = db.ensure_platform_state(name, enabled=pdef["builtin"])
        return out

    @staticmethod
    def _client_headers(state: dict) -> dict:
        cfg = state.get("config") or {}
        headers: dict[str, str] = {}
        if cfg.get("cookies"):
            headers["Cookie"] = str(cfg["cookies"])
        if isinstance(cfg.get("headers"), dict):
            headers.update({str(k): str(v) for k, v in cfg["headers"].items() if v})
        return headers

    # ------------------------------------------------------------------ 启动抓取
    def start_crawl(
        self,
        platforms: list[str] | None = None,
        days: int | None = None,
        trigger: str = "manual",
        limit: int | None = None,
        refresh_existing: bool = False,
    ) -> int:
        # running_run_id 与锁同时判断：create_task 尚未真正进入 _execute（还没拿到锁）时也不能重复启动
        if self.running_run_id is not None or self._lock.locked():
            raise RuntimeError("已有抓取任务正在进行，请稍候")
        run_id = db.create_crawl_run(trigger, platforms or [])
        self.running_run_id = run_id
        asyncio.create_task(self._execute(run_id, platforms, days, limit, refresh_existing))
        return run_id

    async def crawl_and_wait(self, platforms: list[str] | None = None, days: int | None = None,
                             trigger: str = "cli", limit: int | None = None) -> dict:
        if self.running_run_id is not None or self._lock.locked():
            raise RuntimeError("已有抓取任务正在进行，请稍候")
        run_id = db.create_crawl_run(trigger, platforms or [])
        self.running_run_id = run_id
        await self._execute(run_id, platforms, days, limit, False)
        return db.get_crawl_run(run_id) or {}

    # ------------------------------------------------------------------ 重试/补全工具
    @staticmethod
    def _has_gaps(ep_nos: set[int]) -> bool:
        if not ep_nos:
            return False
        top = max(ep_nos)
        return len(ep_nos) < top

    @staticmethod
    async def _load_detail_with_retry(adapter, raw: RawDrama, attempts: int = 3) -> RawDrama:
        """详情页解析带指数退避重试：网络抖动/限流不再直接当成“抓不到”。"""
        last: Exception | None = None
        for i in range(max(1, attempts)):
            try:
                return await adapter.load_detail(raw)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if i < attempts - 1:
                    await asyncio.sleep(0.8 * (2 ** i))
        assert last is not None
        raise last

    @staticmethod
    async def _fetch_new_with_retry(adapter, days: int, limit: int, attempts: int = 2) -> list[RawDrama]:
        last: Exception | None = None
        for i in range(max(1, attempts)):
            try:
                return await adapter.fetch_new(days, limit)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if i < attempts - 1:
                    await asyncio.sleep(1.2 * (2 ** i))
        assert last is not None
        raise last

    @staticmethod
    def _merge_raw_dramas(primary: RawDrama, other: RawDrama) -> RawDrama:
        """把第二次抓取到的分集合并进第一次结果（按集号去重，补全缺失集与地址）。"""
        merged: dict[int, Any] = {e.ep_no: e for e in primary.episodes}
        for ep in other.episodes:
            prev = merged.get(ep.ep_no)
            if prev is None:
                merged[ep.ep_no] = ep
                continue
            prev.title = prev.title or ep.title
            prev.page_url = prev.page_url or ep.page_url
            prev.play_url = prev.play_url or ep.play_url
            prev.is_free = bool(prev.is_free and ep.is_free)
            prev.duration = prev.duration or ep.duration
            if not prev.extra:
                prev.extra = ep.extra
        primary.episodes = [merged[k] for k in sorted(merged)]
        primary.total_episodes = max(int(primary.total_episodes or 0), int(other.total_episodes or 0),
                                     max(merged, default=0))
        primary.cover_url = primary.cover_url or other.cover_url
        primary.synopsis = primary.synopsis or other.synopsis
        primary.tags = primary.tags or other.tags
        primary.release_date = primary.release_date or other.release_date
        primary.episodes_loaded = bool(primary.episodes)
        return primary

    @staticmethod
    def _dedupe_raws(raws: list[RawDrama]) -> list[RawDrama]:
        """同一平台单次抓取结果按 platform_id 去重，保留首次出现顺序并补齐空字段。"""
        out: dict[str, RawDrama] = {}
        for raw in raws or []:
            pid = str(raw.platform_id or "").strip()
            if not pid:
                continue
            prev = out.get(pid)
            if prev is None:
                out[pid] = raw
                continue
            prev.title = prev.title or raw.title
            prev.source_url = prev.source_url or raw.source_url
            prev.cover_url = prev.cover_url or raw.cover_url
            prev.release_date = prev.release_date or raw.release_date
            prev.synopsis = prev.synopsis or raw.synopsis
            if raw.episodes:
                if prev.episodes:
                    CrawlManager._merge_raw_dramas(prev, raw)
                else:
                    prev.episodes = raw.episodes
                    prev.episodes_loaded = raw.episodes_loaded
            prev.extra = {**(raw.extra or {}), **(prev.extra or {})}
            prev.total_episodes = max(int(prev.total_episodes or 0), int(raw.total_episodes or 0))
        return list(out.values())

    async def _execute(self, run_id: int, platforms: list[str] | None, days: int | None,
                       limit: int | None, refresh_existing: bool) -> None:
        async with self._lock:
            details: dict[str, dict] = {}
            new_ids: list[int] = []
            processed = 0
            progress_lock = asyncio.Lock()
            self._inflight_titles = set()
            try:
                settings = db.get_settings()
                days = int(days if days is not None else settings.get("crawl_days", 7))
                limit = int(limit if limit is not None else settings.get("per_platform_limit", 30))
                platform_conc = self._cfg_int(settings, "crawl_concurrency", 3, 1, 12)
                item_conc = self._cfg_int(settings, "crawl_item_concurrency", 4, 1, 16)
                cover_conc = self._cfg_int(settings, "crawl_cover_concurrency", 6, 1, 16)
                states = self._platforms_with_state()
                if platforms:
                    selected = [p for p in platforms if p in states]
                else:
                    selected = [p for p, st in states.items() if st.get("enabled")]
                db.update_crawl_run(run_id, {"platforms": selected})
                if not selected:
                    db.update_crawl_run(run_id, {"status": "failed", "message": "没有启用的平台", "finished_at": now_iso()})
                    return

                platform_sem = asyncio.Semaphore(platform_conc)
                item_sem = asyncio.Semaphore(item_conc)
                cover_sem = asyncio.Semaphore(cover_conc)

                async def flush_progress() -> None:
                    """实时写回进度：前端轮询 /api/crawl/runs/{id} 可看到已处理部数。"""
                    async with progress_lock:
                        db.update_crawl_run(run_id, {"details": details, "processed": processed})

                async def crawl_platform(name: str) -> None:
                    nonlocal processed
                    state = states[name]
                    detail = {"status": "ok", "found": 0, "new": 0, "processed": 0, "skipped": 0,
                              "errors": [], "message": ""}
                    details[name] = detail
                    await flush_progress()
                    async with platform_sem:
                        started = time.time()
                        client = make_client(settings, headers=self._client_headers(state))
                        try:
                            adapter = scrapers.get_adapter(name, client, state.get("config") or {})
                            raws = await asyncio.wait_for(
                                self._fetch_new_with_retry(adapter, days, limit, attempts=2),
                                timeout=PLATFORM_TIMEOUT,
                            )
                            raws = self._dedupe_raws(list(raws or []))
                            detail["found"] = len(raws)
                            await flush_progress()

                            async def handle_one(raw: RawDrama) -> None:
                                nonlocal processed
                                async with item_sem:
                                    try:
                                        created = await asyncio.wait_for(
                                            self._handle_raw(adapter, client, name, raw, detail,
                                                             refresh_existing, days, cover_sem),
                                            timeout=ITEM_TIMEOUT,
                                        )
                                        if created:
                                            new_ids.append(created)
                                    except asyncio.TimeoutError:
                                        log.warning("处理剧集超时 %s/%s", name, raw.platform_id)
                                        if len(detail["errors"]) < 12:
                                            detail["errors"].append(
                                                f"{raw.title or raw.platform_id}: 处理超时（>{int(ITEM_TIMEOUT)}s）"
                                            )
                                    except Exception as exc:  # noqa: BLE001
                                        log.exception("处理剧集失败 %s/%s", name, raw.platform_id)
                                        if len(detail["errors"]) < 12:
                                            detail["errors"].append(f"{raw.title or raw.platform_id}: {exc}")
                                    finally:
                                        processed += 1
                                        detail["processed"] += 1
                                        await flush_progress()

                            if raws:
                                await asyncio.gather(*(handle_one(raw) for raw in raws))
                            msg = f"发现 {detail['found']} 部，新增 {detail['new']} 部"
                            if detail.get("skipped"):
                                msg += f"，跳过 {detail['skipped']} 部（非全集/重复剧名）"
                            detail["message"] = msg
                            db.update_platform_state(name, {
                                "last_crawl_at": now_iso(), "last_status": "ok", "last_message": detail["message"],
                            })
                        except asyncio.TimeoutError:
                            detail["status"] = "error"
                            detail["message"] = f"抓取超时（>{int(PLATFORM_TIMEOUT)}s）"
                            db.update_platform_state(name, {
                                "last_crawl_at": now_iso(), "last_status": "error",
                                "last_message": detail["message"],
                            })
                        except Exception as exc:  # noqa: BLE001
                            log.warning("平台 %s 抓取失败：%s", name, exc)
                            detail["status"] = "error"
                            detail["message"] = f"抓取失败：{exc}"
                            db.update_platform_state(name, {
                                "last_crawl_at": now_iso(), "last_status": "error",
                                "last_message": detail["message"][:500],
                            })
                        finally:
                            await client.aclose()
                            detail["seconds"] = round(time.time() - started, 1)
                            await flush_progress()

                await asyncio.gather(*(crawl_platform(name) for name in selected))

                failed = [n for n, d in details.items() if d["status"] == "error"]
                if selected and len(failed) == len(selected):
                    status, message = "failed", "所有平台均抓取失败，请查看各平台日志"
                else:
                    status = "done"
                    message = f"共处理 {processed} 部，新增 {len(new_ids)} 部"
                    if failed:
                        message += f"；失败平台：{', '.join(failed)}"
                db.update_crawl_run(run_id, {
                    "status": status, "message": message, "finished_at": now_iso(),
                    "found_new": len(new_ids), "processed": processed, "details": details,
                })

                # 抓取后的自动动作
                if new_ids:
                    if settings.get("auto_publish"):
                        try:
                            from . import publisher

                            await publisher.publish_dramas(new_ids)
                        except Exception:  # noqa: BLE001
                            log.exception("自动发布失败")
                    if settings.get("auto_download"):
                        try:
                            from . import downloader

                            for did in new_ids:
                                try:
                                    await downloader.manager.enqueue_drama(did)
                                except Exception as exc:  # noqa: BLE001
                                    log.info("自动下载入队跳过 %s：%s", did, exc)
                        except Exception:  # noqa: BLE001
                            log.exception("自动下载入队失败")
            except Exception as exc:  # noqa: BLE001
                log.exception("抓取任务异常")
                db.update_crawl_run(run_id, {
                    "status": "failed", "message": f"抓取任务异常：{exc}", "finished_at": now_iso(),
                    "details": details, "found_new": len(new_ids), "processed": processed,
                })
            finally:
                self._inflight_titles = set()
                if self.running_run_id == run_id:
                    self.running_run_id = None

    # ------------------------------------------------------------------ 单条处理
    async def _handle_raw(self, adapter, client: httpx.AsyncClient, name: str, raw: RawDrama,
                          detail: dict, refresh_existing: bool, days: int,
                          cover_sem: asyncio.Semaphore | None = None) -> int | None:
        """返回新建剧目的 id；已存在、未通过全集校验或剧名重复返回 None。"""
        existing = db.get_drama_by_platform(name, raw.platform_id)
        if existing:
            db.touch_drama(existing["id"])
            eps_rows = db.list_episodes(existing["id"])
            ep_nos = {int(e["ep_no"]) for e in eps_rows}
            total = int(existing.get("total_episodes") or 0)
            need_refresh = (
                refresh_existing
                or len(eps_rows) <= 1
                or (total > 0 and len(ep_nos) < total)
                or not existing.get("release_date")
                or self._has_gaps(ep_nos)
            )
            if need_refresh:
                base = RawDrama(
                    platform=name, platform_id=raw.platform_id, title=existing["title"],
                    source_url=existing["source_url"], country=existing["country"],
                    cover_url=existing["cover_url"],
                    total_episodes=int(existing.get("total_episodes") or 0),
                )
                try:
                    full = await self._load_detail_with_retry(adapter, base, attempts=3)
                    ok, _why = adapter.is_complete(full)
                    if not ok and full.episodes:
                        # 首轮仍不全时再补抓一次，并把两轮结果合并，尽量补齐缺失分集
                        try:
                            again = await self._load_detail_with_retry(adapter, base, attempts=2)
                            full = self._merge_raw_dramas(full, again)
                            ok, _why = adapter.is_complete(full)
                        except Exception:  # noqa: BLE001
                            pass
                    if full.episodes:
                        # 即使尚未集齐（is_complete=False），也把新识别到的分集合并入库，逐步补全残集；
                        # 只有确认完整时才清理清单外未下载分集（prune）。
                        data = full.to_db()
                        data["title"] = clean_drama_title(existing.get("title") or "") or full.title
                        data["cover_path"] = existing.get("cover_path") or ""
                        if not data["cover_path"] and full.cover_url:
                            try:
                                data["cover_path"] = await self._save_cover(
                                    client, name, full.platform_id, full.cover_url, adapter.base_url, cover_sem
                                )
                            except Exception as exc:  # noqa: BLE001
                                log.info("封面下载失败 %s/%s：%s", name, full.platform_id, exc)
                                data["cover_path"] = ""
                        db.upsert_drama(data)
                        db.sync_episodes(existing["id"], [e.to_db() for e in full.episodes], prune=ok)
                except Exception as exc:  # noqa: BLE001
                    log.warning("刷新已有剧目 %s/%s 分集失败（保留原清单）：%s", name, raw.platform_id, exc)
            return None

        # 新剧：补全详情（带重试，避免网络抖动导致的好剧被误判为不完整而跳过）
        full = raw
        detail_failed: Exception | None = None
        if not full.episodes_loaded:
            try:
                full = await self._load_detail_with_retry(adapter, raw, attempts=3)
            except Exception as exc:  # noqa: BLE001
                detail_failed = exc
                log.warning("详情页解析失败 %s/%s（已重试）：%s", name, raw.platform_id, exc)
                full = raw
        if not full.title or full.title.startswith(f"{adapter.display_name}-"):
            full.title = raw.title or full.title
        full.title = clean_drama_title(full.title) or full.title
        if not full.country:
            full.country = (adapter.options.get("country") if isinstance(getattr(adapter, "options", None), dict) else "") or adapter.default_country
        if not full.source_url:
            full.source_url = raw.source_url

        # ① 必须是全集：抓不全（只有 1 集 / 缺集 / 编号不连续）的剧不入库
        ok, why = adapter.is_complete(full)
        if not ok and not detail_failed and full.episodes:
            # 分集不全时用干净的基础信息再抓一次详情并合并（应对首屏只返回部分分集 / 单次限流）
            try:
                retry_base = RawDrama(
                    platform=name, platform_id=raw.platform_id, title=raw.title or full.title,
                    source_url=raw.source_url or full.source_url, country=full.country,
                    cover_url=full.cover_url or raw.cover_url,
                )
                again = await self._load_detail_with_retry(adapter, retry_base, attempts=2)
                full = self._merge_raw_dramas(full, again)
                ok, why = adapter.is_complete(full)
            except Exception as exc:  # noqa: BLE001
                log.info("补抓详情失败 %s/%s：%s", name, raw.platform_id, exc)
        if not ok:
            detail["skipped"] = int(detail.get("skipped") or 0) + 1
            if len(detail["errors"]) < 12:
                if detail_failed is not None:
                    msg = f"详情页解析失败（已重试仍失败：{detail_failed}）"
                else:
                    msg = f"{why}，已跳过不入库"
                detail["errors"].append(f"{full.title}: {msg}")
            return None

        # ② 按剧名去重（跨平台，忽略大小写/标点/集数后缀）
        key = title_key(full.title)
        reserved = False
        if key:
            # 并发抓取时「查重 → 下载封面 → 入库」之间存在 await，先占位避免同名剧重复入库
            if key in self._inflight_titles:
                detail["skipped"] = int(detail.get("skipped") or 0) + 1
                if len(detail["errors"]) < 12:
                    detail["errors"].append(f"{full.title}: 与正在入库的同名剧目重复，已去重跳过")
                return None
            dup = db.find_drama_by_title_key(key)
            if dup:
                detail["skipped"] = int(detail.get("skipped") or 0) + 1
                if len(detail["errors"]) < 12:
                    detail["errors"].append(
                        f"{full.title}: 与已有剧目 #{dup['id']}（{dup['platform']}）重名，已去重跳过"
                    )
                return None
            self._inflight_titles.add(key)
            reserved = True

        try:
            # 上线时间过滤（二次确认）
            if days > 0 and full.release_date:
                cutoff = (date.today() - timedelta(days=days)).isoformat()
                if full.release_date < cutoff and not full.episodes:
                    return None

            cover_path = ""
            if full.cover_url:
                try:
                    cover_path = await self._save_cover(
                        client, name, full.platform_id, full.cover_url, adapter.base_url, cover_sem
                    )
                except Exception as exc:  # noqa: BLE001
                    log.info("封面下载失败 %s/%s：%s", name, full.platform_id, exc)
                    cover_path = ""

            data = full.to_db()
            data["cover_path"] = cover_path
            drama_id, created = db.upsert_drama(data)
            if full.episodes:
                db.sync_episodes(drama_id, [e.to_db() for e in full.episodes])
            if created:
                detail["new"] += 1
                return drama_id
            return None
        finally:
            if reserved:
                self._inflight_titles.discard(key)

    async def _save_cover(self, client: httpx.AsyncClient, platform: str, platform_id: str,
                          cover_url: str, base_url: str,
                          cover_sem: asyncio.Semaphore | None = None) -> str:
        if cover_sem is not None:
            async with cover_sem:
                return await self._save_cover(client, platform, platform_id, cover_url, base_url)
        path = Path(cover_url.split("?")[0])
        ext = path.suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            ext = ".jpg"
        filename = f"{platform}_{safe_filename(str(platform_id), 60)}{ext}"
        dest = config.COVERS_DIR / filename
        if dest.exists() and dest.stat().st_size > 500:
            return f"covers/{filename}"
        headers = {"Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
        if base_url:
            headers["Referer"] = base_url.rstrip("/") + "/"
        content = b""
        try:
            resp = await client.get(cover_url, headers=headers, timeout=30)
            if resp.status_code == 200 and str(resp.headers.get("content-type", "")).startswith("image") and len(resp.content) >= 500:
                content = resp.content
        except Exception:  # noqa: BLE001
            content = b""
        if not content:
            # 兜底：部分站点（Cloudflare 指纹校验，如 dramagas.com）对普通 Python 客户端返回 403，改用浏览器指纹抓图
            try:
                from .http import browser_get

                bresp = await browser_get(cover_url, headers=headers, timeout=30)
                if bresp.status_code == 200 and bresp.content_type.startswith("image") and len(bresp.content) >= 500:
                    content = bresp.content
            except Exception:  # noqa: BLE001
                content = b""
        if not content:
            return ""
        # 按真实文件头决定扩展名，避免 URL 后缀与内容格式不一致
        real_ext = IMAGE_EXT.get(image_kind(content))
        if real_ext and real_ext != ext:
            ext = real_ext
            filename = f"{platform}_{safe_filename(str(platform_id), 60)}{ext}"
            dest = config.COVERS_DIR / filename
            if dest.exists() and dest.stat().st_size > 500:
                return f"covers/{filename}"
        dest.write_bytes(content)
        return f"covers/{filename}"


async def backfill_missing_release_dates(platform: str | None = None, max_items: int = 200) -> dict:
    """为库内缺少 release_date 的剧目重新拉取详情并回填上线日期。

    - 并发限制 4、单剧超时 45 秒；单剧失败不影响其他剧；
    - 网络不可达的平台会明确记入返回结果，方便前端提示检查代理。
    """
    with db.session() as conn:
        sql = "SELECT id, platform, platform_id, title, source_url, cover_url, country, total_episodes FROM dramas WHERE release_date IS NULL OR TRIM(release_date)=''"
        params: list = []
        if platform:
            sql += " AND platform=?"
            params.append(platform)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(max_items), 1000)))
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    if not rows:
        return {"ok": True, "total": 0, "updated": 0, "failed": 0, "message": "没有缺少上线日期的剧目"}

    settings = db.get_settings()
    states = db.get_platform_states()
    by_platform: dict[str, dict] = {}
    updated_total = 0
    failed_total = 0

    for plat in sorted({r["platform"] for r in rows}):
        items = [r for r in rows if r["platform"] == plat]
        cfg = (states.get(plat) or {}).get("config") or {}
        options = dict(cfg.get("options") or {}) if isinstance(cfg.get("options"), dict) else {}
        for k in ("base_url", "entry_urls", "language_id", "cookies", "headers"):
            if k in cfg:
                options[k] = cfg[k]
        headers: dict[str, str] = {}
        if cfg.get("cookies"):
            headers["Cookie"] = str(cfg["cookies"])
        if isinstance(cfg.get("headers"), dict):
            headers.update({str(k): str(v) for k, v in cfg["headers"].items() if v})
        client = make_client(settings, headers=headers, timeout=35)
        ok_cnt = 0
        errors: list[str] = []
        sem = asyncio.Semaphore(4)

        async def one(row: dict) -> tuple[bool, str]:
            async with sem:
                try:
                    adapter = scrapers.get_adapter(plat, client, options)
                    raw = RawDrama(
                        platform=plat, platform_id=str(row["platform_id"]), title=row["title"],
                        source_url=row["source_url"], cover_url=row["cover_url"] or "",
                        country=row["country"] or "", total_episodes=int(row["total_episodes"] or 0),
                    )
                    full = None
                    last_exc: Exception | None = None
                    for attempt in range(2):
                        try:
                            full = await asyncio.wait_for(adapter.load_detail(raw), timeout=45)
                            break
                        except Exception as exc:  # noqa: BLE001
                            last_exc = exc
                            if attempt == 0:
                                await asyncio.sleep(1.0)
                    if full is None:
                        raise last_exc if last_exc else RuntimeError("详情页解析失败")
                    if full.release_date:
                        db.update_drama(row["id"], {"release_date": full.release_date})
                        return True, full.release_date
                    return False, "详情页未解析到上线日期"
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc).strip() or type(exc).__name__
                    return False, msg[:120]

        try:
            results = await asyncio.gather(*(one(r) for r in items))
        finally:
            await client.aclose()
        for r, (success, info) in zip(items, results):
            if success:
                ok_cnt += 1
            elif len(errors) < 3:
                errors.append(f"{r['title']}: {info}")
        updated_total += ok_cnt
        failed_total += len(items) - ok_cnt
        by_platform[plat] = {"total": len(items), "updated": ok_cnt, "errors": errors}

    return {
        "ok": True,
        "total": len(rows),
        "updated": updated_total,
        "failed": failed_total,
        "by_platform": by_platform,
    }


manager = CrawlManager()
