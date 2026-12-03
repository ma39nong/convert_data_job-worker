"""一次遍历整条 episode 的全部 MCAP 文件，产出各检查共享的摘要（ctx.cache["scan"]）。

按文件物理记录顺序读取（StreamReader），因此：
- 中断后缺少 summary/footer 的分片也能读到最后一条完整记录；
- 只保存小体积信息（log_time、publish_time、header/timestamp、逐帧摘要），不保留传感器负载。
"""
from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from array import array
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from mcap.exceptions import EndOfFile, McapError
from mcap.records import Channel, Chunk, DataEnd, Footer, Header, Message, Schema, Statistics
from mcap.stream_reader import CRCValidationError, StreamReader, breakup_chunk
from mcap_ros2.decoder import DecoderFactory

from . import rvl
from .episode import (
    COMPRESSED_IMAGE_TYPE,
    FLOAT_DEPTH_SUFFIX,
    IMAGE_TYPE,
    RGB_SUFFIX,
    RGB_TYPE,
    RVL_SUFFIX,
    TOPIC_CLOCK_MAPPING,
    TOPIC_EVENTS,
    channel_by_topic,
    mcap_paths,
)
from .h264 import StreamSummary
from .model import RunContext
from .ros2msg import header_is_first_field, normalize_type

STRING_TYPE = "std_msgs/String"
POINTCLOUD2_TYPE = "sensor_msgs/PointCloud2"
CAMERA_INFO = "sensor_msgs/CameraInfo"
AUX_KINDS = ("clock", "event")
_MAX_SAMPLES = 20
_ENC_PATTERN = re.compile(r"^(8U|8S|16U|16S|32S|32F|64F)C([1-9]\d*)$")
_NAMED_IMAGE_BPP: dict[str, tuple[int, int]] = {
    "mono8": (1, 1),
    "mono16": (1, 2),
    "rgb8": (3, 1),
    "bgr8": (3, 1),
    "rgba8": (4, 1),
    "bgra8": (4, 1),
    "rgb16": (3, 2),
    "bgr16": (3, 2),
    "rgba16": (4, 2),
    "bgra16": (4, 2),
    "bayer_rggb8": (1, 1),
    "bayer_bggr8": (1, 1),
    "bayer_gbrg8": (1, 1),
    "bayer_grbg8": (1, 1),
    "bayer_rggb16": (1, 2),
    "bayer_bggr16": (1, 2),
    "bayer_gbrg16": (1, 2),
    "bayer_grbg16": (1, 2),
    "yuv422": (2, 1),
    "yuv422_yuy2": (2, 1),
}
_DEPTH_BYTES = {"8U": 1, "8S": 1, "16U": 2, "16S": 2, "32S": 4, "32F": 4, "64F": 8}


@dataclass(slots=True)
class ChannelInfo:
    file: str
    channel_id: int
    topic: str
    message_encoding: str
    schema_name: str  # 规范化为 pkg/Type；无 schema 为空串
    schema_encoding: str
    schema_data: bytes
    kind: str
    header_first: bool


@dataclass
class FileScan:
    name: str
    path: Path
    size: int = 0
    profile: str | None = None
    library: str | None = None
    reached_end: bool = False
    error: str | None = None
    error_kind: str | None = None  # truncated / crc / invalid / other
    channels: dict[int, ChannelInfo] = field(default_factory=dict)
    counts: Counter = field(default_factory=Counter)
    schema_names_without_channel: set[str] = field(default_factory=set)
    orphan_messages: int = 0
    unchunked_messages: int = 0
    first_log_time: int | None = None
    last_log_time: int | None = None
    chunk_count: int = 0
    chunk_compressions: Counter = field(default_factory=Counter)
    chunk_crc_zero: int = 0
    chunk_crc_errors: list[dict] = field(default_factory=list)
    data_section_crc: int | None = None
    data_section_crc_ok: bool | None = None
    footer: dict | None = None
    summary_crc_ok: bool | None = None
    statistics_present: bool = False


