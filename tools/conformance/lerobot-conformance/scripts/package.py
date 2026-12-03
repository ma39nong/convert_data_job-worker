"""Package declarations, native/legacy selection, integrity and per-episode rows."""

import hashlib
import json
import os
import re
from fractions import Fraction
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from common import (
    MissingEvidence,
    check_array,
    child,
    integer,
    json_file,
    json_lines,
    reference,
    require,
    required_keys,
    same_sets,
    sha,
    unique,
)
from media import feature_size

META = "meta/platform_"
VECTORS = ("observation.state", "action")
ID_COLS = ("frame_index", "episode_index", "index", "task_index")


def detect(root, proto, choice):
    v2 = (
        proto.get("schema_version") == 2
        or proto.get("integrity", {}).get("validation_profile") == "native_indexed_v2"
        or any(
            (root / p).exists()
            for p in (
                META + "index.json",
                META + "segments.jsonl",
                "indices/source",
                "indices/episodes",
                "streams",
            )
        )
    )
    if choice == "legacy" and v2:
        raise ValueError("已发现 v2 证据，不能降级按 legacy 放行")
    return "native_indexed_v2" if v2 or choice == "native_indexed_v2" else "legacy"


def eligible(record):
    require(
        not record.get("example_only")
        and record.get("artifact_role") != "external_distribution_derivative"
        and record.get("training_source_allowed") is not False,
        "示例或禁止训练的分发副本不能作为训练包",
    )


def evidence_refs(a, p):
    status = p["config_compliance"].get("status")
    require(status not in ("fail", "failed", "noncompliant"), "包级编码配置检查已失败")
    if status not in ("pass", "passed", "compliant"):
        raise MissingEvidence(f"包级编码配置状态待核实 {status}")
    required_keys(p["lineage"], "source_dataset_id derivation", "lineage")
    generator, integrity = p["lineage"]["generator"], p["integrity"]
    require(integrity.get("manifest") == META + "manifest.json", "integrity.manifest 路径不符")
    refs = [
        integrity["manifest"],
        p["frame_indexing"]["metadata"],
        p["frame_indexing"]["segments"],
    ]
    if p["lineage"].get("per_episode_ref"):
        refs.append(p["lineage"]["per_episode_ref"])
    for field in ("dependencies_ref", "parameters_ref"):
        if generator.get(field):
            refs.append(generator[field])
    # 按瘦身规范：CI 校验报告留在任务日志中，不再强制塞入数据集目录；若包内可选提供则核对其非 fail
    reports = [v for k, v in integrity.items() if k.endswith("_report") and v]
    for ref in refs + reports:
        with a.section("protocol.evidence_ref", ref):
            result = reference(a.root, ref)
            if ref in reports:
                if hasattr(result, "suffix") and result.suffix == ".json":
                    result = json_file(result)
                if isinstance(result, dict):
                    st = result.get("status", result.get("result"))
                    require(st not in ("fail", "failed", "noncompliant"), "引用了失败的发布报告")
                    if st in ("pending", "unverified", "not_evaluated"):
                        raise MissingEvidence("所引用的配置/完整性报告尚未完成")
    require(
        json_file(child(a.root, integrity["manifest"]))["generator_commit"] == generator["commit"],
        "manifest 与 lineage 的生成器提交不同",
    )

