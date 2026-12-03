"""episode 元数据与三级共享资产读取。

支持两种布局：
1. 三级共享归档（默认）：机型级 assets/models/<model>/、批次级 <session>/_shared/（或 episode.json assets 引用）、轻量 <episode_id>/；
2. 独立自包含交付：devices.yaml / configs/ / calibration/ / models/ 位于 episode 目录内。
"""
from __future__ import annotations

import datetime as _dt
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from .model import RunContext
from .util import load_json, load_yaml

RGB_TYPE = "foxglove_msgs/msg/CompressedVideo"
COMPRESSED_IMAGE_TYPE = "sensor_msgs/msg/CompressedImage"
RGB_SUFFIX = "/color/image_h264"
RVL_SUFFIX = "/depth/image_raw/compressedDepth"
FLOAT_DEPTH_SUFFIX = "/depth/image_raw"
IMAGE_TYPE = "sensor_msgs/msg/Image"

TOPIC_CLOCK_MAPPING = "/recording/clock_mapping"
TOPIC_EVENTS = "/recording/events"


# ---------- A1 manifest.json ----------

def manifest(ctx: RunContext) -> dict[str, Any]:
    if "manifest" not in ctx.cache:
        ctx.cache["manifest"] = load_json(ctx.episode_dir / "manifest.json")
    return ctx.cache["manifest"]


# ---------- A2 episode.json ----------

def episode_json(ctx: RunContext) -> dict[str, Any]:
    if "episode_json" not in ctx.cache:
        path = ctx.episode_dir / "episode.json"
        ctx.cache["episode_json"] = load_json(path) if path.is_file() else {}
    return ctx.cache["episode_json"]


def recovery_record(ctx: RunContext) -> dict[str, Any] | None:
    """A11：恢复记录位于 episode.json 的 "recovery": {"tool", "version", ...}。"""
    rec = episode_json(ctx).get("recovery")
    return rec if isinstance(rec, dict) else None


# ---------- 三级共享资产解析 ----------

def _ref_path_value(ref: Any) -> str | None:
    if isinstance(ref, str) and ref.strip():
        return ref.strip()
    if isinstance(ref, dict):
        for k in ("path", "rel_path", "uri"):
            v = ref.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _ref_sha256_value(ref: Any) -> str | None:
    if isinstance(ref, dict):
        v = ref.get("sha256")
        if isinstance(v, str) and v.strip():
            return v.strip().lower()
    return None


def asset_refs(ctx: RunContext) -> dict[str, Any]:
    assets = episode_json(ctx).get("assets")
    return assets if isinstance(assets, dict) else {}


def shared_dir(ctx: RunContext) -> Path | None:
    """批次/session 级 _shared/ 目录（支持 runs.yaml shared_dir 覆盖或 ../_shared）。"""
    override = ctx.run.get("shared_dir") or ctx.reference("shared_dir")
    if isinstance(override, str) and override.strip():
        p = Path(override).expanduser()
        if not p.is_absolute():
            p = (ctx.episode_dir / p).resolve()
        return p if p.is_dir() else None
    sibling = ctx.episode_dir.parent / "_shared"
    return sibling if sibling.is_dir() else None


def allowed_asset_roots(ctx: RunContext) -> list[Path]:
    """允许解析资产引用的安全根目录：episode 目录、_shared 目录、以及显式声明的模型/资产根。"""
    roots: list[Path] = [ctx.episode_dir.resolve()]
    sdir = shared_dir(ctx)
    if sdir is not None:
        roots.append(sdir.resolve())
    for key in ("assets_root", "models_root"):
        override = ctx.run.get(key) or ctx.reference(key)
        if isinstance(override, str) and override.strip():
            p = Path(override).expanduser().resolve()
            if p.is_dir():
                roots.append(p)
    mref = _ref_path_value(asset_refs(ctx).get("model_ref"))
    if mref and not Path(mref).is_absolute():
        cand = (ctx.episode_dir / mref).resolve()
        if cand.is_dir():
            roots.append(cand)
        elif cand.is_file():
            roots.append(cand.parent)
    return list(dict.fromkeys(roots))