@dataclass
class EpisodeScan:
    files: list[FileScan] = field(default_factory=list)
    # 业务消息：(file, channel_id) -> 每条消息的 log_time / publish_time / sequence / 首字段时间戳
    log_times: dict[tuple[str, int], array] = field(default_factory=dict)
    publish_times: dict[tuple[str, int], array] = field(default_factory=dict)
    sequences: dict[tuple[str, int], array] = field(default_factory=dict)
    stamps: dict[tuple[str, int], array] = field(default_factory=dict)
    clock_mappings: list[dict[str, Any]] = field(default_factory=list)
    clock_mapping_errors: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    event_errors: list[dict[str, Any]] = field(default_factory=list)
    video: dict[str, StreamSummary] = field(default_factory=dict)
    rvl_frames: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    rvl_total: Counter = field(default_factory=Counter)
    rvl_decoded: Counter = field(default_factory=Counter)
    float_depth: dict[str, dict[str, Any]] = field(default_factory=dict)
    camera_info: dict[str, set[tuple[int, int]]] = field(default_factory=dict)
    tactile_checked: int = 0
    tactile_errors: list[dict[str, Any]] = field(default_factory=list)
    tactile_topics: set[str] = field(default_factory=set)
    decode_failures: dict[str, str] = field(default_factory=dict)  # topic -> 首个解码错误
    ffprobe: dict[str, dict[str, Any]] = field(default_factory=dict)  # topic -> 可解码帧统计

    def channels(self) -> Iterator[ChannelInfo]:
        for fs in self.files:
            yield from fs.channels.values()

    def topic_kind(self, kind: str) -> set[str]:
        return {c.topic for c in self.channels() if c.kind == kind}

    def channel(self, file: str, cid: int) -> ChannelInfo | None:
        for fs in self.files:
            if fs.name == file:
                return fs.channels.get(cid)
        return None

    def topic_message_counts(self) -> Counter:
        out: Counter = Counter()
        for fs in self.files:
            for cid, n in fs.counts.items():
                ch = fs.channels.get(cid)
                if ch is not None:
                    out[ch.topic] += n
        return out

    def topic_log_times(self, topic: str) -> list[int]:
        out: list[int] = []
        for fs in self.files:
            for cid, ch in fs.channels.items():
                if ch.topic == topic and (fs.name, cid) in self.log_times:
                    out.extend(self.log_times[(fs.name, cid)])
        return out

    def topic_publish_times(self, topic: str) -> list[int]:
        out: list[int] = []
        for fs in self.files:
            for cid, ch in fs.channels.items():
                if ch.topic == topic and (fs.name, cid) in self.publish_times:
                    out.extend(self.publish_times[(fs.name, cid)])
        return out


def _classify(topic: str, schema_name: str) -> str:
    if topic == TOPIC_CLOCK_MAPPING and schema_name == STRING_TYPE:
        return "clock"
    if topic == TOPIC_EVENTS and schema_name == STRING_TYPE:
        return "event"
    if schema_name == normalize_type(RGB_TYPE) and topic.endswith(RGB_SUFFIX):
        return "rgb"
    if schema_name == normalize_type(COMPRESSED_IMAGE_TYPE) and topic.endswith(RVL_SUFFIX):
        return "rvl"
    if schema_name == normalize_type(IMAGE_TYPE) and topic.endswith(FLOAT_DEPTH_SUFFIX) and "/tactile/" not in topic:
        return "float_depth"
    if schema_name == CAMERA_INFO:
        return "camera_info"
    if "/tactile/" in topic and schema_name == normalize_type(IMAGE_TYPE):
        return "tactile_image"
    if "/tactile/" in topic and schema_name == POINTCLOUD2_TYPE:
        return "tactile_cloud"
    return "other"