def semantics(a, p, features, native):
    required_keys(
        p,
        "schema_version protocol_id embodiment hardware cameras cameras_unused state_spec action_spec action_space time lineage integrity",
        "protocol",
    )
    require(p["schema_version"] == (2 if native else 1), "协议版本与 profile 不符")
    require(
        isinstance(p["protocol_id"], str) and re.search(r"/v[1-9]\d*$", p["protocol_id"]),
        "protocol_id 缺版本",
    )
    cams = {k for k, v in features.items() if v.get("dtype") == "video"}
    used = list(p["cameras"].values())
    unused = p["cameras_unused"]
    require(
        isinstance(unused, list) and len(set(used + unused)) == len(used) + len(unused),
        "相机角色重复或与 unused 重叠",
    )
    same_sets(cams, used + unused)
    require(p["action_space"].get("kind") in ("absolute", "delta"), "缺少动作空间 absolute/delta")
    for key, spec in zip(VECTORS, ("state_spec", "action_spec")):
        rows = p[spec]
        desc = features[key]
        require(desc["shape"] == [len(rows)] and rows, f"{spec} 维数不符")
        require([x["index"] for x in rows] == list(range(len(rows))), f"{spec} index 未连续")
        names = [x["name"] for x in rows]
        require(
            names == desc["names"] and len(set(names)) == len(names), f"{spec} 与 features.names 不符"
        )
        for entry in rows:
            required_keys(entry, "index name class unit frame reference block", spec)
            require(
                all(entry.get(k) for k in ("name", "class", "unit", "frame", "block")),
                f"{spec} 存在未说明的维度",
            )
    if not native:
        profile = p["integrity"].get("validation_profile")
        require(
            isinstance(profile, str) and "legacy" in profile.lower(), "正式存量包需声明 legacy 校验口径"
        )
        require(bool(p["lineage"].get("status")), "legacy 缺少 lineage.status")
        return
    require(
        p["integrity"].get("validation_profile") == "native_indexed_v2", "新包应声明 native_indexed_v2"
    )
    required_keys(
        p,
        "cameras_hardware numeric_sources frame_indexing load_sampling stage preprocessing statistics config_compliance video joint_blocks",
        "protocol v2",
    )
    required_keys(p["hardware"], "robot_model calibration_version", "hardware")
    require(
        all(p["hardware"].get(k) for k in ("robot_model", "calibration_version")),
        "新包硬件型号或标定版本缺失",
    )
    fw = p["hardware"].get("firmware")
    require(fw is None or isinstance(fw, (str, dict)), "硬件固件版本字段类型非法")
    action = p["action_space"]
    require(
        action.get("target")
        and action.get("reference")
        and action.get("delta_applied_by") in ("none", "recording", "training"),
        "动作目标、参考系或 delta 的实施环节缺失",
    )
    require(
        action["kind"] != "delta" or action["delta_applied_by"] == "recording",
        "已存 delta 的动作空间与其形成环节矛盾",
    )
    required_keys(p["lineage"], "generator status", "lineage")
    require(
        p["lineage"]["status"] not in ("unresolved", "unknown") and bool(p["lineage"]["status"]),
        "新包来源尚未确证",
    )
    required_keys(p["lineage"]["generator"], "name version commit", "生成器")
    for cam in cams:
        require(
            re.fullmatch(
                r"observation\.images\.(head|wrist_left|wrist_right|interaction|aux_[A-Za-z0-9_]+)", cam
            ),
            f"新包相机键非法 {cam}",
        )
        role = next((k for k, v in p["cameras"].items() if v == cam), None)
        hw = p["cameras_hardware"].get(cam, p["cameras_hardware"].get(role, {}))
        require(
            bool(hw.get("sensor_id") or hw.get("camera_id")) and hw.get("device_id"), f"缺硬件身份 {cam}"
        )
        video = p["video"][cam]
        pub = video["publication"]
        require(
            pub.get("max_long_edge") == 640 and pub.get("allow_upscale") is False, f"发布策略错误 {cam}"
        )
        if pub.get("sources_ref"):
            reference(a.root, pub["sources_ref"])
        if pub.get("validation_ref"):
            reference(a.root, pub["validation_ref"])
    time = p["time"]
    require(
        time.get("fps_semantics") == "nominal_reference_rate"
        and time.get("timestamp_source") == "source_timestamp_ns",
        "参考 fps 或存储时间来源语义错误",
    )
    require(p.get("quality_tier") and p.get("quality_status"), "编码档位或画质评估状态缺失")
    require(
        time.get("storage_resample") == "none"
        and type(time.get("timestamps_uniform")) is bool
        and time.get("reference_stream"),
        "时间策略或参考流缺失",
    )
    ix, load = p["frame_indexing"], p["load_sampling"]
    require(
        ix.get("tie_break") == "earlier"
        and ix.get("mapping_mode") == "native_indexed"
        and ix.get("tolerance_source") == "per_camera_period",
        "帧映射策略错误",
    )
    require(
        load.get("image") == "nearest"
        and load.get("target_fps")
        and load.get("cross_segment_horizon") is not True,
        "采样策略错误",
    )
    require(
        load.get("on_gap")
        and load.get("plan_version")
        and (load.get("plan_id") or load.get("plan_hash")),
        "缺加载计划版本、标识或间断策略",
    )
    require(
        load.get("runtime_video_scan") is False
        and load.get("cross_segment_horizon") is False
        and load.get("action")
        and load.get("state"),
        "加载计划须声明状态/动作采样、禁跨子段及运行时视频扫描策略",
    )
    require(
        ix.get("row_index_semantics") == "episode_local_frame_index",
        "行映射必须用子 episode 内 frame_index",
    )
    require(p["statistics"].get("scope") == "native_samples_in_training_segment", "统计口径错误")
    for key in VECTORS:
        entry = p["numeric_sources"][key]
        blocks = entry if isinstance(entry, list) else [entry]
        for block in blocks:
            required_keys(block, "assembly field_selector", "numeric_sources." + key)
            require(block.get("stream_id") or block.get("topic"), f"{key} 缺来源")
            require(
                block["assembly"] in ("native_joint_sample", "load_time")
                and block.get("unit_conversion") is not None
                and block.get("training_dtype") == "float32",
                f"{key} 缺原生/异步组装或到 float32 的转换声明",
            )
            if key == "action":
                require(block.get("action_stage"), "未声明训练动作取自哪个控制环节")
                if block["action_stage"] not in (
                    "source",
                    "command",
                    "feedback",
                    "source_action",
                    "final_command",
                    "controller_feedback",
                ):
                    raise MissingEvidence(f"需解释自定义动作环节 {block['action_stage']}")
    pre = p["preprocessing"]
    require(
        pre.get("stored_crop") is not True and pre.get("stored_decimation") is not True,
        "发布层已裁剪/抽帧",
    )
    require(p["stage"].get("task_index_carries_stage") is False, "新包不能将阶段装入 task_index")


