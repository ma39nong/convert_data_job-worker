"""色彩标签比较与 YUV→RGB 显式转换。

规范要求色彩四项（range、matrix、primaries、transfer）显式记录，并与 SPS/VUI、MP4 colr 一致；
未知值不能按分辨率猜。这里把设备清单中的用语映射为 H.273 码点后逐项比较。
"""
from __future__ import annotations

from typing import Any

from .h264 import DEFAULT_COLOR_ALIASES, MATRIX, PRIMARIES, RANGE_ALIASES, RANGE_NAMES, TRANSFER

FIELDS = ("range", "matrix", "primaries", "transfer")
_UNSPECIFIED = 2


def aliases(policy: dict[str, Any]) -> dict[str, dict[str, list[int]]]:
    merged = {k: dict(v) for k, v in DEFAULT_COLOR_ALIASES.items()}
    for fld, table in (policy.get("color_aliases") or {}).items():
        merged.setdefault(fld, {}).update({str(k).lower(): [int(c) for c in v] for k, v in table.items()})
    return merged


def acceptable_codes(fld: str, declared: Any, alias: dict[str, dict[str, list[int]]]) -> list[int] | None:
    """声明值 → 可接受码点。声明值可以是整数码点或名称；无法识别时返回 None。"""
    if declared is None or declared == "":
        return None
    if isinstance(declared, bool):
        return None
    if isinstance(declared, int):
        return [declared]
    text = str(declared).strip().lower()
    if text.isdigit():
        return [int(text)]
    if fld == "range":
        return [RANGE_ALIASES[text]] if text in RANGE_ALIASES else None
    return alias.get(fld, {}).get(text)


def vui_codes(sps: dict[str, Any]) -> dict[str, int | None]:
    """SPS 解析结果 → 四项码点；缺失为 None。"""
    return {
        "range": sps.get("full_range") if sps.get("video_signal_type_present") else None,
        "matrix": sps.get("matrix_coefficients"),
        "primaries": sps.get("colour_primaries"),
        "transfer": sps.get("transfer_characteristics"),
    }


def code_name(fld: str, code: int | None) -> str | None:
    if code is None:
        return None
    table = {"range": RANGE_NAMES, "matrix": MATRIX, "primaries": PRIMARIES, "transfer": TRANSFER}[fld]
    return f"{table.get(code, 'reserved')}({code})"


def compare(declared: dict[str, Any], codes: dict[str, int | None], alias: dict[str, dict[str, list[int]]],
            source: str) -> dict[str, dict[str, Any]]:
    """返回不一致项；空 dict 表示四项都存在且一致。"""
    diff: dict[str, dict[str, Any]] = {}
    for fld in FIELDS:
        want = acceptable_codes(fld, declared.get(fld), alias)
        got = codes.get(fld)
        entry = {"declared": declared.get(fld), source: code_name(fld, got)}
        if want is None:
            entry["issue"] = "声明缺失或无法识别（可在 encoding_policy.color_aliases 中补充映射）"
            diff[fld] = entry
        elif got is None:
            entry["issue"] = f"{source} 中缺失"
            diff[fld] = entry
        elif fld != "range" and got == _UNSPECIFIED:
            entry["issue"] = f"{source} 为 unspecified"
            diff[fld] = entry
        elif got not in want:
            entry["issue"] = "不一致"
            entry["acceptable_codes"] = want
            diff[fld] = entry
    return diff


# ---- YUV → R'G'B'（8-bit，非线性值，不做传递函数转换）----

KR_KB = {
    "bt601": (0.299, 0.114),
    "bt709": (0.2126, 0.0722),
    "bt2020": (0.2627, 0.0593),
}
MATRIX_FAMILY = {1: "bt709", 5: "bt601", 6: "bt601", 9: "bt2020", 10: "bt2020"}


def yuv_to_rgb(y: float, u: float, v: float, matrix: str, full_range: bool) -> tuple[float, float, float]:
    kr, kb = KR_KB[matrix]
    kg = 1.0 - kr - kb
    if full_range:
        yn, cb, cr = y / 255.0, (u - 128.0) / 255.0, (v - 128.0) / 255.0
    else:
        yn, cb, cr = (y - 16.0) / 219.0, (u - 128.0) / 224.0, (v - 128.0) / 224.0
    r = yn + 2.0 * (1.0 - kr) * cr
    b = yn + 2.0 * (1.0 - kb) * cb
    g = (yn - kr * r - kb * b) / kg
    return tuple(max(0.0, min(255.0, c * 255.0)) for c in (r, g, b))  # type: ignore[return-value]
