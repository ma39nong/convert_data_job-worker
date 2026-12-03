"""SC-*：场景专属检查（MCAP 原生，无 SampleTiming / sample_index 依赖）。

判定门限一律从认证目标 scenario_params.<场景> 读取；未配置时相应部分只输出证据并判 indeterminate。
默认仅必测正常录制（S1）；S2（跨分片）、S3（异常中断恢复）、S4（断连续录）保留为可选场景，按需启用。
"""
from __future__ import annotations

from typing import Any

import numpy as np

from ..episode import (
    episode_json,
    manifest,
    mcap_paths,
    param,
    recovery_record,
    rgb_channels,
    run_events,
    utc_to_ns,
)
from ..joins import event_time, events_of, matches_topic
from ..model import Outcome, RunContext, check, failed, indeterminate, passed
from ..scan import AUX_KINDS, scan_episode
from ..util import first_n, load_json

NS = 1_000_000_000


def _verdict(name: str, problems: list | dict, undetermined: list | dict, ok_message: str, **evidence: Any) -> Outcome:
    if problems:
        return failed(f"{name}不合规", problems=problems, undetermined=undetermined, **evidence)
    if undetermined:
        return indeterminate(f"{name}：部分项目无法判定", reasons=undetermined, **evidence)
    return passed(ok_message, **evidence)


# --------------------------------------------------------------------------- S2（超长录可选）

@check("SC-S2-001", "分片边界：每片含 schema/channel，每路首帧为带 SPS/PPS 的 IDR，采集时间跨片递增",
       scenarios=("S2",), spec_ref="超长录分片扩展")
def shard_boundaries(ctx: RunContext) -> Outcome:
    paths = mcap_paths(ctx.episode_dir)
    min_shards = param(ctx, "min_shards")
    if min_shards is None:
        return indeterminate("认证目标未配置 scenario_params.S2.min_shards")
    if len(paths) < int(min_shards):
        return indeterminate(f"只有 {len(paths)} 个分片，场景未触发（需要 ≥{min_shards}）", shards=len(paths))
    scan = scan_episode(ctx)
    problems: list[dict] = []
    undetermined: list[str] = []

    for fs in scan.files:
        if not fs.channels:
            problems.append({"file": fs.name, "issue": "分片中没有 schema/channel 记录"})
        if fs.orphan_messages:
            problems.append({"file": fs.name, "issue": "消息引用了本分片未定义的 channel", "count": fs.orphan_messages})

    topics = sorted(set(scan.video) | set(rgb_channels(ctx)))
    if not topics:
        return indeterminate("没有可检查的 RGB 通道")
    for topic in topics:
        st = scan.video.get(topic)
        frames = st.frames if st else []
        first: dict[str, Any] = {}
        for f in frames:
            first.setdefault(f.file, f)
        for fs in scan.files:
            f = first.get(fs.name)
            if f is None:
                problems.append({"file": fs.name, "topic": topic, "issue": "该分片中无此通道消息"})
            elif not (f.is_idr and f.params_before_vcl):
                problems.append({"file": fs.name, "topic": topic, "frame": f.index,
                                 "is_idr": f.is_idr, "params_before_vcl": f.params_before_vcl})

    # 直接检查各业务 topic 的 publish_time 在分片边界处严格递增
    boundaries = 0
    business_topics = sorted({c.topic for c in scan.channels() if c.kind not in AUX_KINDS and c.topic != "/tf_static"})
    for topic in business_topics:
        prev_last: tuple[str, int] | None = None
        for fs in scan.files:
            shard_pubs: list[int] = []
            for cid, ch in fs.channels.items():
                if ch.topic == topic and (fs.name, cid) in scan.publish_times:
                    shard_pubs.extend(scan.publish_times[(fs.name, cid)])
            if not shard_pubs:
                continue
            if prev_last is not None:
                boundaries += 1
                if shard_pubs[0] <= prev_last[1]:
                    problems.append({
                        "topic": topic, "issue": "分片边界处采集时间（publish_time）不递增",
                        "prev_file": prev_last[0], "prev_last_ns": prev_last[1],
                        "next_file": fs.name, "next_first_ns": shard_pubs[0],
                    })
            prev_last = (fs.name, shard_pubs[-1])
    if boundaries == 0:
        undetermined.append("MCAP 中没有任何业务流跨越多个分片")

    return _verdict("分片边界", first_n(problems), undetermined,
                    f"{len(paths)} 个分片：每片首帧为 IDR+SPS/PPS，采集时间跨片递增", shards=len(paths))


# --------------------------------------------------------------------------- S3