def inspect_info(a, info, episodes, tasks, stats, native):
    required_keys(
        info, "codebase_version fps features data_path video_path total_episodes total_frames", "info"
    )
    require(
        info["codebase_version"] == "v2.1"
        and isinstance(info["fps"], (int, float))
        and np.isfinite(info["fps"])
        and info["fps"] > 0,
        "基础格式或 fps 非法",
    )
    require(episodes and len(episodes) == info["total_episodes"], "episode 数不符")
    require(
        all(
            integer(i) and i >= 0 and integer(e["length"]) and e["length"] > 0
            for i, e in episodes.items()
        ),
        "episode 编号/长度错误",
    )
    require(sum(e["length"] for e in episodes.values()) == info["total_frames"], "总参考行数不符")
    require(
        tasks
        and all(
            integer(k) and isinstance(v["task"], str) and re.search("[a-zA-Z]", v["task"])
            for k, v in tasks.items()
        ),
        "英文任务词表缺失或非法",
    )
    if "total_tasks" in info:
        require(info["total_tasks"] == len(tasks), "任务数不符")
    require(set(stats) == set(episodes), "episodes_stats 与 episode 集合不符")
    f = info["features"]
    required_keys(f, " ".join((*VECTORS, *ID_COLS, "timestamp")), "features")
    for k in ID_COLS:
        require(f[k].get("dtype") == "int64", f"{k} 声明 dtype 错")
    require(f["timestamp"].get("dtype") == "float32", "timestamp 声明 dtype 错")
    if not native:
        for i, e in episodes.items():
            for key in VECTORS:
                item = stats[i]["stats"][key]
                count = item["count"]
                if isinstance(count, list) and len(count) == 1:
                    count = count[0]
                require(count == e["length"], f"旧包 {i}/{key} 统计个数与行数不符")
                limits = [
                    np.asarray(item[field], dtype=float) for field in ("min", "max", "mean", "std")
                ]
                require(
                    all(v.shape == tuple(f[key]["shape"]) and np.isfinite(v).all() for v in limits),
                    f"旧包 {i}/{key} 统计量宽度或取值错误",
                )
                require(
                    np.all(limits[0] <= limits[1]) and np.all(limits[3] >= 0),
                    f"旧包 {i}/{key} 极值或标准差错误",
                )
    if native:
        required_keys(f, "source_timestamp_ns timestamp", "features")
        for k, t in {
            **{k: "int64" for k in (*ID_COLS, "source_timestamp_ns")},
            "timestamp": "float32",
        }.items():
            require(f[k].get("dtype") == t, f"{k} 声明 dtype 应为 {t}")
        require("audit.sample_timestamp_ns" not in f, "加载期目标网格时刻混入存储表")
    for k in VECTORS:
        require(
            f[k]["dtype"] == "float32" and len(f[k]["shape"]) == 1 and f[k]["shape"][0] > 0,
            f"{k} 声明错误",
        )
    for k, v in f.items():
        if v.get("dtype") == "video":
            require(
                not k.startswith(("observation.depths.", "observation.tactile.")),
                "深度或触觉不能用有损视频",
            )
            feature_size(v)


