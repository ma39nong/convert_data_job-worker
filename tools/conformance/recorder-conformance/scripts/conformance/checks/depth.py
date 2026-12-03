"""DP-*：深度校验（毫米整数 RVL 与 32FC1 浮点深度）。"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import numpy as np

from .. import rvl
from ..episode import FLOAT_DEPTH_SUFFIX, RVL_SUFFIX, enabled_channels, mcap_paths
from ..model import Outcome, RunContext, Severity, check, failed, indeterminate, passed
from ..scan import decode_messages, scan_episode


def _rvl_topics(ctx: RunContext) -> set[str]:
    declared = {str(c.get("topic")) for _d, c in enabled_channels(ctx) if str(c.get("topic", "")).endswith(RVL_SUFFIX)}
    return declared | scan_episode(ctx).topic_kind("rvl")


def _camera_info_topic(depth_topic: str) -> str:
    base = depth_topic[: -len(RVL_SUFFIX)] if depth_topic.endswith(RVL_SUFFIX) else depth_topic
    return base + "/depth/camera_info"


def _sensor_id(topic: str) -> str | None:
    parts = topic.strip("/").split("/")
    if "cameras" in parts and parts.index("cameras") + 1 < len(parts):
        return parts[parts.index("cameras") + 1]
    return None


@check("DP-001", "compressedDepth RVL 负载格式完整、可解码、尺寸与 CameraInfo 一致", spec_ref="毫米整数深度 RVL")
def rvl_payload(ctx: RunContext) -> Outcome:
    topics = _rvl_topics(ctx)
    if not topics:
        return passed("没有启用整数深度通道（不适用）")
    scan = scan_episode(ctx)
    problems: dict = {}
    coverage: dict = {}
    undetermined: list[str] = []
    for topic in sorted(topics):
        frames = scan.rvl_frames.get(topic, [])
        total = scan.rvl_total.get(topic, 0)
        if total == 0:
            if topic in scan.decode_failures:
                undetermined.append(f"{topic}: {scan.decode_failures[topic]}")
            else:
                problems[topic] = {"issue": "启用的整数深度通道没有消息"}
            continue
        coverage[topic] = {"frames": total, "decoded": scan.rvl_decoded.get(topic, 0)}
        dims_expected = scan.camera_info.get(_camera_info_topic(topic))
        entry: dict = {}
        errors = [f for f in frames if "error" in f]
        bad_format = sorted({f["format"] for f in frames if not f["format"].startswith(rvl.FORMAT_PREFIX)})
        if bad_format:
            entry["format"] = {"expected_prefix": rvl.FORMAT_PREFIX, "actual": bad_format}
        if errors:
            entry["payload_errors"] = [{"file": f["file"], "ordinal": f["ordinal"], "error": f["error"]}
                                       for f in errors[:10]]
            entry["payload_error_count"] = len(errors)
        dims = {(f["cols"], f["rows"]) for f in frames if "cols" in f}
        if dims_expected is None:
            entry["camera_info"] = f"缺少对应 CameraInfo（{_camera_info_topic(topic)}）"
        else:
            wrong = sorted(dims - dims_expected)
            if wrong:
                bare = sorted({f["bare"] for f in frames if "bare" in f} & dims_expected)
                entry["dims"] = {"payload": wrong, "camera_info": sorted(dims_expected)}
                if bare:
                    entry["dims"]["hint"] = "按裸 RVL 解读宽高与 CameraInfo 一致：负载可能缺少 ConfigHeader"
        if entry:
            problems[topic] = entry
    if problems:
        return failed("compressedDepth RVL 负载不合规", problems=problems, coverage=coverage)
    if undetermined:
        return indeterminate("部分深度通道无法解码", reasons=undetermined)
    if any(c["decoded"] == 0 for c in coverage.values()):
        return indeterminate("部分通道未执行 RVL 解码", coverage=coverage)
    return passed("RVL 负载含 ConfigHeader 与宽高，抽检帧均可完整解码，尺寸与 CameraInfo 一致", coverage=coverage,
                  note="decoded < frames 时为按 depth_decode_stride 抽检")


@check("DP-002", "可选抽检：RVL 解码结果与旁路原始深度逐像素一致（现场默认免检）",
       scenarios=("S1",), severity=Severity.ADVISORY, spec_ref="色彩与校验口径（离线单测替代现场双写）")
def rvl_lossless_spotcheck(ctx: RunContext) -> Outcome:
    """按新版规范：深度 RVL 无损性由编解码库离线单元测试保证，现场采集不要求双写 .npy。

    若 runs.yaml 显式提供了 reference.depth_raw_dir，则按 <depth_raw_dir>/<sensor_id>/<frame_index>.npy 抽检比对。
    """
    topics = _rvl_topics(ctx)
    if not topics:
        return passed("没有启用整数深度通道（不适用）")
    raw_dir = ctx.reference("depth_raw_dir")
    if not raw_dir:
        return passed("未提供现场旁路 .npy；按新版规范 RVL 无损性由编解码库离线单测保证",
                      mode="offline_unit_test_policy")
    root = Path(raw_dir)
    if not root.is_dir():
        return indeterminate("指定的 reference.depth_raw_dir 不存在", depth_raw_dir=str(raw_dir))

    compared = 0
    mismatches: list[dict] = []
    decode_errors: list[dict] = []
    topic_idx: Counter = Counter()

    for _file, _cid, _ord, topic, _raw, m in decode_messages(
        mcap_paths(ctx.episode_dir), topics, relative_to=ctx.episode_dir
    ):
        idx = topic_idx[topic]
        topic_idx[topic] += 1
        sid = _sensor_id(topic)
        if not sid:
            continue
        ref_path = root / sid / f"{idx}.npy"
        if not ref_path.is_file():
            continue
        try:
            ref = np.load(ref_path, allow_pickle=False)
            if ref.dtype != np.uint16 or ref.ndim != 2:
                mismatches.append({"topic": topic, "frame": idx, "issue": "参考帧须为二维 uint16"})
                continue
        except (OSError, ValueError, EOFError) as exc:
            mismatches.append({"topic": topic, "frame": idx, "issue": str(exc)})
            continue
        try:
            _head, img = rvl.decode_payload(bytes(m.data))
        except (ValueError, AttributeError) as exc:
            if len(decode_errors) < 10:
                decode_errors.append({"topic": topic, "frame": idx, "error": str(exc)})
            continue
        compared += 1
        if ref.shape != img.shape or int(np.count_nonzero(ref != img)) != 0:
            if len(mismatches) < 10:
                mismatches.append({"topic": topic, "frame": idx, "ref_shape": ref.shape, "dec_shape": img.shape})

    if mismatches or decode_errors:
        return failed("可选旁路深度抽检发现不一致或解码错误", compared=compared,
                      mismatches=mismatches, decode_errors=decode_errors)
    if compared == 0:
        return indeterminate("指定了 depth_raw_dir 但未匹配到任何 <sensor_id>/<frame_index>.npy 抽检文件",
                             depth_raw_dir=str(raw_dir))
    return passed(f"可选旁路抽检 {compared} 帧 RVL 与原始深度逐像素一致", compared=compared)


def _is_depth_topic(topic: str) -> bool:
    """判断 topic 是否属于相机深度通道，排除触觉（/tactile/）等非深度 32FC1 Image 通道。"""
    if "/tactile/" in topic:
        return False
    return topic.endswith(FLOAT_DEPTH_SUFFIX) or "/depth/" in topic


@check("DP-003", "32FC1 深度字段完整且未被量化", spec_ref="米制浮点深度 32FC1")
def float_depth(ctx: RunContext) -> Outcome:
    scan = scan_episode(ctx)
    declared = {
        str(c.get("topic")): c
        for _d, c in enabled_channels(ctx)
        if _is_depth_topic(str(c.get("topic", "")))
        and (
            str(c.get("encoding", "")).upper() == "32FC1"
            or str(c.get("topic", "")).endswith(FLOAT_DEPTH_SUFFIX)
        )
    }
    topics = set(declared) | set(scan.float_depth)
    if not topics:
        return passed("没有启用浮点深度通道（不适用）")
    problems: dict = {}
    for topic in sorted(topics):
        agg = scan.float_depth.get(topic)
        if agg is None:
            chans = [c for c in scan.channels() if c.topic == topic]
            if chans:
                schemas = sorted({c.schema_name for c in chans})
                if any(s != "sensor_msgs/Image" for s in schemas):
                    problems[topic] = {"issue": "声明为 32FC1 的深度通道在 MCAP 中不是 sensor_msgs/Image",
                                       "schema": schemas}
                else:
                    problems[topic] = {"issue": "声明为 32FC1 的深度通道 topic 后缀不规范（须以 /depth/image_raw 结尾）",
                                       "schema": schemas}
            elif topic in scan.decode_failures:
                problems[topic] = {"issue": scan.decode_failures[topic]}
            else:
                problems[topic] = {"issue": "启用的浮点深度通道没有消息"}
            continue
        entry: dict = {}
        if set(agg["encodings"]) != {"32FC1"}:
            entry["encodings"] = dict(agg["encodings"])
        if agg["problems"]:
            entry["field_problems"] = agg["problems"]
        if len(agg["is_bigendian"]) > 1:
            entry["is_bigendian"] = sorted(agg["is_bigendian"])
        if entry:
            problems[topic] = entry
    if problems:
        return failed("浮点深度不合规（含 32FC1→16UC1 量化或字段不完整）", problems=problems)
    return passed("浮点深度全部为 32FC1，step/长度/字节序一致",
                  frames={t: scan.float_depth[t]["frames"] for t in scan.float_depth},
                  note="NaN/Inf 位模式保持需与设备原生输出对照，脚本无法单独证明")