def _image_encoding_spec(encoding: str) -> tuple[int, int] | None:
    """返回 (channels, bytes_per_channel)；无法识别时返回 None。"""
    enc = encoding.strip()
    if enc in _NAMED_IMAGE_BPP:
        return _NAMED_IMAGE_BPP[enc]
    m = _ENC_PATTERN.match(enc)
    if m:
        return int(m.group(2)), _DEPTH_BYTES[m.group(1)]
    return None


def _validate_tactile_image(m: Any, ch_cfg: dict[str, Any] | None) -> list[str]:
    errs: list[str] = []
    h = int(getattr(m, "height", 0))
    w = int(getattr(m, "width", 0))
    step = int(getattr(m, "step", 0))
    enc = str(getattr(m, "encoding", "") or "")
    data = getattr(m, "data", b"") or b""
    n = len(data)
    if h <= 0 or w <= 0:
        errs.append(f"宽高非法：{w}x{h}")
    spec = _image_encoding_spec(enc)
    if spec is None:
        errs.append(f"未知或非法 Image encoding：{enc!r}")
    else:
        channels, bpc = spec
        min_step = w * channels * bpc
        if step < min_step:
            errs.append(f"step={step}<width×bpp={min_step}")
        if n != step * h:
            errs.append(f"len(data)={n}≠step×height={step * h}")
        if isinstance(ch_cfg, dict):
            decl_enc = ch_cfg.get("encoding")
            if decl_enc and enc != str(decl_enc):
                errs.append(f"encoding={enc!r} 与 devices.yaml 声明 {decl_enc!r} 不一致")
            decl_w, decl_h = ch_cfg.get("width"), ch_cfg.get("height")
            if isinstance(decl_w, int) and decl_w != w:
                errs.append(f"width={w} 与 devices.yaml 声明 {decl_w} 不一致")
            if isinstance(decl_h, int) and decl_h != h:
                errs.append(f"height={h} 与 devices.yaml 声明 {decl_h} 不一致")
            names = ch_cfg.get("component_names")
            units = ch_cfg.get("component_units")
            if isinstance(names, list) and isinstance(units, list) and len(names) != len(units):
                errs.append(f"devices.yaml component_names 长度 {len(names)} ≠ component_units 长度 {len(units)}")
            if isinstance(names, list) and names and len(names) not in (1, channels):
                errs.append(f"devices.yaml component_names 长度 {len(names)} 与通道数 {channels} 不一致")
    return errs


def _validate_tactile_cloud(m: Any, ch_cfg: dict[str, Any] | None) -> list[str]:
    errs: list[str] = []
    h = int(getattr(m, "height", 0))
    w = int(getattr(m, "width", 0))
    pstep = int(getattr(m, "point_step", 0))
    rstep = int(getattr(m, "row_step", 0))
    fields = getattr(m, "fields", None) or []
    data = getattr(m, "data", b"") or b""
    n = len(data)
    if h <= 0 or w <= 0:
        errs.append(f"PointCloud2 宽高非法：{w}x{h}")
    if pstep <= 0:
        errs.append(f"point_step 非法：{pstep}")
    if rstep < w * pstep:
        errs.append(f"row_step={rstep}<width×point_step={w * pstep}")
    if n != rstep * h:
        errs.append(f"len(data)={n}≠row_step×height={rstep * h}")
    if not fields:
        errs.append("PointCloud2 缺少 fields 定义")
    return errs


