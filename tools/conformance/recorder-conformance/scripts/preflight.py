#!/usr/bin/env python3
"""运行环境预检。不通过时不要开始录制测试。"""
from __future__ import annotations

import importlib
import shutil
import subprocess
import sys

MIN_PYTHON = (3, 10)
MODULES = {
    "mcap": "mcap",
    "mcap_ros2": "mcap-ros2-support",
    "numpy": "numpy",
    "yaml": "pyyaml",
}
TOOLS = ("ffprobe", "ffmpeg")


def main() -> int:
    ok = True
    py = sys.version_info[:2]
    print(f"[{'OK' if py >= MIN_PYTHON else 'FAIL'}] Python {sys.version.split()[0]}（需要 ≥ {'.'.join(map(str, MIN_PYTHON))}）")
    ok &= py >= MIN_PYTHON

    for mod, pkg in MODULES.items():
        try:
            m = importlib.import_module(mod)
            print(f"[OK]   {pkg} {getattr(m, '__version__', '')}")
        except ImportError:
            print(f"[FAIL] 缺少 {pkg}（pip install -r scripts/requirements.txt）")
            ok = False

    for tool in TOOLS:
        exe = shutil.which(tool)
        if exe is None:
            # ffprobe 缺失时 VD-006 等检查为 indeterminate；不会误判通过，但无法认证
            print(f"[WARN] 未找到 {tool}，相关检查将无法判定")
            continue
        try:
            first = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=10).stdout.splitlines()[0]
        except (OSError, subprocess.SubprocessError, IndexError):
            first = "版本未知"
        print(f"[OK]   {tool}: {first}")

    print("\n预检" + ("通过" if ok else "未通过"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