@check("SC-S3-001", "中断后状态、可读性、事件与恢复记录", scenarios=("S3",), spec_ref="MCAP 容器与异常收尾")
def interruption(ctx: RunContext) -> Outcome:
    kills = run_events(ctx, "kill")
    if not kills:
        return indeterminate("runs 文件未记录 kill 时刻（events: type=kill）")
    kill_ns = utc_to_ns(kills[0]["at_utc"])
    tol = param(ctx, "event_time_tolerance_s")
    tol_ns = None if tol is None else int(float(tol) * NS)
    scan = scan_episode(ctx)
    problems: list[dict] = []
    undetermined: list[str] = []
    evidence: dict[str, Any] = {"kill_utc": kills[0]["at_utc"]}

    # 1. 不存在 status=complete 的残留清单副本
    for p in sorted(ctx.episode_dir.glob("manifest*.json")):
        if p.name == "manifest.json":
            continue
        try:
            if load_json(p).get("status") == "complete":
                problems.append({"file": p.name, "issue": "存在 status=complete 的残留清单副本"})
        except Exception:
            problems.append({"file": p.name, "issue": "存在无法解析的残留清单副本"})
    if manifest(ctx).get("status") == "complete":
        problems.append({"issue": "中断后 manifest.status=complete（虚假完成）"})

    # 2. 已写数据可读：每个分片读到最后一条完整记录，只允许尾部截断
    readable = {}
    for fs in scan.files:
        n = sum(fs.counts.values())
        readable[fs.name] = {"messages": n, "reached_end": fs.reached_end, "error": fs.error}
        if fs.error_kind not in (None, "truncated"):
            problems.append({"file": fs.name, "issue": "文件无法读取到尾部", "error": fs.error})
        if fs.chunk_crc_errors:
            problems.append({"file": fs.name, "issue": "已写 Chunk CRC 校验失败", "samples": fs.chunk_crc_errors[:3]})
        if n == 0:
            problems.append({"file": fs.name, "issue": "文件中没有可读消息"})
    evidence["shards"] = readable
    last = max((fs.last_log_time for fs in scan.files if fs.last_log_time is not None), default=None)
    if last is not None and tol_ns is not None and last > kill_ns + tol_ns:
        problems.append({"issue": "存在晚于 kill 时刻的消息（时间或登记有误）", "last_log_time": last})

    # 3. 中断事件，时间与登记的 kill 时刻吻合
    events = events_of(ctx, "interrupted")
    if events is None:
        undetermined.append("认证目标未配置 event_types.interrupted")
    elif not events:
        problems.append({"issue": "没有中断事件"})
    else:
        offset = min(abs(event_time(e) - kill_ns) for e in events)
        evidence["interrupt_event_offset_s"] = offset / NS
        if tol_ns is None:
            undetermined.append("认证目标未配置 scenario_params.S3.event_time_tolerance_s")
        elif offset > tol_ns:
            problems.append({"issue": "中断事件时间与 kill 时刻不符", "offset_s": offset / NS, "tolerance_s": tol})

    # 4. 恢复记录：工具版本（episode.json recovery）与恢复事件
    rec = recovery_record(ctx)
    if rec is None:
        undetermined.append("episode.json 中没有 recovery 记录，无法确认恢复工具版本")
    elif not rec.get("tool") or not rec.get("version"):
        problems.append({"issue": "恢复记录缺少工具名或版本", "recovery": rec})
    rec_events = events_of(ctx, "recovery")
    if rec_events is None:
        undetermined.append("认证目标未配置 event_types.recovery")
    elif not rec_events:
        problems.append({"issue": "没有恢复事件"})
    if not episode_json(ctx).get("end_reason"):
        problems.append({"issue": "episode.json 缺少 end_reason"})
    return _verdict("中断处理", problems, undetermined, "中断后状态、可读性、中断事件与恢复记录均合规", **evidence)


# --------------------------------------------------------------------------- S4

def _sensor_topics(scan, device_id: str, sensor_id: str) -> set[str]:
    return {c.topic for c in scan.channels()
            if c.kind not in AUX_KINDS and f"/devices/{device_id}/" in c.topic and f"/{sensor_id}/" in c.topic}


def _count_between(times: np.ndarray, lo: int, hi: int) -> int:
    return int(np.count_nonzero((times >= lo) & (times < hi)))


@check("SC-S4-001", "断连区间有成对 unavailable 事件，其他通道不受影响，重连后恢复且 RGB 首帧为带 SPS/PPS 的 IDR",
       scenarios=("S4",), spec_ref="MCAP 容器与异常收尾 / 时间同步与异常事件")
