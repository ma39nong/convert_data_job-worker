"""TM-*：基于 MCAP 原生时间与消息头的时间一致性校验（无 SampleTiming / sample_index）。

注意：这里只能验证自洽（时间有效、单调、首字段 stamp 与 publish_time 一致、时钟映射有效），不能证明绝对时间准确。
"""
from __future__ import annotations

from collections import Counter

import numpy as np

from ..episode import configs_dir, episode_json
from ..joins import event_time, events_of
from ..model import Outcome, RunContext, check, failed, indeterminate, passed
from ..scan import AUX_KINDS, scan_episode
from ..util import first_n, load_yaml
COMPOSITE_TYPES = {"tf2_msgs/TFMessage"}  # 复合消息保留各子变换原时间，不与单 header 时间比较


@check("TM-001", "各业务通道采集时间（stamp / publish_time）一致且严格单调递增",
       spec_ref="时间同步与异常事件")
def capture_time_consistency(ctx: RunContext) -> Outcome:
    scan = scan_episode(ctx)
    if not scan.files:
        return indeterminate("没有 MCAP 文件（见 ST-001）")

    clock_events = events_of(ctx, "clock")
    clock_times = sorted(event_time(e) for e in (clock_events or []))

    def has_clock_event(t_prev: int, t_curr: int) -> bool:
        lo, hi = min(t_prev, t_curr) - 5_000_000_000, max(t_prev, t_curr) + 5_000_000_000
        return any(lo <= et <= hi for et in clock_times)

    by_topic_pub: dict[str, list[int]] = {}
    invalid_pub: Counter = Counter()
    stamp_mismatch: Counter = Counter()
    stamp_samples: list[dict] = []
    checked_stamps = 0

    for fs in scan.files:
        for cid, ch in fs.channels.items():
            if ch.kind in AUX_KINDS:
                continue
            key = (fs.name, cid)
            pubs = scan.publish_times.get(key)
            if pubs is None or len(pubs) == 0:
                continue
            pub_arr = np.frombuffer(pubs, dtype=np.int64)
            bad_pub = int(np.count_nonzero(pub_arr <= 0))
            if bad_pub:
                invalid_pub[ch.topic] += bad_pub
            by_topic_pub.setdefault(ch.topic, []).extend(pub_arr.tolist())

            if ch.header_first and ch.schema_name not in COMPOSITE_TYPES:
                stamps = scan.stamps.get(key)
                if stamps is not None and len(stamps) == len(pub_arr):
                    st_arr = np.frombuffer(stamps, dtype=np.int64)
                    checked_stamps += len(st_arr)
                    diff_idx = np.flatnonzero(st_arr != pub_arr)
                    if len(diff_idx):
                        stamp_mismatch[ch.topic] += int(len(diff_idx))
                        for idx in diff_idx[:5]:
                            if len(stamp_samples) < 15:
                                stamp_samples.append({
                                    "topic": ch.topic,
                                    "file": fs.name,
                                    "ordinal": int(idx),
                                    "stamp_ns": int(st_arr[idx]),
                                    "publish_time_ns": int(pub_arr[idx]),
                                })

    non_mono: dict[str, int] = {}
    unexplained: dict[str, int] = {}
    for topic, times in by_topic_pub.items():
        if topic == "/tf_static" or len(times) < 2:
            continue
        arr = np.asarray(times, dtype=np.int64)
        drops = np.flatnonzero(np.diff(arr) <= 0)
        if not len(drops):
            continue
        non_mono[topic] = int(len(drops))
        bad = 0
        for idx in drops:
            if clock_events is None or not has_clock_event(int(arr[idx]), int(arr[idx + 1])):
                bad += 1
        if bad:
            unexplained[topic] = bad

    if invalid_pub or stamp_mismatch or unexplained:
        return failed(
            "业务通道采集时间（header.stamp/timestamp 与 publish_time）不自洽或存在未记录回退",
            invalid_publish_time=dict(invalid_pub),
            stamp_vs_publish_mismatch=dict(stamp_mismatch),
            stamp_samples=stamp_samples,
            unexplained_non_monotonic=dict(list(unexplained.items())[:10]),
            clock_events_configured=clock_events is not None,
        )
    note = "仅验证采集时间单调与首字段时间戳/publish_time 一致，不证明绝对时间准确"
    if non_mono:
        return passed("采集时间回退处均有时钟事件；首字段时间戳与 publish_time 一致",
                      non_monotonic=non_mono, checked_stamps=checked_stamps, note=note)
    return passed(f"各业务通道采集时间严格递增；{checked_stamps} 条消息的首字段时间戳与 publish_time 一致",
                  checked_stamps=checked_stamps, note=note)


@check("TM-002", "MCAP 接收时间（log_time）合法且与 episode 时间窗口自洽",
       spec_ref="时间同步与异常事件")
