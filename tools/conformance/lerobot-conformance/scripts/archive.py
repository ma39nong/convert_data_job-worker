"""Bind publication rows to physical MCAP records directly (Foxglove RGB, MCAP-native timestamps, three-tier assets)."""

import hashlib
from math import prod
from pathlib import Path, PurePosixPath
import re
from collections import Counter, defaultdict

import av
import numpy as np
import pyarrow.parquet as pq
import yaml

from bits import h264, rvl
from common import MissingEvidence, child, json_file, require
from media import pixels_digest, published_size
from remux import relative_pts_error

STANDARD_RESIZE_FILTERS = ("bilinear", "bicubic", "lanczos", "area", "neighbor", "spline")
_IMG_ENC_RE = re.compile(r"^(8U|8S|16U|16S|32S|32F|64F)C([1-9]\d*)$")
_IMG_DEPTH_DTYPE = {"8U": "u1", "8S": "i1", "16U": "u2", "16S": "i2", "32S": "i4", "32F": "f4", "64F": "f8"}
_IMG_NAMED_DTYPE = {
    "mono8": ("u1", 1), "mono16": ("u2", 1),
    "rgb8": ("u1", 3), "bgr8": ("u1", 3), "rgba8": ("u1", 4), "bgra8": ("u1", 4),
    "rgb16": ("u2", 3), "bgr16": ("u2", 3), "rgba16": ("u2", 4), "bgra16": ("u2", 4),
}

def archive_dir_map(paths):
    roots = {}
    for path in paths:
        if not path.is_dir():
            raise MissingEvidence(f"尚未取得指定的母版目录 {path}")
        root = path.resolve(strict=True)
        header = json_file(child(root, "episode.json"))
        uid = header.get("episode_uid") or header.get("episode_identity", {}).get("episode_uid")
        require(isinstance(uid, str) and uid and uid not in roots, "归档 UID 缺失或重复")
        roots[uid] = root
    return roots


def _resolve_devices_yaml(root: Path) -> Path | None:
    """支持自包含目录（root/devices.yaml）与三级共享目录（assets.devices_ref 或 ../_shared/devices.yaml）。"""
    local = root / "devices.yaml"
    if local.is_file():
        return local
    ep_path = root / "episode.json"
    if ep_path.is_file():
        ep = json_file(ep_path)
        assets = ep.get("assets") if isinstance(ep, dict) else None
        if isinstance(assets, dict):
            ref = assets.get("devices_ref")
            rel = ref if isinstance(ref, str) else (ref.get("path") if isinstance(ref, dict) else None)
            if isinstance(rel, str) and rel.strip() and not Path(rel).is_absolute():
                cand = (root / rel).resolve()
                if cand.is_file():
                    return cand
    shared = root.parent / "_shared" / "devices.yaml"
    if shared.is_file():
        return shared
    return None


def _ordered_mcaps(root: Path) -> list[Path]:
    """按 metadata.yaml 的 relative_file_paths 顺序读取 data.mcap / data_*.mcap，缺失时按路径排序。"""
    resolved_root = root.resolve()
    actual = {
        p.relative_to(root).as_posix(): p
        for p in root.rglob("*.mcap")
        if p.is_file() and p.resolve().is_relative_to(resolved_root)
    }
    meta_path = root / "metadata.yaml"
    listed = []
    if meta_path.is_file():
        meta = yaml.safe_load(meta_path.read_text()) or {}
        info = meta.get("rosbag2_bagfile_information", meta) or {}
        raw_paths = info.get("relative_file_paths")
        if isinstance(raw_paths, list):
            listed = [PurePosixPath(str(x)).as_posix() for x in raw_paths]
    ordered = list(dict.fromkeys(name for name in listed if name in actual))
    remaining = sorted(actual.keys() - set(ordered))
    return [actual[name] for name in ordered + remaining]


