"""MD-*：设备清单与通道完整性（第一篇 §3.1、§8）。"""
from __future__ import annotations

from ..episode import enabled_channels, iter_channels, rgb_channels
from ..joins import events_of, matches_topic
from ..model import Outcome, RunContext, check, failed, indeterminate, passed
from ..scan import scan_episode
from ..util import first_n

FALLBACK_FIELDS = ("approved_by", "approval_ref", "reason", "scope")


@check("MD-001", "启用的通道在 MCAP 中有消息，或有 unavailable 事件", spec_ref="第一篇 §8 设备能力 / 通道缺失")
def enabled_channels_present(ctx: RunContext) -> Outcome:
    scan = scan_episode(ctx)
    counts = scan.topic_message_counts()
    enabled = [str(ch.get("topic")) for _d, ch in enabled_channels(ctx)]
    if not enabled:
        return failed("devices.yaml 中没有任何启用的通道（格式假设 A3）")
    declared = {str(ch.get("topic")) for _d, ch in iter_channels(ctx)}
    undeclared = sorted(t for t in counts if t not in declared and not t.startswith("/recording/")
                        and t not in ("/tf", "/tf_static"))
    empty = sorted(t for t in enabled if counts.get(t, 0) == 0)
    evidence = {"enabled": len(enabled), "undeclared_topics": first_n(undeclared)}
    if not empty:
        return passed(f"{len(enabled)} 个启用通道均有消息", **evidence)
    if ctx.scenario == "S1":
        # 正常录制场景不允许任何启用通道缺失
        return failed("正常录制中存在无消息的启用通道", empty_topics=empty, **evidence)
    events = events_of(ctx, "unavailable")
    if events is None:
        return indeterminate("存在无消息的启用通道；认证目标未配置 event_types.unavailable，无法核对事件",
                             empty_topics=empty, **evidence)
    uncovered = [t for t in empty if not any(matches_topic(e, [t]) for e in events)]
    if uncovered:
        return failed("无消息的启用通道没有对应的 unavailable 事件", uncovered=uncovered, **evidence)
    return passed("无消息的启用通道均有 unavailable 事件", empty_topics=empty, **evidence)


@check("MD-002", "RGB 通道声明角色，CRF 符合角色策略", spec_ref="第一篇 §3.1 必须的 CRF / 空间退让档")
def rgb_role_and_crf(ctx: RunContext) -> Outcome:
    chans = rgb_channels(ctx)
    if not chans:
        return failed("devices.yaml 中没有启用的 H.264 RGB 通道")
    role_crf = ctx.policy.get("role_crf", {}) or {}
    approved_aux = ctx.policy.get("approved_aux", {}) or {}
    fallback_crf = ctx.policy.get("fallback_crf", 20)
    problems = []
    for topic, ch in chans.items():
        role, crf = ch.get("role"), ch.get("crf")
        if not role:
            problems.append({"topic": topic, "issue": "missing_role"})
            continue
        expected = role_crf.get(role, approved_aux.get(role))
        if expected is None and str(role).startswith("aux_"):
            if crf in (16, 18):
                continue
            if crf == fallback_crf:
                fb = ch.get("fallback") or {}  # 假设 A7
                missing = [k for k in FALLBACK_FIELDS if not fb.get(k)]
                if missing:
                    problems.append({"topic": topic, "issue": "fallback_without_approval", "missing": missing})
                continue
            problems.append({"topic": topic, "role": role, "issue": "crf_mismatch",
                             "expected": "16 or 18", "actual": crf})
            continue
        if expected is None:
            problems.append({"topic": topic, "role": role, "issue": "role_not_in_policy"})
            continue
        if crf == expected:
            continue
        if crf == fallback_crf:
            fb = ch.get("fallback") or {}  # 假设 A7
            missing = [k for k in FALLBACK_FIELDS if not fb.get(k)]
            if missing:
                problems.append({"topic": topic, "issue": "fallback_without_approval", "missing": missing})
            continue
        problems.append({"topic": topic, "role": role, "issue": "crf_mismatch", "expected": expected, "actual": crf})
    if problems:
        return failed("RGB 角色或 CRF 声明不合规", problems=problems)
    return passed(f"{len(chans)} 路 RGB 角色与 CRF 声明合规")
