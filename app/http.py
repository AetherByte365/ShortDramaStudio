# -*- coding: utf-8 -*-
"""HTTP 客户端工厂与统一重试工具。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import sys
import time
from typing import Any

import httpx

from . import config, db

# 可重试的临时性 HTTP 状态码（限流 / 网关抖动 / 服务端临时错误）
RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


def _retry_after_seconds(resp: httpx.Response | None) -> float | None:
    """解析 429/503 响应里的 Retry-After（秒），最多尊重到 30 秒。"""
    if resp is None:
        return None
    raw = (resp.headers.get("retry-after") or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if val < 0:
        return None
    return min(val, 30.0)


async def backoff_sleep(attempt: int, base: float = 0.6, cap: float = 12.0,
                        retry_after: float | None = None) -> None:
    """指数退避 + 抖动；若服务端给出 Retry-After 则优先采用。"""
    if retry_after is not None:
        delay = max(0.2, min(retry_after, 30.0))
    else:
        delay = min(cap, base * (2 ** max(0, attempt)))
        delay += random.uniform(0, delay * 0.25)
    await asyncio.sleep(delay)


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    attempts: int = 3,
    base_delay: float = 0.6,
    timeout: float | httpx.Timeout | None = None,
    retry_statuses: frozenset[int] | set[int] = RETRY_STATUSES,
    **kwargs: Any,
) -> httpx.Response:
    """带指数退避重试的请求：网络异常与 429/5xx 自动重试，返回最后一次响应。

    - 连接失败 / 超时等 TransportError 重试；重试用尽仍失败则抛出最后一个异常；
    - 429/5xx 等临时状态码重试（尊重 Retry-After），用尽后原样返回最后一个响应，
      由调用方 raise_for_status() 或自行处理；
    - 其余 4xx 不重试，直接返回响应。
    """
    attempts = max(1, int(attempts))
    last_exc: Exception | None = None
    last_resp: httpx.Response | None = None
    req_kwargs = dict(kwargs)
    if timeout is not None:
        req_kwargs["timeout"] = timeout
    for i in range(attempts):
        try:
            resp = await client.request(method, url, **req_kwargs)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_exc = exc
            if i < attempts - 1:
                await backoff_sleep(i, base_delay)
            continue
        last_resp = resp
        last_exc = None
        if resp.status_code in retry_statuses and i < attempts - 1:
            await backoff_sleep(i, base_delay, retry_after=_retry_after_seconds(resp))
            continue
        return resp
    if last_resp is not None:
        return last_resp
    if last_exc is not None:
        raise last_exc
    raise httpx.ConnectError(f"请求失败：{url}")

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _windows_system_proxy() -> str | None:
    """读取 Windows 注册表中的系统代理（Python 默认只认环境变量，不认 IE/系统代理）。"""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        )
        enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
        if not enabled:
            return None
        server, _ = winreg.QueryValueEx(key, "ProxyServer")
        server = str(server).strip()
        if not server:
            return None
        # 形如 http=127.0.0.1:10808;https=127.0.0.1:10808，或直接 127.0.0.1:10808
        for scheme in ("https", "http"):
            m = re.search(rf"{scheme}=([^;]+)", server)
            if m:
                server = m.group(1).strip()
                break
        if "://" not in server:
            server = "http://" + server
        return server
    except OSError:
        return None


def _env_proxy() -> str | None:
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(var)
        if val and val.strip():
            return val.strip()
    return None


def _proxy_file() -> str | None:
    """读取项目根目录 proxy.txt（一行代理地址，# 开头为注释），显式覆盖代理。"""
    pf = config.BASE_DIR / "proxy.txt"
    try:
        if pf.is_file():
            for line in pf.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    return line
    except OSError:
        pass
    return None


