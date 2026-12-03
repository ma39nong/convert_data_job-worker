"""H.264 Annex-B 解析（纯 Python）。

实现认证需要的部分：NAL 切分、去防竞争字节、SPS（含 VUI 色彩）/PPS/slice header 关键字段、
x264 SEI 参数串，以及按路维护参数集状态的逐帧摘要。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

NAL_SLICE = 1
NAL_IDR = 5
NAL_SEI = 6
NAL_SPS = 7
NAL_PPS = 8
VCL_TYPES = (NAL_SLICE, NAL_IDR)

SLICE_NAMES = {0: "P", 1: "B", 2: "I", 3: "SP", 4: "SI"}

# x264 写入 user_data_unregistered SEI 时使用的 UUID
X264_UUID = bytes.fromhex("dc45e9bde6d948b7962cd820d923eeef")

_START3 = b"\x00\x00\x01"
_HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


def split_annexb(au: bytes) -> list[bytes] | None:
    """按起始码切分 NAL（返回值含 NAL header 字节）。不以起始码开头时返回 None。"""
    if not (au.startswith(b"\x00\x00\x01") or au.startswith(b"\x00\x00\x00\x01")):
        return None
    positions: list[int] = []
    i = 0
    while True:
        j = au.find(_START3, i)
        if j < 0:
            break
        positions.append(j)
        i = j + 3
    nals: list[bytes] = []
    for k, p in enumerate(positions):
        start = p + 3
        end = positions[k + 1] if k + 1 < len(positions) else len(au)
        # 尾部的 0x00 属于下一个 4 字节起始码或 trailing_zero_8bits
        nal = au[start:end].rstrip(b"\x00")
        if nal:
            nals.append(nal)
    return nals


def split_length_prefixed(sample: bytes, length_size: int) -> list[bytes] | None:
    """按 MP4/avcC 长度前缀切分 NAL；长度越界时返回 None。"""
    nals: list[bytes] = []
    i = 0
    while i < len(sample):
        if i + length_size > len(sample):
            return None
        n = int.from_bytes(sample[i : i + length_size], "big")
        i += length_size
        if n == 0 or i + n > len(sample):
            return None
        nal = sample[i : i + n].rstrip(b"\x00")
        if nal:
            nals.append(nal)
        i += n
    return nals


def vcl_digest(nals: list[bytes]) -> bytes:
    """按顺序对全部 VCL NAL（含 NAL header，不含起始码/长度前缀）取摘要，用于跨封装比较。"""
    h = hashlib.blake2b(digest_size=12)
    for nal in nals:
        if nal and (nal[0] & 0x1F) in VCL_TYPES:
            h.update(len(nal).to_bytes(4, "big"))
            h.update(nal)
    return h.digest()


def ebsp_to_rbsp(data: bytes) -> bytes:
    """去除 emulation_prevention_three_byte。"""
    if b"\x00\x00\x03" not in data:
        return data
    out = bytearray()
    zeros = 0
    for b in data:
        if zeros >= 2 and b == 0x03:
            zeros = 0
            continue
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


class BitReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]  # 越界抛 IndexError，由调用方处理
            v = (v << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("Exp-Golomb 前导零过长")
        return (1 << zeros) - 1 + (self.u(zeros) if zeros else 0)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def _skip_scaling_list(br: BitReader, size: int) -> None:
    last, nxt = 8, 8
    for _ in range(size):
        if nxt != 0:
            nxt = (last + br.se() + 256) % 256
        last = last if nxt == 0 else nxt


def parse_sps(nal: bytes) -> dict[str, Any]:
    """解析 SPS 到 VUI 色彩字段。缺失的 VUI 色彩字段为 None。"""
    br = BitReader(ebsp_to_rbsp(nal[1:]))
    profile_idc = br.u(8)
    br.u(8)  # constraint flags + reserved
    level_idc = br.u(8)
    sps_id = br.ue()
    chroma_format_idc, bit_depth_luma, bit_depth_chroma, separate_planes = 1, 8, 8, 0
    if profile_idc in _HIGH_PROFILES:
        chroma_format_idc = br.ue()
        if chroma_format_idc == 3:
            separate_planes = br.u(1)
        bit_depth_luma = br.ue() + 8
        bit_depth_chroma = br.ue() + 8
        br.u(1)  # qpprime_y_zero_transform_bypass_flag
        if br.u(1):  # seq_scaling_matrix_present_flag
            for i in range(8 if chroma_format_idc != 3 else 12):
                if br.u(1):
                    _skip_scaling_list(br, 16 if i < 6 else 64)
    br.ue()  # log2_max_frame_num_minus4
    poc_type = br.ue()
    if poc_type == 0:
        br.ue()
    elif poc_type == 1:
        br.u(1)
        br.se()
        br.se()
        for _ in range(br.ue()):
            br.se()
    max_num_ref_frames = br.ue()
    br.u(1)  # gaps_in_frame_num_value_allowed_flag
    width_mbs = br.ue() + 1
    height_map_units = br.ue() + 1
    frame_mbs_only = br.u(1)
    if not frame_mbs_only:
        br.u(1)  # mb_adaptive_frame_field_flag
    br.u(1)  # direct_8x8_inference_flag
    crop = (0, 0, 0, 0)
    if br.u(1):
        crop = (br.ue(), br.ue(), br.ue(), br.ue())
    if chroma_format_idc == 0 or separate_planes:
        crop_x, crop_y = 1, 2 - frame_mbs_only
    else:
        sub_w = 1 if chroma_format_idc == 3 else 2
        sub_h = 2 if chroma_format_idc == 1 else 1
        crop_x, crop_y = sub_w, sub_h * (2 - frame_mbs_only)
    width = width_mbs * 16 - crop_x * (crop[0] + crop[1])
    height = (2 - frame_mbs_only) * height_map_units * 16 - crop_y * (crop[2] + crop[3])

    vui = {
        "vui_present": False,
        "video_signal_type_present": False,
        "full_range": None,
        "colour_description_present": False,
        "colour_primaries": None,
        "transfer_characteristics": None,
        "matrix_coefficients": None,
    }
    if br.u(1):  # vui_parameters_present_flag
        vui["vui_present"] = True
        if br.u(1):  # aspect_ratio_info_present_flag
            if br.u(8) == 255:
                br.u(16)
                br.u(16)
        if br.u(1):  # overscan_info_present_flag
            br.u(1)
        if br.u(1):  # video_signal_type_present_flag
            vui["video_signal_type_present"] = True
            br.u(3)  # video_format
            vui["full_range"] = br.u(1)
            if br.u(1):  # colour_description_present_flag
                vui["colour_description_present"] = True
                vui["colour_primaries"] = br.u(8)
                vui["transfer_characteristics"] = br.u(8)
                vui["matrix_coefficients"] = br.u(8)
    return {
        "sps_id": sps_id,
        "profile_idc": profile_idc,
        "level_idc": level_idc,
        "chroma_format_idc": chroma_format_idc,
        "bit_depth_luma": bit_depth_luma,
        "bit_depth_chroma": bit_depth_chroma,
        "max_num_ref_frames": max_num_ref_frames,
        "frame_mbs_only": frame_mbs_only,
        "width": width,
        "height": height,
        **vui,
    }


def parse_pps_ids(nal: bytes) -> tuple[int, int]:
    """返回 (pps_id, 引用的 sps_id)。"""
    br = BitReader(ebsp_to_rbsp(nal[1:16]))
    return br.ue(), br.ue()


def parse_slice_header(nal: bytes) -> tuple[str, int]:
    """返回 (slice_type 名称, 引用的 pps_id)。"""
    br = BitReader(ebsp_to_rbsp(nal[1:16]))
    br.ue()  # first_mb_in_slice
    st = SLICE_NAMES[br.ue() % 5]
    return st, br.ue()


def slice_type(nal: bytes) -> str:
    return parse_slice_header(nal)[0]


def parse_x264_options(text: str) -> tuple[dict[str, str], str | None]:
    m = re.search(r"core \d+(?: r\d+)?", text)
    core = m.group(0) if m else None
    opts: dict[str, str] = {}
    if "options:" in text:
        for tok in text.split("options:", 1)[1].split():
            if "=" in tok:
                k, v = tok.split("=", 1)
                opts[k] = v
    return opts, core


def parse_x264_sei(nal: bytes) -> tuple[dict[str, str], str | None] | None:
    """从 SEI NAL 中提取 x264 参数串；不是 x264 SEI 或解析失败时返回 None。"""
    rbsp = ebsp_to_rbsp(nal[1:])
    i = 0
    try:
        while i < len(rbsp) - 1:  # 末字节为 rbsp_trailing_bits
            ptype = 0
            while rbsp[i] == 0xFF:
                ptype += 255
                i += 1
            ptype += rbsp[i]
            i += 1
            psize = 0
            while rbsp[i] == 0xFF:
                psize += 255
                i += 1
            psize += rbsp[i]
            i += 1
            payload = rbsp[i : i + psize]
            i += psize
            if ptype == 5 and len(payload) > 16 and payload[:16] == X264_UUID:
                text = payload[16:].split(b"\x00", 1)[0].decode("ascii", "replace")
                return parse_x264_options(text)
    except IndexError:
        return None
    return None


@dataclass(slots=True)
class FrameInfo:
    index: int  # 该路在整条 episode 中的帧序（按分片顺序拼接）
    file: str
    channel_id: int
    ordinal: int  # 文件内该 channel 的物理序号
    log_time: int
    annexb: bool
    is_idr: bool
    slice_types: frozenset[str]
    params_before_vcl: bool  # 首个 VCL NAL 之前同时出现过 SPS 和 PPS
    param_issues: tuple[str, ...]
    digest: bytes
    parse_error: str | None = None

    @property
    def is_intra_only(self) -> bool:
        return bool(self.slice_types) and self.slice_types <= {"I", "SI"}


@dataclass
class StreamSummary:
    """一路相机的逐帧摘要。只保存小体积信息，不保留码流，长录也能放进内存。"""

    topic: str
    frames: list[FrameInfo] = field(default_factory=list)
    formats: set[str] = field(default_factory=set)
    # 出现过的 x264 参数组合（按首次出现顺序）：(帧序, core, options)
    x264_variants: list[tuple[int, str | None, dict[str, str]]] = field(default_factory=list)
    # 出现过的 SPS 解析结果（按内容去重）：(帧序, 解析结果)
    sps_variants: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    sps_errors: list[tuple[int, str]] = field(default_factory=list)
    param_changes: list[tuple[int, str, int]] = field(default_factory=list)  # (帧序, sps/pps, id)
    _sps: dict[int, bytes] = field(default_factory=dict, repr=False)
    _pps: dict[int, tuple[bytes, int]] = field(default_factory=dict, repr=False)
    _sps_seen: set[bytes] = field(default_factory=set, repr=False)
    _pps_seen: set[bytes] = field(default_factory=set, repr=False)

    @property
    def sps_nals(self) -> set[bytes]:
        return set(self._sps_seen)

    @property
    def pps_nals(self) -> set[bytes]:
        return set(self._pps_seen)

    @property
    def x264_options(self) -> dict[str, str] | None:
        return self.x264_variants[0][2] if self.x264_variants else None

    @property
    def x264_core(self) -> str | None:
        return self.x264_variants[0][1] if self.x264_variants else None

    def add(self, au: bytes, fmt: str, log_time: int, file: str = "", channel_id: int = 0, ordinal: int = 0) -> FrameInfo:
        self.formats.add(fmt)
        index = len(self.frames)
        nals = split_annexb(au)
        if nals is None:
            info = FrameInfo(index, file, channel_id, ordinal, log_time, False, False, frozenset(), False, (),
                             b"", "缺少 Annex-B 起始码")
            self.frames.append(info)
            return info
        types = [nal[0] & 0x1F for nal in nals]
        is_idr = NAL_IDR in types
        slices: set[str] = set()
        issues: list[str] = []
        err: str | None = None
        au_sps: set[int] = set()
        au_pps: set[int] = set()
        params_ok: bool | None = None
        for nal, t in zip(nals, types):
            if t == NAL_SPS:
                try:
                    sps = parse_sps(nal)
                except (IndexError, ValueError) as exc:
                    self.sps_errors.append((index, f"SPS 解析失败：{exc}"))
                    continue
                sid = sps["sps_id"]
                old = self._sps.get(sid)
                if old is not None and old != nal:
                    self.param_changes.append((index, "sps", sid))
                    if not is_idr:
                        issues.append(f"非 IDR 访问单元中 SPS {sid} 内容变化")
                self._sps[sid] = nal
                if params_ok is None:
                    au_sps.add(sid)
                if nal not in self._sps_seen:
                    self._sps_seen.add(nal)
                    self.sps_variants.append((index, sps))
            elif t == NAL_PPS:
                try:
                    pid, ref_sps = parse_pps_ids(nal)
                except (IndexError, ValueError) as exc:
                    issues.append(f"PPS 解析失败：{exc}")
                    continue
                old_pps = self._pps.get(pid)
                if old_pps is not None and old_pps[0] != nal:
                    self.param_changes.append((index, "pps", pid))
                    if not is_idr:
                        issues.append(f"非 IDR 访问单元中 PPS {pid} 内容变化")
                if ref_sps not in self._sps:
                    issues.append(f"PPS {pid} 引用了未定义的 SPS {ref_sps}")
                self._pps[pid] = (nal, ref_sps)
                self._pps_seen.add(nal)
                if params_ok is None:
                    au_pps.add(pid)
            elif t == NAL_SEI:
                sei = parse_x264_sei(nal)
                if sei is not None:
                    opts, core = sei
                    if not self.x264_variants or self.x264_variants[-1][1:] != (core, opts):
                        self.x264_variants.append((index, core, opts))
            elif t in VCL_TYPES:
                if params_ok is None:
                    params_ok = bool(au_sps) and bool(au_pps)
                try:
                    st, pid = parse_slice_header(nal)
                except (IndexError, ValueError, KeyError) as exc:
                    err = f"slice header 解析失败：{exc}"
                    continue
                slices.add(st)
                pps = self._pps.get(pid)
                if pps is None:
                    issues.append(f"slice 引用了未定义的 PPS {pid}")
                elif is_idr and (pid not in au_pps or pps[1] not in au_sps):
                    issues.append(f"IDR 引用的 PPS {pid}/SPS {pps[1]} 未在本访问单元首个 VCL 之前出现")
        info = FrameInfo(
            index=index,
            file=file,
            channel_id=channel_id,
            ordinal=ordinal,
            log_time=log_time,
            annexb=True,
            is_idr=is_idr,
            slice_types=frozenset(slices),
            params_before_vcl=bool(params_ok),
            param_issues=tuple(dict.fromkeys(issues)),
            digest=vcl_digest(nals),
            parse_error=err,
        )
        self.frames.append(info)
        return info


# ---- 色彩码点（ITU-T H.273 / H.264 Table E-3..E-5）----

PRIMARIES = {1: "bt709", 2: "unspecified", 4: "bt470m", 5: "bt470bg", 6: "smpte170m", 7: "smpte240m",
             8: "film", 9: "bt2020", 10: "smpte428", 11: "smpte431", 12: "smpte432", 22: "ebu3213"}
TRANSFER = {1: "bt709", 2: "unspecified", 4: "gamma22", 5: "gamma28", 6: "smpte170m", 7: "smpte240m",
            8: "linear", 9: "log100", 10: "log316", 11: "iec61966-2-4", 12: "bt1361e", 13: "iec61966-2-1",
            14: "bt2020-10", 15: "bt2020-12", 16: "smpte2084", 17: "smpte428", 18: "arib-std-b67"}
MATRIX = {0: "gbr", 1: "bt709", 2: "unspecified", 4: "fcc", 5: "bt470bg", 6: "smpte170m", 7: "smpte240m",
          8: "ycgco", 9: "bt2020nc", 10: "bt2020c", 11: "smpte2085", 14: "ictcp"}

# 规范/设备清单用语 → 可接受的码点。可在认证目标 encoding_policy.color_aliases 中覆盖或补充。
DEFAULT_COLOR_ALIASES: dict[str, dict[str, list[int]]] = {
    "primaries": {
        "bt709": [1], "bt601": [5, 6], "bt601-625": [5], "bt601-525": [6], "bt470bg": [5],
        "smpte170m": [6], "bt2020": [9], "display-p3": [12], "p3": [12],
    },
    "transfer": {
        "bt709": [1], "bt601": [6], "smpte170m": [6], "srgb": [13], "iec61966-2-1": [13],
        "bt2020": [14], "bt2020-10": [14], "bt2020-12": [15], "linear": [8], "pq": [16], "hlg": [18],
    },
    "matrix": {
        "bt709": [1], "bt601": [5, 6], "bt601-625": [5], "bt601-525": [6], "bt470bg": [5],
        "smpte170m": [6], "bt2020": [9], "bt2020nc": [9], "rgb": [0], "gbr": [0],
    },
}
RANGE_NAMES = {0: "limited", 1: "full"}
RANGE_ALIASES = {"limited": 0, "tv": 0, "mpeg": 0, "full": 1, "pc": 1, "jpeg": 1}
