"""Validate media segments and local-row maps against native clocks and actual MP4."""

from bisect import bisect_left
from fractions import Fraction
from pathlib import Path, PurePosixPath
import yaml

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from common import (
    MissingEvidence,
    child,
    integer,
    json_file,
    reference,
    require,
    required_keys,
    same_sets,
)
from media import feature_size, published_size, rgb_compare, scan_movie, verify_signal
from mp4 import verify_remux_timing

FRAME_TYPES = dict(
    frame_index=pa.uint64(),
    pts=pa.int64(),
    capture_timestamp_ns=pa.int64(),
    is_keyframe=pa.bool_(),
    preceding_keyframe_index=pa.uint64(),
)
MAP_TYPES = dict(
    row_index="i8",
    source_frame_index="u8",
    source_pts="i8",
    preceding_keyframe_pts="i8",
    capture_timestamp_ns="i8",
    delta_ns="i8",
    sampling_period_ns="u8",
)


def source_key(s):
    return s["source_episode_uid"], s["camera_id"], s["media_segment_index"]


def strict_rise(values):
    return all(y > x for x, y in zip(values, values[1:]))


def media_declarations(a, s, info, p):
    key = s["feature_key"]
    camera = s["camera_id"]
    video = p["video"][key]
    hw = p["cameras_hardware"].get(key) or p["cameras_hardware"].get(
        next((r for r, k in p["cameras"].items() if k == key), "")
    )
    require(hw and camera in (hw.get("sensor_id"), hw.get("camera_id")), "相机 source 与硬件表不符")
    pub = s["publication"]
    required_keys(pub, "mode reencoded source_size output_size resize_filter", "媒体段 publication")
    expected = published_size(pub["source_size"])
    require(
        tuple(pub["output_size"]) == expected and feature_size(info["features"][key]) == expected,
        "尺寸与规范或 info 声明不符",
    )
    resized = max(pub["source_size"]) > 640
    require(
        pub["reencoded"] is resized and pub["mode"] == ("resize_transcode" if resized else "remux"),
        "处理方式与采集尺寸不符",
    )
    require(bool(pub["resize_filter"]) if resized else pub["resize_filter"] is None, "缩放滤镜声明错误")
    role = hw.get("role") or next((r for r, k in p["cameras"].items() if k == key), None)
    cfg = dict(video)
    if s.get("encoding_ref"):
        ref = reference(a.root, s["encoding_ref"])
        if isinstance(ref, Path):
            ref = json_file_or_review(ref)
        if not isinstance(ref, dict):
            raise MissingEvidence("媒体段编码证据需解析成配置对象")
        cfg.update(ref)
    cfg.update(s.get("encoding", {}))
    require(
        cfg["codec"] in ("h264", "avc")
        and cfg["encoder"] in ("libx264", "x264")
        and cfg["preset"] == "medium",
        "编码器或 preset 错",
    )
    require(
        cfg["pix_fmt"] == "yuv420p"
        and cfg.get("bframes") == 0
        and cfg.get("scenecut") == 0
        and cfg.get("open_gop") in (False, 0)
        and cfg.get("keyint_declared", cfg.get("keyint")) == 30,
        "编码像素格式/GOP/B 帧参数错",
    )
    require(
        cfg.get("rc") == "crf" and cfg.get("psy_rd") == 1 and cfg.get("psy_trellis") == 0,
        "码率控制或 psy 配置不符",
    )
    crf = cfg.get("crf")
    expected_crf = {"head": 18, "interaction": 18, "wrist_left": 16, "wrist_right": 16}.get(role)
    role_suffix = key.rsplit(".", 1)[-1]
    is_aux = (isinstance(role, str) and role.startswith("aux_")) or role_suffix.startswith("aux_")
    if crf == 20:
        f = p["config_compliance"].get("fallback", {})
        require(
            f.get("enabled")
            and all(f.get(k) for k in ("approved_by", "approval_ref", "reason", "scope")),
            "CRF20 缺批准范围",
        )
        a.record(
            "rgb.approval_scope",
            "unverified",
            s["video_path"],
            "对照审批原件复核设备、相机、episode/时间及配置版本",
        )
    elif expected_crf is not None:
        require(crf == expected_crf, f"{role} 需要 CRF {expected_crf}")
    elif is_aux:
        approved_aux = p["config_compliance"].get("approved_aux") or {}
        aux_expected = approved_aux.get(role, approved_aux.get(key))
        if aux_expected is not None:
            require(crf == aux_expected, f"辅助相机 {role or role_suffix} 需要 CRF {aux_expected}")
        else:
            require(
                crf in (16, 18),
                f"辅助相机 {role or role_suffix} 默认须使用 CRF 16 或 18（实际 {crf}）；退让 CRF 20 须填 fallback 审批",
            )
    else:
        a.record("rgb.aux_profile", "unverified", s["video_path"], "未知相机角色档位须与批准的设备配置核对")
    cfg["_hardware"] = hw
    return cfg