def resolve_proxy(settings: dict | None = None) -> str | None:
    """统一代理解析：设置页 http_proxy > proxy.txt 文件 > 环境变量 > Windows 系统代理（注册表）。

    供 httpx 客户端与 yt-dlp 下载器共用，保证两条链路走同一代理。
    """
    settings = settings or db.get_settings()
    proxy = (settings.get("http_proxy") or "").strip() or _proxy_file() or _env_proxy() or _windows_system_proxy()
    return proxy or None


def make_client(settings: dict | None = None, headers: dict | None = None, timeout: float = 30.0,
                max_connections: int | None = None, max_keepalive_connections: int | None = None) -> httpx.AsyncClient:
    """创建一个带浏览器 UA 的异步客户端。

    代理优先级：设置页 http_proxy > proxy.txt 文件 > 环境变量代理 > Windows 系统代理（注册表）。
    max_connections 默认按「并发任务 × 每集分片并发」自动放大，避免高并发下载时连接池排队拖慢速度。
    """
    settings = settings or db.get_settings()
    base_headers = {
        "User-Agent": BROWSER_UA,
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
    }
    if headers:
        base_headers.update(headers)
    if max_connections is None:
        try:
            pool = int(settings.get("download_concurrency") or 2) * int(settings.get("segment_concurrency") or 8)
        except (TypeError, ValueError):
            pool = 32
        max_connections = max(48, min(512, pool + 16))
    max_connections = max(8, int(max_connections))
    if max_keepalive_connections is None:
        max_keepalive_connections = min(128, max(16, max_connections // 2))
    return httpx.AsyncClient(
        headers=base_headers,
        timeout=httpx.Timeout(timeout, connect=15.0),
        follow_redirects=True,
        http2=False,
        proxy=resolve_proxy(settings),
        trust_env=True,
        limits=httpx.Limits(max_connections=max_connections,
                            max_keepalive_connections=max(8, int(max_keepalive_connections))),
    )


# ----------------------------------------------------------------------------
# 共享客户端池（预览代理 / HLS 分片透传复用连接）
# ----------------------------------------------------------------------------
# 预览 HLS 时浏览器会并发请求几十上百个 ts/m4s 分片。若每个请求都新建
# AsyncClient（重新 TCP 连接 + TLS 握手），首帧和拖动都会明显变慢，还会被
# CDN 当成异常流量。这里按「请求头 + 代理 + 超时」指纹复用长连接客户端。
_shared_clients: dict[tuple[int, str], tuple[httpx.AsyncClient, float]] = {}
_shared_lock: asyncio.Lock | None = None
_SHARED_MAX_ENTRIES = 48


def _shared_pool_lock() -> asyncio.Lock:
    global _shared_lock
    if _shared_lock is None:
        _shared_lock = asyncio.Lock()
    return _shared_lock


def shared_client_key(headers: dict | None = None, settings: dict | None = None,
                     timeout: float = 60.0, namespace: str = "proxy") -> str:
    """根据影响连接身份的因素（请求头 / 代理 / 超时）生成稳定的池 key。"""
    settings = settings or {}
    payload = {
        "ns": namespace,
        "timeout": round(float(timeout), 1),
        "proxy": resolve_proxy(settings) or "",
        "headers": {str(k).lower(): str(v) for k, v in (headers or {}).items()},
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def get_shared_client(key: str, *, headers: dict | None = None, settings: dict | None = None,
                            timeout: float = 60.0, max_connections: int = 32,
                            ttl: float = 300.0) -> httpx.AsyncClient:
    """获取（必要时创建）可复用的共享 AsyncClient；TTL 到期或已关闭会自动重建。"""
    loop_id = id(asyncio.get_running_loop())
    full_key = (loop_id, key)
    now = time.monotonic()
    async with _shared_pool_lock():
        entry = _shared_clients.get(full_key)
        if entry is not None and entry[0].is_closed:
            _shared_clients.pop(full_key, None)
            entry = None
        if entry is not None and now - entry[1] < ttl:
            return entry[0]
        if entry is not None:
            try:
                await entry[0].aclose()
            except Exception:  # noqa: BLE001
                pass
            _shared_clients.pop(full_key, None)
        # 池过大时淘汰最久未刷新的客户端，避免长期运行后连接泄漏
        if len(_shared_clients) >= _SHARED_MAX_ENTRIES:
            oldest_key = min(_shared_clients, key=lambda k: _shared_clients[k][1])
            try:
                await _shared_clients[oldest_key][0].aclose()
            except Exception:  # noqa: BLE001
                pass
            _shared_clients.pop(oldest_key, None)
        client = make_client(
            settings, headers=headers, timeout=timeout,
            max_connections=max_connections,
            max_keepalive_connections=max(8, int(max_connections) // 2),
        )
        _shared_clients[full_key] = (client, now)
        return client


async def close_shared_clients() -> None:
    """应用关闭时释放全部共享连接。"""
    async with _shared_pool_lock():
        clients = [c for c, _ in _shared_clients.values()]
        _shared_clients.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------------
# 浏览器指纹客户端（curl_cffi）：Cloudflare 等对 Python TLS 指纹返回 403 的站点
# ----------------------------------------------------------------------------
class BrowserResponse:
    """curl_cffi 响应的轻量包装，字段与 httpx.Response 常用属性保持一致。"""

    def __init__(self, resp) -> None:
        self.status_code = int(getattr(resp, "status_code", 0) or 0)
        self.content = bytes(getattr(resp, "content", b"") or b"")
        raw_headers = getattr(resp, "headers", None) or {}
        try:
            self.headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
        except Exception:  # noqa: BLE001
            self.headers = {}
        try:
            self.text = resp.text or ""
        except Exception:  # noqa: BLE001
            self.text = self.content.decode("utf-8", "ignore")

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")

    def json(self):
        import json as _json

        return _json.loads(self.text)


class BrowserClient:
    """用 curl_cffi 模拟真实浏览器（TLS/HTTP2 指纹一致）的异步客户端。

    用法：
        async with BrowserClient(headers={...}) as bc:
            resp = await bc.get(url, headers={"Referer": page_url})
    仅在 httpx 被 Cloudflare/指纹识别拦截时使用（如 dramagas.com）。
    """

    def __init__(self, headers: dict | None = None, timeout: float = 40.0,
                 impersonate: str = "chrome", proxy: str | None = None) -> None:
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.impersonate = impersonate
        self.proxy = proxy
        self._sess = None

    async def __aenter__(self) -> "BrowserClient":
        from curl_cffi.requests import AsyncSession

        kwargs: dict = {"impersonate": self.impersonate, "timeout": self.timeout}
        proxy = self.proxy
        if proxy is None:
            try:
                proxy = resolve_proxy()
            except Exception:  # noqa: BLE001
                proxy = None
        if proxy:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        self._sess = AsyncSession(**kwargs)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._sess is not None:
            try:
                await self._sess.close()
            except Exception:  # noqa: BLE001
                pass
            self._sess = None

    async def request(self, method: str, url: str, *, headers: dict | None = None,
                      json_body: dict | None = None, data: dict | None = None,
                      timeout: float | None = None) -> BrowserResponse:
        if self._sess is None:
            await self.__aenter__()
        merged = {**self.headers, **(headers or {})}
        resp = await self._sess.request(
            method.upper(), url, headers=merged, json=json_body, data=data,
            timeout=timeout or self.timeout,
        )
        return BrowserResponse(resp)

    async def get(self, url: str, **kwargs) -> BrowserResponse:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs) -> BrowserResponse:
        return await self.request("POST", url, **kwargs)


async def browser_get(url: str, *, headers: dict | None = None, timeout: float = 40.0) -> BrowserResponse:
    """一次性 curl_cffi GET（用于封面等图片兜底抓取）。"""
    async with BrowserClient(timeout=timeout) as bc:
        return await bc.get(url, headers=headers)