def _load_events_jsonl(es: EpisodeScan, episode_dir: Path) -> None:
    path = episode_dir / "events.jsonl"
    if not path.is_file():
        return
    seen = {
        (e.get("event_id"), e.get("event_type"), e.get("phase"), e.get("stamp_ns"))
        for e in es.events
        if e.get("event_id")
    }
    try:
        lines = path.read_text("utf-8").splitlines()
    except OSError as exc:
        es.event_errors.append({"file": "events.jsonl", "issue": f"无法读取：{exc}"})
        return
    for lineno, raw in enumerate(lines, 1):
        text = raw.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            if len(es.event_errors) < _MAX_SAMPLES:
                es.event_errors.append({"file": "events.jsonl", "line": lineno, "issue": f"JSON 解析失败：{exc}"})
            continue
        if not isinstance(obj, dict):
            if len(es.event_errors) < _MAX_SAMPLES:
                es.event_errors.append({"file": "events.jsonl", "line": lineno, "issue": "事件行不是 JSON 对象"})
            continue
        key = (obj.get("event_id"), obj.get("event_type"), obj.get("phase"), obj.get("stamp_ns"))
        if obj.get("event_id") and key in seen:
            continue
        if obj.get("event_id"):
            seen.add(key)
        stamp = obj.get("stamp_ns")
        es.events.append({
            "file": "events.jsonl",
            "line": lineno,
            "log_time": int(stamp) if isinstance(stamp, int) else 0,
            **obj,
        })

def cdr_header_stamp(data: bytes) -> int | None:
    """首字段为 std_msgs/Header 或 builtin_interfaces/Time 的 CDR 消息：直接读取 (int32 sec, uint32 nanosec)。"""
    if len(data) < 12:
        return None
    endian = "<" if data[1] & 1 else ">"
    sec, nsec = struct.unpack_from(endian + "iI", data, 4)
    return sec * 1_000_000_000 + nsec


def _stamp_ns(header: Any) -> int | None:
    stamp = getattr(header, "stamp", None)
    if stamp is None:
        return None
    return int(getattr(stamp, "sec", 0)) * 1_000_000_000 + int(getattr(stamp, "nanosec", 0))


def _read_footer(path: Path, size: int) -> tuple[dict | None, bool | None]:
    """读取 Footer 并校验 summary CRC。返回 (footer, summary_crc_ok)。"""
    if size < 8 + 29 + 8:
        return None, None
    with path.open("rb") as f:
        f.seek(size - 8 - 29)
        tail = f.read(29 + 8)
        if tail[-8:] != b"\x89MCAP0\r\n" or tail[0] != 0x02:
            return None, None
        summary_start, summary_offset_start, summary_crc = struct.unpack_from("<QQI", tail, 9)
        footer = {"summary_start": summary_start, "summary_offset_start": summary_offset_start,
                  "summary_crc": summary_crc}
        if summary_crc == 0:
            return footer, None
        start = summary_start if summary_start else size - 8 - 29
        f.seek(start)
        body = f.read((size - 8 - 4) - start)
        return footer, (zlib.crc32(body) & 0xFFFFFFFF) == summary_crc


class _FfprobeSink:
    """把一路 H.264 access unit 流式送入 ffprobe，统计可完整解码的帧数与解码错误。"""

    def __init__(self, exe: str, tmpdir: Path, name: str) -> None:
        self.err_path = tmpdir / f"{name}.err"
        self.out_path = tmpdir / f"{name}.json"
        self._err = self.err_path.open("wb")
        self._out = self.out_path.open("wb")
        self.proc = subprocess.Popen(
            [exe, "-v", "error", "-f", "h264", "-count_frames", "-select_streams", "v:0",
             "-show_entries", "stream=nb_read_frames", "-of", "json", "-i", "pipe:0"],
            stdin=subprocess.PIPE, stdout=self._out, stderr=self._err,
        )
        self.broken = False
        self.fed = 0

    def feed(self, au: bytes) -> None:
        if self.broken or self.proc.stdin is None:
            return
        try:
            self.proc.stdin.write(au)
            self.fed += 1
        except (BrokenPipeError, OSError):
            self.broken = True

    def finish(self) -> dict[str, Any]:
        import json

        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=1800)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self._err.close()
        self._out.close()
        errors = [ln for ln in self.err_path.read_text("utf-8", "replace").splitlines() if ln.strip()]
        frames = None
        try:
            streams = json.loads(self.out_path.read_text("utf-8") or "{}").get("streams") or []
            if streams and streams[0].get("nb_read_frames") not in (None, "N/A"):
                frames = int(streams[0]["nb_read_frames"])
        except (ValueError, KeyError):
            pass
        return {"decoded_frames": frames, "fed_frames": self.fed, "error_lines": len(errors),
                "error_samples": errors[:5], "returncode": self.proc.returncode, "broken_pipe": self.broken}