def disconnect(ctx: RunContext) -> Outcome:
    unplugs, replugs = run_events(ctx, "unplug"), run_events(ctx, "replug")
    if not unplugs or len(unplugs) != len(replugs):
        return indeterminate("runs 文件中 unplug/replug 事件缺失或不成对")
    tol, min_ratio, window = (param(ctx, k) for k in ("event_time_tolerance_s", "min_rate_ratio", "baseline_window_s"))
    tol_ns = int(float(tol) * NS) if tol is not None else 5 * NS
    scan = scan_episode(ctx)
    problems: list[dict] = []
    undetermined: list[str] = []
    evidence: dict[str, Any] = {"pairs": []}
    if tol is None or min_ratio is None or window is None:
        undetermined.append("认证目标未配置 scenario_params.S4 的 event_time_tolerance_s / min_rate_ratio / baseline_window_s")
    unavailable = events_of(ctx, "unavailable")
    if unavailable is None:
        undetermined.append("认证目标未配置 event_types.unavailable")
    if manifest(ctx).get("status") != "complete":
        problems.append({"issue": "断连导致 episode 未正常完成", "status": manifest(ctx).get("status")})

    business = {c.topic for c in scan.channels() if c.kind not in AUX_KINDS and c.topic != "/tf_static"}
    log_times = {t: np.asarray(scan.topic_log_times(t), dtype=np.int64) for t in business}

    for up, re_ in zip(unplugs, replugs):
        dev, sensor = str(up.get("device_id")), str(up.get("sensor_id"))
        t0, t1 = utc_to_ns(up["at_utc"]), utc_to_ns(re_["at_utc"])
        pair: dict[str, Any] = {"device_id": dev, "sensor_id": sensor, "duration_s": (t1 - t0) / NS}
        evidence["pairs"].append(pair)
        topics = _sensor_topics(scan, dev, sensor)
        if not topics:
            problems.append({"sensor": sensor, "issue": "MCAP 中找不到该传感器的 topic"})
            continue

        # a. unavailable 事件成对（同一 event_id 的 start/end），覆盖人工记录区间
        if unavailable is not None:
            evs = [e for e in unavailable if matches_topic(e, topics)
                   or (not e.get("topic") and str(e.get("device_id")) == dev)]
            starts = [e for e in evs if e.get("phase") == "start"]
            ends = [e for e in evs if e.get("phase") == "end"]
            if not starts or not ends:
                problems.append({"sensor": sensor, "issue": "缺少成对的 unavailable start/end 事件",
                                 "start": len(starts), "end": len(ends)})
            else:
                ids = {e.get("event_id") for e in starts} & {e.get("event_id") for e in ends}
                if not ids:
                    problems.append({"sensor": sensor, "issue": "unavailable start/end 的 event_id 不一致"})
                ds = min(abs(event_time(e) - t0) for e in starts) / NS
                de = min(abs(event_time(e) - t1) for e in ends) / NS
                pair.update(start_offset_s=ds, end_offset_s=de)
                if tol is not None and (ds > float(tol) or de > float(tol)):
                    problems.append({"sensor": sensor, "issue": "unavailable 区间与人工记录时刻不符",
                                     "start_offset_s": ds, "end_offset_s": de, "tolerance_s": tol})

        # b. 其他通道速率不受影响
        if window is not None:
            w = int(float(window) * NS)
            ratios = {}
            for t in sorted(business - topics):
                before = _count_between(log_times[t], t0 - w, t0) / (w / NS)
                during = _count_between(log_times[t], t0, t1) / max((t1 - t0) / NS, 1e-9)
                after = _count_between(log_times[t], t1, t1 + w)
                if before > 0:
                    ratios[t] = round(during / before, 3)
                if after == 0:
                    problems.append({"topic": t, "issue": "重连后其他通道没有数据（录制可能已终止）"})
            pair["rate_ratio_during"] = ratios
            if min_ratio is not None:
                low = {t: r for t, r in ratios.items() if r < float(min_ratio)}
                if low:
                    problems.append({"sensor": sensor, "issue": "断连期间其他通道速率下降", "ratios": low,
                                     "min_rate_ratio": min_ratio})

        # c. 断连通道在重连后恢复输出
        for t in sorted(topics):
            lt = log_times.get(t, np.empty(0, dtype=np.int64))
            if not np.any(lt >= t1 - tol_ns):
                problems.append({"topic": t, "issue": "重连后没有该通道的数据"})

        # d. RGB 重连后首帧为带 SPS/PPS 的 IDR（定位跨越断连区间的最大间隔后的首帧）
        for t in sorted(topics & set(scan.video)):
            frames = scan.video[t].frames
            if not frames:
                problems.append({"topic": t, "issue": "RGB 通道无帧数据"})
                continue
            # 找位于 [t0 - tol_ns, t1 + tol_ns] 区间内间隔最大的重连首帧
            best_idx = None
            best_gap = -1
            for i in range(1, len(frames)):
                prev_t, curr_t = frames[i - 1].log_time, frames[i].log_time
                if curr_t >= t1 - tol_ns and prev_t <= t1 + tol_ns and curr_t - prev_t > best_gap:
                    best_gap = curr_t - prev_t
                    best_idx = i
            if best_idx is None:
                # 兜底：取重连时刻后的首帧
                after_frames = [f.index for f in frames if f.log_time >= t1 - tol_ns]
                best_idx = after_frames[0] if after_frames else None
            if best_idx is None:
                problems.append({"topic": t, "issue": "找不到重连后的首帧"})
            else:
                f = frames[best_idx]
                if not (f.is_idr and f.params_before_vcl):
                    problems.append({"topic": t, "issue": "重连后首帧不是带 SPS/PPS 的 IDR",
                                     "frame": f.index, "is_idr": f.is_idr, "params_before_vcl": f.params_before_vcl})

    return _verdict("断连恢复", problems, undetermined,
                    "断连区间有成对 unavailable 事件，其他通道不受影响，重连后恢复且 RGB 首帧为带 SPS/PPS 的 IDR",
                    **evidence)
