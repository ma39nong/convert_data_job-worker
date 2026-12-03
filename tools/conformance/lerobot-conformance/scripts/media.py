"""Read each displayed frame and the AVC NAL units actually carried by MP4."""

import hashlib
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction

import av
import numpy as np

from bits import color, h264
from common import MissingEvidence, require
from mp4 import colour_boxes


def published_size(size):
    require(len(size) == 2 and all(type(x) is int and x > 0 for x in size), f"输入宽高非法 {size}")
    w, h = size
    if max(w, h) <= 640:
        return w, h
    short = max(2, 2 * round(Fraction(320 * min(w, h), max(w, h))))
    return (640, short) if w >= h else (short, 640)


def parameter_sets(extra):
    require(extra and len(extra) >= 7 and extra[0] == 1, "缺少 AVCDecoderConfigurationRecord")
    length_size = 1 + (extra[4] & 3)
    offset = 6
    groups = []
    for count in [extra[5] & 31, None]:
        if count is None:
            count = extra[offset]
            offset += 1
        group = set()
        for _ in range(count):
            n = int.from_bytes(extra[offset : offset + 2], "big")
            offset += 2
            require(n and offset + n <= len(extra), "avcC 参数集截断")
            group.add(extra[offset : offset + n])
            offset += n
        groups.append(group)
    return length_size, groups[0], groups[1]


def pixels_digest(frame):
    return hashlib.sha256(frame.to_ndarray(format="yuv420p").tobytes()).digest()


@dataclass
class Film:
    size: tuple = ()
    pts: list = field(default_factory=list)
    idrs: list = field(default_factory=list)
    vcls: list = field(default_factory=list)
    planes: list = field(default_factory=list)
    sps: set = field(default_factory=set)
    pps: set = field(default_factory=set)
    sei: list = field(default_factory=list)
    time_base: Fraction = Fraction(1)
    track_id: int = 0


def scan_movie(path, native):
    film = Film()
    with av.open(str(path)) as container:
        require("mp4" in container.format.name.split(","), "容器不是 MP4")
        require(len(container.streams.video) == 1, "每份媒体文件须有且仅有一条视频轨")
        stream = container.streams.video[0]
        codec = stream.codec_context
        require(codec.name == "h264", f"视频编码为 {codec.name}")
        codec.thread_count = 1
        codec.options = {**codec.options, "err_detect": "explode"}
        film.time_base = Fraction(stream.time_base)
        film.track_id = stream.id
        if native:
            length, film.sps, film.pps = parameter_sets(codec.extradata)
        packet_pts = []
        for packet in container.demux(stream):
            if native and packet.size:
                require(packet.pts is not None and packet.pts == packet.dts, "发布包 DTS/PTS 不符")
                packet_pts.append(packet.pts)
                nals = h264.split_length_prefixed(bytes(packet), length)
                require(nals, "MP4 访问单元 NAL 长度无效")
                slices = {n[0] & 31 for n in nals}
                require(bool(slices & {1, 5}), "样本缺少 VCL")
                for nal in nals:
                    kind = nal[0] & 31
                    if kind in (1, 5):
                        require(h264.slice_type(nal) != "B", "存在 B slice")
                    elif kind == 7:
                        film.sps.add(nal)
                    elif kind == 8:
                        film.pps.add(nal)
                    elif kind == 6:
                        options = h264.parse_x264_sei(nal)
                        if options and options[0] not in film.sei:
                            film.sei.append(options[0])
                film.idrs.append(5 in slices)
                film.vcls.append(h264.vcl_digest(nals))
            for frame in packet.decode():
                require(not frame.is_corrupt, "解码器报告损坏帧")
                size = (frame.width, frame.height)
                if not film.size:
                    film.size = size
                require(film.size == size, "一个 MP4 中解码尺寸变化")
                film.pts.append(frame.pts)
                if native:
                    require(
                        frame.format.name in ("yuv420p", "yuvj420p"),
                        f"非 8-bit 4:2:0：{frame.format.name}",
                    )
                    film.planes.append(pixels_digest(frame))
        require(film.pts, "没有可解码帧")
        if stream.frames:
            require(stream.frames == len(film.pts), "轨道声明帧数与实际解码不符")
        if native:
            require(
                film.pts == packet_pts and all(b > a for a, b in zip(film.pts, film.pts[1:])),
                "显示 PTS / 样本顺序非法",
            )
            require(film.idrs[0] and film.sps and film.pps, "缺少独立 IDR 起点或 SPS/PPS")
            keys = [i for i, yes in enumerate(film.idrs) if yes] + [len(film.pts)]
            require(max(b - a for a, b in zip(keys, keys[1:])) <= 30, "实际 IDR 依赖超过 GOP 30")
    return film


def feature_size(desc):
    names, shape = desc["names"], desc["shape"]
    require(len(names) == len(shape) == 3, "视频 shape/names 必须有三个维度")
    channels = [i for i, n in enumerate(names) if n in ("channel", "channels")]
    require(len(channels) == 1 and shape[channels[0]] == 3, "RGB 通道数错误")
    return shape[names.index("width")], shape[names.index("height")]


def verify_signal(path, film, declared):
    boxes_found = colour_boxes(path)
    for metadata in boxes_found:
        require(
            not color.compare(declared, metadata, color.aliases({}), "nclx"),
            f"色彩声明与 colr 不符 {metadata}",
        )
        for nal in film.sps:
            vui = color.vui_codes(h264.parse_sps(nal))
            require(vui == metadata, f"SPS/VUI {vui} 与 colr {metadata} 不符")
    return boxes_found[0]


def rgb_compare(audit, path, signal):
    """Explicit reference matrix/range versus the RGB path used by a PyAV loader.

    Both outputs stay in the declared primaries/transfer (no RGB gamut conversion).
    """
    matrices = {1: "bt709", 5: "bt601", 6: "bt601", 9: "bt2020"}
    matrix = matrices.get(signal["matrix"])
    if matrix is None:
        raise MissingEvidence(f"独立 RGB 参考路径暂未覆盖矩阵 {signal['matrix']}")
    scale = f"scale=in_color_matrix={matrix}:in_range={'full' if signal['range'] else 'limited'}:out_range=full,format=rgb24"
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-threads",
        "1",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-vf",
        scale,
        "-threads",
        "1",
        "-vsync",
        "0",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    import shutil

    if not shutil.which("ffmpeg"):
        raise MissingEvidence("缺少 ffmpeg，不能独立复核 RGB")
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        largest = 0
        try:
            with av.open(str(path)) as container:
                for frame in container.decode(video=0):
                    actual = frame.to_ndarray(format="rgb24")
                    raw = proc.stdout.read(actual.size)
                    require(len(raw) == actual.size, "显式色彩参考输出提前结束")
                    ref = np.frombuffer(raw, dtype=np.uint8).reshape(actual.shape)
                    largest = max(largest, int(np.abs(ref.astype(np.int16) - actual).max()))
            require(not proc.stdout.read(1) and proc.wait() == 0, "两条 RGB 解码路径帧数不符")
        finally:
            if proc.poll() is None:
                proc.kill()
    audit.metrics["max_rgb_code_difference"] = max(audit.metrics["max_rgb_code_difference"], largest)
    require(
        largest <= 2,
        f"显式色彩参考路径与 PyAV 加载路径最大 RGB 码值差 {largest}，超过规范允许容差 2",
    )