def resolve_block_indices(proto, feature, blocks, widths=None):
    """将 numeric_sources 的单块或分块列表映射到 state_spec / action_spec 的目标维度下标。"""
    spec_key = (
        "state_spec"
        if feature == "observation.state"
        else ("action_spec" if feature == "action" else None)
    )
    if spec_key is None or spec_key not in proto:
        return None
    spec_rows = proto[spec_key]
    total_dim = len(spec_rows)
    if len(blocks) == 1:
        b = blocks[0]
        idxs = _explicit_indices(b)
        if idxs is None:
            idxs = list(range(total_dim))
        require(
            len(idxs) == total_dim and set(idxs) == set(range(total_dim)),
            f"{feature} 单流维度索引未覆盖 0..{total_dim - 1}",
        )
        if widths is not None:
            require(len(idxs) == widths[0], f"{feature} 投影宽度 {widths[0]} 与 spec 维数 {len(idxs)} 不符")
        return [idxs]

    groups = [None] * len(blocks)
    assigned = set()
    bnames = [b.get("block") or b.get("block_name") or b.get("joint_block") for b in blocks]
    name_counts = Counter(n for n in bnames if n)

    for i, b in enumerate(blocks):
        idxs = _explicit_indices(b)
        if idxs is None and bnames[i] and name_counts[bnames[i]] == 1:
            matched = [row["index"] for row in spec_rows if row.get("block") == bnames[i]]
            if matched:
                idxs = matched
        if idxs is not None:
            require(
                all(isinstance(x, int) and 0 <= x < total_dim for x in idxs)
                and len(set(idxs)) == len(idxs)
                and not (assigned & set(idxs)),
                f"{feature} 第 {i} 块维度索引越界或重叠",
            )
            if widths is not None:
                require(
                    len(idxs) == widths[i],
                    f"{feature} 第 {i} 块投影宽度 {widths[i]} 与声明维数 {len(idxs)} 不符",
                )
            groups[i] = idxs
            assigned.update(idxs)

    # 处理同名 block 多子块（如同一机械臂同时拆分位置与速度）或按顺序拼接的块
    shared_pools = {}
    for i, b in enumerate(blocks):
        if groups[i] is not None:
            continue
        w = widths[i] if widths is not None else _infer_selector_width(b)
        if w is None:
            return None
        if bnames[i]:
            pool = shared_pools.setdefault(
                bnames[i],
                [row["index"] for row in spec_rows if row.get("block") == bnames[i] and row["index"] not in assigned],
            )
            require(len(pool) >= w, f"{feature} 块 {bnames[i]} 剩余维度不足")
            idxs = pool[:w]
            del pool[:w]
        else:
            free = [x for x in range(total_dim) if x not in assigned]
            require(len(free) >= w, f"{feature} 第 {i} 块超出 spec 总维数 {total_dim}")
            idxs = free[:w]
        groups[i] = idxs
        assigned.update(idxs)

    require(assigned == set(range(total_dim)), f"{feature} 多流分块未完整覆盖全部 {total_dim} 维")
    return groups


def _explicit_indices(block):
    raw = block.get("indices") if "indices" in block else block.get("target_indices")
    if isinstance(raw, list) and raw:
        return [int(x) for x in raw]
    sl = block.get("slice") if "slice" in block else block.get("index_range")
    if isinstance(sl, list) and len(sl) == 2 and all(isinstance(x, int) for x in sl):
        return list(range(sl[0], sl[1]))
    return None


def _infer_selector_width(block):
    sels = block.get("field_selector")
    if isinstance(sels, str):
        sels = [sels]
    if not isinstance(sels, list) or not sels:
        return None
    total = 0
    for sel in sels:
        if isinstance(sel, dict):
            total += 1
        elif isinstance(sel, str):
            m = re.fullmatch(r"[\w.]+\[(\d+):(\d+)\]", sel)
            if m:
                total += max(0, int(m.group(2)) - int(m.group(1)))
            elif re.fullmatch(r"[\w.]+\[\d+\]", sel):
                total += 1
            else:
                return None
        else:
            return None
    return total