def _depth_stride(ctx: RunContext) -> int:
    value = ctx.scenario_param("depth_decode_stride")
    if value is None:
        value = (ctx.target.get("depth_policy") or {}).get("decode_stride", 1)
    return max(1, int(value))


def scan_episode(ctx: RunContext) -> EpisodeScan:
    if "scan" in ctx.cache:
        return ctx.cache["scan"]
    es = EpisodeScan()
    stride = _depth_stride(ctx)
    ch_map = channel_by_topic(ctx)
    exe = shutil.which("ffprobe")
    with tempfile.TemporaryDirectory(prefix="conformance_") as tmp:  # 不写入 episode 目录
        sinks: dict[str, _FfprobeSink] = {}
        for path in mcap_paths(ctx.episode_dir):
            _scan_file(es, path, ctx.episode_dir, stride, ch_map, lambda topic: _sink(sinks, exe, Path(tmp), topic))
        for topic, sink in sinks.items():
            es.ffprobe[topic] = sink.finish()
    _load_events_jsonl(es, ctx.episode_dir)
    ctx.cache["scan"] = es
    return es

def _sink(sinks: dict[str, _FfprobeSink], exe: str | None, tmp: Path, topic: str) -> _FfprobeSink | None:
    if exe is None:
        return None
    if topic not in sinks:
        sinks[topic] = _FfprobeSink(exe, tmp, f"s{len(sinks)}")
    return sinks[topic]


