"""桌面一键启动（纯标准库，不绕过 PowerShell 执行策略）。

流程：确保 .env 有访问口令 → 确保 Docker 可用 → docker compose up -d --build
→ 轮询 /api/health → 用 Edge 打开界面（口令经 URL hash 传入，不发送给服务器）。
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT / ".env"
LOG_FILE = PROJECT / "data" / "launch.log"
HEALTH_URL = "http://127.0.0.1:8890/api/health"
UI_URL = "http://127.0.0.1:8890/"


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(f"[launch] {msg}", flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def ensure_env() -> str:
    if not ENV_FILE.exists():
        example = PROJECT / ".env.example"
        ENV_FILE.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    text = ENV_FILE.read_text(encoding="utf-8")
    token = ""
    for line in text.splitlines():
        if line.strip().startswith("UI_ACCESS_TOKEN="):
            token = line.split("=", 1)[1].strip()
    if not token:
        token = secrets.token_hex(20)
        lines = text.splitlines()
        replaced = False
        for i, line in enumerate(lines):
            if line.strip().startswith("UI_ACCESS_TOKEN="):
                lines[i] = f"UI_ACCESS_TOKEN={token}"
                replaced = True
        if not replaced:
            lines.append(f"UI_ACCESS_TOKEN={token}")
        ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        log("已生成 UI_ACCESS_TOKEN 写入 .env")
    return token


def docker_ready() -> bool:
    try:
        r = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0
    except Exception:
        return False


def ensure_docker() -> bool:
    if docker_ready():
        return True
    candidates = [
        shutil.which("Docker Desktop"),
        r"C:\Program Files\Docker\Docker\Docker Desktop.exe",
    ]
    exe = next((c for c in candidates if c and Path(c).exists()), None)
    if exe is None:
        print("[launch] 未找到 Docker Desktop，请先安装/启动 Docker。", flush=True)
        return False
    log("Docker 未运行，正在启动 Docker Desktop（最多等待 180 秒）…")
    subprocess.Popen([exe], shell=False)
    for _ in range(90):
        time.sleep(2)
        if docker_ready():
            return True
    return False


def image_exists() -> bool:
    try:
        r = subprocess.run(["docker", "image", "inspect", "polymarket-platform:phase1"],
                           capture_output=True, text=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False


def compose_up() -> bool:
    # 优先用本地已有镜像直接启动（不依赖网络/代理）；只有镜像不存在时才构建。
    if image_exists():
        log("检测到本地镜像，正在启动容器（docker compose up -d，不重新构建）…")
        r = subprocess.run(["docker", "compose", "up", "-d"], cwd=str(PROJECT))
        if r.returncode == 0:
            return True
        log("直接启动失败，尝试重新构建（需要网络）…")
    else:
        log("本地镜像不存在，正在构建并启动（需要网络）…")
    r = subprocess.run(["docker", "compose", "up", "-d", "--build"], cwd=str(PROJECT))
    if r.returncode != 0:
        print("[launch] docker compose 失败，请查看上面的输出。", flush=True)
        return False
    return True


def wait_health() -> dict | None:
    # 本地请求绕过任何 HTTP_PROXY/HTTPS_PROXY 代理，避免 127.0.0.1 被代理转发
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(60):
        try:
            with opener.open(HEALTH_URL, timeout=3) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8")).get("data", {})
        except Exception:
            pass
        time.sleep(2)
    return None


def open_ui(token: str) -> bool:
    url = f"{UI_URL}#token={token}"
    edges = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    edge = next((e for e in edges if Path(e).exists()), None)
    try:
        if edge:
            subprocess.Popen([edge, url])
            return True
        import webbrowser

        return bool(webbrowser.open(url))
    except Exception as exc:  # noqa: BLE001
        log(f"自动打开浏览器失败，请手动访问 {UI_URL}（口令在项目 .env 的 UI_ACCESS_TOKEN）：{exc}")
        return False


def main() -> int:
    print("=" * 60, flush=True)
    print("  Polymarket 交易预测程序 - 一键启动", flush=True)
    print("=" * 60, flush=True)
    token = ensure_env()
    if not ensure_docker():
        print("[launch] Docker 未就绪，启动中止。", flush=True)
        return 1
    log("Docker 已就绪")
    if not compose_up():
        return 1
    health = wait_health()
    if health is None:
        print("[launch] 服务未在 127.0.0.1:8890 就绪，最近日志：", flush=True)
        try:
            subprocess.run(["docker", "logs", "--tail", "20", "polymarket-platform"])
        except Exception:
            pass
        return 1
    log("服务已就绪：")
    print(json.dumps(health, ensure_ascii=False, indent=2), flush=True)
    if not open_ui(token):
        log("未能自动打开浏览器，请手动打开 Edge 访问 " + UI_URL + "（访问口令见项目 .env 的 UI_ACCESS_TOKEN）。")
        return 1
    log(f"界面已打开：{UI_URL}")
    log("默认模式 READ_ONLY；在界面点击「开启手动真实交易」并确认对账后可下单（每笔订单仍需确认）。")
    log("停止服务可在项目目录运行 scripts/stop.py（或 docker compose down）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
