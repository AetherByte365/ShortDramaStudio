# -*- coding: utf-8 -*-
"""SQLite 数据层（标准库 sqlite3，WAL 模式，短连接）。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from . import config
from .utils import json_dumps, json_loads, now_iso, title_key

_SCHEMA = """
CREATE TABLE IF NOT EXISTS dramas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    platform_id TEXT NOT NULL,
    title TEXT NOT NULL,
    country TEXT DEFAULT '',
    source_url TEXT DEFAULT '',
    release_date TEXT,
    tags TEXT DEFAULT '[]',
    synopsis TEXT DEFAULT '',
    cover_url TEXT DEFAULT '',
    cover_path TEXT DEFAULT '',
    total_episodes INTEGER DEFAULT 0,
    download_dir TEXT DEFAULT '',
    extra TEXT DEFAULT '{}',
    first_seen_at TEXT,
    last_seen_at TEXT,
    updated_at TEXT,
    UNIQUE(platform, platform_id)
);
CREATE INDEX IF NOT EXISTS idx_dramas_platform ON dramas(platform);
CREATE INDEX IF NOT EXISTS idx_dramas_release ON dramas(release_date);
CREATE INDEX IF NOT EXISTS idx_dramas_first_seen ON dramas(first_seen_at);

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drama_id INTEGER NOT NULL,
    ep_no INTEGER NOT NULL,
    title TEXT DEFAULT '',
    page_url TEXT DEFAULT '',
    play_url TEXT DEFAULT '',
    duration INTEGER,
    is_free INTEGER DEFAULT 1,
    download_status TEXT DEFAULT 'pending',
    file_path TEXT DEFAULT '',
    file_size INTEGER DEFAULT 0,
    downloaded_at TEXT,
    error TEXT DEFAULT '',
    extra TEXT DEFAULT '{}',
    UNIQUE(drama_id, ep_no)
);
CREATE INDEX IF NOT EXISTS idx_episodes_drama ON episodes(drama_id);

CREATE TABLE IF NOT EXISTS download_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drama_id INTEGER,
    drama_title TEXT DEFAULT '',
    platform TEXT DEFAULT '',
    status TEXT DEFAULT 'queued',
    total INTEGER DEFAULT 0,
    done INTEGER DEFAULT 0,
    failed INTEGER DEFAULT 0,
    locked INTEGER DEFAULT 0,
    current_ep INTEGER DEFAULT 0,
    message TEXT DEFAULT '',
    ep_ids TEXT DEFAULT '[]',
    download_dir TEXT DEFAULT '',
    failed_eps TEXT DEFAULT '[]',
    full_scope INTEGER DEFAULT 1,
    created_at TEXT,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS crawl_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger TEXT DEFAULT 'manual',
    status TEXT DEFAULT 'running',
    platforms TEXT DEFAULT '[]',
    started_at TEXT,
    finished_at TEXT,
    found_new INTEGER DEFAULT 0,
    processed INTEGER DEFAULT 0,
    message TEXT DEFAULT '',
    details TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS platform_state (
    platform TEXT PRIMARY KEY,
    enabled INTEGER DEFAULT 1,
    last_crawl_at TEXT,
    last_status TEXT DEFAULT '',
    last_message TEXT DEFAULT '',
    config TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS publish_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drama_id INTEGER NOT NULL,
    target TEXT DEFAULT 'DramaTV',
    country_code TEXT NOT NULL,
    country_name TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    remote_id TEXT DEFAULT '',
    message TEXT DEFAULT '',
    file_path TEXT DEFAULT '',
    created_at TEXT,
    updated_at TEXT,
    UNIQUE(drama_id, target, country_code)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def session() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def init_db() -> None:
    config.ensure_dirs()
    with session() as conn:
        conn.executescript(_SCHEMA)
        # 兼容旧库：补充自定义下载目录字段
        _ensure_column(conn, "dramas", "download_dir", "download_dir TEXT DEFAULT ''")
        _ensure_column(conn, "download_tasks", "download_dir", "download_dir TEXT DEFAULT ''")
        # 失败分集明细（JSON：[{ep_id, ep_no, error}]），用于在下载列表写清哪一集无法下载
        _ensure_column(conn, "download_tasks", "failed_eps", "failed_eps TEXT DEFAULT '[]'")
        # 是否整剧任务：1=需要全集 + 简介 + 封面齐全才算完成，0=仅下载指定分集
        _ensure_column(conn, "download_tasks", "full_scope", "full_scope INTEGER DEFAULT 1")
        # 同一剧目同时只允许一个进行中的下载任务（防止重复点击/脚本重入导致重复下载、文件写乱）
        try:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_active_task_drama "
                "ON download_tasks(drama_id) WHERE status IN ('queued','running')"
            )
        except sqlite3.IntegrityError:
            # 旧库里若已存在重复活动任务，不阻塞启动；后续入队逻辑仍会做应用层拦截
            pass