def resolve_asset(
    ctx: RunContext,
    ref_key: str,
    local_rel: str,
    shared_rel: str | None = None,
    *,
    expect_dir: bool = False,
) -> Path | None:
    """按优先级解析资产：1) episode 内部自包含路径；2) episode.json assets.<ref_key>；3) ../_shared/<shared_rel>。"""
    check = (lambda p: p.is_dir()) if expect_dir else (lambda p: p.is_file())
    local = ctx.episode_dir / local_rel
    if check(local):
        return local
    ref_val = _ref_path_value(asset_refs(ctx).get(ref_key))
    if ref_val and not Path(ref_val).is_absolute():
        for base in (ctx.episode_dir, shared_dir(ctx)):
            if base is None:
                continue
            cand = (base / ref_val).resolve()
            if check(cand):
                return cand
    sdir = shared_dir(ctx)
    if sdir is not None:
        cand = sdir / (shared_rel or local_rel)
        if check(cand):
            return cand
    return None


def devices_path(ctx: RunContext) -> Path | None:
    return resolve_asset(ctx, "devices_ref", "devices.yaml", "devices.yaml", expect_dir=False)


def configs_dir(ctx: RunContext) -> Path | None:
    return resolve_asset(ctx, "config_ref", "configs", "configs", expect_dir=True)


def calibration_dir(ctx: RunContext) -> Path | None:
    return resolve_asset(ctx, "calibration_ref", "calibration", "calibration", expect_dir=True)


def models_dir(ctx: RunContext) -> Path | None:
    p = resolve_asset(ctx, "model_ref", "models", "models", expect_dir=True)
    if p is not None:
        return p
    # 若 model_ref 指向单个 URDF/模型文件，则取其所在目录
    ref_val = _ref_path_value(asset_refs(ctx).get("model_ref"))
    if ref_val and not Path(ref_val).is_absolute():
        cand = (ctx.episode_dir / ref_val).resolve()
        if cand.is_file():
            return cand.parent
    return None


def is_self_contained(ctx: RunContext) -> bool:
    return (ctx.episode_dir / "devices.yaml").is_file() and (ctx.episode_dir / "configs").is_dir()


# ---------- A3 devices.yaml ----------

def devices(ctx: RunContext) -> dict[str, Any]:
    if "devices" not in ctx.cache:
        path = devices_path(ctx)
        ctx.cache["devices"] = (load_yaml(path) or {}) if path is not None else {}
    return ctx.cache["devices"]


def iter_channels(ctx: RunContext) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """devices: [{device_id, channels: [...]}]"""
    for dev in devices(ctx).get("devices", []) or []:
        for ch in dev.get("channels", []) or []:
            yield dev, ch


def enabled_channels(ctx: RunContext) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [(d, c) for d, c in iter_channels(ctx) if c.get("recording") == "enabled"]


def channel_by_topic(ctx: RunContext) -> dict[str, dict[str, Any]]:
    return {str(c.get("topic")): c for _d, c in iter_channels(ctx)}


def rgb_channels(ctx: RunContext) -> dict[str, dict[str, Any]]:
    """topic -> 通道配置，仅启用的 H.264 RGB 通道（foxglove_msgs/msg/CompressedVideo）。"""
    out: dict[str, dict[str, Any]] = {}
    for _dev, ch in enabled_channels(ctx):
        topic = str(ch.get("topic", ""))
        if ch.get("type") == RGB_TYPE and topic.endswith(RGB_SUFFIX):
            out[topic] = ch
    return out


def expected_status(scenario: str) -> str:
    return "interrupted" if scenario == "S3" else "complete"


# ---------- A6 MCAP 文件与分片顺序 ----------

def rosbag_metadata(episode_dir: Path) -> dict[str, Any]:
    path = episode_dir / "metadata.yaml"
    if not path.is_file():
        return {}
    meta = load_yaml(path) or {}
    return meta.get("rosbag2_bagfile_information", meta) or {}


def _is_data_mcap(path: Path) -> bool:
    return path.name == "data.mcap" or (path.name.startswith("data_") and path.suffix == ".mcap")


def mcap_paths(episode_dir: Path) -> list[Path]:
    """默认单文件 data.mcap；超长录分片为 data_*.mcap。

    顺序取 metadata.yaml 的 relative_file_paths；缺失时退回文件名排序。
    只返回实际存在的 data.mcap / data_*.mcap；metadata 与实际文件不一致由 MC-003 报告。
    """
    root = episode_dir.resolve()
    actual = {
        p.relative_to(episode_dir).as_posix(): p
        for p in episode_dir.rglob("*.mcap")
        if p.is_file() and _is_data_mcap(p) and p.resolve().is_relative_to(root)
    }
    listed = rosbag_metadata(episode_dir).get("relative_file_paths")
    names = [normalize_rel_path(p) for p in listed] if isinstance(listed, list) else []
    ordered = dict.fromkeys(name for name in names if name in actual)
    return [actual[name] for name in ordered] + [actual[name] for name in sorted(actual.keys() - ordered.keys())]


