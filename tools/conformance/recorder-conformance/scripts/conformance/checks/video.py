"""VD-*：RGB H.264 码流（foxglove_msgs/msg/CompressedVideo）。

所有检查共享一次 MCAP 遍历得到的逐帧摘要（scan.video）。
"""
from __future__ import annotations

from collections import Counter

import yaml

from .. import color
from ..episode import (
    REGULAR_KEYFRAME_REASONS,
    channel_stats,
    configs_dir,
    keyframes,
    normalize_rel_path,
    rgb_channels,
    stat_value,
)
from ..h264 import StreamSummary
from ..joins import event_time, events_of, matches_topic
from ..model import Outcome, RunContext, check, failed, indeterminate, passed
from ..scan import scan_episode
from ..util import first_n, load_yaml, recorded_value

_FORCED_IDR_WINDOW_NS = 2_000_000_000


def summaries(ctx: RunContext) -> dict[str, StreamSummary]:
    """devices.yaml 声明的启用 RGB 通道 ∪ MCAP 中实际出现的 RGB topic。"""
    scan = scan_episode(ctx)
    out = dict(scan.video)
    for topic in rgb_channels(ctx):
        out.setdefault(topic, StreamSummary(topic))
    return out


def _no_streams(s: dict[str, StreamSummary]) -> Outcome | None:
    if not s:
        return indeterminate("没有可检查的 RGB 通道（见 MD-002）")
    empty = [t for t, v in s.items() if not v.frames]
    if empty:
        return indeterminate("部分 RGB 通道没有消息（见 MD-001）", empty_topics=empty)
    return None


@check("VD-001", "format=h264 且 data 为 Annex-B", spec_ref="相机 RGB CompressedVideo")
def annexb(ctx: RunContext) -> Outcome:
    s = summaries(ctx)
    if (o := _no_streams(s)) is not None:
        return o
    problems = {}
    for topic, st in s.items():
        bad_fmt = sorted(st.formats - {"h264"})
        not_annexb = [f.index for f in st.frames if not f.annexb]
        if bad_fmt or not_annexb:
            problems[topic] = {"formats": bad_fmt, "non_annexb_frames": first_n(not_annexb), "count": len(not_annexb)}
    if problems:
        return failed("存在非 h264 format 或非 Annex-B 消息", problems=problems)
    return passed("全部 RGB 消息为 Annex-B H.264", frames={t: len(v.frames) for t, v in s.items()})


@check("VD-002", "每个 IDR 的首个 VCL 之前有 SPS 和 PPS，参数集 ID 一致", spec_ref="RGB 母版编码要求")
def idr_has_parameter_sets(ctx: RunContext) -> Outcome:
    s = summaries(ctx)
    if (o := _no_streams(s)) is not None:
        return o
    problems, changes = {}, {}
    for topic, st in s.items():
        bad = [f.index for f in st.frames if f.is_idr and not f.params_before_vcl]
        issues: Counter = Counter()
        samples: list[dict] = []
        for f in st.frames:
            for msg in f.param_issues:
                issues[msg] += 1
                if len(samples) < 10:
                    samples.append({"frame": f.index, "file": f.file, "issue": msg})
        entry: dict = {}
        if bad:
            entry["idr_without_sps_pps"] = first_n(bad)
            entry["count"] = len(bad)
        if issues:
            entry["parameter_set_issues"] = dict(issues)
            entry["samples"] = samples
        if st.sps_errors:
            entry["sps_parse_errors"] = st.sps_errors[:5]
        if entry:
            problems[topic] = entry
        if st.param_changes:
            changes[topic] = first_n(st.param_changes)
    if problems:
        return failed("IDR 参数集缺失或参数集 ID 不一致", problems=problems)
    return passed("全部 IDR 首个 VCL 前均有适用的 SPS/PPS，参数集引用一致",
                  idr_count={t: sum(1 for f in v.frames if f.is_idr) for t, v in s.items()},
                  parameter_set_changes_at_idr=changes)