# ----------------------------------------------------------------------------
# 设置
# ----------------------------------------------------------------------------
def get_settings() -> dict:
    result = json.loads(json.dumps(config.DEFAULT_SETTINGS))
    with session() as conn:
        for r in conn.execute("SELECT key, value FROM settings"):
            try:
                result[r["key"]] = json.loads(r["value"])
            except (ValueError, TypeError):
                result[r["key"]] = r["value"]
    # 嵌套的 publisher 字典做一次合并，避免缺字段
    pub = json.loads(json.dumps(config.DEFAULT_SETTINGS["publisher"]))
    if isinstance(result.get("publisher"), dict):
        pub.update(result["publisher"])
    result["publisher"] = pub
    return result


def save_settings(patch: dict) -> dict:
    current = get_settings()
    for key, value in patch.items():
        if key == "publisher" and isinstance(value, dict):
            merged = dict(current.get("publisher") or {})
            merged.update(value)
            value = merged
        with session() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
    return get_settings()


def migrate_download_tuning() -> dict:
    """一次性把旧库的下载并发默认值升级到更快的配置（保留用户调得更高的值）。

    只在缺少版本标记时执行，之后用户在「下载数量设置」里保存的值不会被覆盖。
    """
    settings = get_settings()
    if settings.get("_tuning_v2"):
        return {"migrated": False}
    patch: dict[str, Any] = {}
    try:
        if int(settings.get("download_concurrency") or 0) < int(config.DEFAULT_SETTINGS["download_concurrency"]):
            patch["download_concurrency"] = int(config.DEFAULT_SETTINGS["download_concurrency"])
    except (TypeError, ValueError):
        patch["download_concurrency"] = int(config.DEFAULT_SETTINGS["download_concurrency"])
    try:
        if int(settings.get("segment_concurrency") or 0) < int(config.DEFAULT_SETTINGS["segment_concurrency"]):
            patch["segment_concurrency"] = int(config.DEFAULT_SETTINGS["segment_concurrency"])
    except (TypeError, ValueError):
        patch["segment_concurrency"] = int(config.DEFAULT_SETTINGS["segment_concurrency"])
    try:
        if int(settings.get("episode_concurrency") or 0) < 1:
            patch["episode_concurrency"] = int(config.DEFAULT_SETTINGS["episode_concurrency"])
    except (TypeError, ValueError):
        patch["episode_concurrency"] = int(config.DEFAULT_SETTINGS["episode_concurrency"])
    patch["_tuning_v2"] = True
    save_settings(patch)
    return {"migrated": True, **patch}


# ----------------------------------------------------------------------------
# 剧集
# ----------------------------------------------------------------------------
def get_drama(drama_id: int) -> dict | None:
    """读取单部剧目；tags/extra 反序列化为 list/dict，供各适配器直接使用。"""
    with session() as conn:
        row = _row(conn.execute("SELECT * FROM dramas WHERE id=?", (drama_id,)).fetchone())
    if row:
        row["tags"] = json_loads(row.get("tags"), [])
        row["extra"] = json_loads(row.get("extra"), {})
    return row


def get_drama_with_episodes(drama_id: int) -> dict | None:
    drama = get_drama(drama_id)
    if not drama:
        return None
    drama["episodes"] = list_episodes(drama_id)
    return drama


def get_drama_by_platform(platform: str, platform_id: str) -> dict | None:
    with session() as conn:
        return _row(
            conn.execute(
                "SELECT * FROM dramas WHERE platform=? AND platform_id=?", (platform, str(platform_id))
            ).fetchone()
        )


_DRAMA_FIELDS = (
    "title", "country", "source_url", "release_date", "tags", "synopsis",
    "cover_url", "cover_path", "total_episodes", "extra",
)


