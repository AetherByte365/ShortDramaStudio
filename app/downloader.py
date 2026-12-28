# -*- coding: utf-8 -*-
"""HLS / m3u8 与直链视频下载器。

流程与参考程序（FlickReels / ShortMax 客户端）一致：
    解析 m3u8 → 选清晰度 → 并发下载分片 → AES-128 解密 → ffmpeg 合并为 MP4
没有 ffmpeg 时自动降级为「解密后 TS 直接拼接」，文件仍可用播放器打开。

同时维护下载任务表（download_tasks）与分集状态（episodes.download_status）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import config, db, fileops, scrapers
from .http import RETRY_STATUSES, _retry_after_seconds, backoff_sleep, make_client, resolve_proxy
from .utils import (convert_to_jpeg, dedupe_keep_order, ensure_cover_jpeg, image_kind, json_loads,
                    normalize_media_url, now_iso, safe_filename)

log = logging.getLogger("drama.downloader")

ProgressCb = Callable[[int, int], Awaitable[None] | None]

# 单集最大尝试次数：只要一集下载不下来，就刷新播放地址重复下载，最多 7 次；
# 7 次后仍失败则跳过该集继续下载后续分集/其他剧，并在任务里标记为「失败项目」写明集数。
MAX_EP_ATTEMPTS = 7


def _format_ep_nos(nums: list[int], limit: int = 10) -> str:
    """把集号格式化成「第 12、15 集」或连续段「第 11–72 集」；片段过多时只列前 limit 段并注明总集数。"""
    uniq = sorted({int(n) for n in nums if int(n) > 0})
    if not uniq:
        return "若干分集"
    ranges: list[tuple[int, int]] = []
    start = prev = uniq[0]
    for n in uniq[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append((start, prev))
            start = prev = n
    ranges.append((start, prev))

    def one(a: int, b: int) -> str:
        return f"第 {a} 集" if a == b else f"第 {a}–{b} 集"

    parts = [one(a, b) for a, b in ranges]
    if len(parts) <= limit:
        return "、".join(parts)
    return "、".join(parts[:limit]) + f" 等共 {len(uniq)} 集"


# 会员/付费/锁定类提示关键词：用于把「未解锁」统一改写为「无法下载」
_PAID_HINTS = ("会员", "付费", "vip", "解锁", "coin", "paid", "purchase", "登录", "login", "购买", "金币", "锁定", "锁")


def _blocked_reason(reason: str) -> str:
    """把适配器返回的无法播放原因规范化为失败原因（会员/付费类明确标注）。"""
    r = str(reason or "").strip()
    if r.startswith("会员/付费"):
        return r[:300]
    low = r.lower()
    if any(k in low for k in _PAID_HINTS):
        return "会员/付费视频，无法下载" + (f"（{r[:120]}）" if r else "")
    return r[:200] or "源站未提供播放地址，无法下载"


_JPEG_SOI = b"\xff\xd8\xff"
_JPEG_EOI = b"\xff\xd9"


def _intro_issue(intro: Path) -> str:
    """检查 简介.txt 是否存在、可读、为有效 UTF-8 文本且内容非空；通过返回空字符串。"""
    try:
        if not intro.is_file():
            return "简介.txt 未下载"
        if intro.stat().st_size <= 0:
            return "简介.txt 未下载或内容为空"
        raw = intro.read_bytes()
    except OSError:
        return "简介.txt 无法读取"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "简介.txt 已损坏（不是有效的 UTF-8 文本）"
    if not text.strip() or "\x00" in text:
        return "简介.txt 已损坏（内容为空或包含异常字符）"
    return ""


def _cover_decode_ok(cover: Path, settings: dict | None = None) -> bool:
    """用 ffmpeg 实际解码封面首帧；未找到 ffmpeg 时返回 True（由 JPEG 结构检查兜底）。"""
    ffmpeg = find_ffmpeg(settings)
    if not ffmpeg:
        return True
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-v", "error", "-xerror", "-i", str(cover),
             "-frames:v", "1", "-f", "null", "-"],
            capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and not (proc.stderr or b"").strip()


def _cover_issue(cover: Path, settings: dict | None = None) -> str:
    """检查 cover.jpg 是否为完整可解码的 JPEG；通过返回空字符串。"""
    try:
        if not cover.is_file():
            return "cover.jpg 未下载"
        if cover.stat().st_size <= 500:
            return "cover.jpg 未下载或文件过小"
        data = cover.read_bytes()
    except OSError:
        return "cover.jpg 无法读取"
    if image_kind(data[:16]) != "jpeg":
        return "cover.jpg 不是有效 JPEG"
    if not data.startswith(_JPEG_SOI) or _JPEG_EOI not in data[-64:]:
        return "cover.jpg 已损坏（文件不完整，缺少 JPEG 结束标记）"
    if not _cover_decode_ok(cover, settings):
        return "cover.jpg 已损坏（无法解码）"
    return ""


def _materials_issues(folder: Path | None, settings: dict | None = None) -> list[str]:
    """检查剧目文件夹内的 简介.txt 与 cover.jpg 是否已下载且未损坏（内容有效、JPEG 完整可解码）。"""
    if folder is None:
        return ["简介.txt 与 cover.jpg 未下载（缺少保存目录）"]
    issues: list[str] = []
    folder = Path(folder)
    intro_issue = _intro_issue(folder / "简介.txt")
    if intro_issue:
        issues.append(intro_issue)
    cover_issue = _cover_issue(folder / "cover.jpg", settings)
    if cover_issue:
        issues.append(cover_issue)
    return issues


def _task_scope_episodes(task: dict, all_eps: list[dict]) -> tuple[list[dict], bool]:
    """返回任务覆盖的分集范围，以及是否整剧任务。"""
    raw = task.get("full_scope")
    full = True if raw is None or str(raw).strip() == "" else bool(int(raw))
    if full:
        return all_eps, True
    ids = {int(x) for x in (task.get("ep_ids") or [])}
    return [e for e in all_eps if int(e["id"]) in ids], False


def _build_incomplete_details(task: dict) -> tuple[list[dict], int, int, list[dict], list[str], Path | None]:
    """按「全集 + 简介 + 封面」规则计算任务的未完成明细。

    返回 (details, done_count, total_count, incomplete_episodes, material_issues, folder)。
    details 中分集的 ep_id>0；简介/封面缺失用 ep_id=0、label='封面/简介' 表示。
    """
    drama = db.get_drama(int(task["drama_id"])) if task.get("drama_id") else None
    settings = db.get_settings()
    raw_dir = str(task.get("download_dir") or "").strip()
    folder = Path(raw_dir) if raw_dir else (resolve_drama_folder(drama, settings=settings) if drama else None)
    all_eps = db.list_episodes(int(task["drama_id"])) if task.get("drama_id") else []
    scope, _full = _task_scope_episodes(task, all_eps)
    incomplete = [e for e in scope if e.get("download_status") != "done"]
    details: list[dict] = []
    for e in incomplete:
        err = str(e.get("error") or "").strip()
        if not err:
            err = "未下载完成" if e.get("download_status") == "pending" else "下载失败"
        details.append({"ep_id": int(e["id"]), "ep_no": int(e["ep_no"]), "error": err[:200]})
    material = _materials_issues(folder, settings=settings)
    for mi in material:
        details.append({"ep_id": 0, "ep_no": 0, "label": "封面/简介", "error": mi})
    done_n = sum(1 for e in scope if e.get("download_status") == "done")
    return details, done_n, len(scope), incomplete, material, folder


def task_incomplete_details(task: dict) -> list[dict]:
    """供接口层展示：返回任务未完成明细（分集 + 封面/简介）。"""
    details, _done, _total, _inc, _mat, _folder = _build_incomplete_details(task)
    return details


def format_failure_message(details: list[dict], done_n: int, total_n: int = 0) -> str:
    """生成失败项目文案：写清哪一集无法下载 / 终检未通过、是否会员/付费视频、已完成多少集。"""
    ep_items = [d for d in details if int(d.get("ep_id") or 0) > 0]
    mat_items = [d for d in details if int(d.get("ep_id") or 0) <= 0]
    verify_items = [d for d in ep_items if str(d.get("error") or "").startswith("终检未通过")]
    dl_items = [d for d in ep_items if d not in verify_items]
    parts: list[str] = []
    if dl_items:
        nos = [int(d.get("ep_no") or 0) for d in dl_items]
        seg = f"{_format_ep_nos(nos)}无法下载"
        paid_n = sum(1 for d in dl_items if "会员/付费" in str(d.get("error") or ""))
        if paid_n and paid_n == len(dl_items):
            seg += "（会员/付费视频，已跳过）"
        elif paid_n:
            seg += "（含会员/付费视频，已跳过）"
        parts.append(seg)
    if verify_items:
        nos = [int(d.get("ep_no") or 0) for d in verify_items]
        parts.append(f"{_format_ep_nos(nos)}终检未通过（视频文件缺失或损坏）")
    if mat_items:
        parts.append("封面/简介缺失或损坏")
    summary = "失败项目：" + "；".join(parts if parts else ["存在未完成项"])
    if done_n:
        summary += f"；已完成 {done_n} 集" + (f"/{total_n} 集" if total_n else "")
    return summary


def reconcile_finished_tasks() -> dict:
    """启动对账：已结束任务必须「全集 + 简介 + 封面」齐全才算完成，否则改为失败项目并写明未完成明细。

    同时把旧的 done（其实只下了前几集）、partial 任务统一归入失败项目，可被「重试/清除失败项目」处理。
    """
    changed: list[int] = []
    for task in db.list_all_tasks():
        status = str(task.get("status") or "")
        if status not in ("done", "partial", "failed"):
            continue
        tid = int(task["id"])
        details, done_n, total_n, incomplete, _material, _folder = _build_incomplete_details(task)
        if not details:
            target_total = total_n or int(task.get("total") or done_n)
            if (status != "done" or int(task.get("done") or 0) != done_n
                    or int(task.get("locked") or 0) != 0 or int(task.get("failed") or 0) != 0
                    or int(task.get("total") or 0) != target_total or task.get("failed_eps")):
                db.update_task(tid, {
                    "status": "done", "done": done_n, "total": target_total,
                    "failed": 0, "locked": 0, "failed_eps": [],
                    "message": f"完成 {done_n} 集（已含封面与简介）",
                })
                changed.append(tid)
            continue
        msg = format_failure_message(details, done_n, total_n)
        db.update_task(tid, {
            "status": "failed", "done": done_n, "total": total_n or int(task.get("total") or 0),
            "failed": len(incomplete), "locked": 0, "failed_eps": details, "message": msg,
        })
        changed.append(tid)
    return {"total": len(changed), "ids": changed}


def _delete_drama_folder(folder: Path) -> tuple[bool, bool, str]:
    """安全删除剧目文件夹（连同已下载分集、封面、简介、未完成的临时分片）。

    返回 (ok, deleted, message)；ok=False 时保留任务记录以便稍后重试清理。
    """
    try:
        p = Path(folder).expanduser().resolve()
    except OSError as exc:
        return False, False, f"路径无效：{exc}"
    if not p.exists():
        return True, False, "目录不存在"
    try:
        if p.is_symlink() or not p.is_dir():
            return False, False, "不是普通文件夹"
    except OSError as exc:
        return False, False, f"无法访问：{exc}"
    # 安全护栏：拒绝删除盘符根目录、一级目录、项目/数据目录
    try:
        if p == p.parent or p.parent == p.parent.parent:
            return False, False, "拒绝删除顶层目录"
    except OSError:
        pass
    protected = {config.DATA_DIR.resolve(), config.BASE_DIR.resolve(), config.DOWNLOADS_DIR.resolve()}
    if p in protected:
        return False, False, "拒绝删除受保护的目录"
    try:
        entries = list(p.iterdir())
    except OSError as exc:
        return False, False, f"无法读取目录内容：{exc}"
    # 识别剧目目录里的正常文件：分集视频（含未完成的 .part/.tmp 临时分片）、封面、简介
    media_re = re.compile(r"^\d{1,4}\.(mp4|ts|mkv|mov|webm|flv|m4v)(\.part|\.tmp)?$", re.I)
    other_re = re.compile(r"^(简介\.txt|cover\.(jpg|jpeg|png|webp)|\.write_test_[0-9a-f]+\.tmp)$", re.I)
    looks_like_drama = (not entries) or any(
        x.is_file() and (media_re.match(x.name) or other_re.match(x.name))
        for x in entries
    )
    if not looks_like_drama:
        sample = [x.name for x in entries[:5]]
        return False, False, f"文件夹内容不像剧目目录，已拒绝删除（{sample}）"
    try:
        # 用应用自带的系统级删除（不依赖宿主 Python 对 unlink/rmtree 的劫持，见 fileops）
        fileops.remove_tree(p)
    except OSError as exc:
        return False, False, f"删除失败（可能被播放器/资源管理器占用）：{exc}"
    try:
        if p.exists():
            return False, False, "删除后目录仍然存在（可能被占用）"
    except OSError:
        pass
    return True, True, ""


def _norm_path_key(p: Path | str) -> str:
    """路径比较键（绝对化 + 统一大小写），用于判断两个任务是否指向同一本地文件夹。"""
    try:
        rp = Path(p).expanduser().resolve()
    except OSError:
        rp = Path(os.path.abspath(str(p)))
    return os.path.normcase(str(rp))


def _task_folder_path(task: dict, drama: dict | None = None,
                      settings: dict | None = None) -> Path | None:
    """任务对应的本地剧名文件夹：优先任务入队时记录的目录，其次按剧目配置解析。"""
    raw = str(task.get("download_dir") or "").strip()
    if raw:
        try:
            return Path(raw).expanduser().resolve()
        except OSError:
            return Path(raw)
    if drama:
        try:
            return resolve_drama_folder(drama, settings=settings).expanduser().resolve()
        except OSError:
            return None
    return None


def _drama_folder_candidates(task: dict, drama: dict | None,
                             settings: dict | None = None) -> list[Path]:
    """找出该任务/剧目可能落盘的本地剧名文件夹（任务目录、剧目当前解析目录、已完成分集所在目录）。"""
    out: list[Path] = []
    seen: set[str] = set()

    def add(p: Path | None) -> None:
        if p is None:
            return
        try:
            rp = Path(p).expanduser().resolve()
        except OSError:
            rp = Path(os.path.abspath(str(p)))
        key = _norm_path_key(rp)
        if key not in seen:
            seen.add(key)
            out.append(rp)

    add(_task_folder_path(task, drama, settings))
    if drama:
        try:
            add(resolve_drama_folder(drama, settings=settings))
        except OSError:
            pass
        did = int(drama.get("id") or 0)
        if did:
            try:
                eps = db.list_episodes(did)
            except Exception:  # noqa: BLE001
                eps = []
            for e in eps:
                fp = str(e.get("file_path") or "").strip()
                if not fp:
                    continue
                try:
                    add(config.resolve_stored_file(fp).parent)
                except OSError:
                    continue
    return out


def _reset_episodes_in_folder(drama_id: int, folder: Path) -> list[int]:
    """把文件位于已删除文件夹内的分集重置为待下载，返回被重置的分集 id 列表。"""
    if not drama_id:
        return []
    folder_key = _norm_path_key(folder)
    reset_ids: list[int] = []
    try:
        eps = db.list_episodes(drama_id)
    except Exception:  # noqa: BLE001
        return []
    for ep in eps:
        fp = str(ep.get("file_path") or "").strip()
        if not fp:
            continue
        try:
            parent_key = _norm_path_key(config.resolve_stored_file(fp).parent)
        except OSError:
            continue
        if parent_key == folder_key:
            db.update_episode(int(ep["id"]), {
                "download_status": "pending", "file_path": "", "file_size": 0,
                "downloaded_at": None, "error": "", "play_url": "",
            })
            reset_ids.append(int(ep["id"]))
    return reset_ids


class CanceledError(Exception):
    pass


class HlsError(Exception):
    pass


class HttpStatusError(HlsError):
    """上游返回了非 2xx 状态码。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class UrlExpiredError(HlsError):
    """上游返回 401/403/404/410：通常是签名/播放地址过期或已失效，需要重新解析播放地址。"""


