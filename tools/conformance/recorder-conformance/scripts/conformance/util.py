"""通用工具。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

_CHUNK = 8 * 1024 * 1024


class _ConfigLoader(yaml.SafeLoader):
    """保留 ISO 日期的原始文本，包括时区、纳秒和未加引号的 YAML 时间戳。"""


_ConfigLoader.add_constructor("tag:yaml.org,2002:timestamp", _ConfigLoader.construct_scalar)


def load_yaml(path: str | Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as f:
        return yaml.load(f, Loader=_ConfigLoader)


def load_json(path: str | Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as f:
        return json.load(f)


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while True:
            block = f.read(_CHUNK)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def rel_files(root: Path) -> set[str]:
    """root 下全部普通文件的相对 POSIX 路径。"""
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def first_n(items: list[Any], n: int = 20) -> list[Any]:
    """证据中只保留前 n 个样本，避免报告膨胀。"""
    return items[:n]


def recorded_value(value: Any) -> str | None:
    """取用于认证的非空身份字段，清理空白及模板占位符。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.casefold() in {"unknown", "unavailable", "n/a", "todo"} or text.upper().startswith("TODO:"):
        return None
    return text