def _scan_file(es: EpisodeScan, path: Path, episode_dir: Path, stride: int, ch_map: dict[str, dict[str, Any]],
               sink_for: Callable[[str], _FfprobeSink | None]) -> None:
    fs = FileScan(name=path.relative_to(episode_dir).as_posix(), path=path, size=path.stat().st_size)
    es.files.append(fs)
    schemas: dict[int, Schema] = {}
    decoders: dict[int, Callable[[bytes], Any] | None] = {}
    factory = DecoderFactory()  # 每个文件独立：schema id 只在文件内唯一
    _schema_id: dict[int, int] = {}

    def decoder(info: ChannelInfo) -> Callable[[bytes], Any] | None:
        if info.channel_id not in decoders:
            schema = schemas.get(_schema_id[info.channel_id])
            try:
                decoders[info.channel_id] = factory.decoder_for(info.message_encoding, schema)
            except Exception as exc:  # schema 无法解析
                decoders[info.channel_id] = None
                es.decode_failures.setdefault(info.topic, f"schema 解析失败：{exc}")
        return decoders[info.channel_id]

    def on_channel(rec: Channel) -> None:
        if rec.id in fs.channels:
            return
        schema = schemas.get(rec.schema_id)
        name = normalize_type(schema.name) if schema else ""
        data = bytes(schema.data) if schema else b""
        header_first = False
        if schema is not None and schema.encoding == "ros2msg":
            try:
                header_first = header_is_first_field(schema.name, data.decode("utf-8", "replace"))
            except Exception:
                header_first = False
        info = ChannelInfo(fs.name, rec.id, rec.topic, rec.message_encoding, name,
                           schema.encoding if schema else "", data, _classify(rec.topic, name), header_first)
        fs.channels[rec.id] = info
        _schema_id[rec.id] = rec.schema_id
        if info.kind not in AUX_KINDS:
            es.sequences[(fs.name, rec.id)] = array("I")
            es.log_times[(fs.name, rec.id)] = array("q")
            es.publish_times[(fs.name, rec.id)] = array("q")
            if header_first:
                es.stamps[(fs.name, rec.id)] = array("q")

    def on_message(msg: Message) -> None:
        info = fs.channels.get(msg.channel_id)
        if info is None:
            fs.orphan_messages += 1
            return
        ordinal = fs.counts[msg.channel_id]
        fs.counts[msg.channel_id] += 1
        if fs.first_log_time is None or msg.log_time < fs.first_log_time:
            fs.first_log_time = msg.log_time
        if fs.last_log_time is None or msg.log_time > fs.last_log_time:
            fs.last_log_time = msg.log_time
        key = (fs.name, msg.channel_id)
        kind = info.kind
        if kind not in AUX_KINDS:
            es.sequences[key].append(msg.sequence)
            es.log_times[key].append(msg.log_time)
            es.publish_times[key].append(msg.publish_time)
            if info.header_first:
                stamp = cdr_header_stamp(msg.data)
                es.stamps[key].append(-1 if stamp is None else stamp)
            if kind == "other":
                return
        dec = decoder(info)
        if dec is None:
            es.decode_failures.setdefault(info.topic, "没有可用的解码器（schema 缺失或非 ros2msg）")
            return
        try:
            m = dec(msg.data)
        except Exception as exc:
            es.decode_failures.setdefault(info.topic, f"解码失败：{type(exc).__name__}: {exc}")
            return
        _handle_decoded(es, fs, info, key, ordinal, msg, m, stride, ch_map.get(info.topic), sink_for)

    reader_file = path.open("rb")
    try:
        reader = StreamReader(reader_file, emit_chunks=True, validate_crcs=True)
        for rec in reader.records:
            if isinstance(rec, Header):
                fs.profile, fs.library = rec.profile, rec.library
            elif isinstance(rec, Schema):
                schemas.setdefault(rec.id, rec)
            elif isinstance(rec, Channel):
                on_channel(rec)
            elif isinstance(rec, Message):
                fs.unchunked_messages += 1
                on_message(rec)
            elif isinstance(rec, Chunk):
                fs.chunk_count += 1
                fs.chunk_compressions[rec.compression] += 1
                if rec.uncompressed_crc == 0:
                    fs.chunk_crc_zero += 1
                try:
                    inner = breakup_chunk(rec, validate_crc=True)
                except CRCValidationError as exc:
                    if len(fs.chunk_crc_errors) < _MAX_SAMPLES:
                        fs.chunk_crc_errors.append({"chunk": fs.chunk_count - 1, "error": str(exc)})
                    inner = breakup_chunk(rec, validate_crc=False)
                for r in inner:
                    if isinstance(r, Schema):
                        schemas.setdefault(r.id, r)
                    elif isinstance(r, Channel):
                        on_channel(r)
                    elif isinstance(r, Message):
                        on_message(r)
            elif isinstance(rec, DataEnd):
                fs.data_section_crc = rec.data_section_crc
                if rec.data_section_crc:
                    fs.data_section_crc_ok = True  # 不一致时 StreamReader 抛 CRCValidationError
            elif isinstance(rec, Statistics):
                fs.statistics_present = True
            elif isinstance(rec, Footer):
                pass
        fs.reached_end = True
    except CRCValidationError as exc:
        fs.error, fs.error_kind = f"数据段 CRC 不一致：{exc}", "crc"
        fs.data_section_crc_ok = False
    except EndOfFile:
        fs.error, fs.error_kind = "文件在记录中间结束（截断）", "truncated"
    except (McapError, struct.error) as exc:
        fs.error, fs.error_kind = f"{type(exc).__name__}: {exc}", "invalid"
    except Exception as exc:  # zstd 解压失败等
        fs.error, fs.error_kind = f"{type(exc).__name__}: {exc}", "other"
    finally:
        reader_file.close()
    fs.footer, fs.summary_crc_ok = _read_footer(path, fs.size)