# ----------------------------------------------------------------------------
# ffmpeg 探测
# ----------------------------------------------------------------------------
_FFMPEG_WORKS_CACHE: dict[str, bool] = {}


def _ffmpeg_works(path: str) -> bool:
    """真正跑一次 -version，避免拿到损坏/被锁定的同名文件；结果按路径缓存（避免每集重复起子进程）。"""
    cached = _FFMPEG_WORKS_CACHE.get(path)
    if cached is not None:
        return cached
    try:
        proc = subprocess.run(
            [path, "-hide_banner", "-version"], capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ok = proc.returncode == 0 and b"ffmpeg version" in (proc.stdout or b"").lower()
    except (OSError, subprocess.SubprocessError):
        ok = False
    if ok:
        _FFMPEG_WORKS_CACHE[path] = True
    return ok


def find_ffmpeg(settings: dict | None = None) -> str | None:
    settings = settings or db.get_settings()
    candidates: list[str] = []
    if settings.get("ffmpeg_path"):
        candidates.append(str(settings["ffmpeg_path"]))
    if os.environ.get("FFMPEG_PATH"):
        candidates.append(os.environ["FFMPEG_PATH"])
    for name in ("ffmpeg.exe", "ffmpeg"):
        candidates.append(str(config.BIN_DIR / name))
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(which)
    for c in candidates:
        if c and Path(c).is_file() and _ffmpeg_works(c):
            return c
    return None


_FFPROBE_CACHE: dict[str, str] = {}


def find_ffprobe(settings: dict | None = None) -> str | None:
    """优先找 ffprobe（与 ffmpeg 同目录、bin 目录或 PATH）。"""
    settings = settings or db.get_settings()
    ffmpeg = find_ffmpeg(settings)
    cache_key = str(ffmpeg or "") + "|" + str(config.BIN_DIR)
    cached = _FFPROBE_CACHE.get(cache_key)
    if cached and Path(cached).is_file():
        return cached
    candidates: list[str] = []
    for base in ([Path(ffmpeg).parent] if ffmpeg else []) + [config.BIN_DIR]:
        candidates.extend([str(base / "ffprobe.exe"), str(base / "ffprobe")])
    which = shutil.which("ffprobe")
    if which:
        candidates.append(which)
    for c in candidates:
        if c and Path(c).is_file():
            _FFPROBE_CACHE[cache_key] = c
            return c
    return None


async def verify_video_file_async(path: Path, settings: dict | None = None,
                                  deep: bool = False) -> tuple[bool, str]:
    """异步校验产物视频流（放到线程里跑 ffprobe/ffmpeg，避免阻塞事件循环拖慢其他并行分集/剧目）。"""
    return await asyncio.to_thread(verify_video_file, path, settings, deep)


def verify_video_file(path: Path, settings: dict | None = None,
                      deep: bool = False) -> tuple[bool, str]:
    """用 ffprobe / ffmpeg 校验产物确实存在视频流，防止把纯音频或垃圾文件标记为完成。

    deep=True 时额外对整段视频做解复用检查（-c copy -f null），能发现被截断或数据损坏的文件；
    用于任务收尾「终检」，下载过程中的单集校验仍用快速模式。
    """
    if not path or not path.is_file():
        return False, "输出文件不存在"
    try:
        size = path.stat().st_size
    except OSError as exc:
        return False, f"输出文件无法访问：{exc}"
    if size < 1024:
        return False, "输出文件过小（<1KB），疑似无效内容"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    ffprobe = find_ffprobe(settings)
    ffmpeg = find_ffmpeg(settings)
    if ffprobe:
        try:
            proc = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_type,codec_name", "-of", "json", str(path)],
                capture_output=True, timeout=30, creationflags=flags,
            )
            import json as _json
            data = _json.loads(proc.stdout.decode("utf-8", "ignore") or "{}")
            streams = data.get("streams") or []
            if proc.returncode == 0 and any(s.get("codec_type") == "video" for s in streams):
                pass
            else:
                return False, "输出文件中没有视频流（ffprobe 仅检测到音频或无法解析）"
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            log.warning("ffprobe 校验异常，改用 ffmpeg 检查：%s", exc)
            ffprobe = None
    if not ffprobe:
        if ffmpeg:
            try:
                proc = subprocess.run(
                    [ffmpeg, "-hide_banner", "-i", str(path)],
                    capture_output=True, timeout=30, creationflags=flags,
                )
                text = (proc.stderr or b"").decode("utf-8", "ignore")
                if " Video:" not in text:
                    return False, "输出文件中没有视频流（ffmpeg 未识别到 Video 流）"
            except (OSError, subprocess.SubprocessError) as exc:
                return False, f"无法校验输出文件编码：{exc}"
        else:
            # 没有 ffmpeg/ffprobe 时仅做基础容器魔数检查
            try:
                with open(path, "rb") as f:
                    head = f.read(16)
            except OSError as exc:
                return False, f"输出文件无法读取：{exc}"
            if head[:4] != b"\x1aE\xdf\xa3" and head[4:8] not in (b"ftyp",) and b"\x47" not in head[:2]:
                return False, "无 ffprobe 可用且文件头不是有效 MP4/MKV/TS 容器"
    if deep and ffmpeg:
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-v", "error", "-xerror", "-i", str(path),
                 "-map", "0:v:0", "-c", "copy", "-f", "null", "-"],
                capture_output=True, timeout=300, creationflags=flags,
            )
        except subprocess.TimeoutExpired:
            return False, "视频文件校验超时（读取过慢或文件异常）"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"视频文件校验失败：{exc}"
        err = (proc.stderr or b"").decode("utf-8", "ignore").strip()
        if proc.returncode != 0 or err:
            first = err.splitlines()[0][:160] if err else f"ffmpeg 退出码 {proc.returncode}"
            return False, f"视频流数据损坏（{first}）"
    return True, ""


def verify_episode_output(ep: dict, settings: dict | None = None) -> str:
    """终检单个已下载分集：视频文件存在、大小与记录一致、可解析视频流且整段数据未损坏。

    返回问题描述；空字符串表示通过。用于任务收尾「终检」以及下载前的文件复核。
    """
    fp = str(ep.get("file_path") or "").strip()
    if not fp:
        return "视频文件缺失（未记录保存路径）"
    try:
        p = config.resolve_stored_file(fp)
    except (OSError, ValueError):
        return f"视频文件路径无效：{fp}"
    try:
        st = p.stat()
    except OSError:
        return f"视频文件缺失：{p}"
    if not p.is_file():
        return f"视频文件缺失或不是普通文件：{p}"
    if st.st_size < 1024:
        return f"视频文件已损坏（文件过小：{st.st_size} 字节）"
    try:
        recorded = int(ep.get("file_size") or 0)
    except (TypeError, ValueError):
        recorded = 0
    if recorded > 0 and st.st_size != recorded:
        return (f"视频文件已损坏（记录大小 {recorded} 字节，实际 {st.st_size} 字节，"
                "可能被截断或覆盖）")
    ok, why = verify_video_file(p, settings, deep=True)
    if not ok:
        return f"视频文件已损坏：{why}"
    return ""


async def verify_episode_outputs_async(eps: list[dict], settings: dict | None = None,
                                       concurrency: int = 4) -> dict[int, str]:
    """并行终检一批已下载分集，返回 {ep_id: 问题描述}（只包含未通过的集）。"""
    if not eps:
        return {}
    sem = asyncio.Semaphore(max(1, min(8, int(concurrency or 4))))

    async def one(ep: dict) -> tuple[int, str]:
        async with sem:
            try:
                why = await asyncio.to_thread(verify_episode_output, ep, settings)
            except Exception as exc:  # noqa: BLE001 终检异常一律视为未通过
                why = f"终检异常：{exc}"
            return int(ep["id"]), why

    rows = await asyncio.gather(*(one(e) for e in eps))
    return {eid: why for eid, why in rows if why}


# ----------------------------------------------------------------------------
# m3u8 解析
# ----------------------------------------------------------------------------
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _parse_attrs(text: str) -> dict[str, str]:
    return {k: v.strip().strip('"') for k, v in _ATTR_RE.findall(text)}


def _choose_variant(text: str, playlist_url: str, quality: str = "best") -> str:
    lines = text.splitlines()
    variants: list[tuple[int, int, str]] = []
    for i, ln in enumerate(lines):
        if ln.strip().startswith("#EXT-X-STREAM-INF"):
            attrs = _parse_attrs(ln.split(":", 1)[1] if ":" in ln else "")
            url = ""
            for nxt in lines[i + 1:]:
                if nxt.strip() and not nxt.strip().startswith("#"):
                    url = urljoin(playlist_url, nxt.strip())
                    break
            if not url:
                continue
            try:
                bw = int(attrs.get("BANDWIDTH") or attrs.get("AVERAGE-BANDWIDTH") or 0)
            except ValueError:
                bw = 0
            height = 0
            m = re.match(r"(\d+)x(\d+)", attrs.get("RESOLUTION") or "")
            if m:
                w, h = int(m.group(1)), int(m.group(2))
                height = min(w, h) if w > h else h  # 竖屏短剧按长边算
            variants.append((bw, height, url))
    if not variants:
        return playlist_url
    if quality in ("1080", "720", "480", "360"):
        target = int(quality)
        fit = [v for v in variants if v[1] and v[1] <= target]
        if fit:
            return max(fit, key=lambda v: v[0])[2]
        return min(variants, key=lambda v: v[0])[2]
    return max(variants, key=lambda v: v[0])[2]


