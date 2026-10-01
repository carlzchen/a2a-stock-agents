"""一键启动：拉起 3 个 A2A Service + Web 看板，再进入命令行 Client

用法：
    python run.py              启动全部服务 + Web 看板 + 交互式 Client
    python run.py --web-only   只启动服务与 Web 看板（不开命令行）
    python run.py --no-services 只启动 Client（服务已在别处运行）
    python run.py --no-stream   Client 用 message/send 而不是 message/stream
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config import CN_MARKET_PORT, INDICATOR_PORT, US_MARKET_PORT, WEB_PORT, WEB_URL  # noqa: E402

SERVICES = [
    ("service_cn_market.py", CN_MARKET_PORT, "A股行情智能体"),
    ("service_us_market.py", US_MARKET_PORT, "美股行情智能体"),
    ("service_indicator.py", INDICATOR_PORT, "技术指标计算智能体"),
    ("web_app.py", WEB_PORT, "Web 看板"),
]


def wait_health(port: int, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2.0)
            if resp.status_code == 200:
                return True
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    return False


def main() -> None:
    args = set(sys.argv[1:])
    procs: list[subprocess.Popen] = []

    if "--no-services" not in args:
        for script, port, name in SERVICES:
            print(f"启动 {name}（{script} -> :{port}）")
            procs.append(
                subprocess.Popen(
                    [sys.executable, str(ROOT / script)],
                    cwd=str(ROOT),
                    stdout=sys.stdout,
                    stderr=sys.stderr,
                )
            )

        ready = []
        for _, port, name in SERVICES:
            if wait_health(port):
                print(f"  ✓ {name} 就绪（:{port}）")
                ready.append(name)
            else:
                print(f"  ✗ {name} 未能在超时时间内就绪（:{port}），请查看上面的日志")
        print()
        if "Web 看板" in ready:
            print(f"👉 浏览器打开看板：{WEB_URL}\n")

    try:
        if "--web-only" in args:
            print("（--web-only 模式：按 Ctrl+C 退出）")
            while True:
                time.sleep(1)
        else:
            from client_agent import main as client_main

            asyncio.run(client_main())
    except KeyboardInterrupt:
        pass
    finally:
        if procs:
            print("\n正在关闭后台服务 ...")
            for proc in procs:
                proc.terminate()
            for proc in procs:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    main()