def receive_time_validity(ctx: RunContext) -> Outcome:
    scan = scan_episode(ctx)
    if not scan.files:
        return indeterminate("没有 MCAP 文件（见 ST-001）")
    problems: list[dict] = []
    for fs in scan.files:
        for cid, ch in fs.channels.items():
            if ch.kind in AUX_KINDS:
                continue
            logs = scan.log_times.get((fs.name, cid))
            if logs is None or len(logs) == 0:
                continue
            arr = np.frombuffer(logs, dtype=np.int64)
            bad_zero = int(np.count_nonzero(arr <= 0))
            if bad_zero:
                problems.append({"file": fs.name, "topic": ch.topic, "issue": "存在非正 log_time", "count": bad_zero})
            regressed = int(np.count_nonzero(np.diff(arr) < 0))
            if regressed:
                problems.append({"file": fs.name, "topic": ch.topic, "issue": "文件内 log_time 倒退", "count": regressed})

    ep = episode_json(ctx)
    start_ns, end_ns = ep.get("start_time_ns"), ep.get("end_time_ns")
    if isinstance(start_ns, int) and isinstance(end_ns, int) and end_ns < start_ns:
        problems.append({"issue": "episode.json end_time_ns 早于 start_time_ns",
                         "start_time_ns": start_ns, "end_time_ns": end_ns})

    if problems:
        return failed("MCAP 接收时间或 episode 时间窗口不合法", problems=first_n(problems))
    return passed("各分片与通道 log_time 合法且时间窗口自洽")


VALID_EVENT_PHASES = {"start", "end", "instant"}
VALID_EVENT_SEVERITIES = {"info", "warning", "error", "fatal"}


@check("TM-003", "时钟映射配置、/recording/clock_mapping 与事件 JSON 有效一致",
       spec_ref="时间同步与事件格式")
def clock_mapping_validity(ctx: RunContext) -> Outcome:
    scan = scan_episode(ctx)
    cdir = configs_dir(ctx)
    problems: list[dict] = []
    if cdir is None or not (cdir / "clock_mapping.yaml").is_file():
        problems.append({"issue": "缺少 configs/clock_mapping.yaml（舍入/闰秒及对时策略）"})
    else:
        try:
            cfg = load_yaml(cdir / "clock_mapping.yaml")
            if not isinstance(cfg, (dict, list)) or not cfg:
                problems.append({"issue": "configs/clock_mapping.yaml 内容为空或非映射/列表"})
        except Exception as exc:
            problems.append({"issue": f"configs/clock_mapping.yaml 无法解析：{exc}"})

    for err in scan.clock_mapping_errors:
        problems.append({"source": "/recording/clock_mapping", **err})
    for err in scan.event_errors:
        problems.append({"source": "events", **err})

    by_clock: dict[str, list[dict]] = {}
    for idx, m in enumerate(scan.clock_mappings):
        cid = str(m.get("source_clock_id") or "").strip()
        method = str(m.get("method") or "").strip()
        sync_state = str(m.get("sync_state") or "").strip()
        scale = m.get("scale_ns_per_tick")
        vfrom = m.get("valid_from_ns")
        if not cid or not method or not sync_state:
            problems.append({"index": idx, "issue": "/recording/clock_mapping JSON 缺少 source_clock_id / method / sync_state"})
            continue
        if not isinstance(scale, (int, float)) or float(scale) <= 0:
            problems.append({"index": idx, "source_clock_id": cid, "issue": "scale_ns_per_tick 须为正数", "actual": scale})
        if not isinstance(vfrom, int) or vfrom < 0:
            problems.append({"index": idx, "source_clock_id": cid, "issue": "valid_from_ns 须为非负整数", "actual": vfrom})
            continue
        by_clock.setdefault(cid, []).append(m)

    for cid, items in by_clock.items():
        vfroms = [int(m["valid_from_ns"]) for m in items]
        if any(b < a for a, b in zip(vfroms, vfroms[1:])):
            problems.append({"source_clock_id": cid, "issue": "同一时钟的 clock_mapping valid_from_ns 倒退"})

    for idx, ev in enumerate(scan.events):
        etype = str(ev.get("event_type") or "").strip()
        phase = ev.get("phase")
        sev = ev.get("severity")
        if not etype:
            problems.append({"event_index": idx, "issue": "事件缺少 event_type", "file": ev.get("file")})
        if phase not in (None, "") and str(phase) not in VALID_EVENT_PHASES:
            problems.append({"event_index": idx, "issue": "事件 phase 取值非法", "actual": phase})
        if sev not in (None, "") and str(sev) not in VALID_EVENT_SEVERITIES:
            problems.append({"event_index": idx, "issue": "事件 severity 取值非法", "actual": sev})

    if problems:
        return failed("时钟映射配置或事件 JSON 不合规", problems=first_n(problems))
    return passed(
        f"clock_mapping.yaml 有效，{len(scan.clock_mappings)} 条时钟映射 JSON 与 {len(scan.events)} 条事件均合法",
        clocks=sorted(by_clock),
        clock_mapping_messages=len(scan.clock_mappings),
        events_count=len(scan.events),
    )