def upsert_drama(data: dict) -> tuple[int, bool]:
    """按 (platform, platform_id) 新增或更新，返回 (id, 是否新建)。"""
    now = now_iso()
    payload = {
        "platform": data["platform"],
        "platform_id": str(data["platform_id"]),
        "title": data.get("title") or "未命名",
        "country": data.get("country") or "",
        "source_url": data.get("source_url") or "",
        "release_date": data.get("release_date"),
        "tags": json_dumps(data.get("tags") or []),
        "synopsis": data.get("synopsis") or "",
        "cover_url": data.get("cover_url") or "",
        "cover_path": data.get("cover_path") or "",
        "total_episodes": int(data.get("total_episodes") or 0),
        "extra": json_dumps(data.get("extra") or {}),
    }
    with session() as conn:
        existing = conn.execute(
            "SELECT * FROM dramas WHERE platform=? AND platform_id=?",
            (payload["platform"], payload["platform_id"]),
        ).fetchone()
        if existing:
            fields = []
            values: list[Any] = []
            for f in _DRAMA_FIELDS:
                new_val = payload[f]
                old_val = existing[f]
                # 不用空值覆盖已有内容
                if new_val in ("", "[]", "{}", None) and old_val not in ("", "[]", "{}", None):
                    continue
                if f in ("tags", "extra"):
                    merged_new = json_loads(new_val, [] if f == "tags" else {})
                    merged_old = json_loads(old_val, [] if f == "tags" else {})
                    if not merged_new:
                        continue
                    fields.append(f"{f}=?")
                    values.append(new_val)
                elif f == "total_episodes":
                    fields.append("total_episodes=?")
                    values.append(max(int(new_val or 0), int(old_val or 0)))
                else:
                    fields.append(f"{f}=?")
                    values.append(new_val)
            fields.append("last_seen_at=?")
            values.append(now)
            fields.append("updated_at=?")
            values.append(now)
            values.extend([existing["id"]])
            conn.execute(f"UPDATE dramas SET {', '.join(fields)} WHERE id=?", values)
            return int(existing["id"]), False
        cur = conn.execute(
            """INSERT INTO dramas(platform, platform_id, title, country, source_url, release_date, tags,
                                  synopsis, cover_url, cover_path, total_episodes, extra,
                                  first_seen_at, last_seen_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                payload["platform"], payload["platform_id"], payload["title"], payload["country"],
                payload["source_url"], payload["release_date"], payload["tags"], payload["synopsis"],
                payload["cover_url"], payload["cover_path"], payload["total_episodes"], payload["extra"],
                now, now, now,
            ),
        )
        return int(cur.lastrowid), True


def count_episodes(drama_id: int) -> int:
    with session() as conn:
        return int(conn.execute("SELECT COUNT(*) AS c FROM episodes WHERE drama_id=?", (drama_id,)).fetchone()["c"])


def find_drama_by_title_key(key: str, exclude_id: int | None = None) -> dict | None:
    """按归一化剧名查找是否已存在（跨平台去重）。"""
    if not key:
        return None
    with session() as conn:
        rows = conn.execute("SELECT id, platform, platform_id, title, total_episodes FROM dramas").fetchall()
    for r in rows:
        if exclude_id and int(r["id"]) == int(exclude_id):
            continue
        if title_key(r["title"]) == key:
            return dict(r)
    return None


def touch_drama(drama_id: int) -> None:
    with session() as conn:
        conn.execute("UPDATE dramas SET last_seen_at=? WHERE id=?", (now_iso(), drama_id))


def update_drama(drama_id: int, fields: dict) -> None:
    allowed = {"title", "country", "release_date", "tags", "synopsis", "cover_url", "cover_path",
               "total_episodes", "source_url", "download_dir", "extra"}
    sets: list[str] = []
    values: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "tags" and isinstance(v, (list, tuple)):
            v = json_dumps(list(v))
        if k == "extra" and isinstance(v, dict):
            v = json_dumps(v)
        sets.append(f"{k}=?")
        values.append(v)
    if not sets:
        return
    sets.append("updated_at=?")
    values.append(now_iso())
    values.append(drama_id)
    with session() as conn:
        conn.execute(f"UPDATE dramas SET {', '.join(sets)} WHERE id=?", values)


def delete_drama(drama_id: int) -> None:
    """删除剧目及其分集、发布记录与下载任务记录（本地已下载文件保留）。"""
    with session() as conn:
        conn.execute("DELETE FROM episodes WHERE drama_id=?", (drama_id,))
        conn.execute("DELETE FROM publish_records WHERE drama_id=?", (drama_id,))
        conn.execute("DELETE FROM download_tasks WHERE drama_id=?", (drama_id,))
        conn.execute("DELETE FROM dramas WHERE id=?", (drama_id,))


def delete_dramas(drama_ids: list[int]) -> dict:
    """批量删除剧目及其分集、发布记录、下载任务记录，返回删除数量统计。"""
    ids = sorted({int(x) for x in (drama_ids or []) if int(x) > 0})
    if not ids:
        return {"dramas": 0, "episodes": 0, "tasks": 0, "publish_records": 0}
    marks = ",".join("?" for _ in ids)
    with session() as conn:
        ep = conn.execute(f"DELETE FROM episodes WHERE drama_id IN ({marks})", ids).rowcount or 0
        pub = conn.execute(f"DELETE FROM publish_records WHERE drama_id IN ({marks})", ids).rowcount or 0
        tk = conn.execute(f"DELETE FROM download_tasks WHERE drama_id IN ({marks})", ids).rowcount or 0
        dr = conn.execute(f"DELETE FROM dramas WHERE id IN ({marks})", ids).rowcount or 0
    return {"dramas": int(dr), "episodes": int(ep), "tasks": int(tk), "publish_records": int(pub)}


def cleanup_orphan_tasks() -> int:
    """清理剧目已被删除的孤儿下载任务记录（任务列表/重试/清除不再出现无效条目）。"""
    with session() as conn:
        cur = conn.execute(
            "DELETE FROM download_tasks WHERE drama_id IS NULL OR drama_id NOT IN (SELECT id FROM dramas)"
        )
        return int(cur.rowcount or 0)


def _drama_where(
    platform: str | None = None,
    country: str | None = None,
    q: str | None = None,
    only_new_days: int | None = None,
    origin_platform: str | None = None,
    alias: str = "d",
) -> tuple[str, list[Any]]:
    """构造剧库筛选 SQL 片段（列表与清除剧目共用同一口径，避免两边条件不一致）。"""
    where: list[str] = []
    params: list[Any] = []
    if platform:
        where.append(f"{alias}.platform=?")
        params.append(platform)
    if country:
        where.append(f"{alias}.country=?")
        params.append(country)
    if origin_platform:
        # ONShort 等聚合站的源平台标记（extra.origin_platform）
        where.append(
            f"json_extract(CASE WHEN json_valid({alias}.extra) THEN {alias}.extra ELSE '{{}}' END, '$.origin_platform')=?"
        )
        params.append(origin_platform)
    if q:
        where.append(f"({alias}.title LIKE ? OR {alias}.synopsis LIKE ? OR {alias}.tags LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like])
    if only_new_days:
        where.append(f"{alias}.first_seen_at >= datetime('now', ?)")
        params.append(f"-{int(only_new_days)} days")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    return where_sql, params


def count_clear_scopes(
    platform: str | None = None,
    country: str | None = None,
    q: str | None = None,
    only_new_days: int | None = None,
    origin_platform: str | None = None,
) -> dict:
    """「清除剧目」面板需要的数量预览：当前筛选结果 / 未下载任何分集的剧 / 全部剧目。"""
    where_sql, params = _drama_where(platform, country, q, only_new_days, origin_platform)
    with session() as conn:
        filtered = int(conn.execute(f"SELECT COUNT(*) AS c FROM dramas d {where_sql}", params).fetchone()["c"])
        all_n = int(conn.execute("SELECT COUNT(*) AS c FROM dramas").fetchone()["c"])
        undownloaded = int(conn.execute(
            "SELECT COUNT(*) AS c FROM dramas d WHERE NOT EXISTS ("
            "SELECT 1 FROM episodes e WHERE e.drama_id=d.id AND e.download_status='done')"
        ).fetchone()["c"])
    return {"filtered": filtered, "undownloaded": undownloaded, "all": all_n}


def list_clear_targets(
    scope: str = "filtered",
    platform: str | None = None,
    country: str | None = None,
    q: str | None = None,
    only_new_days: int | None = None,
    origin_platform: str | None = None,
) -> list[dict]:
    """返回「清除剧目」要删除的剧目行（id/title/platform/platform_id/cover_path/download_dir）。"""
    cols = "d.id, d.title, d.platform, d.platform_id, d.cover_path, d.download_dir"
    with session() as conn:
        if scope == "all":
            rows = conn.execute(f"SELECT {cols} FROM dramas d ORDER BY d.id").fetchall()
        elif scope == "undownloaded":
            rows = conn.execute(
                f"SELECT {cols} FROM dramas d WHERE NOT EXISTS ("
                "SELECT 1 FROM episodes e WHERE e.drama_id=d.id AND e.download_status='done') ORDER BY d.id"
            ).fetchall()
        else:
            where_sql, params = _drama_where(platform, country, q, only_new_days, origin_platform)
            rows = conn.execute(f"SELECT {cols} FROM dramas d {where_sql} ORDER BY d.id", params).fetchall()
    return [dict(r) for r in rows]


def list_dramas(
    platform: str | None = None,
    country: str | None = None,
    q: str | None = None,
    only_new_days: int | None = None,
    sort: str = "newest",
    page: int = 1,
    page_size: int = 24,
    origin_platform: str | None = None,
) -> dict:
    where_sql, params = _drama_where(platform, country, q, only_new_days, origin_platform)
    order = {
        "newest": "d.first_seen_at DESC, d.id DESC",
        "release": "COALESCE(d.release_date, '') DESC, d.id DESC",
        "title": "d.title COLLATE NOCASE ASC",
        "episodes": "d.total_episodes DESC",
    }.get(sort, "d.first_seen_at DESC, d.id DESC")
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))
    offset = (page - 1) * page_size
    base = f"FROM dramas d {where_sql}"
    with session() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c {base}", params).fetchone()["c"]
        rows = conn.execute(
            f"""SELECT d.*,
                       (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id) AS ep_total,
                       (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.is_free=1) AS ep_free,
                       (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.download_status='done') AS ep_done
                {base} ORDER BY {order} LIMIT ? OFFSET ?""",
            [*params, page_size, offset],
        ).fetchall()
    items = []
    for r in rows:
        item = dict(r)
        item["tags"] = json_loads(item.get("tags"), [])
        item["extra"] = json_loads(item.get("extra"), {})
        items.append(item)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


# ----------------------------------------------------------------------------
# 分集
# ----------------------------------------------------------------------------
def list_episodes(drama_id: int) -> list[dict]:
    with session() as conn:
        rows = conn.execute(
            "SELECT * FROM episodes WHERE drama_id=? ORDER BY ep_no ASC", (drama_id,)
        ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["extra"] = json_loads(item.get("extra"), {})
        item["is_free"] = bool(item.get("is_free"))
        out.append(item)
    return out


def get_episode(ep_id: int) -> dict | None:
    with session() as conn:
        row = _row(conn.execute("SELECT * FROM episodes WHERE id=?", (ep_id,)).fetchone())
    if row:
        row["extra"] = json_loads(row.get("extra"), {})
        row["is_free"] = bool(row.get("is_free"))
    return row


def sync_episodes(drama_id: int, episodes: Iterable[dict], prune: bool = False) -> int:
    """写入/更新分集清单，保留已有下载状态与文件信息。

    默认不删除本次清单中没出现的旧分集（避免上游只返回部分分集时误删后续集数）；
    仅在确认本次清单完整（prune=True）时清理已不存在的未下载分集。
    """
    eps = list(episodes)
    keep_nos: list[int] = []
    with session() as conn:
        for ep in eps:
            ep_no = int(ep["ep_no"])
            keep_nos.append(ep_no)
            conn.execute(
                """INSERT INTO episodes(drama_id, ep_no, title, page_url, play_url, duration, is_free, extra)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(drama_id, ep_no) DO UPDATE SET
                       title=excluded.title,
                       page_url=CASE WHEN excluded.page_url<>'' THEN excluded.page_url ELSE episodes.page_url END,
                       play_url=CASE WHEN excluded.play_url<>'' THEN excluded.play_url ELSE episodes.play_url END,
                       duration=COALESCE(excluded.duration, episodes.duration),
                       is_free=excluded.is_free,
                       extra=excluded.extra""",
                (
                    drama_id, ep_no, ep.get("title") or f"第{ep_no}集", ep.get("page_url") or "",
                    ep.get("play_url") or "", ep.get("duration"), 1 if ep.get("is_free", True) else 0,
                    json_dumps(ep.get("extra") or {}),
                ),
            )
        if prune and keep_nos:
            placeholders = ",".join("?" for _ in keep_nos)
            conn.execute(
                f"DELETE FROM episodes WHERE drama_id=? AND download_status IN ('pending','locked') "
                f"AND ep_no NOT IN ({placeholders})",
                [drama_id, *keep_nos],
            )
        max_ep = max([len(keep_nos), *keep_nos]) if keep_nos else 0
        conn.execute(
            "UPDATE dramas SET total_episodes=MAX(total_episodes, ?), updated_at=? WHERE id=?",
            (max_ep, now_iso(), drama_id),
        )
    return len(keep_nos)


def update_episode(ep_id: int, fields: dict) -> None:
    allowed = {"title", "page_url", "play_url", "duration", "is_free", "download_status",
               "file_path", "file_size", "downloaded_at", "error", "extra"}
    sets: list[str] = []
    values: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "extra" and isinstance(v, dict):
            v = json_dumps(v)
        if k == "is_free":
            v = 1 if v else 0
        sets.append(f"{k}=?")
        values.append(v)
    if not sets:
        return
    values.append(ep_id)
    with session() as conn:
        conn.execute(f"UPDATE episodes SET {', '.join(sets)} WHERE id=?", values)


# ----------------------------------------------------------------------------
# 下载任务
# ----------------------------------------------------------------------------
def create_task(drama_id: int, drama_title: str, platform: str, ep_ids: list[int], message: str = "",
                download_dir: str = "", full_scope: int = 1, total: int | None = None,
                done: int = 0) -> int:
    with session() as conn:
        cur = conn.execute(
            """INSERT INTO download_tasks(drama_id, drama_title, platform, status, total, done, ep_ids, message, download_dir, full_scope, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (drama_id, drama_title, platform, "queued", len(ep_ids) if total is None else int(total),
             int(done), json_dumps(ep_ids), message, download_dir, 1 if full_scope else 0, now_iso()),
        )
        return int(cur.lastrowid)


def update_task(task_id: int, fields: dict) -> None:
    allowed = {"status", "total", "done", "failed", "locked", "current_ep", "message",
               "started_at", "finished_at", "ep_ids", "failed_eps", "full_scope"}
    sets: list[str] = []
    values: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k in ("ep_ids", "failed_eps") and not isinstance(v, str):
            v = json_dumps(list(v or []))
        sets.append(f"{k}=?")
        values.append(v)
    if not sets:
        return
    values.append(task_id)
    with session() as conn:
        conn.execute(f"UPDATE download_tasks SET {', '.join(sets)} WHERE id=?", values)


def _parse_task(row: sqlite3.Row | dict | None) -> dict | None:
    if row is None:
        return None
    item = dict(row)
    item["ep_ids"] = json_loads(item.get("ep_ids"), [])
    item["failed_eps"] = json_loads(item.get("failed_eps"), [])
    return item


def get_task(task_id: int) -> dict | None:
    with session() as conn:
        row = conn.execute("SELECT * FROM download_tasks WHERE id=?", (task_id,)).fetchone()
    return _parse_task(row)


def list_tasks(limit: int = 50) -> list[dict]:
    """任务列表：进行中优先，其次是失败项目（方便在列表里直接看到哪集失败），其余按 id 倒序。"""
    with session() as conn:
        rows = conn.execute(
            "SELECT * FROM download_tasks "
            "ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 "
            "WHEN 'failed' THEN 2 WHEN 'partial' THEN 2 ELSE 3 END, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_parse_task(r) for r in rows]


def list_all_tasks() -> list[dict]:
    """返回全部下载任务（按 id 升序），用于重复任务清理等维护操作。"""
    with session() as conn:
        rows = conn.execute("SELECT * FROM download_tasks ORDER BY id").fetchall()
    return [_parse_task(r) for r in rows]


def list_active_tasks() -> list[dict]:
    """返回状态为 queued/running 的任务（按 id 升序）。"""
    with session() as conn:
        rows = conn.execute(
            "SELECT * FROM download_tasks WHERE status IN ('queued','running') ORDER BY id"
        ).fetchall()
    return [_parse_task(r) for r in rows]


def list_failed_tasks() -> list[dict]:
    """返回失败项目（status 为 failed/partial 的任务），完成得多的优先，便于重试。"""
    with session() as conn:
        rows = conn.execute(
            "SELECT * FROM download_tasks WHERE status IN ('failed','partial') "
            "ORDER BY done DESC, id DESC"
        ).fetchall()
    return [_parse_task(r) for r in rows]


def count_failed_tasks() -> int:
    """失败项目数量（供页面按钮展示与禁用状态使用）。"""
    with session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM download_tasks WHERE status IN ('failed','partial')"
        ).fetchone()
    return int(row["n"]) if row else 0


def delete_failed_tasks() -> list[int]:
    """把失败项目从下载任务列表移除，只删任务记录，不动任何已下载文件/分集数据。"""
    with session() as conn:
        rows = conn.execute(
            "SELECT id FROM download_tasks WHERE status IN ('failed','partial')"
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        if ids:
            conn.execute("DELETE FROM download_tasks WHERE status IN ('failed','partial')")
    return ids


def failed_episodes_for_drama(drama_id: int, ep_ids: list[int] | None = None) -> list[dict]:
    """返回剧目中下载失败的分集（可按 ep_ids 限定范围），用于失败项目展示与重试。"""
    eps = list_episodes(drama_id)
    wanted = {int(x) for x in ep_ids} if ep_ids else None
    out: list[dict] = []
    for e in eps:
        if wanted is not None and int(e["id"]) not in wanted:
            continue
        if e.get("download_status") == "failed":
            out.append({
                "ep_id": int(e["id"]),
                "ep_no": int(e["ep_no"]),
                "error": str(e.get("error") or "")[:200],
            })
    return out


def delete_tasks(task_ids: list[int]) -> int:
    """删除指定的下载任务记录（不删除已下载文件）。"""
    ids = [int(x) for x in (task_ids or [])]
    if not ids:
        return 0
    with session() as conn:
        marks = ",".join("?" for _ in ids)
        cur = conn.execute(f"DELETE FROM download_tasks WHERE id IN ({marks})", ids)
        return int(cur.rowcount or 0)


def get_active_task_for_drama(drama_id: int) -> dict | None:
    with session() as conn:
        row = conn.execute(
            "SELECT * FROM download_tasks WHERE drama_id=? AND status IN ('queued','running') ORDER BY id LIMIT 1",
            (drama_id,),
        ).fetchone()
    return _parse_task(row)


def migrate_locked_to_failed() -> int:
    """把历史上标记为 locked（未解锁）的分集统一改记为 failed（无法下载）。

    会员/付费/源站不提供播放源的集不再使用「未解锁」概念，统一按失败项处理，
    任务是否完成由「全集 + 简介 + 封面」完整度决定（见 downloader.reconcile_finished_tasks）。
    """
    with session() as conn:
        cur = conn.execute(
            "UPDATE episodes SET download_status='failed', "
            "error = CASE "
            "  WHEN TRIM(COALESCE(error,''))='' THEN '会员/付费视频，无法下载' "
            "  WHEN error LIKE '%会员/付费%' THEN error "
            "  ELSE '会员/付费视频，无法下载：' || error END "
            "WHERE download_status='locked'"
        )
        return int(cur.rowcount or 0)


def reset_drama_episodes(drama_id: int) -> int:
    """清除失败项目时把该剧所有分集重置为待下载（配合本地剧名文件夹被删除）。"""
    with session() as conn:
        cur = conn.execute(
            "UPDATE episodes SET download_status='pending', file_path='', file_size=0, "
            "downloaded_at=NULL, error='', play_url='' WHERE drama_id=?",
            (drama_id,),
        )
        return int(cur.rowcount or 0)


def reset_missing_done_episodes(drama_id: int | None = None) -> list[dict]:
    """把「已标记完成但本地文件实际不存在/为空/大小与记录不符」的分集重置为待下载。

    返回被重置的分集明细（含 reason）。用于修复磁盘文件被移动/删除/截断后数据库仍显示已完成的状态漂移，
    避免用户再次点下载时被误判为“已经全部下载完成”。
    """
    sql = "SELECT id, drama_id, ep_no, file_path, file_size FROM episodes WHERE download_status='done'"
    params: tuple = ()
    if drama_id is not None:
        sql += " AND drama_id=?"
        params = (drama_id,)
    with session() as conn:
        rows = conn.execute(sql, params).fetchall()
    missing: list[dict] = []
    for r in rows:
        fp = str(r["file_path"] or "").strip()
        reason = "原下载文件已丢失，已重置为待下载"
        ok = False
        if fp:
            try:
                p = config.resolve_stored_file(fp)
                if p.is_file():
                    actual = p.stat().st_size
                    try:
                        recorded = int(r["file_size"] or 0)
                    except (TypeError, ValueError):
                        recorded = 0
                    if actual > 0 and (recorded <= 0 or actual == recorded):
                        ok = True
                    elif actual > 0:
                        reason = "原下载文件大小与记录不一致（可能被截断或覆盖），已重置为待下载"
            except (OSError, ValueError):
                ok = False
        if not ok:
            missing.append({"id": int(r["id"]), "drama_id": int(r["drama_id"]),
                            "ep_no": int(r["ep_no"]), "reason": reason})
    if missing:
        with session() as conn:
            conn.executemany(
                "UPDATE episodes SET download_status='pending', file_path='', file_size=0, "
                "downloaded_at=NULL, error=? WHERE id=?",
                [(m["reason"], m["id"]) for m in missing],
            )
    return missing


def mark_interrupted_tasks() -> list[int]:
    """服务重启时，把进行中的任务保留为待恢复队列，并复位分集/抓取状态。

    返回被中断的任务 id 列表；启动后由 downloader.manager.resume_after_restart() 自动恢复，
    不再把整队任务标记为失败导致需要手工重新入队。
    """
    with session() as conn:
        rows = conn.execute(
            "SELECT id FROM download_tasks WHERE status IN ('queued','running') ORDER BY id"
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        if ids:
            conn.execute(
                "UPDATE download_tasks SET status='queued', message='服务重启，等待自动恢复', "
                "started_at=NULL, finished_at=NULL WHERE status IN ('queued','running')"
            )
        conn.execute(
            "UPDATE episodes SET download_status='pending' WHERE download_status IN ('queued','downloading')"
        )
        conn.execute(
            "UPDATE crawl_runs SET status='failed', message='服务重启导致抓取中断', finished_at=? "
            "WHERE status='running'",
            (now_iso(),),
        )
    return ids


# ----------------------------------------------------------------------------
# 抓取记录
# ----------------------------------------------------------------------------
def create_crawl_run(trigger: str, platforms: list[str]) -> int:
    with session() as conn:
        cur = conn.execute(
            "INSERT INTO crawl_runs(trigger, status, platforms, started_at) VALUES(?,?,?,?)",
            (trigger, "running", json_dumps(platforms), now_iso()),
        )
        return int(cur.lastrowid)


def update_crawl_run(run_id: int, fields: dict) -> None:
    allowed = {"status", "finished_at", "found_new", "processed", "message", "details", "platforms"}
    sets: list[str] = []
    values: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k in ("details", "platforms") and not isinstance(v, str):
            v = json_dumps(v)
        sets.append(f"{k}=?")
        values.append(v)
    if not sets:
        return
    values.append(run_id)
    with session() as conn:
        conn.execute(f"UPDATE crawl_runs SET {', '.join(sets)} WHERE id=?", values)


def get_crawl_run(run_id: int) -> dict | None:
    with session() as conn:
        row = _row(conn.execute("SELECT * FROM crawl_runs WHERE id=?", (run_id,)).fetchone())
    if row:
        row["platforms"] = json_loads(row.get("platforms"), [])
        row["details"] = json_loads(row.get("details"), {})
    return row


def list_crawl_runs(limit: int = 20) -> list[dict]:
    with session() as conn:
        rows = conn.execute("SELECT * FROM crawl_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["platforms"] = json_loads(item.get("platforms"), [])
        item["details"] = json_loads(item.get("details"), {})
        out.append(item)
    return out


# ----------------------------------------------------------------------------
# 平台状态
# ----------------------------------------------------------------------------
def get_platform_states() -> dict[str, dict]:
    with session() as conn:
        rows = conn.execute("SELECT * FROM platform_state").fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        item = dict(r)
        item["enabled"] = bool(item.get("enabled"))
        item["config"] = json_loads(item.get("config"), {}) or {}
        out[item["platform"]] = item
    return out


def ensure_platform_state(platform: str, enabled: bool = True) -> dict:
    with session() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO platform_state(platform, enabled, config) VALUES(?,?, '{}')",
            (platform, 1 if enabled else 0),
        )
        row = conn.execute("SELECT * FROM platform_state WHERE platform=?", (platform,)).fetchone()
    item = dict(row)
    item["enabled"] = bool(item.get("enabled"))
    item["config"] = json_loads(item.get("config"), {}) or {}
    return item


def get_platform_state_safe(platform: str) -> dict:
    return ensure_platform_state(platform, enabled=True)


def update_platform_state(platform: str, fields: dict) -> None:
    allowed = {"enabled", "last_crawl_at", "last_status", "last_message", "config"}
    sets: list[str] = []
    values: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "enabled":
            v = 1 if v else 0
        if k == "config" and not isinstance(v, str):
            v = json_dumps(v)
        sets.append(f"{k}=?")
        values.append(v)
    if not sets:
        return
    values.append(platform)
    with session() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO platform_state(platform, enabled, config) VALUES(?, 1, '{}')", (platform,)
        )
        conn.execute(f"UPDATE platform_state SET {', '.join(sets)} WHERE platform=?", values)


# ----------------------------------------------------------------------------
# 发布记录
# ----------------------------------------------------------------------------
def upsert_publish_record(
    drama_id: int, country_code: str, country_name: str, status: str,
    message: str = "", file_path: str = "", remote_id: str = "", target: str = config.PUBLISH_TARGET,
) -> None:
    now = now_iso()
    with session() as conn:
        conn.execute(
            """INSERT INTO publish_records(drama_id, target, country_code, country_name, status,
                                           remote_id, message, file_path, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(drama_id, target, country_code) DO UPDATE SET
                   country_name=excluded.country_name,
                   status=excluded.status,
                   remote_id=CASE WHEN excluded.remote_id<>'' THEN excluded.remote_id ELSE publish_records.remote_id END,
                   message=excluded.message,
                   file_path=CASE WHEN excluded.file_path<>'' THEN excluded.file_path ELSE publish_records.file_path END,
                   updated_at=excluded.updated_at""",
            (drama_id, target, country_code, country_name, status, remote_id, message, file_path, now, now),
        )


def list_publish_records(drama_id: int | None = None) -> list[dict]:
    with session() as conn:
        if drama_id:
            rows = conn.execute(
                "SELECT * FROM publish_records WHERE drama_id=? ORDER BY country_code", (drama_id,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM publish_records ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def publish_summary() -> dict:
    """按国家统计：总数 / 已发布 / 待发布 / 失败。"""
    with session() as conn:
        drama_ids = [r["id"] for r in conn.execute("SELECT id FROM dramas").fetchall()]
        records = [dict(r) for r in conn.execute("SELECT * FROM publish_records").fetchall()]
    total = len(drama_ids)
    by_key: dict[tuple[int, str], dict] = {(r["drama_id"], r["country_code"]): r for r in records}
    summary = []
    for c in config.PUBLISH_COUNTRIES:
        published = pending = failed = 0
        for did in drama_ids:
            rec = by_key.get((did, c["code"]))
            if rec is None or rec["status"] in ("pending", "exported"):
                pending += 1
            elif rec["status"] == "published":
                published += 1
            else:
                failed += 1
        summary.append({**c, "total": total, "published": published, "pending": pending, "failed": failed})
    return {"target": config.PUBLISH_TARGET, "countries": summary, "total_dramas": total}
