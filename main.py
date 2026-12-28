# -*- coding: utf-8 -*-
"""项目入口：启动 Web 控制台 + 每日定时抓取。

用法：
    .venv\\Scripts\\python.exe main.py            # 默认 http://127.0.0.1:8000 并自动打开浏览器
    .venv\\Scripts\\python.exe main.py --port 9000 --no-browser
"""
from __future__ import annotations
import argparse
import sys
import threading
import time
import webbrowser
from pathlib import Path
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
def _port_in_use(host: str, port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        try:
            s.bind((host, port))
        except OSError:
            return True
    return False

def _existing_console_alive(url: str) -> bool:
    """端口被占用时，确认是不是已经有一个控制台实例在运行。"""
    import json
    import urllib.request

    try:
        with urllib.request.urlopen(url + "/api/health", timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        return bool(data.get("ok"))
    except Exception:  # noqa: BLE001
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="短剧采集发布控制台")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=8000, help="端口，默认 8000")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--reload", action="store_true", help="开发模式：代码变更自动重载")
    args = parser.parse_args()
    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}"
    print("=" * 62)
    print("  短剧采集发布控制台")
    print(f"  控制台地址：{url}")
    print("  关闭本窗口或按 Ctrl+C 停止服务（定时任务随之停止）")
    print("=" * 62)

    # 端口已被占用：若已有控制台实例在运行，直接打开它而不是报错退出；
    # 若是别的程序占了端口，给出明确提示，正常退出（exit code 0）。
    check_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    if _port_in_use(check_host, args.port):
        if _existing_console_alive(url):
            print(f"  控制台已经在运行：{url}")
            print("  无需重复启动，正在为你打开页面；如需重启，请先关闭已运行的窗口。")
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
            return
        print(f"  端口 {args.port} 已被其他程序占用，无法启动。")
        print("  请关闭占用该端口的程序，或换一个端口启动，例如：")
        print(f"      .venv\\Scripts\\python.exe main.py --port {args.port + 1}")
        return

    if not args.no_browser and not args.reload:
        def _open() -> None:
            time.sleep(1.5)
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=_open, daemon=True).start()
    import uvicorn
    if args.reload:
        uvicorn.run("app.api:app", host=args.host, port=args.port, reload=True, log_level="info")
    else:
        uvicorn.run("app.api:app", host=args.host, port=args.port, log_level="info")

if __name__ == "__main__":
    main()