def parse_media_playlist(text: str, playlist_url: str) -> dict:
    """解析媒体播放列表，返回 {segments: [{url, seq, key}], map_url}。"""
    if not text.lstrip().startswith("#EXTM3U"):
        raise HlsError("播放地址返回的不是 m3u8 清单（可能已过期或需要鉴权）")
    if "#EXT-X-BYTERANGE" in text:
        raise HlsError("暂不支持 EXT-X-BYTERANGE 单文件分片")
    lines = [ln.strip() for ln in text.splitlines()]
    media_seq = 0
    current_key: dict | None = None
    key_cache: dict[str, dict] = {}
    map_url = ""
    segments: list[dict] = []
    for ln in lines:
        if not ln:
            continue
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_seq = int(ln.split(":", 1)[1].strip())
            except ValueError:
                media_seq = 0
        elif ln.startswith("#EXT-X-KEY:"):
            attrs = _parse_attrs(ln.split(":", 1)[1] if ":" in ln else "")
            method = attrs.get("METHOD", "NONE").upper()
            if method == "NONE":
                current_key = None
            elif method == "AES-128":
                uri = attrs.get("URI")
                if not uri:
                    raise HlsError("AES-128 密钥缺少 URI")
                uri = urljoin(playlist_url, uri)
                if uri not in key_cache:
                    key_cache[uri] = {"method": "AES-128", "uri": uri, "iv": attrs.get("IV")}
                current_key = key_cache[uri]
            else:
                raise HlsError(f"不支持的加密方式：{method}")
        elif ln.startswith("#EXT-X-MAP:"):
            attrs = _parse_attrs(ln.split(":", 1)[1] if ":" in ln else "")
            if attrs.get("URI"):
                map_url = urljoin(playlist_url, attrs["URI"])
        elif ln.startswith("#"):
            continue
        else:
            seg_url = urljoin(playlist_url, ln)
            segments.append({"url": seg_url, "seq": media_seq + len(segments), "key": current_key})
    if not segments:
        raise HlsError("m3u8 中没有分片")
    return {"segments": segments, "map_url": map_url}


def _aes128_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    out = dec.update(data) + dec.finalize()
    if out:
        pad = out[-1]
        if 1 <= pad <= 16 and out[-pad:] == bytes([pad]) * pad:
            out = out[:-pad]
    return out


def _iv_from(key: dict, seq: int) -> bytes:
    iv_hex = key.get("iv")
    if iv_hex:
        h = iv_hex[2:] if iv_hex.lower().startswith("0x") else iv_hex
        try:
            return bytes.fromhex(h.rjust(32, "0"))[-16:]
        except ValueError:
            pass
    return seq.to_bytes(16, "big")


# ----------------------------------------------------------------------------
# 下载实现
# ----------------------------------------------------------------------------
RESUME_ROOT = config.TMP_DIR / "hls_resume"


def _resume_dir(dest_stem: Path) -> Path:
    """按目标文件路径生成稳定的断点续传目录（同一集重试时复用已下载分片）。"""
    key = hashlib.sha1(str(dest_stem.resolve()).encode("utf-8")).hexdigest()[:16]
    return RESUME_ROOT / key


def cleanup_stale_tmp(max_age_hours: float = 72.0) -> None:
    """清理超过指定时长未再更新的断点续传分片目录（服务启动时调用）。"""
    try:
        if not RESUME_ROOT.is_dir():
            return
        cutoff = time.time() - max_age_hours * 3600
        for d in RESUME_ROOT.iterdir():
            try:
                if d.is_dir() and d.stat().st_mtime < cutoff:
                    fileops.remove_tree(d, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        pass


async def _fetch_bytes(client: httpx.AsyncClient, url: str, headers: dict, attempts: int = 5,
                       timeout: float = 40.0) -> bytes:
    """下载一个小文件（m3u8 / 密钥 / 分片），带指数退避 + 抖动重试。

    - 401/403/404/410 立即抛 UrlExpiredError（交给上层重新解析播放地址，不做无意义重试）；
    - 429/5xx 与网络异常自动退避重试，429/503 尊重 Retry-After。
    """
    attempts = max(1, int(attempts))
    last: Exception | None = None
    for i in range(attempts):
        try:
            resp = await client.get(url, headers=headers, timeout=timeout)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last = exc
            if i < attempts - 1:
                await backoff_sleep(i, base_delay=0.7)
            continue
        status = resp.status_code
        if status in (200, 206):
            if resp.content:
                return resp.content
            last = HlsError("响应内容为空")
        elif status in (401, 403, 404, 410):
            raise UrlExpiredError(f"下载失败 {url[:120]}：HTTP {status}")
        elif status in RETRY_STATUSES:
            last = HttpStatusError(f"下载失败 {url[:120]}：HTTP {status}", status)
            if i < attempts - 1:
                await backoff_sleep(i, base_delay=0.8, retry_after=_retry_after_seconds(resp))
            continue
        else:
            raise HttpStatusError(f"下载失败 {url[:120]}：HTTP {status}", status)
        if i < attempts - 1:
            await backoff_sleep(i, base_delay=0.7)
    raise HlsError(f"下载失败 {url[:120]}（已重试 {attempts} 次）：{last}")


async def _download_direct(client: httpx.AsyncClient, url: str, dest_stem: Path, headers: dict,
                           progress: ProgressCb | None = None, cancel: asyncio.Event | None = None,
                           attempts: int = 4) -> Path:
    """直链 MP4 下载：支持断点续传（.part + Range）、进度校验与退避重试。"""
    dest = dest_stem.with_suffix(".mp4")
    part = dest.with_suffix(".mp4.part")
    attempts = max(1, int(attempts))
    last: Exception | None = None
    for i in range(attempts):
        if cancel is not None and cancel.is_set():
            raise CanceledError()
        existing = part.stat().st_size if part.exists() else 0
        req_headers = dict(headers or {})
        if existing > 0:
            req_headers["Range"] = f"bytes={existing}-"
        try:
            async with client.stream("GET", url, headers=req_headers,
                                     timeout=httpx.Timeout(60.0, connect=20.0)) as resp:
                st = resp.status_code
                if st in (401, 403, 404, 410):
                    fileops.remove_file(part)
                    raise UrlExpiredError(f"直链下载失败：HTTP {st}")
                if st not in (200, 206):
                    if st in RETRY_STATUSES and i < attempts - 1:
                        last = HttpStatusError(f"直链下载失败：HTTP {st}", st)
                        await backoff_sleep(i, base_delay=0.8, retry_after=_retry_after_seconds(resp))
                        continue
                    raise HttpStatusError(f"直链下载失败：HTTP {st}", st)
                if st == 200 and existing > 0:
                    # 服务端不支持 Range，从头下载
                    existing = 0
                    fileops.remove_file(part)
                total = 0
                cl = resp.headers.get("content-length")
                if cl and str(cl).isdigit():
                    total = int(cl) + existing
                done = existing
                with open(part, "ab" if existing else "wb") as f:
                    async for chunk in resp.aiter_bytes(512 * 1024):
                        if cancel is not None and cancel.is_set():
                            raise CanceledError()
                        if not chunk:
                            continue
                        f.write(chunk)
                        done += len(chunk)
                        if progress and total:
                            _emit(progress, min(done, total), total)
                size = part.stat().st_size
                if total and size < total:
                    last = HlsError(f"直链下载不完整：{size}/{total} 字节")
                elif size < 1024:
                    fileops.remove_file(part)
                    last = HlsError("直链下载内容为空")
                else:
                    part.replace(dest)
                    if progress:
                        _emit(progress, 1, 1)
                    return dest
        except CanceledError:
            fileops.remove_file(part)
            raise
        except UrlExpiredError:
            raise
        except (httpx.HTTPError, httpx.TimeoutException, OSError) as exc:
            last = exc
        if i < attempts - 1:
            await backoff_sleep(i, base_delay=0.8)
    raise HlsError(f"直链下载失败（已重试 {attempts} 次）：{last}")


async def _download_hls(client: httpx.AsyncClient, url: str, dest_stem: Path, headers: dict,
                        settings: dict, progress: ProgressCb | None = None,
                        cancel: asyncio.Event | None = None) -> Path:
    """HLS 下载：分片并发 + 重试退避 + 断点续传（失败重来时跳过已完成分片）+ AES-128 解密 + ffmpeg 合并。"""
    text = (await _fetch_bytes(client, url, headers)).decode("utf-8", "ignore")
    media_url = _choose_variant(text, url, str(settings.get("quality") or "best"))
    if media_url != url:
        text = (await _fetch_bytes(client, media_url, headers)).decode("utf-8", "ignore")
    parsed = parse_media_playlist(text, media_url)
    segments: list[dict] = parsed["segments"]
    total = len(segments)

    resume = _resume_dir(dest_stem)
    resume.mkdir(parents=True, exist_ok=True)
    meta = {"urls": [s["url"] for s in segments], "map": parsed.get("map_url") or ""}
    meta_file = resume / "meta.json"
    try:
        old_meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else None
    except (OSError, ValueError):
        old_meta = None
    if old_meta != meta:
        for p in resume.glob("seg_*.ts*"):
            fileops.remove_file(p)
        fileops.remove_file(resume / "init.bin")
        meta_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    def seg_path(idx: int) -> Path:
        return resume / f"seg_{idx:05d}.ts"

    try:
        # 1) 密钥（并发拉取，带重试）
        key_bytes: dict[str, bytes] = {}
        key_uris = dedupe_keep_order([s["key"]["uri"] for s in segments if s.get("key") and s["key"].get("uri")])
        if key_uris:
            fetched_keys = await asyncio.gather(*(
                _fetch_bytes(client, ku, headers, attempts=5) for ku in key_uris
            ))
            for ku, kb in zip(key_uris, fetched_keys):
                if len(kb) != 16:
                    raise HlsError("AES-128 密钥长度不是 16 字节")
                key_bytes[ku] = kb

        # 2) init 分片（fMP4），已下载则复用
        init_bytes = b""
        if parsed.get("map_url"):
            init_file = resume / "init.bin"
            if init_file.is_file() and init_file.stat().st_size > 0:
                init_bytes = init_file.read_bytes()
            else:
                init_bytes = await _fetch_bytes(client, parsed["map_url"], headers, attempts=5)
                init_file.write_bytes(init_bytes)

        # 3) 并发下载 + 解密；已存在且校验通过的分片直接复用（断点续传）
        done = 0
        last_emit = 0.0
        lock = asyncio.Lock()
        pending: list[tuple[int, dict]] = []
        for idx, seg in enumerate(segments):
            p = seg_path(idx)
            if p.is_file() and p.stat().st_size >= 188:
                try:
                    ok = _is_valid_segment(p.read_bytes())
                except OSError:
                    ok = False
                if ok:
                    done += 1
                    continue
                fileops.remove_file(p)
            pending.append((idx, seg))
        if progress and done:
            _emit(progress, done, total)

        sem = asyncio.Semaphore(max(1, int(settings.get("segment_concurrency") or 8)))

        async def fetch_one(idx: int, seg: dict) -> None:
            nonlocal done, last_emit
            if cancel is not None and cancel.is_set():
                raise CanceledError()
            async with sem:
                if cancel is not None and cancel.is_set():
                    raise CanceledError()
                data = await _fetch_bytes(client, seg["url"], headers, attempts=5)
                key = seg.get("key")
                if key:
                    data = _aes128_decrypt(data, key_bytes[key["uri"]], _iv_from(key, seg["seq"]))
                if not _is_valid_segment(data):
                    preview = repr(data[:20])
                    raise HlsError(
                        f"分片不是有效的 TS/fMP4 视频数据（文件头 {preview}）。"
                        "源站可能使用了私有加密封装（非标准 AES-128 HLS），已中止下载以免生成只有声音或打不开的坏文件"
                    )
                if cancel is not None and cancel.is_set():
                    raise CanceledError()
                target = seg_path(idx)
                tmp = target.with_suffix(".ts.tmp")
                tmp.write_bytes(data)
                tmp.replace(target)
            async with lock:
                done += 1
                if progress and (done == total or time.monotonic() - last_emit > 0.4):
                    last_emit = time.monotonic()
                    _emit(progress, done, total)

        if pending:
            tasks = [asyncio.create_task(fetch_one(i, seg)) for i, seg in pending]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
        seg_paths = [seg_path(i) for i in range(total)]
        missing = [i + 1 for i, p in enumerate(seg_paths) if not p.is_file()]
        if missing:
            raise HlsError(f"仍有 {len(missing)} 个分片未下载完成（如第 {missing[:6]} 片）")

        # 4) 合并（所有分片已齐；合并失败说明分片数据本身有问题，清掉断点避免反复复用坏分片）
        try:
            out = await _merge_segments(seg_paths, init_bytes, dest_stem, settings)
        except Exception:
            fileops.remove_tree(resume, ignore_errors=True)
            raise
        fileops.remove_tree(resume, ignore_errors=True)
        return out
    except UrlExpiredError:
        # 地址过期：保留已下载分片，上层重新解析地址后若清单一致可继续续传
        raise
    except CanceledError:
        raise


def _emit(progress: ProgressCb, done: int, total: int) -> None:
    try:
        res = progress(done, total)
        if asyncio.iscoroutine(res):
            asyncio.create_task(res)
    except Exception:  # noqa: BLE001
        pass


def _is_valid_segment(data: bytes) -> bool:
    """校验分片（解密后）是标准 MPEG-TS（0x47 同步头）或 fMP4（ftyp/styp/moof box）。"""
    if not data or len(data) < 188:
        return False
    if data[0] == 0x47:
        return True
    if data[4:8] in (b"ftyp", b"styp", b"moof", b"sidx"):
        return True
    return False


def _concat_ts(seg_paths: list[Path], init_bytes: bytes, dest: Path) -> None:
    with open(dest, "wb") as out:
        if init_bytes:
            out.write(init_bytes)
        for p in seg_paths:
            with open(p, "rb") as f:
                shutil.copyfileobj(f, out, 1024 * 1024)


async def _run_ffmpeg(ffmpeg: str, args: list[str], timeout: int = 1800) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "ffmpeg 超时"
    return proc.returncode or 0, (stderr or b"").decode("utf-8", "ignore")[-500:]


async def _merge_segments(seg_paths: list[Path], init_bytes: bytes, dest_stem: Path,
                          settings: dict) -> Path:
    first_head = seg_paths[0].open("rb").read(12) if seg_paths else b""
    is_fmp4 = bool(init_bytes) or first_head[4:8] in (b"ftyp", b"styp", b"moof")
    ffmpeg = find_ffmpeg(settings)
    if ffmpeg:
        # TS 用 mpegts 解复用；fMP4 用 init + m4s 拼接为 mp4 容器输入
        joined = dest_stem.with_suffix(".joined.mp4" if is_fmp4 else ".joined.ts")
        _concat_ts(seg_paths, init_bytes, joined)
        out = dest_stem.with_suffix(".mp4")
        for extra in (["-bsf:a", "aac_adtstoasc"], []):
            args = ["-hide_banner", "-loglevel", "error", "-y"]
            if not is_fmp4:
                args += ["-f", "mpegts"]
            # 强制要求视频流：没有视频流时直接失败，绝不再把纯音频文件当作正片
            args += ["-i", str(joined), "-map", "0:v:0", "-map", "0:a?",
                     "-c", "copy", "-movflags", "+faststart", *extra, str(out)]
            code, err = await _run_ffmpeg(ffmpeg, args)
            if code == 0 and out.exists() and out.stat().st_size > 1024:
                ok, why = await verify_video_file_async(out, settings)
                if ok:
                    fileops.remove_file(joined)
                    return out
                log.warning("ffmpeg 输出未通过视频流校验：%s", why)
            else:
                log.warning("ffmpeg 合并失败（%s）：%s", extra or "no-bsf", err)
        fileops.remove_file(joined)
        fileops.remove_file(out)
        raise HlsError("合并后的文件未包含有效视频流（源站分片可能为私有加密数据或音频流）")
    # 降级：直接拼接 TS（仅限已通过 TS 魔数校验的分片）
    if is_fmp4:
        raise HlsError("fMP4 分片合并需要 ffmpeg，但当前未找到可用的 ffmpeg")
    out_ts = dest_stem.with_suffix(".ts")
    _concat_ts(seg_paths, init_bytes, out_ts)
    if out_ts.stat().st_size < 1024:
        raise HlsError("合并后的视频为空")
    return out_ts


async def _looks_like_hls(client: httpx.AsyncClient, url: str, headers: dict) -> bool:
    """地址不带 .m3u8 后缀时，嗅探开头是否为 #EXTM3U。"""
    try:
        async with client.stream("GET", url, headers={**headers, "Range": "bytes=0-1023"}, timeout=20) as resp:
            if resp.status_code not in (200, 206):
                return False
            buf = b""
            async for chunk in resp.aiter_bytes(1024):
                buf += chunk
                if len(buf) >= 512:
                    break
            return buf.lstrip()[:7] == b"#EXTM3U"
    except httpx.HTTPError:
        return False


async def download_media(client: httpx.AsyncClient, url: str, dest_stem: Path, headers: dict | None,
                         settings: dict, progress: ProgressCb | None = None,
                         cancel: asyncio.Event | None = None, force_hls: bool | None = None) -> Path:
    """按地址类型分发到 HLS 或直链下载，返回最终文件路径。

    force_hls 为适配器明确告知的类型（部分站点直链不带 .m3u8 后缀）；
    未指定且地址后缀不明显时，自动嗅探响应开头是否为 #EXTM3U。
    """
    url = normalize_media_url(url)
    headers = {k: v for k, v in (headers or {}).items() if v}
    dest_stem.parent.mkdir(parents=True, exist_ok=True)
    is_hls = force_hls if force_hls is not None else (".m3u8" in url.lower())
    if not is_hls:
        tail = urlsplit(url).path.rsplit("/", 1)[-1]
        if "." not in tail:
            is_hls = await _looks_like_hls(client, url, headers)
    out: Path
    if is_hls:
        out = await _download_hls(client, url, dest_stem, headers, settings, progress, cancel)
    else:
        out = await _download_direct(client, url, dest_stem, headers, progress, cancel)
    ok, why = await verify_video_file_async(out, settings)
    if not ok:
        # 失败时清掉本次生成的无效文件，绝不让它留在目录里或写进 done 状态
        for candidate in {out, dest_stem.with_suffix(".mp4"), dest_stem.with_suffix(".ts")}:
            try:
                fileops.remove_file(candidate)
            except OSError:
                pass
        raise HlsError(f"下载结果校验失败：{why}，已自动清理无效文件")
    return out


async def download_with_ytdlp(drama: dict, episode: dict, resolved: dict, dest_stem: Path,
                              settings: dict, cancel: asyncio.Event | None = None,
                              progress: ProgressCb | None = None) -> Path:
    """用 yt-dlp 下载转载源（YouTube / Dailymotion）公开流，产物仍走 ffprobe 视频流校验。

    与原站 HLS 链路不同：YouTube/Dailymotion 的流签名与分片协议由 yt-dlp 处理，
    这里只负责调度、进度回写、断点续传参数与最终有效性校验。
    """
    import yt_dlp

    source = drama.get("source_url") or resolved.get("url") or ""
    if not source:
        raise HlsError("缺少转载源地址")
    outdir = dest_stem.parent
    outdir.mkdir(parents=True, exist_ok=True)
    collected: dict[str, str] = {"path": ""}
    hook_state = {"last": 0.0}

    def hook(d: dict) -> None:
        if cancel is not None and cancel.is_set():
            raise CanceledError()
        if d.get("status") == "finished":
            collected["path"] = d.get("filename") or ""
        elif d.get("status") == "downloading":
            tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if progress and tot and time.monotonic() - hook_state["last"] > 0.4:
                hook_state["last"] = time.monotonic()
                _emit(progress, d.get("downloaded_bytes", 0), tot)

    proxy = resolve_proxy(settings)
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "format": "best[ext=mp4]/best",
        "outtmpl": str(dest_stem) + ".%(ext)s",
        "progress_hooks": [hook],
        "noplaylist": True,
        "concurrent_fragment_downloads": max(1, int(settings.get("segment_concurrency") or 8)),
        "retries": 10,
        "fragment_retries": 10,
        "continuedl": True,
        "noprogress": True,
        "socket_timeout": 30,
    }
    if proxy:
        opts["proxy"] = proxy
    cf = config.DATA_DIR / "youtube_cookies.txt"
    if cf.is_file():
        opts["cookiefile"] = str(cf)

    def _run() -> None:
        with yt_dlp.YoutubeDL(opts) as y:
            y.download([source])

    last_exc: Exception | None = None
    for attempt in range(2):
        if cancel is not None and cancel.is_set():
            raise CanceledError()
        try:
            await asyncio.get_running_loop().run_in_executor(None, _run)
            last_exc = None
            break
        except CanceledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网络抖动重试一次（yt-dlp 自身有续传）
            last_exc = exc
            if attempt == 0:
                await asyncio.sleep(1.5)
    if last_exc is not None:
        raise HlsError(f"yt-dlp 下载失败（已重试）：{last_exc}")

    path = collected["path"]
    if not path or not Path(path).is_file():
        cands = [p for p in outdir.glob(dest_stem.name + ".*")
                 if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".ts", ".m4v")]
        if cands:
            path = str(cands[0])
    if not path:
        raise HlsError("yt-dlp 下载未生成文件")
    out = Path(path)
    ok, why = await verify_video_file_async(out, settings)
    if not ok:
        fileops.remove_file(out)
        raise HlsError(f"下载结果校验失败：{why}，已自动清理无效文件")
    return out