@check("VD-003", "不存在 B slice", spec_ref="RGB 母版编码要求")
def no_b_slices(ctx: RunContext) -> Outcome:
    s = summaries(ctx)
    if (o := _no_streams(s)) is not None:
        return o
    problems, parse_errors = {}, {}
    for topic, st in s.items():
        b = [f.index for f in st.frames if "B" in f.slice_types]
        errs = [f.index for f in st.frames if f.parse_error]
        if b:
            problems[topic] = {"b_frames": first_n(b), "count": len(b)}
        if errs:
            parse_errors[topic] = first_n(errs)
    if problems:
        return failed("存在 B slice", problems=problems)
    if parse_errors:
        return indeterminate("部分帧 slice header 解析失败", parse_errors=parse_errors)
    return passed("无 B slice")


def _optional_keyframes_by_topic(ctx: RunContext) -> dict[str, list[dict]] | None:
    rows = keyframes(ctx)
    if rows is None:
        return None
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(str(r.get("topic") or ""), []).append(r)
    return out


def _reconnect_starts(ctx: RunContext, topic: str, frames: list) -> set[int]:
    """根据 unavailable end 事件定位重连后的恢复首帧索引。"""
    unavail = events_of(ctx, "unavailable") or []
    ends = [event_time(e) for e in unavail if e.get("phase") == "end" and matches_topic(e, [topic])]
    starts: set[int] = set()
    for t_end in ends:
        for f in frames:
            if f.log_time >= t_end - _FORCED_IDR_WINDOW_NS:
                starts.add(f.index)
                break
    return starts


@check("VD-004", "关键帧全部为 IDR、首帧 IDR、GOP 间隔合规（可选校验 keyframes.json）",
       spec_ref="RGB 母版编码要求")
def gop_structure(ctx: RunContext) -> Outcome:
    s = summaries(ctx)
    if (o := _no_streams(s)) is not None:
        return o
    gop = int(ctx.policy.get("gop_frames", 30))
    kf_by_topic = _optional_keyframes_by_topic(ctx)
    forced_events = events_of(ctx, "forced_keyframe")
    fails: dict = {}
    unexplained: dict = {}
    kf_issues: dict = {}

    for topic, st in s.items():
        frames = st.frames
        issues: dict = {}
        non_idr_intra = [f.index for f in frames if not f.is_idr and f.is_intra_only]
        if non_idr_intra:
            issues["non_idr_intra_frames"] = first_n(non_idr_intra)

        starts = {0} | _reconnect_starts(ctx, topic, frames)
        shard_first: dict[str, int] = {}
        for f in frames:
            shard_first.setdefault(f.file, f.index)
        starts |= set(shard_first.values())

        bad_start = sorted(i for i in starts if 0 <= i < len(frames) and not frames[i].is_idr)
        if bad_start:
            issues["stream_first_frame_not_idr"] = first_n(bad_start)

        idr = [f.index for f in frames if f.is_idr]
        bounds = sorted(set(idr) | starts) + [len(frames)]
        too_long, early = [], []
        for k in range(len(bounds) - 1):
            a, n = bounds[k], bounds[k + 1] - bounds[k]
            if n > gop:
                too_long.append((a, n))
            nxt = bounds[k + 1]
            if n < gop and nxt < len(frames) and nxt not in starts:
                early.append(nxt)
        if too_long:
            issues["gop_longer_than_policy"] = first_n(too_long)
        if issues:
            fails[topic] = issues

        forced_times = [
            event_time(e) for e in (forced_events or [])
            if not e.get("topic") or matches_topic(e, [topic])
        ]
        kf_rows = (kf_by_topic or {}).get(topic, [])
        kf_by_log = {int(r["log_time_ns"]): r for r in kf_rows if r.get("log_time_ns") is not None}
        kf_by_idx = {int(r["frame_index"]): r for r in kf_rows if r.get("frame_index") is not None}

        for i in early:
            f = frames[i]
            if any(abs(f.log_time - et) <= _FORCED_IDR_WINDOW_NS for et in forced_times):
                continue
            r = kf_by_idx.get(f.index) or kf_by_log.get(f.log_time)
            if r is not None and str(r.get("reason", "")) not in REGULAR_KEYFRAME_REASONS:
                continue
            unexplained.setdefault(topic, []).append(i)

        # 若可选的 keyframes.json 存在，则核对其与实际 IDR 一致性
        if kf_by_topic is not None:
            actual_logs = {f.log_time: f for f in frames if f.is_idr}
            listed_logs = {int(r["log_time_ns"]): r for r in kf_rows if r.get("log_time_ns") is not None}
            if listed_logs:
                miss = sorted(set(actual_logs) - set(listed_logs))
                extra = sorted(set(listed_logs) - set(actual_logs))
                wrong: list[dict] = []
                for lt in sorted(set(actual_logs) & set(listed_logs)):
                    f, r = actual_logs[lt], listed_logs[lt]
                    if r.get("mcap_path") is not None and normalize_rel_path(r["mcap_path"]) != f.file:
                        wrong.append({"log_time_ns": lt, "field": "mcap_path", "keyframes": r["mcap_path"], "actual": f.file})
                if miss or extra or wrong:
                    kf_issues[topic] = {"idr_not_listed": miss[:20], "listed_not_idr": extra[:20], "field_mismatch": wrong[:10]}

    if fails or kf_issues:
        return failed("GOP 结构或可选关键帧索引不合规", gop=fails, keyframes_json=kf_issues)
    if unexplained:
        return indeterminate("存在提前 IDR，未在 forced_keyframe 事件或 keyframes.json 中找到说明",
                             early_idr={t: first_n(v) for t, v in unexplained.items()},
                             forced_keyframe_configured=forced_events is not None)
    return passed(f"GOP ≤ {gop} 帧、全部关键帧为 IDR、首帧与重连/分片边界合规",
                  keyframes_json_present=kf_by_topic is not None)


