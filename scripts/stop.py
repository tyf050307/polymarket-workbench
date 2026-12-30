"""一键停止容器（纯标准库）。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]


def main() -> int:
    print("[stop] 正在停止并移除容器…", flush=True)
    r = subprocess.run(["docker", "compose", "down"], cwd=str(PROJECT))
    print("[stop] 完成。数据保留在 data/ 目录。" if r.returncode == 0 else "[stop] 停止失败。", flush=True)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