def get_values(msg, block):
    conversion = block.get("unit_conversion")
    scale, offset = 1.0, 0.0
    if isinstance(conversion, str):
        conv = conversion.strip().lower()
        if conv in ("identity", "identity_rad", "none") or conv.startswith("identity_"):
            pass
        elif conv in ("deg_to_rad", "degrees_to_radians"):
            scale = float(np.pi / 180.0)
        elif conv in ("mm_to_m", "millimeter_to_meter"):
            scale = 0.001
        else:
            raise MissingEvidence("需按设备验证数值单位变换 " + conversion)
    elif isinstance(conversion, dict) and "scale" in conversion:
        scale = float(conversion["scale"])
        offset = float(conversion.get("offset", 0.0))
    else:
        raise MissingEvidence("需解析数值单位变换")
    result = []
    sels = block["field_selector"]
    if isinstance(sels, str):
        sels = [sels]
    for sel in sels:
        if isinstance(sel, dict):
            if ("joint_name" in sel or "name" in sel) and hasattr(msg, "name"):
                jname = sel.get("joint_name", sel.get("name"))
                names = list(getattr(msg, "name", []))
                require(jname in names, f"来源消息缺少关节名 {jname}")
                field = sel.get("field", "position")
                arr = getattr(msg, field)
                idx = names.index(jname)
                require(0 <= idx < len(arr), f"来源消息 {field} 长度不足以索引关节 {jname}")
                result.append(arr[idx])
                continue
            if hasattr(msg, "encoding") and hasattr(msg, "data") and hasattr(msg, "step"):
                enc = str(msg.encoding).strip()
                if enc in _IMG_NAMED_DTYPE:
                    base_dt, channels = _IMG_NAMED_DTYPE[enc]
                else:
                    m = _IMG_ENC_RE.match(enc)
                    if not m:
                        raise MissingEvidence(f"需适配标准 Image 编码 {enc}")
                    base_dt, channels = _IMG_DEPTH_DTYPE[m.group(1)], int(m.group(2))
                bo = ">" if int(getattr(msg, "is_bigendian", 0)) else "<"
                dtype = np.dtype(bo + base_dt)
                h, w, step = int(msg.height), int(msg.width), int(msg.step)
                raw = bytes(msg.data)
                row_bytes = w * channels * dtype.itemsize
                require(
                    h > 0 and w > 0 and step >= row_bytes and len(raw) == step * h,
                    "标准 Image 编码/尺寸与载荷长度不符",
                )
                if step == row_bytes:
                    values = np.frombuffer(raw, dtype=dtype)
                else:
                    rows = np.frombuffer(raw, dtype=np.uint8).reshape(h, step)[:, :row_bytes]
                    values = np.frombuffer(rows.tobytes(), dtype=dtype)
                ix = sel.get("element_index")
                require(type(ix) is int and 0 <= ix < len(values), "Image element_index 越界")
                result.append(values[ix])
                continue
            raise MissingEvidence(f"需解析字段选择器 {sel}")
        value = msg
        for token in sel.split("."):
            match = re.fullmatch(r"(\w+)(?:\[(\d*):(\d*)\]|\[(\d+)\])?", token)
            if not match:
                raise MissingEvidence(f"需解析字段选择器 {sel}")
            if not hasattr(value, match[1]):
                raise ValueError(f"来源消息缺字段 {match[1]}")
            value = getattr(value, match[1])
            if match[4] is not None:
                value = value[int(match[4])]
            elif match[2] is not None or match[3] is not None:
                lo_s = int(match[2]) if match[2] else None
                hi_s = int(match[3]) if match[3] else None
                value = value[lo_s:hi_s]
        result.extend(value if isinstance(value, (list, tuple, np.ndarray)) else [value])
    arr = np.asarray(result, dtype="float64")
    if scale != 1.0 or offset != 0.0:
        arr = arr * scale + offset
    return arr.astype("<f4")


