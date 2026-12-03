"""跨数据源关联辅助：MCAP 物理统计与事件（events.jsonl / /recording/events JSON）匹配。"""
from __future__ import annotations

from typing import Any, Iterable

from .episode import event_types
from .model import RunContext
from .scan import EpisodeScan, scan_episode


def file_counts(scan: EpisodeScan) -> dict[tuple[str, int], int]:
    return {(fs.name, cid): n for fs in scan.files for cid, n in fs.counts.items()}


def events_of(ctx: RunContext, category: str) -> list[dict[str, Any]] | None:
    """属于某类别的事件；类别未在认证目标 event_types 中配置时返回 None。"""
    types = event_types(ctx, category)
    if types is None:
        return None
    return [e for e in scan_episode(ctx).events if str(e.get("event_type")) in types]


def event_time(e: dict[str, Any]) -> int:
    """事件发生时间：stamp_ns，缺失时回退 log_time。"""
    stamp = e.get("stamp_ns")
    return int(stamp) if stamp else int(e.get("log_time") or 0)


def matches_topic(e: dict[str, Any], topics: Iterable[str]) -> bool:
    return str(e.get("topic") or "") in set(topics)