def read_episode(a, path, info, e, tasks, stages, native, proto, child_meta):
    table = pq.ParquetFile(path)
    ix = e["episode_index"]
    require(e["length"] == table.metadata.num_rows, "Parquet 实际行数与 episodes.length 不符")
    schema = table.schema_arrow
    cols = list(ID_COLS) + list(VECTORS)
    extra = ("timestamp", "source_timestamp_ns", "stage.coarse_index", "stage.fine_index", "stage_index")
    cols.extend(k for k in extra if k in schema.names)
    require(all(k in schema.names for k in cols) and "timestamp" in schema.names, "缺少基本列")
    for k in ID_COLS:
        require(schema.field(k).type == pa.int64(), f"{k} 实际类型须是 int64")
    require(schema.field("timestamp").type == pa.float32(), "timestamp 实际类型须为 float32")
    if native:
        require("timestamp" in cols and "source_timestamp_ns" in cols, "缺少两路必需时间列")
        for k in (*ID_COLS, "source_timestamp_ns"):
            require(schema.field(k).type == pa.int64(), f"{k} 实际类型须是 int64")
        require(schema.field("timestamp").type == pa.float32(), "timestamp 必须是 float32")
        required_data = {
            k
            for k, v in info["features"].items()
            if v.get("dtype") != "video" and k not in proto.get("numeric_sources", {})
        }
        # Asynchronous payloads may live exclusively in streams.
        require(
            required_data.issubset(schema.names),
            f"实际表缺少已声明特征 {sorted(required_data - set(schema.names))}",
        )
        origin = child_meta["timestamp_origin_ns"]
    offset = 0
    start = None
    captures = []
    previous_time = previous_ns = None
    task_ids = set(tasks)
    for batch in table.iter_batches(batch_size=2048, columns=cols):
        b = batch.to_pydict()
        local = np.arange(offset, offset + batch.num_rows, dtype=np.int64)
        check_array(np.asarray(b["episode_index"]) == ix, "episode_index 错")
        check_array(np.asarray(b["frame_index"]) == local, "局部 frame_index 错")
        if start is None:
            start = b["index"][0]
        check_array(np.asarray(b["index"]) == start + local, "全局 index 不连续")
        require(set(b["task_index"]) <= task_ids, "task_index 未登记")
        for k in ("stage.coarse_index", "stage.fine_index"):
            if k in b:
                kind = k.split(".")[1].split("_")[0]
                require(all((kind, i) in stages for i in b[k]), f"{k} 不在阶段词表")
                if native:
                    require(schema.field(k).type == pa.int64(), f"{k} 需 int64")
        for k in VECTORS:
            dtype = schema.field(k).type
            require(
                (
                    pa.types.is_list(dtype)
                    or pa.types.is_fixed_size_list(dtype)
                    or pa.types.is_large_list(dtype)
                )
                and dtype.value_type == pa.float32(),
                f"{k} 实际类型错误",
            )
            spec = proto.get("numeric_sources", {}).get(k, {})
            blocks = spec if isinstance(spec, list) else [spec]
            deferred = native and any(x.get("assembly") == "load_time" for x in blocks)
            for v in b[k]:
                if deferred:
                    require(v is None, f"{k} 声明为异步组装却预填了值")
                else:
                    require(
                        v is not None
                        and len(v) == info["features"][k]["shape"][0]
                        and np.isfinite(v).all(),
                        f"{k} 在参考表为空、宽度错误或非有限",
                    )
        if "timestamp" in b:
            times = np.array(b["timestamp"], dtype=np.float64)
            require(np.isfinite(times).all() and np.all(times >= 0), "timestamp 无效")
            if not native:
                require(
                    (previous_time is None or times[0] > previous_time) and np.all(np.diff(times) > 0),
                    "旧包时间未递增",
                )
            previous_time = times[-1]
        if "source_timestamp_ns" in b:
            ns = b["source_timestamp_ns"]
            if native:
                require(
                    all(integer(t) for t in ns)
                    and (previous_ns is None or ns[0] > previous_ns)
                    and all(y > x for x, y in zip(ns, ns[1:])),
                    "源采集时间未严格递增",
                )
                require(offset != 0 or ns[0] == origin, "子段原点应等于第一条参考行的来源时间")
                expected = np.array([(t - origin) / 1e9 for t in ns], dtype=np.float32)
                check_array(times == expected, "相对时间与原生纳秒时刻不符")
            previous_ns = ns[-1]
            captures.extend(ns)
        offset += batch.num_rows
    if native:
        if proto["time"].get("timestamps_uniform") and len(captures) > 1:
            step = Fraction(10**9, 1) / Fraction(str(info["fps"]))
            require(
                all(abs((t - captures[0]) - j * step) <= 1 for j, t in enumerate(captures)),
                "声明均匀但真实采集时间偏离等间隔网格",
            )
        require(
            start == child_meta["global_index_start"] and child_meta["length"] == e["length"],
            "子段全局起点/行数错",
        )
    a.metrics["parquet_rows_checked"] += offset
    return start, captures