def scan_archive(root, wanted_topics, scratch, projection):
    """直接按 topic 扫描母 MCAP（无 sample_index / SampleTiming 依赖），使用 msg.publish_time / msg.log_time。"""
    from mcap.reader import make_reader
    from mcap_ros2.decoder import DecoderFactory

    mcap_files = _ordered_mcaps(root)
    require(bool(mcap_files), "归档目录中缺少 MCAP 文件")
    samples = {}
    times = {}
    projected = {}
    topic_counts = Counter()
    rawfile = scratch.open("w+b")
    try:
        for path in mcap_files:
            factory = DecoderFactory()
            decoders = {}
            with path.open("rb") as f:
                reader = make_reader(f, validate_crcs=True)
                for schema, ch, msg in reader.iter_messages(log_time_order=False):
                    topic = ch.topic
                    if topic not in wanted_topics:
                        continue
                    idx = topic_counts[topic]
                    topic_counts[topic] += 1
                    key = (topic, idx)
                    mode = wanted_topics[topic]
                    times[key] = dict(
                        capture_timestamp_ns=msg.publish_time,
                        receive_timestamp_ns=msg.log_time,
                    )
                    out = {
                        "topic": topic,
                        "cdr": hashlib.sha256(msg.data).digest(),
                        "schema_hash": hashlib.sha256(schema.data).hexdigest() if schema else "",
                    }
                    if mode in ("video", "png") or topic in projection:
                        if ch.id not in decoders:
                            decoders[ch.id] = factory.decoder_for(ch.message_encoding, schema)
                        decode = decoders[ch.id]
                        if not decode:
                            raise MissingEvidence(f"需支持 ROS schema {schema.name if schema else '?'}")
                        obj = decode(msg.data)
                    if mode == "video":
                        require(obj.format.strip().lower() == "h264", "归档 RGB 消息格式不是 h264")
                        au = bytes(obj.data)
                        ns = h264.split_annexb(au)
                        require(ns and any((n[0] & 31) in (1, 5) for n in ns), "坏的母版 AU")
                        types = [n[0] & 31 for n in ns]
                        if 5 in types:
                            first = next(i for i, t in enumerate(types) if t in (1, 5))
                            require({7, 8} <= set(types[:first]), "归档 IDR 前缺 SPS/PPS")
                        out.update(
                            offset=rawfile.tell(),
                            size=len(au),
                            vcl=h264.vcl_digest(ns),
                            sps={n for n in ns if n[0] & 31 == 7},
                            pps={n for n in ns if n[0] & 31 == 8},
                        )
                        rawfile.write(au)
                    elif mode == "png":
                        require(
                            "rvl" in obj.format.lower() and "16uc1" in obj.format.lower(),
                            "PNG 来源不是 16UC1/RVL",
                        )
                        _, pixels = rvl.decode_payload(bytes(obj.data))
                        out["png"] = hashlib.sha256(pixels.astype("<u2").tobytes()).digest()
                        out["png_shape"] = list(pixels.shape)
                    for feature, block_idx, block in projection.get(topic, []):
                        try:
                            projected[(key, feature, block_idx)] = get_values(obj, block)
                        except (MissingEvidence, AttributeError, StopIteration) as exc:
                            projected[(key, feature, block_idx)] = str(exc) or "扩展结构需复核"
                    samples[key] = out
    finally:
        rawfile.close()
    return samples, times, projected, topic_counts


def plane_digests(path):
    with av.open(str(path), format="h264") as c:
        for frame in c.decode(video=0):
            yield pixels_digest(frame)


def verify_resize_properties(a, s, film, source_size, frame_count):
    """有损缩放分支核对客观属性：标准滤镜、目标尺寸公式、帧数一致、无损坏帧（不做单线程逐比特重放）。"""
    filt = s["publication"]["resize_filter"]
    require(filt in STANDARD_RESIZE_FILTERS, f"有损缩放滤镜不在标准白名单内：{filt}")
    expected_out = published_size(list(source_size))
    require(
        tuple(s["publication"]["output_size"]) == expected_out == film.size,
        f"缩小后实际宽高 {film.size} 与规范目标尺寸 {expected_out} 不符",
    )
    require(len(film.pts) == frame_count, "缩小后 MP4 帧数与母版媒体段不一致")
    a.metrics["verified_resize_frames"] = a.metrics.get("verified_resize_frames", 0) + len(film.pts)