def normalize_rel_path(value: Any) -> str:
    """保留 episode 相对路径中的目录，以同一物理分片键关联清单与消息。"""
    return PurePosixPath(str(value)).as_posix()


# ---------- A9 channel_stats.json ----------

_STAT_ALIASES = {
    "message_count": ("message_count", "count"),
    "dropped_frames": ("dropped_frames", "dropped"),
    "encode_errors": ("encode_errors",),
    "decode_errors": ("decode_errors",),
    "actual_rate_hz": ("actual_rate_hz",),
}


def channel_stats(ctx: RunContext) -> list[dict[str, Any]] | None:
    """A9：{"streams": [{topic, message_count, dropped_frames, encode_errors, decode_errors,
    actual_rate_hz, null_reasons: {字段: 原因}}]}；也接受顶层列表或 "channels" 键。"""
    if "channel_stats" in ctx.cache:
        return ctx.cache["channel_stats"]
    path = ctx.episode_dir / "channel_stats.json"
    result: list[dict[str, Any]] | None = None
    if path.is_file():
        doc = load_json(path)
        if isinstance(doc, list):
            rows = doc
        elif isinstance(doc, dict):
            rows = doc.get("streams") if isinstance(doc.get("streams"), list) else doc.get("channels")
        else:
            rows = None
        if isinstance(rows, list):
            result = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                norm: dict[str, Any] = {
                    "topic": row.get("topic"),
                    "null_reasons": row.get("null_reasons") or {},
                    "_present": set(),
                }
                for key, names in _STAT_ALIASES.items():
                    for n in names:
                        if n in row:
                            norm[key] = row[n]
                            norm["_present"].add(key)
                            break
                    else:
                        norm[key] = None
                result.append(norm)
    ctx.cache["channel_stats"] = result
    return result


def stat_value(row: dict[str, Any], key: str) -> tuple[Any, str | None]:
    """返回 (值, 问题)。值为 null 时须有原因（规范：未知数量用 null + 原因）。"""
    if key not in row["_present"]:
        return None, "字段缺失"
    value = row.get(key)
    if value is None and not row["null_reasons"].get(key):
        return None, "为 null 且未给出原因"
    return value, None


# ---------- A8 keyframes.json（可选） ----------

def keyframes(ctx: RunContext) -> list[dict[str, Any]] | None:
    """可选 keyframes.json：{"keyframes": [{topic, frame_index, acquisition_time_ns, log_time_ns, mcap_path, reason}]}。"""
    path = ctx.episode_dir / "keyframes.json"
    if not path.is_file():
        return None
    doc = load_json(path)
    rows = doc if isinstance(doc, list) else (doc.get("keyframes") if isinstance(doc, dict) else None)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else None


REGULAR_KEYFRAME_REASONS = {"gop", "regular", ""}


# ---------- A10 事件类型词表 ----------

def event_types(ctx: RunContext, category: str) -> set[str] | None:
    """认证目标 event_types.<category> 列出的事件 event_type 取值（来自 events.jsonl 或 /recording/events JSON）；未配置返回 None。"""
    table = ctx.target.get("event_types") or {}
    values = [str(v) for v in (table.get(category) or []) if not str(v).startswith("TODO")]
    if not values:
        return None
    return set(values)


# ---------- 运行登记中的时间 ----------

def utc_to_ns(value: Any) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, _dt.datetime):
        dt = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        dt = _dt.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return int(dt.timestamp()) * 1_000_000_000 + dt.microsecond * 1000


def run_events(ctx: RunContext, kind: str) -> list[dict[str, Any]]:
    return [e for e in (ctx.run.get("events") or []) if isinstance(e, dict) and e.get("type") == kind]


def param(ctx: RunContext, key: str) -> Any:
    """场景门限：只从认证目标 scenario_params.<场景> 读取，不提供代码内默认值。"""
    return ctx.scenario_param(key)