def _handle_decoded(es: EpisodeScan, fs: FileScan, info: ChannelInfo, key: tuple[str, int], ordinal: int,
                    msg: Message, m: Any, stride: int, ch_cfg: dict[str, Any] | None,
                    sink_for: Callable[[str], _FfprobeSink | None]) -> None:
    kind = info.kind
    if kind == "clock":
        raw = getattr(m, "data", "")
        try:
            obj = json.loads(raw) if isinstance(raw, str) else None
        except json.JSONDecodeError as exc:
            if len(es.clock_mapping_errors) < _MAX_SAMPLES:
                es.clock_mapping_errors.append({"file": fs.name, "ordinal": ordinal, "issue": f"JSON 解析失败：{exc}"})
            return
        if not isinstance(obj, dict):
            if len(es.clock_mapping_errors) < _MAX_SAMPLES:
                es.clock_mapping_errors.append({"file": fs.name, "ordinal": ordinal, "issue": "消息 data 不是 JSON 对象"})
            return
        es.clock_mappings.append({"file": fs.name, "log_time": msg.log_time, **obj})
    elif kind == "event":
        raw = getattr(m, "data", "")
        try:
            obj = json.loads(raw) if isinstance(raw, str) else None
        except json.JSONDecodeError as exc:
            if len(es.event_errors) < _MAX_SAMPLES:
                es.event_errors.append({"file": fs.name, "ordinal": ordinal, "issue": f"JSON 解析失败：{exc}"})
            return
        if not isinstance(obj, dict):
            if len(es.event_errors) < _MAX_SAMPLES:
                es.event_errors.append({"file": fs.name, "ordinal": ordinal, "issue": "消息 data 不是 JSON 对象"})
            return
        stamp = obj.get("stamp_ns")
        if stamp is None:
            stamp = msg.publish_time or msg.log_time
        es.events.append({
            "file": fs.name,
            "log_time": msg.log_time,
            **obj,
            "stamp_ns": stamp,
        })
    elif kind == "rgb":
        st = es.video.get(info.topic)
        if st is None:
            st = es.video[info.topic] = StreamSummary(info.topic)
        au = bytes(m.data)
        st.add(au, str(m.format), msg.log_time, fs.name, info.channel_id, ordinal)
        sink = sink_for(info.topic)
        if sink is not None:
            sink.feed(au)
    elif kind == "rvl":
        frames = es.rvl_frames.setdefault(info.topic, [])
        data = bytes(m.data)
        rec: dict[str, Any] = {"file": fs.name, "ordinal": ordinal, "format": str(m.format)}
        try:
            head = rvl.parse_payload(data)
            rec.update(cols=head["cols"], rows=head["rows"], bare=(head["bare_cols"], head["bare_rows"]))
            if es.rvl_total[info.topic] % stride == 0:
                rvl.decode_payload(data)
                es.rvl_decoded[info.topic] += 1
                rec["decoded"] = True
        except rvl.RvlError as exc:
            rec["error"] = str(exc)
        es.rvl_total[info.topic] += 1
        if "error" in rec or len(frames) < 1 or rec.get("cols") != frames[-1].get("cols") \
                or rec.get("rows") != frames[-1].get("rows") or rec["format"] != frames[-1].get("format"):
            frames.append(rec)  # 只保留首帧、出错帧和属性变化处，控制内存
        else:
            frames[-1]["repeat"] = frames[-1].get("repeat", 0) + 1
    elif kind == "float_depth":
        agg = es.float_depth.setdefault(info.topic, {"frames": 0, "encodings": Counter(), "problems": [],
                                                     "is_bigendian": set(), "dims": set()})
        agg["frames"] += 1
        enc = str(m.encoding)
        agg["encodings"][enc] += 1
        h, w, step = int(m.height), int(m.width), int(m.step)
        agg["dims"].add((w, h))
        agg["is_bigendian"].add(int(m.is_bigendian))
        n = len(m.data)
        issues = []
        if enc != "32FC1":
            issues.append(f"encoding={enc}")
        if step != w * 4:
            issues.append(f"step={step}≠width×4={w * 4}")
        if n != step * h:
            issues.append(f"len(data)={n}≠step×height={step * h}")
        if issues and len(agg["problems"]) < _MAX_SAMPLES:
            agg["problems"].append({"file": fs.name, "ordinal": ordinal, "issues": issues})
    elif kind == "camera_info":
        es.camera_info.setdefault(info.topic, set()).add((int(m.width), int(m.height)))
    elif kind == "tactile_image":
        es.tactile_topics.add(info.topic)
        es.tactile_checked += 1
        errs = _validate_tactile_image(m, ch_cfg)
        if errs and len(es.tactile_errors) < _MAX_SAMPLES:
            es.tactile_errors.append({"topic": info.topic, "file": fs.name, "ordinal": ordinal, "errors": errs})
    elif kind == "tactile_cloud":
        es.tactile_topics.add(info.topic)
        es.tactile_checked += 1
        errs = _validate_tactile_cloud(m, ch_cfg)
        if errs and len(es.tactile_errors) < _MAX_SAMPLES:
            es.tactile_errors.append({"topic": info.topic, "file": fs.name, "ordinal": ordinal, "errors": errs})

