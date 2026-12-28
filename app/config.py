# -*- coding: utf-8 -*-
"""全局配置与默认参数。

所有运行期可调参数保存在 SQLite 的 settings 表中（见 db.get_settings），
这里的 DEFAULT_SETTINGS 只提供初始值，可在 Web 控制台「定时与平台」页面修改。
"""
from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "短剧采集发布控制台"
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DRAMA_DATA_DIR", BASE_DIR / "data")).resolve()

DB_PATH = DATA_DIR / "app.db"
COVERS_DIR = DATA_DIR / "covers"
DOWNLOADS_DIR = DATA_DIR / "downloads"
TMP_DIR = DATA_DIR / "tmp"
EXPORTS_DIR = DATA_DIR / "exports"
LOGS_DIR = DATA_DIR / "logs"
BIN_DIR = DATA_DIR / "bin"
WEB_DIR = Path(__file__).resolve().parent / "web"

# 目标发布平台（截图中的 DramaTV 多国家发布配置）
PUBLISH_TARGET = "DramaTV"

# 截图里出现的 10 个发布国家/站点
PUBLISH_COUNTRIES = [
    {"code": "VN", "name": "越南", "region": "东南亚"},
    {"code": "TH", "name": "泰国", "region": "东南亚"},
    {"code": "ID", "name": "印度尼西亚", "region": "东南亚"},
    {"code": "CA", "name": "加拿大", "region": "北美"},
    {"code": "US", "name": "美国", "region": "北美"},
    {"code": "JP", "name": "日本", "region": "东亚"},
    {"code": "MX", "name": "墨西哥", "region": "拉美"},
    {"code": "BR", "name": "巴西", "region": "拉美"},
    {"code": "SA", "name": "沙特阿拉伯", "region": "中东"},
    {"code": "EG", "name": "埃及", "region": "中东/北非"},
]

DEFAULT_SETTINGS: dict = {
    # 每天新剧刷新时间（24 小时制 HH:MM）与时区
    "daily_time": "09:00",
    "timezone": "Asia/Shanghai",
    # 只抓取最近 N 天内上线的剧（0 表示不按时间过滤）
    "crawl_days": 7,
    # 单平台单次最多处理多少部候选剧
    "per_platform_limit": 30,
    # 抓取并发：同时抓取的平台数 / 每平台同时处理的候选剧数 / 封面并发下载数
    "crawl_concurrency": 3,
    "crawl_item_concurrency": 4,
    "crawl_cover_concurrency": 6,
    # 抓取完成后自动把新剧推送到目标平台（导出发布包 / 调用接口）
    "auto_publish": False,
    # 抓取完成后自动下载新剧的可播放分集
    "auto_download": False,
    # 同时进行的下载任务数、每部剧同时下载的分集数、单个 HLS 的分片并发数
    # （三项均可随时在「下载任务」页的「下载数量设置」里调整并立即生效）
    "download_concurrency": 4,
    "episode_concurrency": 2,
    "segment_concurrency": 12,
    # 下载清晰度偏好：best / 1080 / 720
    "quality": "best",
    # 默认下载根目录（留空则使用 data/downloads）；单剧目自定义下载目录优先于此设置
    "download_dir": "",
    # ffmpeg 可执行文件路径（留空则自动探测 PATH 与 data/bin 目录）
    "ffmpeg_path": "",
    # 可选：显式 HTTP 代理，例如 http://127.0.0.1:7890；留空则跟随系统环境变量
    "http_proxy": "",
    # 发布接口（留空则使用“导出发布包 + 待发布清单”模式）
    "publisher": {
        "mode": "export",  # export | http
        "api_base_url": "",
        "publish_endpoint": "/api/content/publish",
        "api_token": "",
        "token_header": "Authorization",
        "timeout": 30,
    },
}


def ensure_dirs() -> None:
    for d in (DATA_DIR, COVERS_DIR, DOWNLOADS_DIR, TMP_DIR, EXPORTS_DIR, LOGS_DIR, BIN_DIR):
        d.mkdir(parents=True, exist_ok=True)


def resolve_stored_file(file_path: str) -> Path:
    """把 episodes.file_path 解析为实际文件路径（兼容 DATA_DIR 相对路径与自定义目录绝对路径）。"""
    p = Path(str(file_path or ""))
    return p if p.is_absolute() else (DATA_DIR / p)