def optional_features(a, info, p, index):
    features = info["features"]
    sources = p["numeric_sources"]
    require("observation.engaged" not in features, "新版需使用 observation.arm_engaged")
    stage = p["stage"]
    for kind in ("coarse", "fine"):
        if f"stage.{kind}_index" in features:
            vocab = stage.get(kind + "_vocab_id")
            rows = json_lines(child(a.root, "meta/stages.jsonl"))
            require(
                vocab and all(r["vocab_id"] == vocab for r in rows if r["kind"] == kind),
                f"{kind} 阶段词表身份不符",
            )
    modals = {
        k
        for k in set(features) | set(sources)
        if k.startswith(("observation.depths.", "observation.tactile."))
    }
    for key in sorted(modals):
        with a.section("numeric.modality", key):
            require(key in features and key in sources, "启用的深度/触觉缺特征描述或原生来源")
            feature = features[key]
            entries = sources[key] if isinstance(sources[key], list) else [sources[key]]
            for block in entries:
                records = [
                    s
                    for s in index["numeric_streams"]
                    if s["stream_id"] == block.get("stream_id") or s["topic"] == block.get("topic")
                ]
                require(records, f"未找到 {key} 的原生流")
                for desc in records:
                    if desc.get("shape"):
                        require(feature["shape"] == desc["shape"], "特征与原生流的 shape 不符")
                    if "png" in desc["payload_encoding"].lower():
                        require(feature["dtype"] == "uint16", "深度 PNG 特征未声明 uint16")
                    if not block.get("assembly") == "load_time":
                        a.record(
                            "numeric.inline_modality",
                            "unverified",
                            key,
                            "需核对该设备直接写入参考行的可选模态与对应来源像素/数值",
                        )
                if key.endswith(".wrench"):
                    require(feature["shape"] == [6], "F6 必须有六个分量")
                    names = block.get("component_names") or feature.get("names")
                    units = block.get("component_units") or feature.get("component_units")
                    frame = block.get("frame") or feature.get("frame")
                    if not (
                        isinstance(names, list)
                        and len(set(names)) == 6
                        and isinstance(units, list)
                        and len(units) == 6
                        and frame
                    ):
                        raise MissingEvidence("需按实际触觉配置解析 F6 的六分量、单位与参考系")

    def inspect_hash(entry, field, path):
        if entry.get(field) and path:
            require(
                entry[field].removeprefix("sha256:") == a.file_hashes.get(path),
                f"{path} 在来源索引和 manifest 的哈希不同",
            )

    for record in index["sources"]:
        for field, path in (("video_sha256", "video_path"), ("frame_index_sha256", "frame_index_path")):
            inspect_hash(record, field, record[path])
    for record in index["numeric_streams"]:
        inspect_hash(record, "sha256", record["path"])
    for ep in index["training_episodes"]:
        inspect_hash(ep, "parquet_sha256", ep["parquet_path"])
        for m in ep["maps"]:
            inspect_hash(m, "sha256", m["path"])