def _expected_x264(ctx: RunContext, topic: str) -> dict[str, str]:
    ch = rgb_channels(ctx).get(topic, {})
    exp = {
        "keyint": str(ctx.policy.get("gop_frames", 30)),
        "scenecut": "0",
        "bframes": "0",
        "open_gop": "0",
        "rc": "crf",
    }
    psy = ctx.policy.get("expected_psy_rd")
    if psy:
        exp["psy_rd"] = str(psy)
    if ch.get("crf") is not None:
        exp["crf"] = f"{float(ch['crf']):.1f}"
    return exp


def _ffmpeg_version(value: object) -> str | None:
    text = recorded_value(value)
    if text and text.lower().startswith("ffmpeg version "):
        text = text.split()[2]
    return recorded_value(text)


@check("VD-005", "x264 码流客观属性合规（8-bit yuv420p、原生宽高、CRF/GOP/闭合/无B帧、保留 SEI）",
       spec_ref="RGB 母版编码要求与校验口径")
def x264_parameters(ctx: RunContext) -> Outcome:
    s = summaries(ctx)
    if (o := _no_streams(s)) is not None:
        return o
    target_encoder = (ctx.target.get("target") or {}).get("encoder") or {}
    # 按瘦身规范：默认不强制绑定 FFmpeg 发行版构建后缀、x264_core 或内部 preset_fingerprint；
    # 仅在认证目标显式填写有效值（非空且非 TODO）时作为可选一致性检查。
    want_core = recorded_value(target_encoder.get("x264_core"))
    expected_version = _ffmpeg_version(target_encoder.get("ffmpeg_version"))
    actual_version = None
    cdir = configs_dir(ctx)
    encoder_path = (cdir / "encoder.yaml") if cdir is not None else (ctx.episode_dir / "configs" / "encoder.yaml")
    if encoder_path.is_file():
        try:
            cfg = load_yaml(encoder_path)
            if isinstance(cfg, dict):
                actual_version = _ffmpeg_version(cfg.get("ffmpeg_version"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            return indeterminate("configs/encoder.yaml 无法读取", reason="missing_evidence", detail=str(exc))

    fingerprint = {k: str(v) for k, v in (ctx.policy.get("preset_fingerprint") or {}).items()}
    mismatches, no_sei = {}, []
    sizes, declared_sizes, unknown_sizes = {}, {}, []
    channels = rgb_channels(ctx)

    for topic, st in s.items():
        diff: dict = {}
        sizes[topic] = sorted({(sps["width"], sps["height"]) for _, sps in st.sps_variants})
        channel = channels.get(topic, {})
        if "width" in channel or "height" in channel:
            width, height = channel.get("width"), channel.get("height")
            if type(width) is not int or type(height) is not int or min(width, height) <= 0:
                unknown_sizes.append(topic)
            else:
                declared_sizes[topic] = (width, height)
                if any(size != (width, height) for size in sizes[topic]):
                    diff["native_size_wh"] = {"declared": (width, height), "encoded": sizes[topic]}
        if not sizes[topic]:
            unknown_sizes.append(topic)
        for idx, sps in st.sps_variants:
            if sps["chroma_format_idc"] != 1 or sps["bit_depth_luma"] != 8 or sps["bit_depth_chroma"] != 8:
                diff[f"sps@{idx}"] = {
                    "expected": "yuv420p 8-bit",
                    "chroma_format_idc": sps["chroma_format_idc"],
                    "bit_depth": [sps["bit_depth_luma"], sps["bit_depth_chroma"]],
                }
        if not st.x264_variants:
            no_sei.append(topic)
        expected = dict(_expected_x264(ctx, topic))
        expected.update(fingerprint)
        for idx, core, opts in st.x264_variants:
            for k, v in expected.items():
                if k == "open_gop" and k not in opts and opts.get("bframes") == "0":
                    continue
                if opts.get(k) != v:
                    diff[f"{k}@{idx}"] = {"expected": v, "actual": opts.get(k)}
            if want_core and core != want_core:
                diff[f"x264_core@{idx}"] = {"expected": want_core, "actual": core}
        if diff:
            mismatches[topic] = diff

    if expected_version and actual_version and expected_version != actual_version:
        mismatches["ffmpeg_version"] = {
            "expected": expected_version,
            "actual": actual_version,
            "source": "configs/encoder.yaml",
        }

    if mismatches:
        return failed("归档编码器、码流客观参数或原生宽高不匹配", mismatches=mismatches)
    if unknown_sizes:
        return indeterminate("缺少可解析的 SPS 或通道宽高声明不完整", reason="missing_evidence",
                             topics=sorted(set(unknown_sizes)), encoded_sizes_wh=sizes)
    if no_sei:
        return failed("部分通道码流缺失 x264 SEI（规范禁止剥离 x264 SEI）", topics=no_sei)
    return passed(
        "码流客观参数合规（8-bit yuv420p、原生宽高、CRF/GOP/闭合/无 B 帧、保留 x264 SEI）",
        ffmpeg_version=actual_version,
        encoded_sizes_wh=sizes,
        declared_native_sizes_wh=declared_sizes,
        encoder_instances={t: len(v.x264_variants) for t, v in s.items()},
    )


@check("VD-006", "SPS/VUI 色彩标签存在（禁止 unspecified）且与 devices.yaml 声明一致", spec_ref="色彩与校验口径")
def vui_color(ctx: RunContext) -> Outcome:
    s = summaries(ctx)
    if (o := _no_streams(s)) is not None:
        return o
    chans = rgb_channels(ctx)
    alias = color.aliases(ctx.policy)
    problems = {}
    for topic, st in s.items():
        declared = (chans.get(topic) or {}).get("color") or {}
        if not declared:
            problems[topic] = {"issue": "devices.yaml 未声明 color"}
            continue
        if not st.sps_variants:
            problems[topic] = {"issue": "码流中没有可解析的 SPS", "sps_errors": st.sps_errors[:3]}
            continue
        for idx, sps in st.sps_variants:
            diff = color.compare(declared, color.vui_codes(sps), alias, "vui")
            if diff:
                problems.setdefault(topic, {})[f"sps@{idx}"] = diff
    if problems:
        return failed("VUI 色彩标签缺失、为 unspecified 或与声明不一致", problems=problems)
    return passed("VUI 色彩四项非 unspecified 且与 devices.yaml 声明一致")


@check("VD-007", "消息数、可解码帧数与 channel_stats 一致", spec_ref="channel_stats.json")
def frame_counts(ctx: RunContext) -> Outcome:
    s = summaries(ctx)
    if (o := _no_streams(s)) is not None:
        return o
    scan = scan_episode(ctx)
    stats = channel_stats(ctx)
    if stats is None:
        return failed("channel_stats.json 缺失或无法按格式假设 A9 读取")

    by_topic: dict[str, list[dict]] = {}
    for r in stats:
        by_topic.setdefault(str(r.get("topic") or ""), []).append(r)

    problems: dict = {}
    undetermined: dict = {}
    unknown_counts = []

    for topic, st in s.items():
        entry: dict = {}
        rows = by_topic.get(topic)
        if not rows:
            entry["missing_in_channel_stats"] = True
        else:
            total_stat = 0
            any_unknown_count = False
            for idx, row in enumerate(rows):
                tag = f"row[{idx}]" if len(rows) > 1 else "stats"
                count, why = stat_value(row, "message_count")
                if why:
                    entry.setdefault("message_count_issue", {})[tag] = why
                elif count is None:
                    any_unknown_count = True
                    unknown_counts.append({
                        "topic": topic, "field": "message_count",
                        "reason": row["null_reasons"].get("message_count"),
                    })
                elif type(count) is not int or count < 0:
                    entry.setdefault("message_count_issue", {})[tag] = "message_count 须为非负整数"
                else:
                    total_stat += count

                for fld in ("dropped_frames", "encode_errors", "decode_errors"):
                    v, why = stat_value(row, fld)
                    if why:
                        entry.setdefault("field_issues", {})[f"{tag}.{fld}"] = why
                    elif v is not None and (type(v) is not int or v < 0):
                        entry.setdefault("field_issues", {})[f"{tag}.{fld}"] = "计数须为非负整数"
                    elif v is None and fld in ("dropped_frames", "encode_errors"):
                        unknown_counts.append({
                            "topic": topic, "field": fld,
                            "reason": row["null_reasons"].get(fld),
                        })
            if not any_unknown_count and "message_count_issue" not in entry and total_stat != len(st.frames):
                entry["message_count_mismatch"] = {"channel_stats": total_stat, "mcap": len(st.frames)}

        probe = scan.ffprobe.get(topic)
        if probe is None:
            undetermined[topic] = "未找到 ffprobe，无法统计可解码帧数"
        else:
            if probe["decoded_frames"] is None:
                undetermined[topic] = f"ffprobe 未返回解码帧数：{probe['error_samples'][:2]}"
            elif probe["decoded_frames"] != len(st.frames):
                entry["decoded_vs_messages"] = {"decoded": probe["decoded_frames"], "messages": len(st.frames)}
            if probe["error_lines"]:
                entry["decode_errors"] = probe["error_samples"]
        if entry:
            problems[topic] = entry

    if problems:
        return failed("消息数、可解码帧数或统计字段与 channel_stats 不一致", problems=problems)
    decoded = {t: scan.ffprobe[t]["decoded_frames"] for t in s if t in scan.ffprobe}
    if undetermined or unknown_counts:
        return indeterminate("部分计数无法核对", reason="missing_evidence", reasons=undetermined,
                             unknown_counts=unknown_counts, decoded=decoded)
    return passed("各路消息数与 channel_stats 一致，全部帧可完整解码且无解码错误", decoded=decoded)