def _plain(v: Any) -> Any:
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def iter_topic_messages(paths: Iterable[Path], topics: set[str]) -> Iterator[tuple[str, int, int, str, Message]]:
    """第二遍读取指定 topic：产出 (文件名, channel_id, ordinal, topic, Message)。截断处静默结束。"""
    for path in paths:
        channels: dict[int, str] = {}
        counts: Counter = Counter()
        with path.open("rb") as f:
            try:
                for rec in StreamReader(f, emit_chunks=False).records:
                    if isinstance(rec, Channel):
                        channels.setdefault(rec.id, rec.topic)
                    elif isinstance(rec, Message):
                        topic = channels.get(rec.channel_id)
                        if topic is None:
                            continue
                        ordinal = counts[rec.channel_id]
                        counts[rec.channel_id] += 1
                        if topic in topics:
                            yield path.name, rec.channel_id, ordinal, topic, rec
            except (McapError, struct.error, ValueError):
                continue


def decode_messages(paths: Iterable[Path], topics: set[str], *, relative_to: Path | None = None
                    ) -> Iterator[tuple[str, int, int, str, Message, Any]]:
    """同 iter_topic_messages，并按 MCAP 内嵌 schema 解码。"""
    for path in paths:
        name = path.relative_to(relative_to).as_posix() if relative_to is not None else path.name
        factory = DecoderFactory()
        schemas: dict[int, Schema] = {}
        channels: dict[int, Channel] = {}
        decoders: dict[int, Any] = {}
        counts: Counter = Counter()
        with path.open("rb") as f:
            try:
                for rec in StreamReader(f, emit_chunks=False).records:
                    if isinstance(rec, Schema):
                        schemas.setdefault(rec.id, rec)
                    elif isinstance(rec, Channel):
                        channels.setdefault(rec.id, rec)
                    elif isinstance(rec, Message):
                        ch = channels.get(rec.channel_id)
                        if ch is None:
                            continue
                        ordinal = counts[rec.channel_id]
                        counts[rec.channel_id] += 1
                        if ch.topic not in topics:
                            continue
                        if ch.id not in decoders:
                            decoders[ch.id] = factory.decoder_for(ch.message_encoding, schemas.get(ch.schema_id))
                        dec = decoders[ch.id]
                        if dec is None:
                            continue
                        yield name, ch.id, ordinal, ch.topic, rec, dec(rec.data)
            except (McapError, struct.error, ValueError):
                continue
