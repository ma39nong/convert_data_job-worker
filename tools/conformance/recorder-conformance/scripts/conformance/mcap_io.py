"""MCAP summary 读取封装（随机访问，依赖 summary/footer）。逐消息遍历见 scan.py。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from mcap.reader import make_reader


def read_header_summary(path: Path) -> tuple[Any, Any]:
    """返回 (header, summary)。文件缺少或损坏 summary（例如中断后未收尾）时 summary 为 None。"""
    with path.open("rb") as f:
        reader = make_reader(f)
        header = reader.get_header()
        try:
            summary = reader.get_summary()
        except Exception:  # 截断/损坏的 footer 或 summary
            summary = None
        return header, summary