def source_evidence(a, s, film, p):
    # 按瘦身规范：不强制包内随附 probe/muxer/index_generator 参数小文件；若可选提供则核对其一致性
    if s.get("schema_ref"):
        reference(a.root, s["schema_ref"])
    probe = None
    if s.get("actual_probe_ref"):
        probe = reference(a.root, s["actual_probe_ref"])
        if isinstance(probe, Path):
            probe = json_file_or_review(probe)
    elif isinstance(s.get("actual_probe"), dict):
        probe = s["actual_probe"]
    if isinstance(probe, dict):
        if "streams" in probe:
            tracks = [st for st in probe["streams"] if st.get("codec_type") == "video"]
            require(len(tracks) == 1, "引用的探测报告视频轨数错误")
            probe = tracks[0]
        if all(k in probe for k in ("width", "height", "codec_name")):
            require(
                (probe["width"], probe["height"]) == film.size and probe["codec_name"] == "h264",
                "探测报告与实际宽高/编码不同",
            )
        for field in ("nb_frames", "nb_read_frames", "frame_count"):
            if field in probe and probe[field] != "N/A":
                require(int(probe[field]) == len(film.pts), "探测报告帧数与实际不同")
        if "time_base" in probe:
            require(Fraction(probe["time_base"]) == film.time_base, "探测报告时基与实际不同")
    if not s.get("encoding_ref") and not s.get("encoding") and s["feature_key"] not in p["video"]:
        raise MissingEvidence("缺媒体段编码配置")