def compare_source_video(a, root, s, d, film, samples, times, topic_ts_index, spool, config, work, devices):
    topic = s["source_topic"]
    ts_map = topic_ts_index.get(topic, {})
    matched_indices = []
    for i, cap_ns in enumerate(d["capture_timestamp_ns"]):
        idx = ts_map.get(cap_ns)
        require(idx is not None, f"帧表第 {i} 帧采集时刻 {cap_ns} 在母版 topic {topic} 中不存在")
        matched_indices.append(idx)
    keys = [(topic, idx) for idx in matched_indices]

    path = work / "source.h264"
    sps, pps = set(), set()
    with path.open("wb") as out, spool.open("rb") as raw:
        for i, k in enumerate(keys):
            x = samples[k]
            require(x["topic"] == topic, "源 topic 错")
            require(times[k]["capture_timestamp_ns"] == d["capture_timestamp_ns"][i], f"源帧 {i} 采集时间不符")
            sps.update(x["sps"])
            pps.update(x["pps"])
            raw.seek(x["offset"])
            out.write(raw.read(x["size"]))
    require(sps, "母版媒体段没有 SPS")
    config_sizes = {(v["width"], v["height"]) for v in map(h264.parse_sps, sps)}
    require(config_sizes == {tuple(s["publication"]["source_size"])}, "采集宽高与母版 SPS 不符")
    source_size = next(iter(config_sizes))
    if s["publication"]["mode"] == "resize_transcode":
        a.remux.confirm_resize(s["video_path"])
    from bits import color

    for n in sps:
        vui = color.vui_codes(h264.parse_sps(n))
        require(
            not color.compare(config["color"], vui, color.aliases({}), "archive.vui"),
            "母版实际 VUI 与发布声明不同",
        )
    ch = devices.get(topic, {})
    with a.section("source.hardware", s["video_path"]):
        if not ch or not ch.get("color"):
            raise MissingEvidence("需核实归档 devices.yaml 中实际相机角色、硬件和色彩定义")
        camera_id = ch.get("sensor_id") or ch.get("camera_id")
        if not camera_id:
            raise MissingEvidence("归档通道缺少相机硬件 ID")
        require(camera_id == s["camera_id"], "归档相机身份不符")
        for field in ("device_id", "serial"):
            expected = config.get("_hardware", {}).get(field)
            if expected and ch.get(field) is not None:
                require(ch[field] == expected, f"来源相机 {field} 不符")
        role = s["feature_key"].rsplit(".", 1)[-1]
        if role in ("head", "wrist_left", "wrist_right", "interaction"):
            require(ch.get("role") == role, "相机角色与归档不符")
        elif role.startswith("aux_") and ch.get("role") is not None:
            require(
                ch.get("role") in (role, role.removeprefix("aux_")),
                "辅助相机角色与归档不符",
            )
        if ch.get("crf") is not None and config.get("crf") is not None:
            require(float(ch["crf"]) == float(config["crf"]), "相机 CRF 与归档 devices.yaml 不符")
        declared = ch["color"]
        require(isinstance(declared, dict), "归档相机色彩声明类型错误")
        aliases = color.aliases({})
        missing = {field for field in color.FIELDS if color.acceptable_codes(field, declared.get(field), aliases) is None}
        for n in sps:
            diff = color.compare(declared, color.vui_codes(h264.parse_sps(n)), aliases, "devices")
            mismatches = sorted(diff.keys() - missing)
            require(not mismatches, f"归档颜色声明与实际 VUI 不符：{', '.join(mismatches)}")
        if missing:
            raise MissingEvidence("归档相机颜色声明缺失或无法识别：" + ", ".join(sorted(missing)))
    if s["publication"]["mode"] == "remux":
        error = relative_pts_error(film.pts, [times[k]["capture_timestamp_ns"] for k in keys], film.time_base)
        a.metrics["max_remux_pts_deviation_ticks"] = max(a.metrics["max_remux_pts_deviation_ticks"], float(error))
        require(error <= 1, f"MP4 相对 PTS 与母版采集时间相差 {float(error):.6g} tick，允许最多 1 tick")
        require(
            [samples[k]["vcl"] for k in keys] == film.vcls and film.sps == sps and film.pps == pps,
            "remux 的 VCL 序列或参数集与源视频不符",
        )
        require(list(plane_digests(path)) == film.planes, "remux 解码 YUV 平面不一致")
        a.metrics["source_remux_frames"] += len(keys)
    else:
        verify_resize_properties(a, s, film, source_size, len(keys))
    return matched_indices