def file_fingerprint(entries):
    ordered = sorted(entries, key=lambda item: tuple(item["path"].split("/")))
    content = json.dumps(ordered, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(content).hexdigest()


def manifest(a, snapshot, info, native, published):
    path = META + "manifest.json"
    m = json_file(child(a.root, path))
    required_keys(m, "schema_version files counts generator_commit dataset_fingerprint", "manifest")
    records = m["files"]
    if isinstance(records, dict):
        records = [dict(v, path=k) for k, v in records.items()]
    entries = unique(records, "path")
    a.file_hashes = {k: v.get("sha256", "").removeprefix("sha256:") for k, v in entries.items()}
    wanted = set(snapshot) - {path, "_SUCCESS"}
    a.check(
        "manifest.coverage",
        wanted == set(entries),
        path,
        f"漏列 {sorted(wanted - set(entries))[:12]}，多列 {sorted(set(entries) - wanted)[:12]}",
    )
    canonical = []
    for rel in sorted(wanted & set(entries)):
        entry = entries[rel]
        with a.section("manifest.file", rel):
            expected = entry["sha256"].removeprefix("sha256:")
            length = snapshot[rel][0]
            require(entry.get("size", entry.get("size_bytes")) == length, "文件长度不符")
            actual = sha(child(a.root, rel))
            require(actual == expected, "SHA-256 不符")
            canonical.append(dict(path=rel, size=length, sha256=actual))
    c = m["counts"]
    actual = dict(
        episodes=info.get("total_episodes"),
        frames=info.get("total_frames"),
        mp4=sum(p.endswith(".mp4") for p in wanted),
        parquet=sum(p.endswith(".parquet") for p in wanted),
        training_parquet=sum(p.startswith("data/") and p.endswith(".parquet") for p in wanted),
        frame_indices=sum(p.startswith("indices/source/") and p.endswith(".parquet") for p in wanted),
        numeric_stream_tables=sum(p.startswith("streams/") and p.endswith(".parquet") for p in wanted),
    )
    for k in actual if native else ("episodes", "frames", "mp4", "parquet"):
        a.check("manifest.counts", actual[k] == c.get(k), k, f"应为 {actual[k]}，声明 {c.get(k)}")
    algorithm = (
        m.get("fingerprint_algorithm")
        or m.get("fingerprint_version")
        or m.get("fingerprint_algorithm_version")
    )
    known = {"sha256:canonical-json-v1"}
    if not algorithm and native:
        a.record("manifest.fingerprint", "fail", path, "新清单缺指纹算法版本")
    elif algorithm not in known:
        a.record("manifest.fingerprint", "unverified", path, f"需核实指纹算法版本 {algorithm!r}")
    elif len(canonical) == len(entries) == len(wanted):
        digest = m["dataset_fingerprint"].removeprefix("sha256:")
        a.check(
            "manifest.fingerprint", digest == file_fingerprint(canonical), path, "平台 SHA-256 指纹不符"
        )