# ----------------------------------------------------------------------------
# 下载目录与文件路径工具
# ----------------------------------------------------------------------------
def validate_download_dir(raw: str | None) -> str:
    """校验并规范化自定义目录，返回绝对路径字符串；空字符串表示恢复默认。

    会实际创建目录并做一次写探针测试，确保后续下载不会因为权限/路径问题失败。
    """
    s = str(raw or "").strip().strip('"').strip("'")
    if not s:
        return ""
    if "\x00" in s:
        raise ValueError("下载目录路径包含非法字符")
    try:
        p = Path(s).expanduser().resolve()
    except OSError as exc:
        raise ValueError(f"下载目录路径无效：{exc}") from exc
    if p.exists() and not p.is_dir():
        raise ValueError(f"目标路径已存在且不是文件夹：{p}")
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / f".write_test_{uuid.uuid4().hex[:8]}.tmp"
        probe.write_bytes(b"ok")
        fileops.remove_file(probe)
    except OSError as exc:
        raise ValueError(f"下载目录不可写（{p}）：{exc}") from exc
    return str(p)


def _normalize_download_root(raw: str | None, settings: dict | None = None) -> Path:
    """把自定义根目录/全局设置/默认目录统一解析为绝对路径。"""
    custom = str(raw or "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    settings = settings if settings is not None else db.get_settings()
    root_raw = str(settings.get("download_dir") or "").strip()
    return Path(root_raw).expanduser().resolve() if root_raw else config.DOWNLOADS_DIR


def _same_folder_owner_ids(root: Path, folder_name: str, settings: dict | None = None) -> list[int]:
    """找出会与「root/同名文件夹」冲突的剧目 id（包含任务历史目录占位，防止改名后撞目录）。"""
    try:
        settings = settings if settings is not None else db.get_settings()
        default_root = _normalize_download_root("", settings)
        target_key = os.path.normcase(str(root))
        name_key = folder_name.strip().lower()
        base_key = os.path.normcase(str(root / folder_name))
        with db.session() as conn:
            dramas = conn.execute("SELECT id, title, download_dir FROM dramas").fetchall()
            tasks = conn.execute(
                "SELECT DISTINCT drama_id, download_dir FROM download_tasks "
                "WHERE download_dir IS NOT NULL AND TRIM(download_dir)<>''"
            ).fetchall()
        ids: set[int] = set()
        for r in dramas:
            raw = str(r["download_dir"] or "").strip()
            try:
                r_root = _normalize_download_root(raw, settings) if raw else default_root
            except OSError:
                continue
            if os.path.normcase(str(r_root)) != target_key:
                continue
            if safe_filename(str(r["title"] or "untitled"), 120).lower() == name_key:
                ids.add(int(r["id"]))
        for r in tasks:
            if not r["drama_id"]:
                continue
            try:
                t_key = os.path.normcase(str(Path(str(r["download_dir"])).expanduser().resolve()))
            except OSError:
                continue
            if t_key == base_key:
                ids.add(int(r["drama_id"]))
        return sorted(ids)
    except Exception:  # noqa: BLE001
        return []


def _existing_drama_folder(drama_id: int, root: Path) -> Path | None:
    """剧目在当前根目录下已有的保存文件夹（优先磁盘上真实存在的目录，其次任务记录目录）。"""
    if not drama_id:
        return None
    try:
        with db.session() as conn:
            task_rows = conn.execute(
                "SELECT download_dir FROM download_tasks WHERE drama_id=? "
                "AND download_dir IS NOT NULL AND TRIM(download_dir)<>'' ORDER BY id DESC LIMIT 5",
                (drama_id,),
            ).fetchall()
            ep_rows = conn.execute(
                "SELECT file_path FROM episodes WHERE drama_id=? AND download_status='done' "
                "AND file_path IS NOT NULL AND TRIM(file_path)<>'' ORDER BY ep_no LIMIT 300",
                (drama_id,),
            ).fetchall()
    except Exception:  # noqa: BLE001
        return None
    root_key = os.path.normcase(str(root))
    candidates: list[Path] = []
    for r in task_rows:
        try:
            candidates.append(Path(str(r["download_dir"])).expanduser().resolve())
        except OSError:
            continue
    for r in ep_rows:
        try:
            candidates.append(config.resolve_stored_file(r["file_path"]).parent.resolve())
        except OSError:
            continue
    for p in candidates:
        try:
            if os.path.normcase(str(p.parent.resolve())) == root_key and p.is_dir():
                return p
        except OSError:
            continue
    for p in candidates:
        try:
            if os.path.normcase(str(p.parent.resolve())) == root_key:
                return p
        except OSError:
            continue
    return None


def resolve_drama_folder(drama: dict, download_dir: str | None = None,
                         settings: dict | None = None) -> Path:
    """计算一部剧的实际保存文件夹：始终为「<根目录>/<剧名>」。

    - 根目录优先级：显式传入 download_dir > 单剧 download_dir > 全局 settings.download_dir > data/downloads；
    - 无论使用哪个根目录，每部剧都会在其下单独创建以剧名命名的子文件夹，
      子文件夹内放 01.mp4、02.mp4…、简介.txt 和 cover.jpg；
    - 同一根目录下若不同剧目剧名（忽略大小写）相同，只有最早入库的剧目使用原目录，
      其余自动追加「[平台_平台ID]」后缀，避免不同剧集的文件混进同一个文件夹；
    - 已有任务/已下载分集所在文件夹在当前根目录下时优先沿用，避免改名或重跑后目录分裂。
    """
    custom = download_dir if download_dir is not None else str(drama.get("download_dir") or "")
    root = _normalize_download_root(custom, settings)
    if download_dir is None:
        existing = _existing_drama_folder(int(drama.get("id") or 0), root)
        if existing is not None:
            return existing
    title = str(drama.get("title") or drama.get("platform_id") or "untitled")
    name = safe_filename(title, 120)
    owner_ids = _same_folder_owner_ids(root, name, settings)
    if owner_ids:
        current_id = int(drama.get("id") or 0)
        owner_id = min(owner_ids)
        if current_id != owner_id:
            suffix = (
                " ["
                + safe_filename(str(drama.get("platform") or "drama"), 16)
                + "_"
                + safe_filename(str(drama.get("platform_id") or drama.get("id") or "0"), 24)
                + "]"
            )
            budget = max(16, 140 - len(suffix))
            name = safe_filename(title, budget).rstrip(" ._") + suffix
            name = safe_filename(name, 160)
    return root / name


def store_media_path(path: Path) -> str:
    """记录下载文件路径：在 DATA_DIR 内用相对路径（兼容旧数据），否则存绝对路径。"""
    resolved = path.resolve()
    try:
        return str(resolved.relative_to(config.DATA_DIR.resolve())).replace("\\", "/")
    except ValueError:
        return str(resolved)


# ----------------------------------------------------------------------------
# 任务管理
# ----------------------------------------------------------------------------
class DynamicLimiter:
    """可在运行中调整上限的并发闸门（下载数量设置保存后立即生效，无需重启或等待旧任务结束）。"""

    def __init__(self, limit: int = 4) -> None:
        self.limit = max(1, int(limit))
        self.active = 0
        self._waiters: list[asyncio.Future] = []

    async def acquire(self, cancel: asyncio.Event | None = None) -> bool:
        """获取并发槽；若等待期间 cancel 被置位则返回 False（不占用槽位）。"""
        while self.active >= self.limit:
            if cancel is not None and cancel.is_set():
                return False
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            try:
                # 短超时轮询取消事件，避免排队中的任务被取消/暂停后还要等别的任务释放槽位才退出
                await asyncio.wait_for(fut, timeout=0.25 if cancel is not None else None)
            except asyncio.TimeoutError:
                pass
            except BaseException:
                raise
            finally:
                if fut in self._waiters:
                    self._waiters.remove(fut)
            if cancel is not None and cancel.is_set():
                return False
        self.active += 1
        return True

    def release(self) -> None:
        if self.active > 0:
            self.active -= 1
        self._wake()

    def set_limit(self, limit: int) -> None:
        self.limit = max(1, int(limit))
        self._wake()

    def _wake(self) -> None:
        waiters, self._waiters = self._waiters, []
        for fut in waiters:
            if not fut.done():
                fut.set_result(True)


class DownloadManager:
    def __init__(self) -> None:
        self._tasks: dict[int, asyncio.Task] = {}
        self._cancel: dict[int, asyncio.Event] = {}
        self._running: set[int] = set()
        self.paused: bool = False
        self._gate = asyncio.Event()
        self._gate.set()
        # 任务级并发（同时下载多少部剧）：可动态调整；分集并发在 _run_task 中实时读取
        self._limiter = DynamicLimiter(int(config.DEFAULT_SETTINGS["download_concurrency"]))
        self._task_limit = int(config.DEFAULT_SETTINGS["download_concurrency"])
        self.episode_limit = int(config.DEFAULT_SETTINGS["episode_concurrency"])
        self.segment_limit = int(config.DEFAULT_SETTINGS["segment_concurrency"])
        self._settings_applied = False

    def apply_settings(self, settings: dict | None = None) -> dict:
        """应用下载并发设置（任务数 / 每剧分集数）；正在排队的任务立即重新调度。"""
        settings = settings or db.get_settings()
        try:
            task_limit = max(1, min(16, int(settings.get("download_concurrency") or 4)))
        except (TypeError, ValueError):
            task_limit = 4
        try:
            episode_limit = max(1, min(12, int(settings.get("episode_concurrency") or 2)))
        except (TypeError, ValueError):
            episode_limit = 2
        try:
            segment_limit = max(1, min(64, int(settings.get("segment_concurrency") or 12)))
        except (TypeError, ValueError):
            segment_limit = 12
        self._task_limit = task_limit
        self.episode_limit = episode_limit
        self.segment_limit = segment_limit
        self._limiter.set_limit(task_limit)
        self._settings_applied = True
        return {"download_concurrency": task_limit, "episode_concurrency": episode_limit,
                "segment_concurrency": segment_limit}

    # ------------------------------------------------------------------ 入队
    async def enqueue_drama(self, drama_id: int, ep_ids: list[int] | None = None,
                            include_all: bool = False, download_dir: str | None = None,
                            refresh_episodes: bool | None = None, retry_locked: bool = False) -> int:
        drama = db.get_drama(drama_id)
        if not drama:
            raise ValueError("剧目不存在")
        # 防重复入队：同一剧目同时只允许一个排队/运行中的任务，避免重复下载和同一文件被并发写乱
        active = db.get_active_task_for_drama(drama_id)
        if active:
            raise ValueError(f"该剧已有下载任务 #{active['id']} 正在进行中，请等待完成或先取消该任务")
        # 显式传入自定义目录时先校验并持久化到剧目上，后续自动/手动下载同样生效
        if download_dir is not None:
            normalized_dir = validate_download_dir(download_dir)
            db.update_drama(drama_id, {"download_dir": normalized_dir})
            drama["download_dir"] = normalized_dir

        settings = db.get_settings()
        eps = db.list_episodes(drama_id)
        # 整剧下载时始终重新同步一次分集清单（而非仅在清单为空时），避免历史残缺清单只下载前几集；
        # 指定了具体 ep_ids（如单集下载）时沿用原清单，避免多余请求。
        should_refresh = refresh_episodes if refresh_episodes is not None else not bool(ep_ids)
        if not eps or should_refresh:
            try:
                await self._populate_episodes(drama)
            except Exception as exc:  # noqa: BLE001
                log.warning("刷新剧目 %s 分集清单失败，沿用已有分集继续下载：%s", drama_id, exc)
            eps = db.list_episodes(drama_id)
            drama = db.get_drama(drama_id) or drama
        if not eps:
            raise ValueError("该剧还没有分集清单，请先刷新详情")
        # 修复状态漂移：历史标记完成但本地文件已被移动/删除的分集重置为待下载，避免误判「已全部下载」
        missing = db.reset_missing_done_episodes(drama_id)
        if missing:
            log.warning("剧目 %s 有 %s 集标记完成但本地文件丢失，已重置为待下载", drama_id, len(missing))
            eps = db.list_episodes(drama_id)
        target_folder = resolve_drama_folder(drama, settings=settings)
        validate_download_dir(str(target_folder))
        full_scope = not bool(ep_ids)
        if ep_ids:
            wanted = set(int(x) for x in ep_ids)
            selected = [ep for ep in eps if ep["id"] in wanted]
        else:
            # 整剧下载：所有未完成分集（含之前下载失败/会员付费锁定的集）都作为本次待下集；
            # 未下载下来的集会被跳过并在任务结束后标记为「失败项目」。
            selected = [ep for ep in eps if ep["download_status"] != "done"]
        material_only = False
        if not selected and full_scope and _materials_issues(target_folder):
            # 分集已齐但封面/简介缺失：允许再建一个任务补齐素材
            material_only = True
        elif not selected:
            raise ValueError("该剧的分集已经全部下载完成（全集与封面、简介均已就绪）")
        already_done = sum(1 for ep in eps if ep["download_status"] == "done") if full_scope else 0
        task_total = len(eps) if full_scope else len(selected)
        task_msg = f"保存目录：{target_folder}"
        if material_only:
            task_msg += "（分集已齐，仅补齐封面与简介）"
        elif already_done:
            task_msg += f"（已完成 {already_done}/{len(eps)} 集，待下载 {len(selected)} 集）"
        try:
            task_id = db.create_task(
                drama_id, drama["title"], drama["platform"], [ep["id"] for ep in selected],
                message=task_msg, download_dir=str(target_folder),
                full_scope=1 if full_scope else 0, total=task_total, done=already_done,
            )
        except sqlite3.IntegrityError as exc:
            active = db.get_active_task_for_drama(drama_id)
            if active:
                raise ValueError(
                    f"该剧已有下载任务 #{active['id']} 正在进行中，请等待完成或先取消该任务"
                ) from exc
            raise
        self._cancel[task_id] = asyncio.Event()
        self._tasks[task_id] = asyncio.create_task(self._run_task(task_id))
        return task_id

    # ------------------------------------------------------------------ 下载目录与素材
    async def _prepare_drama_folder(self, client: httpx.AsyncClient, drama: dict,
                                    base_headers: dict | None = None,
                                    folder: Path | None = None,
                                    settings: dict | None = None) -> Path:
        """剧目保存目录（默认 data/downloads/{剧名}/，或自定义目录），并写入 简介.txt 与 cover.jpg。"""
        if folder is None:
            folder = resolve_drama_folder(drama, settings=settings)
        folder = Path(folder)
        settings = settings or db.get_settings()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HlsError(f"无法创建下载目录 {folder}：{exc}") from exc

        # 简介.txt（内容为该剧简介；旧文件损坏/无法按 UTF-8 读取时直接重写）
        intro = folder / "简介.txt"
        content = (drama.get("synopsis") or "").strip() or str(drama.get("title") or "")
        try:
            if not intro.exists() or intro.read_text(encoding="utf-8") != content:
                intro.write_text(content, encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            try:
                intro.write_text(content, encoding="utf-8")
            except OSError:
                log.warning("写入简介失败：%s", intro)

        # cover.jpg（必须是完整可解码的 JPEG：上游封面多为 WebP/PNG，直接按 .jpg 落盘会导致系统看图打不开）
        cover = folder / "cover.jpg"
        if cover.exists():
            if not _cover_issue(cover, settings):
                return folder
            if cover.stat().st_size > 500 and ensure_cover_jpeg(cover) and not _cover_issue(cover, settings):
                return folder
            log.warning("封面文件缺失/损坏或格式异常，重新生成：%s", cover)
        headers = {"Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
        for k, v in (base_headers or {}).items():
            if k.lower() == "referer" and v:
                headers["Referer"] = v
        url = drama.get("cover_url") or ""
        if url:
            try:
                resp = await client.get(url, headers=headers, timeout=30)
                ctype = resp.headers.get("content-type", "")
                if resp.status_code == 200 and ctype.startswith("image") and len(resp.content) > 500:
                    jpeg = convert_to_jpeg(resp.content)
                    if jpeg:
                        try:
                            cover.write_bytes(jpeg)
                        except OSError as exc:
                            log.warning("写入封面失败（文件可能被占用）：%s：%s", cover, exc)
                        return folder
                    log.warning("封面转 JPEG 失败，尝试本地缓存：%s", url)
            except Exception:  # noqa: BLE001
                log.info("下载封面失败，尝试浏览器指纹/本地缓存：%s", url)
            else:
                if _cover_issue(cover, settings):
                    # 普通客户端被源站（Cloudflare 指纹校验，如 dramagas.com）拦下时，改用浏览器指纹兜底抓取封面
                    try:
                        from .http import browser_get

                        bresp = await browser_get(url, headers=headers, timeout=30)
                        if bresp.status_code == 200 and bresp.content_type.startswith("image") and len(bresp.content) > 500:
                            jpeg = convert_to_jpeg(bresp.content)
                            if jpeg:
                                try:
                                    cover.write_bytes(jpeg)
                                except OSError as exc:
                                    log.warning("写入封面失败（文件可能被占用）：%s：%s", cover, exc)
                                return folder
                    except Exception:  # noqa: BLE001
                        log.info("浏览器指纹抓取封面失败，尝试使用本地缓存：%s", url)
        local_rel = drama.get("cover_path") or ""
        if local_rel:
            for cand in (config.DATA_DIR / local_rel, config.COVERS_DIR / Path(local_rel).name):
                try:
                    if cand.is_file() and cand.stat().st_size > 500:
                        jpeg = convert_to_jpeg(cand.read_bytes())
                        if jpeg:
                            try:
                                cover.write_bytes(jpeg)
                            except OSError as exc:
                                log.warning("写入封面失败（文件可能被占用）：%s：%s", cover, exc)
                            break
                except OSError:
                    continue
        return folder

    async def _populate_episodes(self, drama: dict) -> None:
        settings = db.get_settings()
        state = db.get_platform_states().get(drama["platform"], {})
        cfg = state.get("config") or {}
        options = dict(cfg.get("options") or {}) if isinstance(cfg.get("options"), dict) else {}
        for k in ("base_url", "entry_urls", "language_id", "cookies", "headers"):
            if k in cfg:
                options[k] = cfg[k]
        client = make_client(settings, headers=self._state_headers(cfg))
        try:
            adapter = scrapers.get_adapter(drama["platform"], client, options)
            from .scrapers.base import RawDrama

            raw = RawDrama(
                platform=drama["platform"], platform_id=drama["platform_id"], title=drama["title"],
                source_url=drama["source_url"], country=drama["country"], cover_url=drama["cover_url"],
                total_episodes=int(drama.get("total_episodes") or 0),
            )
            full = None
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    full = await adapter.load_detail(raw)
                    break
                except Exception as exc:  # noqa: BLE001 - 刷新分集清单失败自动重试一次
                    last_exc = exc
                    if attempt == 0:
                        await asyncio.sleep(1.0)
            if full is None:
                raise last_exc or RuntimeError("刷新分集清单失败")
            if full.episodes:
                # 合并而非覆盖式清理，保留已下载记录与历史分集，防止部分返回时丢集
                db.sync_episodes(drama["id"], [e.to_db() for e in full.episodes], prune=False)
                db.upsert_drama({**full.to_db(), "title": drama["title"] or full.title})
        finally:
            await client.aclose()

    @staticmethod
    def _state_headers(cfg: dict) -> dict:
        headers: dict[str, str] = {}
        if cfg.get("cookies"):
            headers["Cookie"] = str(cfg["cookies"])
        if isinstance(cfg.get("headers"), dict):
            headers.update({str(k): str(v) for k, v in cfg["headers"].items() if v})
        return headers

    def cancel(self, task_id: int) -> bool:
        """取消排队/运行中的任务：立即置为已取消并通知正在执行的协程尽快退出。"""
        ev = self._cancel.get(task_id)
        if ev:
            ev.set()
        task = db.get_task(task_id)
        if task and task.get("status") in ("queued", "running"):
            db.update_task(task_id, {"status": "canceled", "message": "已取消", "finished_at": now_iso()})
            return True
        return bool(ev)

    def is_running(self, task_id: int) -> bool:
        t = self._tasks.get(task_id)
        return bool(t and not t.done())

    async def wait_tasks(self, task_ids: list[int], timeout: float = 3.0) -> int:
        """等待指定任务协程退出（最多 timeout 秒），用于清除剧目前先停稳正在写的任务。"""
        waiters = []
        for tid in task_ids or []:
            t = self._tasks.get(int(tid))
            if t is not None and not t.done():
                waiters.append(t)
        if not waiters:
            return 0
        done, pending = await asyncio.wait(waiters, timeout=max(0.1, timeout))
        return len(done)

    def pause_all(self) -> dict:
        """暂停全部下载：正在下载的任务在当前分集处停止并保留进度，排队任务保持等待。"""
        self.paused = True
        self._gate.clear()
        stopping = 0
        for tid in list(self._running):
            ev = self._cancel.get(tid)
            if ev and not ev.is_set():
                ev.set()
                stopping += 1
        return {"paused": True, "stopping": stopping}

    def resume_all(self) -> dict:
        """恢复下载：解除暂停，重新拉起被暂停的任务；仍在排队的任务自动继续。"""
        self.paused = False
        launched = 0
        for task in db.list_active_tasks():
            tid = int(task["id"])
            if task.get("status") != "queued" or tid in self._tasks:
                continue
            done = int(task.get("done") or 0)
            total = int(task.get("total") or 0)
            remaining = len(task.get("ep_ids") or [])
            if str(task.get("message") or "").startswith("已暂停"):
                db.update_task(tid, {
                    "message": f"已重启，继续下载（已完成 {done}/{total} 集，剩余 {remaining} 集）",
                })
            self._cancel[tid] = asyncio.Event()
            self._tasks[tid] = asyncio.create_task(self._run_task(tid))
            launched += 1
        # 先创建被暂停任务的协程再开闸，让它们优先拿到并发槽继续下载
        self._gate.set()
        return {"paused": False, "resumed": launched}

    def cancel_duplicates(self) -> dict:
        """取消/清理重复的下载任务：同一剧目只保留最有效的一条任务记录。

        - 同一剧目存在多个任务时保留进度最多的一个（运行中 > 排队中 > 已完成 > 失败 > 已取消），其余立即取消；
        - 被移除的重复任务如果独占一个本地剧名文件夹（目录与保留任务/其他任务都不同），
          连同其中的视频、封面、简介一起删除；
        - 如果重复任务与保留任务共用同一个剧名文件夹（同一部剧的正常情况），
          只移除重复的任务记录并保留文件，避免把保留任务已下载的内容一起删掉；
        - 删除独占目录后，把指向该目录的已完成分集重置为待下载，并补进保留任务的下载清单。
        """
        rank = {"running": 6, "queued": 5, "done": 4, "partial": 3, "failed": 2, "canceled": 1}
        all_tasks = {int(t["id"]): t for t in db.list_all_tasks()}
        groups: dict[int, list[dict]] = {}
        for task in all_tasks.values():
            groups.setdefault(int(task["drama_id"]), []).append(task)

        def score(t: dict) -> tuple:
            status = str(t.get("status") or "")
            done = int(t.get("done") or 0)
            return (rank.get(status, 0), done, -int(t["id"]))

        to_cancel: list[int] = []
        plans: list[tuple[dict, dict]] = []
        to_delete_ids: set[int] = set()
        for tasks in groups.values():
            if len(tasks) <= 1:
                continue
            keeper = max(tasks, key=score)
            for t in tasks:
                tid = int(t["id"])
                if tid == int(keeper["id"]):
                    continue
                if t.get("status") in ("queued", "running"):
                    to_cancel.append(tid)
                plans.append((t, keeper))
                to_delete_ids.add(tid)

        # 先停掉重复的进行中任务，再处理磁盘目录
        for tid in to_cancel:
            try:
                self.cancel(tid)
            except Exception:  # noqa: BLE001
                pass

        settings = db.get_settings()
        # 保留任务（未被移除的所有任务）占用的目录：这些目录不能删
        remaining_dirs: dict[str, int] = {}
        for t in all_tasks.values():
            if int(t["id"]) in to_delete_ids:
                continue
            f = _task_folder_path(t, settings=settings)
            if f is not None:
                remaining_dirs[_norm_path_key(f)] = int(t["id"])

        deleted_dirs = 0
        kept_shared = 0
        removed_ids: list[int] = []
        errors: list[dict] = []
        deleted_keys: set[str] = set()
        for extra, keeper in plans:
            tid = int(extra["id"])
            did = int(extra.get("drama_id") or 0)
            drama = db.get_drama(did) if did else None
            folder = _task_folder_path(extra, drama, settings)
            keep_removing = True
            if folder is not None:
                key = _norm_path_key(folder)
                if key in remaining_dirs:
                    # 与保留任务共用目录：文件属于保留任务，不能删
                    kept_shared += 1
                elif key in deleted_keys:
                    pass
                else:
                    ok, deleted, msg = _delete_drama_folder(folder)
                    if not ok:
                        errors.append({"task_id": tid, "folder": str(folder), "error": msg})
                        db.update_task(tid, {"message": f"取消重复任务：本地目录删除失败（{msg}）：{folder}"})
                        keep_removing = False
                    elif deleted:
                        deleted_dirs += 1
                        deleted_keys.add(key)
                        reset_ids = _reset_episodes_in_folder(did, folder)
                        # 保留任务若仍在队列/运行中，把被重置的分集补进它的下载清单
                        if reset_ids and keeper.get("status") in ("queued", "running"):
                            old_ids = [int(x) for x in (keeper.get("ep_ids") or [])]
                            merged = old_ids + [x for x in reset_ids if x not in set(old_ids)]
                            # 原地更新 keeper 字典，避免同一保留任务有多个重复任务时互相覆盖合并结果
                            keeper["ep_ids"] = merged
                            keeper["total"] = max(int(keeper.get("total") or 0), len(merged))
                            db.update_task(int(keeper["id"]), {
                                "ep_ids": merged, "total": keeper["total"],
                            })
            if keep_removing:
                removed_ids.append(tid)
        removed = db.delete_tasks(removed_ids)
        return {"canceled": len(to_cancel), "removed": removed,
                "deleted_dirs": deleted_dirs, "kept_shared": kept_shared, "errors": errors}

    def clear_failed(self) -> dict:
        """清除失败项目：从下载任务列表移除失败任务，并删除本地剧名文件夹（含已下载的分集、简介、封面）。

        - 只处理失败项目，不影响其他正常任务；同一剧目仍有进行中任务时跳过；
        - 删除任务实际落盘的剧名文件夹（任务目录 / 剧目目录 / 已完成分集所在目录），
          而不只是删除任务列表里的记录；删除后把该剧分集状态重置为待下载；
        - 如果某文件夹同时被其他正常任务使用，保留该文件夹和分集状态，只移除失败记录；
        - 删除失败的（如文件被占用）保留任务记录并返回错误原因，便于稍后重试清除。
        """
        settings = db.get_settings()
        tasks = db.list_failed_tasks()
        failed_ids = {int(t["id"]) for t in tasks}
        all_tasks = db.list_all_tasks()
        # 不在本次清理范围内的正常任务占用的目录与剧目
        remaining_dirs: dict[str, int] = {}
        other_task_dramas: set[int] = set()
        for t in all_tasks:
            if int(t["id"]) in failed_ids:
                continue
            did = int(t.get("drama_id") or 0)
            if did:
                other_task_dramas.add(did)
            raw = str(t.get("download_dir") or "").strip()
            if raw:
                remaining_dirs[_norm_path_key(raw)] = int(t["id"])

        removed_ids: list[int] = []
        deleted_dirs = 0
        kept_shared = 0
        skipped: list[dict] = []
        errors: list[dict] = []
        reset_done: set[int] = set()
        deleted_keys: set[str] = set()
        for task in tasks:
            tid = int(task["id"])
            did = int(task.get("drama_id") or 0)
            active = db.get_active_task_for_drama(did) if did else None
            if active and int(active["id"]) != tid:
                skipped.append({"task_id": tid, "reason": f"该剧仍有进行中的任务 #{active['id']}，暂不删除"})
                continue
            drama = db.get_drama(did) if did else None
            shared_any = bool(did and did in other_task_dramas)
            if shared_any:
                kept_shared += 1
            candidates: list[tuple[Path, str]] = []
            if not shared_any:
                for folder in _drama_folder_candidates(task, drama, settings):
                    key = _norm_path_key(folder)
                    if key in remaining_dirs:
                        shared_any = True
                        kept_shared += 1
                        continue
                    candidates.append((folder, key))
            failed_here = False
            for folder, key in candidates:
                if key in deleted_keys:
                    continue
                ok, deleted, msg = _delete_drama_folder(folder)
                if not ok:
                    errors.append({"task_id": tid, "folder": str(folder), "error": msg})
                    db.update_task(tid, {"message": f"清除失败：本地目录删除失败（{msg}）：{folder}"})
                    failed_here = True
                    break
                if deleted:
                    deleted_dirs += 1
                    deleted_keys.add(key)
            if failed_here:
                continue
            if did and did not in reset_done and not shared_any:
                db.reset_drama_episodes(did)
                reset_done.add(did)
            removed_ids.append(tid)
        removed = db.delete_tasks(removed_ids)
        return {"removed": removed, "ids": removed_ids, "deleted_dirs": deleted_dirs,
                "kept_shared": kept_shared, "skipped": skipped, "errors": errors}

    def retry_failed(self) -> dict:
        """重试失败项目：把未完成分集重置为待下载并重新挂回下载队列。

        - 同一剧目只重试一条任务（完成得最多的那条）；该剧已有进行中的任务时跳过，避免并发写同一目录；
        - 沿用原任务 id，状态回到 queued；完成后若仍有分集无法下载或封面/简介不全，会再次标记为失败项目并写明集数；
        - 重试时清空旧的播放地址缓存，强制从源站重新解析。
        """
        retried: list[int] = []
        skipped: list[dict] = []
        total_eps = 0
        seen_dramas: set[int] = set()
        for task in db.list_failed_tasks():
            tid = int(task["id"])
            did = int(task.get("drama_id") or 0)
            if did in seen_dramas:
                skipped.append({"task_id": tid, "reason": "同一剧目已有更合适的失败项目在重试"})
                continue
            active = db.get_active_task_for_drama(did)
            if active:
                skipped.append({"task_id": tid, "reason": f"该剧已有下载任务 #{active['id']} 正在进行中"})
                continue
            drama = db.get_drama(did)
            if not drama:
                skipped.append({"task_id": tid, "reason": "剧目已被删除"})
                continue
            raw_scope = task.get("full_scope")
            full_scope = True if raw_scope is None or str(raw_scope).strip() == "" else bool(int(raw_scope))
            eps = db.list_episodes(did)
            task_ep_ids = [int(x) for x in (task.get("ep_ids") or [])]
            wanted = None if full_scope or not task_ep_ids else set(task_ep_ids)
            targets = [
                e for e in eps
                if (wanted is None or int(e["id"]) in wanted) and e.get("download_status") != "done"
            ]
            material_only = False
            if not targets:
                # 分集状态均已完成但任务仍为失败项目（封面/简介缺失或损坏等）：
                # 重试时保留分集范围，重新生成素材并在收尾再次终检视频/封面/简介。
                material_only = True
            retry_ids = [int(e["id"]) for e in targets] if targets else ([] if full_scope else task_ep_ids)
            ep_nos = [int(e["ep_no"]) for e in targets]
            if not material_only:
                for e in targets:
                    db.update_episode(int(e["id"]), {"download_status": "pending", "error": "", "play_url": ""})
            try:
                db.update_task(tid, {
                    "status": "queued", "ep_ids": retry_ids, "current_ep": 0,
                    "total": max(int(task.get("total") or 0), len(eps)) if full_scope else int(task.get("total") or 0),
                    "failed": 0, "locked": 0, "failed_eps": [], "started_at": None, "finished_at": None,
                    "message": ("重试失败项目：修复封面/简介并重新终检视频、封面与简介" if material_only
                                else f"重试失败项目：{_format_ep_nos(ep_nos)}（每集最多重试 {MAX_EP_ATTEMPTS} 次）"),
                })
            except sqlite3.IntegrityError:
                skipped.append({"task_id": tid, "reason": "该剧已有进行中的下载任务"})
                for e in targets:
                    db.update_episode(int(e["id"]), {"download_status": "failed", "error": e.get("error") or ""})
                continue
            seen_dramas.add(did)
            self._cancel[tid] = asyncio.Event()
            self._tasks[tid] = asyncio.create_task(self._run_task(tid))
            retried.append(tid)
            total_eps += len(retry_ids)
        return {"retried": len(retried), "task_ids": retried, "episodes": total_eps,
                "skipped": skipped}

    def resume_after_restart(self, task_ids: list[int] | None = None) -> int:
        """服务重启后自动恢复被中断的排队/运行任务。

        - 已下载完成且文件仍存在的分集不再重复下载，只把剩余分集重新挂回执行；
        - 任务行沿用原 id（状态保持 queued），不会产生重复任务或重复文件；
        - 任务总集数保持不变，已完成集数计入进度，避免进度条被清零。
        """
        resumed = 0
        for raw_id in task_ids or []:
            try:
                tid = int(raw_id)
            except (TypeError, ValueError):
                continue
            task = db.get_task(tid)
            if not task or task.get("status") != "queued" or tid in self._tasks:
                continue
            drama = db.get_drama(task["drama_id"])
            if not drama:
                db.update_task(tid, {"status": "failed", "message": "剧目已被删除", "finished_at": now_iso()})
                continue
            all_eps = db.list_episodes(task["drama_id"])
            eps = {int(e["id"]): e for e in all_eps}
            task_ep_ids = [int(x) for x in (task.get("ep_ids") or [])]
            raw_scope = task.get("full_scope")
            full_scope = True if raw_scope is None or str(raw_scope).strip() == "" else bool(int(raw_scope))
            keep: list[int] = []
            if full_scope:
                # 整剧任务：所有未真正完成（状态非 done 或文件缺失）的分集都需要继续/重试
                for ep in all_eps:
                    eid = int(ep["id"])
                    if ep.get("download_status") == "done" and ep.get("file_path"):
                        try:
                            fp = config.resolve_stored_file(ep["file_path"])
                            if fp.is_file() and fp.stat().st_size > 0:
                                continue
                        except OSError:
                            pass
                    keep.append(eid)
                scope_total = len(all_eps)
                done_base = scope_total - len(keep)
            else:
                for eid in task_ep_ids:
                    ep = eps.get(eid)
                    if not ep:
                        continue
                    if ep.get("download_status") == "done" and ep.get("file_path"):
                        try:
                            fp = config.resolve_stored_file(ep["file_path"])
                            if fp.is_file() and fp.stat().st_size > 0:
                                continue
                        except OSError:
                            pass
                    keep.append(eid)
                stored_total = int(task.get("total") or len(task_ep_ids) or 0)
                scope_total = max(stored_total, len(keep))
                stored_done = int(task.get("done") or 0)
                done_base = stored_done if stored_done > 0 else max(0, scope_total - len(keep))
            if not keep:
                # 分集已齐也要走一遍收尾终检（视频/封面/简介完整才标记完成），不直接判 done
                db.update_task(tid, {
                    "status": "queued", "ep_ids": [], "total": scope_total, "done": done_base,
                    "failed": 0, "locked": 0, "failed_eps": [], "current_ep": 0, "started_at": None,
                    "message": "重启恢复：分集已全部完成，正在终检视频、封面与简介",
                })
                self._cancel[tid] = asyncio.Event()
                self._tasks[tid] = asyncio.create_task(self._run_task(tid))
                resumed += 1
                continue
            db.update_task(tid, {
                "ep_ids": keep, "total": scope_total, "done": max(0, scope_total - len(keep)),
                "failed": 0, "locked": 0, "failed_eps": [], "current_ep": 0, "started_at": None,
                "message": f"服务重启，自动恢复下载（已完成 {max(0, scope_total - len(keep))}/{scope_total} 集，剩余 {len(keep)} 集）",
            })
            self._cancel[tid] = asyncio.Event()
            self._tasks[tid] = asyncio.create_task(self._run_task(tid))
            resumed += 1
        return resumed

    # ------------------------------------------------------------------ 执行
    async def _run_task(self, task_id: int) -> None:
        task = db.get_task(task_id)
        if not task:
            return
        current = asyncio.current_task()
        cancel = self._cancel.get(task_id) or asyncio.Event()
        # 排队期间已被取消的任务：直接结束，不要再占用并发槽或写目录
        if cancel.is_set() or task.get("status") == "canceled":
            db.update_task(task_id, {"status": "canceled", "message": "已取消",
                                     "finished_at": task.get("finished_at") or now_iso()})
            self._drop_task_refs(task_id, current)
            return
        drama = db.get_drama(task["drama_id"])
        if not drama:
            db.update_task(task_id, {"status": "failed", "message": "剧目已被删除", "finished_at": now_iso()})
            self._drop_task_refs(task_id, current)
            return
        # 兜底：确保 extra 为 dict，避免旧调用方传入 JSON 字符串时适配器读不到源平台/接口信息
        if isinstance(drama.get("extra"), str):
            drama["extra"] = json_loads(drama["extra"], {})
        # 暂停期间排队任务在进入并发槽之前等待，避免占用并发槽；同时可响应取消
        while not self._gate.is_set() and not cancel.is_set():
            await asyncio.sleep(0.2)
        fresh = db.get_task(task_id) or {}
        if cancel.is_set() or fresh.get("status") == "canceled":
            db.update_task(task_id, {"status": "canceled", "message": "已取消",
                                     "finished_at": fresh.get("finished_at") or now_iso()})
            self._drop_task_refs(task_id, current)
            return
        # 任务级并发闸门支持运行中调整「同时下载剧目数」；等待期间可响应取消
        if not await self._limiter.acquire(cancel):
            fresh_c = db.get_task(task_id) or { }
            db.update_task(task_id, {"status": "canceled", "message": "已取消",
                                     "finished_at": fresh_c.get("finished_at") or now_iso()})
            self._drop_task_refs(task_id, current)
            return
        client = None
        try:
            # 等待并发槽期间若触发了暂停，进入槽后同样要等到恢复才继续，确保暂停期间不再下载
            while not self._gate.is_set() and not cancel.is_set():
                await asyncio.sleep(0.2)
            fresh = db.get_task(task_id) or {}
            if cancel.is_set() or fresh.get("status") == "canceled":
                db.update_task(task_id, {"status": "canceled", "message": "已取消",
                                         "finished_at": fresh.get("finished_at") or now_iso()})
                return
            self._running.add(task_id)
            db.update_task(task_id, {"status": "running",
                                     "started_at": task.get("started_at") or now_iso(),
                                     "message": "准备下载"})
            settings = db.get_settings()
            state = db.get_platform_states().get(drama["platform"], {})
            cfg = state.get("config") or {}
            options = dict(cfg.get("options") or {}) if isinstance(cfg.get("options"), dict) else {}
            for k in ("base_url", "entry_urls", "language_id", "cookies", "headers"):
                if k in cfg:
                    options[k] = cfg[k]
            # 客户端连接池按实际最大并发放大（任务数 × 每剧最多并行分集 × 每集分片并发），
            # 即使运行中把分集/分片并发调高也不会被连接池上限卡住
            try:
                seg_conc = max(1, min(64, int(self.segment_limit)))
            except (TypeError, ValueError):
                seg_conc = 12
            pool = max(64, min(512, self._task_limit * 12 * seg_conc + 16))
            client = make_client(settings, headers=self._state_headers(cfg), timeout=60,
                                 max_connections=pool,
                                 max_keepalive_connections=min(128, max(16, pool // 2)))
            adapter = scrapers.get_adapter(drama["platform"], client, options)
            base_headers = self._state_headers(cfg)
            if not base_headers.get("Referer") and getattr(adapter, "base_url", ""):
                base_headers["Referer"] = str(adapter.base_url).rstrip("/") + "/"
            # 目标文件夹：优先使用入队时确定的任务目录，其次剧目自定义目录，最后默认目录
            target = Path(task["download_dir"]) if task.get("download_dir") else resolve_drama_folder(drama, settings=settings)
            folder = await self._prepare_drama_folder(client, drama, base_headers, folder=target,
                                                      settings=settings)
            ep_ids = [int(x) for x in (task.get("ep_ids") or [])]
            raw_scope = task.get("full_scope")
            full_scope = True if raw_scope is None or str(raw_scope).strip() == "" else bool(int(raw_scope))
            # 范围与基数以数据库实际分集状态为准：整剧任务覆盖全部集，单集任务仅覆盖指定集
            all_eps_now = db.list_episodes(drama["id"])
            if full_scope:
                scope_eps_now = all_eps_now
            else:
                scope_ids_now = set(ep_ids)
                scope_eps_now = [e for e in all_eps_now if int(e["id"]) in scope_ids_now]
            total = len(scope_eps_now) if scope_eps_now else max(int(task.get("total") or 0), len(ep_ids))
            base_done = sum(1 for e in scope_eps_now if e.get("download_status") == "done")
            ep_no_by_id = {int(e["id"]): int(e["ep_no"]) for e in all_eps_now}
            results: dict[int, str] = {}
            active_progress: dict[int, str] = {}
            last_report = {"t": 0.0}

            def summary_counts() -> dict:
                return {
                    "done": base_done + sum(1 for v in results.values() if v == "done"),
                    "failed": sum(1 for v in results.values() if v in ("failed", "blocked")),
                    "locked": 0,
                }

            def report(force: bool = False) -> None:
                """汇总并行分集的进度写入任务消息（节流，避免高频写库拖慢下载）。"""
                now = time.monotonic()
                if not force and now - last_report["t"] < 0.7:
                    return
                last_report["t"] = now
                done_now = base_done + sum(1 for v in results.values() if v == "done")
                if active_progress:
                    items = sorted(active_progress.items())[:4]
                    parts = [f"第 {no} 集 {txt}" for no, txt in items]
                    msg = f"{'；'.join(parts)}（已完成 {done_now}/{total} 集）"
                elif not results:
                    msg = f"准备下载（共 {total} 集）"
                else:
                    msg = f"已完成 {done_now}/{total} 集，继续下载…"
                updates: dict[str, Any] = {**summary_counts(), "message": msg}
                if active_progress:
                    updates["current_ep"] = min(active_progress)
                try:
                    db.update_task(task_id, updates)
                except Exception:  # noqa: BLE001
                    pass

            async def attempt_download(ep_id: int, idx: int) -> str:
                """处理单集：解析播放地址 → 下载 → 校验；失败就在该集刷新地址重复下载，最多 7 次。

                - 每次失败都会清空缓存的 play_url，强制重新向源站解析最新播放地址后再试；
                - 连续 MAX_EP_ATTEMPTS(7) 次仍失败：记为 failed 并写清原因，上层跳过该集继续后续分集；
                - 源站明确表示会员/付费或未提供播放源：直接记为 failed（不再叫「未解锁」），不做无意义重复请求；
                - 分集之间并行执行（数量由「下载数量设置 → 每部剧同时下载分集数」控制，可运行中调整）。
                """
                ep = db.get_episode(ep_id)
                if not ep:
                    return "failed"
                ep_no = int(ep["ep_no"])
                if ep["download_status"] == "done" and ep.get("file_path") and config.resolve_stored_file(ep["file_path"]).is_file():
                    existing = config.resolve_stored_file(ep["file_path"])
                    valid, why = await verify_video_file_async(existing, settings)
                    if valid:
                        return "done"
                    log.warning("第 %s 集历史标记 done 的文件校验无视频流（%s），将重新下载并覆盖：%s", ep_no, why, existing)
                prev_status = ep.get("download_status")
                prev_err = ep.get("error") or ""
                db.update_episode(ep_id, {"download_status": "downloading", "error": ""})
                active_progress[ep_no] = "解析播放地址中"
                report(force=True)
                last_err = ""
                try:
                    for attempt in range(1, MAX_EP_ATTEMPTS + 1):
                        if cancel.is_set():
                            raise CanceledError()
                        retry_tag = f"（第{attempt}/{MAX_EP_ATTEMPTS}次）" if attempt > 1 else ""
                        try:
                            # 每次尝试都强制刷新播放地址（忽略数据库缓存的旧 play_url），应对签名/令牌过期
                            resolved = await adapter.resolve_play_url(drama, {**ep, "play_url": ""})
                            if resolved.get("locked"):
                                reason = _blocked_reason(str(resolved.get("reason") or ""))
                                db.update_episode(ep_id, {"download_status": "failed", "error": reason, "play_url": ""})
                                log.info("第 %s 集无法下载（会员/付费或源站不提供播放源），已跳过：%s", ep_no, reason)
                                return "blocked"
                            if not resolved.get("url"):
                                raise HlsError(resolved.get("error") or "未获取到播放地址")
                            play_url = resolved["url"]
                            db.update_episode(ep_id, {"play_url": play_url})
                            headers = {**base_headers, **(resolved.get("headers") or {})}
                            # 集文件名：01、02、03…（两位补零，≥100 集自然递增），位于以剧名命名的文件夹内
                            stem = folder / f"{int(ep_no):02d}"
                            active_progress[ep_no] = "下载中 0%" + retry_tag
                            report(force=True)

                            def on_progress(d: int, t: int, no: int = ep_no, tag: str = retry_tag) -> None:
                                pct = int(d * 100 / t) if t else 0
                                active_progress[no] = f"下载中 {pct}%{tag}"
                                report()

                            # 实时读取最新分片并发（下载数量设置保存后对正在运行的任务也立即生效）
                            dl_settings = {**settings, "segment_concurrency": max(1, int(self.segment_limit))}
                            if getattr(adapter, "use_ytdlp_download", False):
                                out_path = await download_with_ytdlp(
                                    drama, ep, resolved, stem, dl_settings, cancel, on_progress,
                                )
                            else:
                                out_path = await download_media(
                                    client, play_url, stem, headers, dl_settings, on_progress, cancel,
                                    force_hls=resolved.get("hls"),
                                )
                            if cancel.is_set():
                                raise CanceledError()
                            rel = store_media_path(out_path)
                            db.update_episode(ep_id, {
                                "download_status": "done", "file_path": rel, "file_size": out_path.stat().st_size,
                                "downloaded_at": now_iso(), "error": "",
                            })
                            # 重新下载后若容器后缀变化（如旧 01.ts → 新 01.mp4），清理同目录旧文件避免重复集
                            old_fp = str(ep.get("file_path") or "").strip()
                            if old_fp:
                                try:
                                    old_file = config.resolve_stored_file(old_fp)
                                    if (old_file.is_file() and old_file.resolve() != out_path.resolve()
                                            and old_file.parent.resolve() == out_path.parent.resolve()):
                                        fileops.remove_file(old_file)
                                except OSError:
                                    pass
                            return "done"
                        except CanceledError:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            last_err = str(exc).strip() or type(exc).__name__
                            if attempt < MAX_EP_ATTEMPTS:
                                log.info(
                                    "第 %s 集第 %s/%s 次下载失败（%s），刷新播放地址后重试",
                                    ep_no, attempt, MAX_EP_ATTEMPTS, last_err[:160],
                                )
                                active_progress[ep_no] = f"第{attempt}/{MAX_EP_ATTEMPTS}次失败重试：{last_err[:26]}"
                                report(force=True)
                                await asyncio.sleep(min(0.8 + 0.4 * (attempt - 1), 2.5))
                                active_progress[ep_no] = f"重新解析地址（第{attempt + 1}/{MAX_EP_ATTEMPTS}次）"
                                report(force=True)
                                ep = db.get_episode(ep_id) or ep
                except CanceledError:
                    restore = "failed" if prev_status == "failed" else "pending"
                    db.update_episode(ep_id, {
                        "download_status": restore,
                        "error": prev_err if restore == "failed" else "",
                    })
                    raise
                # 7 次尝试均失败：记为 failed 并写清原因（上层跳过该集继续后续分集）
                log.warning("第 %s 集连续 %s 次下载失败，已跳过该集：%s", ep_no, MAX_EP_ATTEMPTS, last_err)
                db.update_episode(ep_id, {"download_status": "failed", "error": last_err[:400], "play_url": ""})
                return "failed"

            # ------------------------------------------------------------------ 并行调度分集
            # 同时最多下载 episode_limit 集（可在「下载数量设置」里调整，下次调度立即读取新值）；
            # 任一集失败只影响该集（最多 7 次刷新地址重试），不会中断其他分集。
            next_i = 0
            n_eps = len(ep_ids)
            inflight: dict[asyncio.Task, tuple[int, int]] = {}
            while True:
                if cancel.is_set():
                    break
                lim = max(1, min(12, int(self.episode_limit)))
                while next_i < n_eps and len(inflight) < lim and not cancel.is_set():
                    eid = ep_ids[next_i]
                    child = asyncio.create_task(attempt_download(eid, next_i))
                    inflight[child] = (eid, next_i)
                    next_i += 1
                if not inflight:
                    break
                done_set, _ = await asyncio.wait(list(inflight.keys()), return_when=asyncio.FIRST_COMPLETED)
                for child in done_set:
                    eid, idx = inflight.pop(child)
                    try:
                        status = child.result()
                    except (CanceledError, asyncio.CancelledError):
                        status = "canceled"
                    except Exception as exc:  # noqa: BLE001
                        log.exception("第 %s 集下载协程异常", ep_no_by_id.get(eid, idx + 1))
                        status = "failed"
                        try:
                            db.update_episode(eid, {"download_status": "failed", "error": str(exc)[:400]})
                        except Exception:  # noqa: BLE001
                            pass
                    if status != "canceled":
                        results[eid] = status
                    active_progress.pop(ep_no_by_id.get(eid, 0), None)
                report(force=True)
                # 连续 5 集为会员/付费或源站不提供播放源：剩余尚未开始的集一并跳过并标记为失败
                # （按集号顺序检查结果，未完成/并行中的集不打断连续段，避免并行调度下检测不到）
                run = 0
                start_idx = None
                hit_start = None
                for i, eid in enumerate(ep_ids):
                    st_res = results.get(eid)
                    if st_res == "blocked":
                        if run == 0:
                            start_idx = i
                        run += 1
                        if run >= 5:
                            hit_start = start_idx
                            break
                    elif st_res is not None:
                        run = 0
                        start_idx = None
                if hit_start is not None and next_i < n_eps:
                    reason_row = db.get_episode(ep_ids[hit_start]) or {}
                    reason = str(reason_row.get("error") or "会员/付费视频，无法下载")
                    rest = [eid for eid in ep_ids[next_i:] if eid not in results]
                    for eid in rest:
                        results[eid] = "blocked"
                        db.update_episode(eid, {"download_status": "failed", "error": reason[:400]})
                    next_i = n_eps
                    if rest:
                        log.info("第 %s 集起连续 %s 集无法下载（会员/付费或源站不提供播放源），剩余 %s 集已跳过",
                                 int(reason_row.get("ep_no") or 0), 5, len(rest))
                    report(force=True)
                if cancel.is_set():
                    break
            if cancel.is_set() and inflight:
                # 取消/暂停：等正在执行的分集协程尽快退出（它们会自行恢复分集状态）
                await asyncio.gather(*inflight.keys(), return_exceptions=True)
                inflight.clear()
            active_progress.clear()

            # 以数据库实际分集状态为准：只有「全集 + 简介 + 封面」齐全且终检通过才算完成，
            # 只要有任何一集没下载下来、视频/封面/简介缺失或损坏，整个任务就是「失败项目」。
            all_eps_final = db.list_episodes(drama["id"])
            if full_scope:
                scope_eps_final = all_eps_final
            else:
                keep_ids = set(ep_ids) | set(results.keys())
                scope_eps_final = [e for e in all_eps_final if int(e["id"]) in keep_ids]
            total = len(scope_eps_final) or total

            # 交付前终检：在把任务标记为「下载完成」之前，重新核对简介、封面与每一集视频文件
            # 是否存在、大小与记录一致、可解析出视频流且整段数据可解复用（未截断/未损坏）。
            # 任一项未通过：对应分集改回 failed（清空文件记录），任务按规则记为「失败项目」，
            # 可在下载任务页「重试失败项目」重新下载，或「清除失败项目」清理。
            if not cancel.is_set():
                done_eps = [e for e in scope_eps_final if e.get("download_status") == "done"]
                if done_eps:
                    try:
                        db.update_task(task_id, {
                            "message": f"正在终检：核对 {len(done_eps)} 集视频、简介与封面是否完整…",
                        })
                    except Exception:  # noqa: BLE001
                        pass
                    bad_map = await verify_episode_outputs_async(done_eps, settings)
                    if bad_map:
                        for e in scope_eps_final:
                            eid = int(e["id"])
                            if eid not in bad_map:
                                continue
                            reason = ("终检未通过：" + bad_map[eid])[:400]
                            try:
                                db.update_episode(eid, {
                                    "download_status": "failed", "error": reason,
                                    "file_path": "", "file_size": 0,
                                    "downloaded_at": None, "play_url": "",
                                })
                            except Exception:  # noqa: BLE001
                                log.exception("终检重置分集 %s 状态失败", eid)
                            e["download_status"] = "failed"
                            e["error"] = reason
                            e["file_path"] = ""
                            log.warning("终检未通过：剧目「%s」第 %s 集 %s",
                                        drama.get("title"), e.get("ep_no"), bad_map[eid])
                        log.info("剧目「%s」终检：%s/%s 集未通过（视频缺失或损坏），任务将标记为失败项目",
                                 drama.get("title"), len(bad_map), len(done_eps))

            incomplete = [e for e in scope_eps_final if e.get("download_status") != "done"]
            done = len(scope_eps_final) - len(incomplete)
            material_issues = _materials_issues(folder, settings=settings)
            failed_details: list[dict] = []
            for e in incomplete:
                err = str(e.get("error") or "").strip()
                if not err:
                    err = "未下载完成" if e.get("download_status") == "pending" else "下载失败"
                failed_details.append({
                    "ep_id": int(e["id"]), "ep_no": int(e["ep_no"]), "error": err[:200],
                })
            for mi in material_issues:
                failed_details.append({"ep_id": 0, "ep_no": 0, "label": "封面/简介", "error": mi})
            failed = len(incomplete)
            fresh = db.get_task(task_id) or {}
            canceled = cancel.is_set() and fresh.get("status") == "canceled"
            # 因暂停而中止（非用户取消）：保留已完成进度，把未完成分集放回队列等待恢复
            paused_here = cancel.is_set() and not canceled and self.paused
            if paused_here:
                remaining = [int(e["id"]) for e in scope_eps_final if e.get("download_status") != "done"]
                db.update_task(task_id, {
                    "status": "queued", "ep_ids": remaining, "total": total,
                    "done": done, "failed": 0, "locked": 0, "failed_eps": [], "current_ep": 0,
                    "started_at": None, "finished_at": None,
                    "message": f"已暂停（已完成 {done}/{total} 集，剩余 {len(remaining)} 集）",
                })
                # 极端竞态兜底：暂停收尾期间用户已经点了「重启所有下载任务」，则立即重新入队避免卡在 queued 无协程
                if not self.paused:
                    self._cancel[task_id] = asyncio.Event()
                    self._tasks[task_id] = asyncio.create_task(self._run_task(task_id))
            else:
                if canceled:
                    status = "canceled"
                    summary = "已取消"
                elif failed == 0 and not material_issues:
                    status = "done"
                    summary = f"完成 {done} 集（终检通过：视频、封面与简介完整）"
                else:
                    # 只要全集没有下齐，或终检未通过/封面简介缺失损坏，整个任务标记为「失败项目」
                    status = "failed"
                    summary = format_failure_message(failed_details, done, total)
                db.update_task(task_id, {
                    "status": status, "done": done, "total": total,
                    "failed": failed, "locked": 0,
                    "failed_eps": failed_details if status == "failed" else [],
                    "message": summary, "finished_at": now_iso(),
                })
        except Exception as exc:  # noqa: BLE001
            log.exception("下载任务异常")
            db.update_task(task_id, {"status": "failed", "message": f"任务异常：{exc}", "finished_at": now_iso()})
        finally:
            if client is not None:
                await client.aclose()
            self._running.discard(task_id)
            self._limiter.release()
            self._drop_task_refs(task_id, current)

    def _drop_task_refs(self, task_id: int, current: asyncio.Task | None) -> None:
        """只清理属于当前协程的任务引用；暂停后立即重新入队的任务不会被旧协程的 finally 误清掉。"""
        if current is None or self._tasks.get(task_id) is current:
            self._tasks.pop(task_id, None)
            self._cancel.pop(task_id, None)


manager = DownloadManager()
