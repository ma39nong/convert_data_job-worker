"""Read native numeric tables in batches, keeping identifiers and digests only."""

import hashlib
import io
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image

from common import MissingEvidence, child, require, required_keys, sha

SCHEMA = dict(
    sample_index=pa.uint64(),
    capture_timestamp_ns=pa.int64(),
    receive_timestamp_ns=pa.int64(),
)


def png_digest(payload):
    require(
        payload[:8] == b"\x89PNG\r\n\x1a\n" and payload[24:26] == b"\x10\x00",
        "深度须为 16-bit 单通道 PNG",
    )
    with Image.open(io.BytesIO(payload)) as im:
        im.load()
        a = np.asarray(im)
        require(a.ndim == 2 and int(a.min()) >= 0 and int(a.max()) < 65536, "PNG 深度值域错误")
        return a.shape, hashlib.sha256(a.astype("<u2").tobytes()).digest()


def load_numeric(a, desc):
    path = child(a.root, desc["path"])
    uid, stream = desc["source_episode_uid"], desc["stream_id"]
    require(
        path.relative_to(a.root).parts[:2] == ("streams", uid) and path.stem == stream,
        "原生流路径/身份错误",
    )
    pf = pq.ParquetFile(path)
    require(pf.metadata.num_rows == desc["sample_count"], "原生样本数不符")
    schema = pf.schema_arrow
    for k, t in SCHEMA.items():
        require(schema.field(k).type == t, f"原生列 {k} dtype 错")
    require(bool(desc.get("topic")), "numeric_streams 缺 topic")
    # 按零自定义 ROS 消息规范：schema_name / schema_sha256 / payload_encoding 统一登记在 platform_index.json，
    # 归档与发布包均不维护独立的 ROS 消息定义文件目录；若历史元数据可选提供 schema_path 则核对哈希。
    if desc.get("schema_path"):
        actual_hash = sha(child(a.root, desc["schema_path"]))
        expected_hash = desc.get("schema_sha256")
        if expected_hash:
            require(expected_hash.removeprefix("sha256:") == actual_hash, "ROS 消息定义哈希错")
    encoding = str(desc.get("payload_encoding", "")).lower()
    if encoding not in ("cdr", "ros2_cdr", "png", "png16", "png_uint16", "16uc1_png"):
        raise MissingEvidence(f"扩展载荷编码需适配 {encoding}")
    png = "png" in encoding
    if png:
        required_keys(desc, "unit invalid_policy shape dtype", "深度 PNG 声明")
        require(
            desc["dtype"] in ("uint16", "16UC1") and desc["unit"] in ("mm", "millimeter", "millimetre"),
            "整数深度 dtype/单位错",
        )
    else:
        require(bool(desc.get("schema_name") or desc.get("schema_sha256")), "CDR 原生流缺少 schema_name/schema_sha256")
    if "payload" in schema.names:
        require(
            pa.types.is_binary(schema.field("payload").type)
            or pa.types.is_large_binary(schema.field("payload").type),
            "payload 不是 binary",
        )
        payload_col = "payload"
    else:
        payload_col = next((x for x in ("payload_path", "payload_ref") if x in schema.names), None)
        if not payload_col:
            raise MissingEvidence("需解析此外部无损载荷引用的 schema")
    rows = {}
    count = 0
    prev_cap = None
    for batch in pf.iter_batches(batch_size=32, columns=[*SCHEMA, payload_col]):
        for row in batch.to_pylist():
            idx = row["sample_index"]
            require(idx == count and idx not in rows, "sample_index 非法或未从 0 连续")
            require(all(row[k] is not None for k in SCHEMA), "原生时间/序号缺失")
            cap = row["capture_timestamp_ns"]
            require(prev_cap is None or cap > prev_cap, "原生采集时间未严格递增")
            prev_cap = cap
            raw = row.pop(payload_col)
            if payload_col != "payload":
                raw = child(a.root, raw).read_bytes()
            require(isinstance(raw, bytes) and bool(raw), "原生载荷丢失")
            if png:
                shape, digest = png_digest(raw)
                require(list(shape) == desc["shape"], "PNG shape 不符")
            else:
                digest = hashlib.sha256(raw).digest()
            rows[idx] = (row, digest)
            count += 1
    a.metrics["native_numeric_samples_checked"] += count
    return rows


def split_intervals(a, children, segments, numeric, proto):
    records = {}
    by_parent = {}
    for seg in segments:
        uid = seg["source_episode_uid"]
        kind = seg["kind"]
        start, end = seg["source_reference_rows"]
        require(type(start) is int and type(end) is int and 0 <= start < end, "参考行区间无效")
        if kind == "segment":
            k = seg["episode_index"]
            require(k not in records and k in children, "子段重复或未登记")
            c = children[k]
            require(
                c["source_episode_uid"] == uid
                and c["episode_uid"] == seg["episode_uid"]
                and [start, end]
                == [c["source_reference_row_start"], c["source_reference_row_end_exclusive"]]
                and end - start == c["length"]
                and seg["source_time_range_ns"] == c["source_time_range_ns"],
                "物理子段与来源索引不符",
            )
            records[k] = seg
            times = seg["source_time_range_ns"]
        elif kind in ("gap", "excluded"):
            required_keys(seg, "reason gap_start_ns gap_end_ns", "gap/excluded")
            if not ("affected_stream_ids" in seg or "camera_ids" in seg):
                raise MissingEvidence("需解释间断影响的相机或数值流")
            require(bool(seg["reason"]), "间断需说明原因")
            times = (seg["gap_start_ns"], seg["gap_end_ns"])
        else:
            raise ValueError(f"未知分段类型 {kind}")
        require(times[0] < times[1], "区间非左闭右开有效范围")
        by_parent.setdefault(uid, []).append((start, end, *times))
    require(set(records) == set(children), "物理训练 episode 与 segments 不一一对应")
    for uid, intervals in by_parent.items():
        order = sorted(intervals)
        require(
            order[0][0] == 0
            and all(a1 == b0 and t1 <= t2 for (_, a1, _, t1), (b0, _, t2, _) in zip(order, order[1:])),
            f"{uid} 子段/排除区间存在重叠或未解释的行缺口",
        )
        stream = proto["time"]["reference_stream"]
        entry = numeric.get((uid, stream))
        if entry is not None:
            require(order[-1][1] == len(entry[1]), f"{uid} 末尾参考样本未纳入覆盖")
        else:
            a.record(
                "segments.reference_coverage", "unverified", uid, "需从已声明的参考原生流核对覆盖范围"
            )
