"""ros2msg schema 文本解析：拆分依赖段、提取字段类型、计算传递依赖。

MCAP ros2 profile 中，ros2msg schema 的 data 为主类型定义，随后每个依赖类型以
一行 '=' 分隔、'MSG: pkg/Type' 开头。
"""
from __future__ import annotations

import re

PRIMITIVES = {
    "bool", "byte", "char", "float32", "float64", "int8", "uint8", "int16", "uint16",
    "int32", "uint32", "int64", "uint64", "string", "wstring", "time", "duration",
}
_SEP = re.compile(r"^={10,}\s*$")
_ARRAY = re.compile(r"\[[^\]]*\]$")
_BOUND = re.compile(r"<=\d+$")


def normalize_type(name: str) -> str:
    """'pkg/msg/Type' → 'pkg/Type'。"""
    parts = name.strip().split("/")
    if len(parts) == 3:
        return f"{parts[0]}/{parts[2]}"
    return name.strip()


def split_sections(main_type: str, text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = normalize_type(main_type)
    lines: list[str] = []
    for line in text.splitlines():
        if _SEP.match(line):
            if current is not None:
                sections[current] = lines
            current, lines = None, []
            continue
        if current is None:
            if line.startswith("MSG: "):
                current = normalize_type(line[5:])
            continue
        lines.append(line)
    if current is not None:
        sections[current] = lines
    return sections


def strip_comment(line: str) -> str:
    return line.split("#", 1)[0].strip()


def field_types(type_name: str, lines: list[str]) -> set[str]:
    pkg = type_name.split("/")[0]
    deps: set[str] = set()
    for raw in lines:
        line = strip_comment(raw)
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        base = _BOUND.sub("", _ARRAY.sub("", parts[0]))
        base = _BOUND.sub("", base)
        if base in PRIMITIVES:
            continue
        if base == "Header":
            deps.add("std_msgs/Header")
        elif "/" in base:
            deps.add(normalize_type(base))
        else:
            deps.add(f"{pkg}/{base}")
    return deps


def missing_dependencies(main_type: str, text: str) -> tuple[dict[str, list[str]], set[str]]:
    """返回 (全部段, 缺失定义的依赖类型集合)。"""
    sections = split_sections(main_type, text)
    missing: set[str] = set()
    seen: set[str] = set()
    stack = [normalize_type(main_type)]
    while stack:
        t = stack.pop()
        if t in seen:
            continue
        seen.add(t)
        if t not in sections:
            missing.add(t)
            continue
        stack.extend(field_types(t, sections[t]) - seen)
    return sections, missing


def header_is_first_field(main_type: str, text: str) -> bool:
    """主类型的第一个字段是否为 std_msgs/Header 或 builtin_interfaces/Time（用于直接读取 CDR 首字段时间戳）。"""
    sections = split_sections(main_type, text)
    for raw in sections.get(normalize_type(main_type), []):
        line = strip_comment(raw)
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        if "=" in parts[1] or (len(parts) > 2 and parts[2].startswith("=")):
            continue  # 常量
        return parts[0] in (
            "std_msgs/Header",
            "std_msgs/msg/Header",
            "Header",
            "builtin_interfaces/Time",
            "builtin_interfaces/msg/Time",
        )
    return False

def normalized_definition(lines: list[str]) -> list[str]:
    """去掉注释与空行、合并空白，用于比较两份定义文本。"""
    out = []
    for raw in lines:
        line = strip_comment(raw)
        if line:
            out.append(" ".join(line.split()))
    return out