def frame_index(a, s, film):
    path = child(a.root, s["frame_index_path"])
    tbl = pq.ParquetFile(path)
    for key, typ in FRAME_TYPES.items():
        require(tbl.schema_arrow.field(key).type == typ, f"帧表 {key} 类型应为 {typ}")
    d = tbl.read(columns=list(FRAME_TYPES)).to_pydict()
    n = len(d["pts"])
    require(n == s["frame_count"] == len(film.pts) and n > 0, "实际视频帧数/索引行数/声明不一致")
    for k, v in d.items():
        require(None not in v, f"帧表 {k} 为空")
    require(
        d["frame_index"] == list(range(n)) and d["pts"] == film.pts and d["is_keyframe"] == film.idrs,
        "帧号/PTS/真实 IDR 不符",
    )
    prev = -1
    for i, key in enumerate(film.idrs):
        if key:
            prev = i
        require(d["preceding_keyframe_index"][i] == prev, f"帧 {i} 的前置 IDR 错")
    require(strict_rise(d["capture_timestamp_ns"]), "本媒体段统一采集时间未严格递增")
    tb = Fraction(s["time_base_num"], s["time_base_den"])
    require(tb == film.time_base and tb > 0, "探测的 time_base 与来源索引不符")
    how = s["pts_rounding"]
    for i, (ts, pts) in enumerate(zip(d["capture_timestamp_ns"], film.pts)):
        value = Fraction(ts - s["capture_origin_ns"], 1_000_000_000) / tb
        if how in ("nearest_ties_to_even", "nearest_even"):
            expected = round(value)
        elif how == "floor":
            expected = value.numerator // value.denominator
        elif how in ("ceil", "ceiling"):
            expected = -(-value.numerator // value.denominator)
        elif how in ("nearest_ties_away_from_zero", "nearest_ties_to_later", "nearest_ties_to_earlier"):
            lower = value.numerator // value.denominator
            halfway = value - lower == Fraction(1, 2)
            if halfway:
                expected = lower + int(
                    how == "nearest_ties_to_later"
                    or (how == "nearest_ties_away_from_zero" and value > 0)
                )
            else:
                expected = round(value)
        else:
            if i == 0:
                a.record(
                    "timing.pts_rounding",
                    "unverified",
                    s["frame_index_path"],
                    f"需解释 PTS 舍入策略 {how}",
                )
            continue
        require(pts == expected + s["pts_origin"], f"第 {i} 帧 PTS 与采集时间错位")
    if "capture_time_range_ns" in s:
        lo, hi = s["capture_time_range_ns"]
        require(
            lo <= d["capture_timestamp_ns"][0] and d["capture_timestamp_ns"][-1] < hi,
            "帧超出媒体时间范围",
        )
    return d


def read_sources(a, index, info, p):
    outputs = {}
    resized = False
    for s in index["sources"]:
        where = s.get("video_path", "<source>")
        with a.section("video.source", where):
            ident = source_key(s)
            require(ident not in outputs and type(ident[2]) is int and ident[2] >= 0, "重复/无效媒体段")
            require(s["feature_key"] in info["features"], "未声明视频特征")
            key = s["feature_key"]
            path = child(a.root, where)
            fp = PurePosixPath(s["frame_index_path"])
            require(
                fp.parent.parent.parent.name == ident[0]
                and fp.parent.parent.name == ident[1]
                and fp.parts[:2] == ("indices", "source")
                and fp.name == "frames.parquet"
                and fp.parent.name.startswith("part_")
                and int(fp.parent.name[5:]) == ident[2],
                "帧索引路径的母段、相机或媒体段错误",
            )
            name = path.stem.split("_")
            require(
                PurePosixPath(where).parts[0] == "videos"
                and path.parent.name == key
                and len(name) == 4
                and name[0] == "episode"
                and name[2] == "part"
                and int(name[1]) == s["source_video_index"]
                and int(name[3]) == ident[2],
                "视频路径与母 episode/媒体段不符",
            )
            require(
                p["time"].get("timestamps_uniform") is False
                or s.get("period_source") != "measured_median",
                "实测 VFR 应标 timestamps_uniform=false",
            )
            cfg = media_declarations(a, s, info, p)
            resized |= s["publication"]["reencoded"]
            film = scan_movie(path, True)
            a.metrics["decoded_videos"] += 1
            a.metrics["decoded_video_frames"] += len(film.pts)
            if s["publication"]["mode"] == "remux":
                with a.section("video.remux_timing", where):
                    verify_remux_timing(path, film.track_id, len(film.pts))
            require(tuple(s["publication"]["output_size"]) == film.size, "实际解码宽高错误")
            d = frame_index(a, s, film)
            outputs[ident] = (s, d, film)
            a.media_configs[ident] = cfg
            with a.section("video.source_evidence", where):
                source_evidence(a, s, film, p)
            with a.section("video.colour", where):
                signal = verify_signal(path, film, cfg["color"])
                with a.section("video.rgb_independent", where):
                    rgb_compare(a, path, signal)
            with a.section("video.codec_evidence", where):
                require(bool(film.sei), "发布 MP4 缺失 x264 SEI（规范禁止剥离 x264 SEI）")
                for opts in film.sei:
                    for k, v in {
                        "bframes": "0",
                        "keyint": "30",
                        "scenecut": "0",
                        "open_gop": "0",
                        "rc": "crf",
                    }.items():
                        if k in opts:
                            require(opts[k] == v, f"x264 SEI 的 {k} 不符")
                    if "crf" in opts:
                        require(float(opts["crf"]) == cfg["crf"], "SEI CRF 与配置不符")
                # 可选：若包内仍随附了 encoder_log_ref，则顺带核对其字段不矛盾；默认不要求塞入训练包
                log = s.get("encoder_log_ref") or cfg.get("encoder_log_ref")
                if log:
                    declaration = reference(a.root, log)
                    if hasattr(declaration, "is_file"):
                        declaration = json_file_or_review(declaration)
                    if isinstance(declaration, dict):
                        for k in ("preset", "crf", "psy_rd", "psy_trellis"):
                            if k in declaration:
                                require(declaration.get(k) == cfg[k], f"编码日志 {k} 不符")
            gaps = np.diff(np.flatnonzero(film.idrs))
            if any(gaps < 30):
                a.record("video.early_idr", "unverified", where, "有提前 IDR，核对归档分片或恢复事件")
    a.check(
        "video.stored_resize",
        p.get("preprocessing", {}).get("stored_resize") is resized,
        "preprocessing",
        "stored_resize 与媒体段汇总不符",
    )
    a.check(
        "video.inventory",
        {s["video_path"] for s in index["sources"]}
        == {f for f in a.snapshot if f.startswith("videos/") and f.endswith(".mp4")},
        "videos",
        "实际 MP4 集合不匹配",
    )
    declared_paths = [s["frame_index_path"] for s in index["sources"]]
    require(
        len(set(declared_paths)) == len(declared_paths)
        and len({s["video_path"] for s in index["sources"]}) == len(declared_paths),
        "多个来源记录共用媒体或帧索引路径",
    )
    same_sets(
        declared_paths,
        [p for p in a.snapshot if p.startswith("indices/source/") and p.endswith(".parquet")],
    )
    return outputs


def json_file_or_review(path):
    from common import json_file

    if path.suffix.lower() != ".json":
        raise MissingEvidence("需人工核对所引用的编码日志")
    return json_file(path)


def period_for(a, s, times):
    period = s["sampling_period_ns"]
    require(integer(period) and period > 0, "相机周期应为正整数 ns")
    if s["period_source"] == "nominal_config":
        hz = s.get("native_rate_hz")
        if hz:
            require(int(Fraction(10**9, 1) / Fraction(str(hz))) == period, "周期与标称频率不符")
        if s.get("period_config_ref"):
            config = reference(a.root, s["period_config_ref"])
            if isinstance(config, Path):
                if config.suffix.lower() in (".yaml", ".yml"):
                    config = yaml.safe_load(config.read_text())
                elif config.suffix.lower() == ".json":
                    config = json_file(config)
            if isinstance(config, dict):
                periods = []
                if "sampling_period_ns" in config:
                    periods.append(config["sampling_period_ns"])
                for key in ("native_rate_hz", "nominal_fps", "fps"):
                    if key in config:
                        periods.append(int(Fraction(10**9, 1) / Fraction(str(config[key]))))
                if periods:
                    require(all(x == period for x in periods), "标称周期与实际设备模式配置不符")
    elif s["period_source"] == "measured_median":
        cfg = s.get("period_estimation") or s.get("period_evidence")
        if not isinstance(cfg, dict):
            raise MissingEvidence("需 VFR 稳定窗口、有效间隔数、中位数/分位数、排除规则和估计算法")
        require(
            cfg.get("median_ns") == period and cfg.get("valid_interval_count", 0) > 0,
            "VFR 中位数/样本量不符",
        )
        window = cfg.get("window")
        if (
            not isinstance(window, list)
            or len(window) != 2
            or not all(integer(t) for t in window)
            or window[0] >= window[1]
            or not cfg.get("quantiles")
            or not cfg.get("algorithm_version")
        ):
            raise MissingEvidence("须核对 VFR 的时间窗口、分位数和算法版本")
        rule = cfg.get("exclusion_rule")
        exclusions = cfg.get("excluded_ranges_ns", [])
        if rule not in ("none", "explicit_ranges", "exclude_recorded_gaps") or (
            rule != "none" and "excluded_ranges_ns" not in cfg
        ):
            raise MissingEvidence("需按生产方的 VFR 停机/间断排除算法复算有效间隔")
        require(
            all(
                isinstance(r, list) and len(r) == 2 and all(integer(t) for t in r) and r[0] < r[1]
                for r in exclusions
            ),
            "VFR 排除区间非法",
        )
        selected = times[bisect_left(times, window[0]) : bisect_left(times, window[1])]
        gaps = sorted(
            b - a0
            for a0, b in zip(selected, selected[1:])
            if not any(a0 < hi and b >= lo for lo, hi in exclusions)
        )
        require(len(gaps) > 0 and len(gaps) == cfg["valid_interval_count"], "VFR 有效间隔数量与实测不符")

        def percentile(q):
            pos = (len(gaps) - 1) * q
            lo = pos.numerator // pos.denominator
            return int(gaps[lo] + (pos - lo) * (gaps[min(lo + 1, len(gaps) - 1)] - gaps[lo]))

        require(percentile(Fraction(1, 2)) == period, "从实际采集时刻重算的中位数与容差周期不符")
        for label, value in cfg["quantiles"].items():
            if not str(label).startswith("p") or not str(label)[1:].isdigit():
                raise MissingEvidence("需解释 VFR 分位数标签 " + str(label))
            q = Fraction(int(str(label)[1:]), 100)
            require(0 <= q <= 1, "VFR 分位数超范围")
            if q == Fraction(1, 2):
                require(value == period, "p50 与实测中位数不符")
            elif cfg.get("quantile_method") in ("linear", "linear_floor"):
                require(value == percentile(q), "VFR 分位数与实际时刻不符")
            elif not gaps[0] <= value <= gaps[-1]:
                raise ValueError("VFR 分位数超出实测间隔范围")
            else:
                raise MissingEvidence("需指定分位数插值方法以复核 VFR 统计")
    else:
        raise MissingEvidence(f"参考周期来源待确定 {s['period_source']}")
    return period


def row_map(a, ep, m, source, captures, idx):
    s, d, film = source
    ident = source_key(s)
    require(
        ident[0] == ep["source_episode_uid"] and ident[1] == m["camera_id"], "映射跨母 trajectory 或相机"
    )
    name = PurePosixPath(m["path"])
    require(
        name.parts[:2] == ("indices", "episodes")
        and name.parent.name == ident[1]
        and name.parent.parent.name.startswith("episode_")
        and int(name.parent.parent.name[8:]) == ep["episode_index"]
        and name.name == "row_to_frame.npy",
        "映射路径未按训练子段×相机组织",
    )
    arr = np.load(child(a.root, m["path"]), mmap_mode="r", allow_pickle=False)
    require(arr.ndim == 1 and len(arr) == m["rows"] == ep["length"] == len(captures), "映射行数不符")
    require(
        not arr.dtype.hasobject and set(arr.dtype.names or ()) == set(MAP_TYPES), "映射 dtype 字段错误"
    )
    for k, t in MAP_TYPES.items():
        dt = arr.dtype.fields[k][0]
        require(dt.kind == t[0] and dt.itemsize == 8, f"映射 {k} dtype 不符")
    declared = m.get("dtype")
    if not declared and m.get("dtype_ref"):
        tokens = m["dtype_ref"].replace("#/", "/").replace("/", ".").strip(".").split(".")
        declared = idx
        for part in tokens:
            declared = declared[part]
    require(
        declared and arr.dtype == np.dtype([tuple(x) for x in declared]), "NPY 头与声明 dtype/字节序不符"
    )
    lo, hi = ep["source_time_range_ns"]
    times = d["capture_timestamp_ns"]
    left, right = bisect_left(times, lo), bisect_left(times, hi)
    require(left < right and lo <= captures[0] <= captures[-1] < hi, "子段有效时间范围错误")
    mean_period = None
    with a.section("timing.period", m["path"]):
        mean_period = period_for(a, s, times)
    if mean_period is None:
        raise MissingEvidence("可信周期未建立，不能认证此映射符合半周期容差")
    audit_columns = []
    if ep.get("parquet_path"):
        pf = pq.ParquetFile(child(a.root, ep["parquet_path"]))
        labels = {ident[1], s["feature_key"].rsplit(".", 1)[-1]}
        for label in labels:
            col = f"audit.{label}.capture_timestamp_ns"
            if col in pf.schema_arrow.names:
                require(pf.schema_arrow.field(col).type == pa.int64(), f"{col} 须为 int64")
                audit_columns.append((col, pf.read(columns=[col]).column(0).to_pylist()))
    biggest = 0
    for i, t in enumerate(captures):
        pos = bisect_left(times, t, left, right)
        candidates = [k for k in (pos - 1, pos) if left <= k < right]
        chosen = min(candidates, key=lambda k: (abs(times[k] - t), times[k]))
        row = arr[i]
        actual = int(row["source_frame_index"])
        delta = times[chosen] - t
        for col, values in audit_columns:
            require(values[i] == times[chosen], f"行 {i} 的 {col} 与所选帧时刻不一致")
        preceding = d["preceding_keyframe_index"][chosen]
        require(
            i == row["row_index"] and actual == chosen,
            f"行 {i} 的本地行号/最近邻错，应选 {chosen}，实选 {actual}",
        )
        require(
            int(row["source_pts"]) == film.pts[chosen]
            and int(row["preceding_keyframe_pts"]) == film.pts[preceding],
            f"行 {i} 的 PTS/前置 IDR 错",
        )
        require(
            int(row["capture_timestamp_ns"]) == times[chosen] and int(row["delta_ns"]) == delta,
            f"行 {i} 的时间/偏差错",
        )
        require(
            int(row["sampling_period_ns"]) == mean_period and 2 * abs(delta) <= mean_period,
            f"行 {i} 超半个采样周期或周期被修改",
        )
        biggest = max(biggest, abs(delta))
    require(m["max_abs_delta_ns"] == biggest, "逐子段相机最大偏差未如实记录")
    a.metrics["mapped_rows_checked"] += len(arr)
    return biggest