def archive_checks(a, uid, root, sources, numeric, children, proto, work, stats=None):
    clips = {k: v for k, v in sources.items() if k[0] == uid}
    tables = {k: v for k, v in numeric.items() if k[0] == uid}

    wanted_topics = {}
    stream_to_topic = {}
    for (_, sid), (d, _rows) in tables.items():
        topic = d["topic"]
        wanted_topics[topic] = "png" if "png" in d["payload_encoding"].lower() else "cdr"
        stream_to_topic[sid] = topic
    for s, _, _ in clips.values():
        wanted_topics[s["source_topic"]] = "video"

    projection = defaultdict(list)
    feature_blocks = defaultdict(list)
    for key in ("observation.state", "action"):
        entry = proto["numeric_sources"].get(key)
        blocks = entry if isinstance(entry, list) else ([entry] if isinstance(entry, dict) and entry else [])
        for bi, b in enumerate(blocks):
            if not isinstance(b, dict) or b.get("assembly") not in ("native_joint_sample", "load_time"):
                continue
            sid = b.get("stream_id")
            topic = b.get("topic") or (stream_to_topic.get(sid) if sid else None)
            if not sid and topic:
                matches = [s_id for (_, s_id), (desc, _) in tables.items() if desc.get("topic") == topic]
                sid = matches[0] if len(matches) == 1 else None
            if b["assembly"] == "native_joint_sample":
                if not topic or topic not in wanted_topics:
                    a.record(
                        "source.vector_projection",
                        "unverified",
                        key,
                        "无法定位直接写入参考行的原生数值流",
                    )
                    feature_blocks.pop(key, None)
                    break
                require(sid == proto["time"]["reference_stream"], f"{key} 源自独立流，应在加载期组装")
            if not topic:
                a.record(
                    "source.vector_projection",
                    "unverified",
                    key,
                    f"第 {bi} 块缺少可定位母 MCAP 的 topic/stream_id",
                )
                feature_blocks.pop(key, None)
                break
            wanted_topics.setdefault(topic, "cdr")
            projection[topic].append((key, bi, b))
            feature_blocks[key].append((bi, topic, b))
    spool = work / "source.bytes"
    from mcap.exceptions import (
        DecoderNotFoundError,
        EndOfFile,
        InvalidMagic,
        RecordLengthLimitExceeded,
        UnsupportedCompressionError,
    )

    try:
        samples, times, projected, topic_counts = scan_archive(root, wanted_topics, spool, projection)
    except (InvalidMagic, EndOfFile) as e:
        raise ValueError(f"源 MCAP 文件损坏或截断 {e}") from e
    except (DecoderNotFoundError, UnsupportedCompressionError, RecordLengthLimitExceeded) as e:
        raise MissingEvidence(f"当前 MCAP 读取器无法核实该归档 {e}") from e

    dev_path = _resolve_devices_yaml(root)
    dev = yaml.safe_load(dev_path.read_text()) if dev_path is not None else {}
    device_map = {
        c["topic"]: dict({"device_id": device.get("device_id")}, **c)
        for device in dev.get("devices", [])
        for c in device.get("channels", [])
        if "topic" in c
    }
    for role, entry in dev.get("camera_roles", {}).items():
        if not isinstance(entry, dict) or not entry.get("topic"):
            continue
        fields = device_map.setdefault(entry["topic"], {})
        for name, value in {**entry, "role": role}.items():
            require(fields.get(name) in (None, value), f"归档 camera_roles 与通道字段冲突 {role}/{name}")
            fields[name] = value

    # 1. 原生数值流与深度 PNG 核对
    for k, (desc, rows) in tables.items():
        with a.section("source.numeric_payload", desc["path"]):
            topic = desc["topic"]
            expected_indices = set(range(topic_counts.get(topic, 0)))
            require(set(rows) == expected_indices, "发布未保留全部原生样本")
            mode = wanted_topics[topic]
            if desc.get("schema_sha256") and mode == "cdr":
                schema_versions = {samples[(topic, idx)]["schema_hash"] for idx in rows}
                if schema_versions != {desc["schema_sha256"].removeprefix("sha256:")}:
                    a.record(
                        "source.schema_equivalence",
                        "unverified",
                        desc["path"],
                        "声明的 schema_sha256 与 MCAP 内嵌定义字节不同，须核实类型等价",
                    )
            for idx, (row, digest) in rows.items():
                identity = (topic, idx)
                require(
                    row["capture_timestamp_ns"] == times[identity]["capture_timestamp_ns"]
                    and row["receive_timestamp_ns"] == times[identity]["receive_timestamp_ns"],
                    f"来源数值时刻与母版 MCAP 不符 {idx}",
                )
                require(
                    samples[identity][mode] == digest,
                    f"原生 CDR/解码深度像素不一致 {idx}",
                )
                if mode == "png":
                    require(
                        samples[identity]["png_shape"] == desc["shape"],
                        f"源 RVL 与发布 PNG 高宽不一致 {idx}",
                    )
                    a.metrics["source_depth_frames"] += 1
                else:
                    a.metrics["source_cdr_samples"] += 1
            if mode == "png":
                ch = device_map.get(topic, {})
                if ch.get("invalid_policy") is not None:
                    require(desc["invalid_policy"] == ch["invalid_policy"], "PNG 深度无效值语义变化")
                else:
                    pol = str(desc.get("invalid_policy", "")).lower()
                    require("0" in pol or "zero" in pol, "16UC1 毫米深度 PNG 须声明 0 表示无效")
                if ch.get("unit") is not None:
                    require(desc["unit"] == ch["unit"], "PNG 深度单位与归档 devices.yaml 不符")
    # 2. RGB 视频媒体段与母版逐帧关联（按 capture_timestamp_ns ↔ publish_time 精确对应）
    topic_ts_index = {}
    for topic, mode in wanted_topics.items():
        if mode == "video":
            ts_map = {}
            for idx in range(topic_counts.get(topic, 0)):
                t = times[(topic, idx)]["capture_timestamp_ns"]
                require(t not in ts_map, f"母版视频 {topic} 存在重复采集时刻 {t}")
                ts_map[t] = idx
            topic_ts_index[topic] = ts_map

    matched_by_topic = defaultdict(list)
    for s, d, film in sorted(clips.values(), key=lambda v: v[0]["media_segment_index"]):
        topic = s["source_topic"]
        with a.section("source.rgb", s["video_path"]):
            cfg = a.media_configs[(s["source_episode_uid"], s["camera_id"], s["media_segment_index"])]
            idxs = compare_source_video(a, root, s, d, film, samples, times, topic_ts_index, spool, cfg, work, device_map)
            matched_by_topic[topic].extend(idxs)

    for topic, ordered_idxs in matched_by_topic.items():
        expected = list(range(topic_counts.get(topic, 0)))
        a.check("source.frame_coverage", expected == ordered_idxs, (uid, topic), "媒体段未按顺序完整覆盖归档帧")

    # 3. 逐子段原生样本统计量复算（同时支持单流 dict 与双臂/双手多流分块 list）
    if stats is not None:
        for ep in children.values():
            if ep["source_episode_uid"] != uid:
                continue
            lo, hi = ep["source_time_range_ns"]
            for feature, blist in feature_blocks.items():
                with a.section("stats.numeric_values", f"{ep['episode_index']}/{feature}"):
                    block_arrays = []
                    for bi, topic, _blk in blist:
                        keys = [
                            (topic, idx)
                            for idx in range(topic_counts.get(topic, 0))
                            if lo <= times[(topic, idx)]["capture_timestamp_ns"] < hi
                        ]
                        values = [projected[(k, feature, bi)] for k in keys]
                        if not values:
                            block_arrays.append(None)
                            continue
                        if any(isinstance(v, str) for v in values):
                            err = next(v for v in values if isinstance(v, str))
                            raise MissingEvidence(f"此流需先解析字段/单位才能核实统计量：{err}")
                        block_arrays.append(np.stack(values).astype("float64"))
                    if all(arr is None for arr in block_arrays):
                        continue
                    if any(arr is None for arr in block_arrays):
                        raise MissingEvidence(f"{feature} 部分分块流在子段内无原生样本，无法完整复算")
                    recorded = stats[ep["episode_index"]]["stats"][feature]
                    if not all(k in recorded for k in ("min", "max", "mean", "std")):
                        raise MissingEvidence("缺少可按原生样本复算的特征统计量或统计定义")
                    widths = [arr.shape[1] for arr in block_arrays]
                    index_groups = resolve_block_indices(
                        proto, feature, [blk for _, _, blk in blist], widths=widths
                    )
                    require(index_groups is not None, f"无法解析 {feature} 分块维度映射")
                    total_dim = sum(widths)
                    minimum = np.empty(total_dim, dtype="float64")
                    maximum = np.empty(total_dim, dtype="float64")
                    mean = np.empty(total_dim, dtype="float64")
                    std = np.empty(total_dim, dtype="float64")
                    std_ddof1 = np.empty(total_dim, dtype="float64")
                    for arr, idxs in zip(block_arrays, index_groups):
                        minimum[idxs] = arr.min(axis=0)
                        maximum[idxs] = arr.max(axis=0)
                        mean[idxs] = arr.mean(axis=0)
                        std[idxs] = arr.std(axis=0)
                        std_ddof1[idxs] = arr.std(axis=0, ddof=1) if arr.shape[0] > 1 else 0.0
                    for stat_key, actual in (
                        ("min", minimum),
                        ("max", maximum),
                        ("mean", mean),
                        ("std", std),
                    ):
                        supplied = np.asarray(recorded[stat_key], dtype="float64")
                        require(
                            supplied.shape == actual.shape and np.isfinite(supplied).all(),
                            f"{stat_key} 形状或数值非法",
                        )
                        if stat_key in ("min", "max"):
                            require(
                                np.array_equal(supplied.astype("float32"), actual.astype("float32")),
                                f"原生样本 {stat_key} 错",
                            )
                        elif stat_key == "mean":
                            tol = 1e-6 * np.maximum(1.0, np.maximum(np.abs(minimum), np.abs(maximum)))
                            require(
                                np.all(supplied >= minimum - tol) and np.all(supplied <= maximum + tol),
                                "均值超出原生取值区间",
                            )
                            require(
                                np.allclose(supplied, actual, rtol=1e-5, atol=1e-6),
                                "原生样本 mean 与母 MCAP 复算不一致",
                            )
                        else:
                            require(np.all(supplied >= 0), "标准差为负")
                            if not np.allclose(supplied, actual, rtol=1e-5, atol=1e-6):
                                if np.allclose(supplied, std_ddof1, rtol=1e-5, atol=1e-6):
                                    raise MissingEvidence(
                                        "std 使用样本标准差(ddof=1)，与总体标准差(ddof=0)口径不同"
                                    )
                                require(False, "原生样本 std 与母 MCAP 复算不一致")
                    a.metrics["source_vector_stats_checked"] += 1

    # 4. 参考流训练行投影核对
    ref = proto["time"]["reference_stream"]
    if (uid, ref) in tables:
        ref_topic = stream_to_topic[ref]
        native_rows = list(tables[(uid, ref)][1].items())
        for ep in children.values():
            if ep["source_episode_uid"] != uid:
                continue
            with a.section("source.reference", ep["episode_index"]):
                rows = native_rows[
                    ep["source_reference_row_start"] : ep["source_reference_row_end_exclusive"]
                ]
                data = (
                    pq.ParquetFile(child(a.root, ep["parquet_path"]))
                    .read(columns=["source_timestamp_ns", "observation.state", "action"])
                    .to_pydict()
                )
                require(
                    [v[0]["capture_timestamp_ns"] for _, v in rows] == data["source_timestamp_ns"],
                    "训练行来源时刻与母参考流不符",
                )
                for feature, blist in feature_blocks.items():
                    if not all(blk["assembly"] == "native_joint_sample" and t == ref_topic for _, t, blk in blist):
                        continue
                    for i, (idx, _) in enumerate(rows):
                        parts = []
                        for bi, _, _ in blist:
                            val = projected[((ref_topic, idx), feature, bi)]
                            if isinstance(val, str):
                                raise MissingEvidence(val)
                            parts.append(val)
                        index_groups = resolve_block_indices(
                            proto, feature, [blk for _, _, blk in blist], widths=[len(p) for p in parts]
                        )
                        require(index_groups is not None, f"无法解析 {feature} 参考行分块映射")
                        expected = np.empty(sum(len(p) for p in parts), dtype="<f4")
                        for part, idxs in zip(parts, index_groups):
                            expected[idxs] = part
                        require(
                            np.array_equal(np.asarray(data[feature][i], dtype="<f4"), expected),
                            f"训练向量与实际来源不符 {feature} 行 {i}",
                        )
