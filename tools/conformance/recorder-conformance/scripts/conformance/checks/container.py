"""MC-*：MCAP 容器与 rosbag2 配置（第一篇 §1）。"""
from __future__ import annotations

from ..episode import mcap_paths, normalize_rel_path, rosbag_metadata
from ..mcap_io import read_header_summary
from ..model import Outcome, RunContext, check, failed, indeterminate, passed
from ..ros2msg import missing_dependencies
from ..scan import scan_episode
from ..util import first_n

ROS2_SCHEMA_ENCODINGS = {"ros2msg", "ros2idl"}
FORBIDDEN_CUSTOM_PREFIX = "robot_data_msgs/"

@check("MC-001", "MCAP profile=ros2、消息编码 cdr、内嵌 schema 完整（零自定义消息）", spec_ref="第一篇 §1 MCAP")
def ros2_profile(ctx: RunContext) -> Outcome:
    scan = scan_episode(ctx)
    if not scan.files:
        return indeterminate("没有 MCAP 分片（见 ST-001）")
    problems: list[dict] = []
    defs: dict[str, tuple[str, str]] = {}  # 类型 -> (定义来源文件, 定义文本段)
    seen_schemas: set[tuple[str, bytes]] = set()
    for fs in scan.files:
        if fs.profile != "ros2":
            problems.append({"file": fs.name, "issue": "profile", "actual": fs.profile})
        if not fs.channels:
            problems.append({"file": fs.name, "issue": "分片中没有 channel 记录"})
        for ch in fs.channels.values():
            if ch.message_encoding != "cdr":
                problems.append({"file": fs.name, "topic": ch.topic, "issue": "message_encoding",
                                 "actual": ch.message_encoding})
            if not ch.schema_name or ch.schema_encoding not in ROS2_SCHEMA_ENCODINGS or not ch.schema_data:
                problems.append({"file": fs.name, "topic": ch.topic, "issue": "schema 缺失或为空",
                                 "schema_encoding": ch.schema_encoding})
                continue
            if ch.schema_name.startswith(FORBIDDEN_CUSTOM_PREFIX):
                problems.append({"file": fs.name, "topic": ch.topic, "schema": ch.schema_name,
                                 "issue": "禁止使用已废弃的自定义包 robot_data_msgs（须使用标准 ROS 2 消息或 JSON）"})
            if ch.schema_encoding != "ros2msg" or (ch.schema_name, ch.schema_data) in seen_schemas:
                continue
            seen_schemas.add((ch.schema_name, ch.schema_data))
            text = ch.schema_data.decode("utf-8", "replace")
            sections, missing = missing_dependencies(ch.schema_name, text)
            if missing:
                problems.append({"file": fs.name, "topic": ch.topic, "schema": ch.schema_name,
                                 "issue": "schema 缺少传递依赖定义", "missing": sorted(missing)})
            for t, lines in sections.items():
                defs.setdefault(t, (fs.name, "\n".join(lines)))
        if fs.orphan_messages:
            problems.append({"file": fs.name, "issue": "消息引用了分片内未定义的 channel",
                             "count": fs.orphan_messages})

    if problems:
        return failed("MCAP profile / 编码 / 内嵌 schema 不合规", problems=first_n(problems), count=len(problems))
    return passed(f"{len(scan.files)} 个分片 profile=ros2、cdr；{len(defs)} 个 MCAP 内嵌类型定义完整")


@check("MC-002", "Chunk 使用 zstd，保留索引与 statistics；Chunk/Summary CRC", spec_ref="第一篇 §1 MCAP")
def chunk_and_index(ctx: RunContext) -> Outcome:
    scan = scan_episode(ctx)
    if not scan.files:
        return indeterminate("没有 MCAP 分片（见 ST-001）")
    problems: list[dict] = []
    crc_info: dict[str, dict] = {}
    for fs in scan.files:
        if fs.chunk_count == 0:
            problems.append({"file": fs.name, "issue": "没有 Chunk"})
        bad = {k: v for k, v in fs.chunk_compressions.items() if k != "zstd"}
        if bad:
            problems.append({"file": fs.name, "issue": "chunk_compression", "actual": bad})
        if fs.unchunked_messages:
            problems.append({"file": fs.name, "issue": "存在 Chunk 之外的消息", "count": fs.unchunked_messages})
        _header, summary = read_header_summary(fs.path)
        if summary is None:
            problems.append({"file": fs.name, "issue": "缺少 summary（无 chunk/message index、statistics）"})
        else:
            if not summary.chunk_indexes:
                problems.append({"file": fs.name, "issue": "没有 chunk index"})
            elif any(not ci.message_index_offsets for ci in summary.chunk_indexes):
                problems.append({"file": fs.name, "issue": "部分 chunk 没有 message index"})
            if summary.statistics is None:
                problems.append({"file": fs.name, "issue": "没有 statistics"})
        # CRC：Chunk 的 uncompressed_crc 与 Footer 的 summary_crc 必须启用（非 0）且校验一致
        if fs.chunk_crc_zero:
            problems.append({"file": fs.name, "issue": "Chunk CRC 未启用", "chunks_without_crc": fs.chunk_crc_zero})
        if fs.chunk_crc_errors:
            problems.append({"file": fs.name, "issue": "Chunk CRC 校验失败", "samples": fs.chunk_crc_errors[:5]})
        if fs.footer is None:
            problems.append({"file": fs.name, "issue": "缺少 Footer（文件未正常收尾）"})
        elif fs.footer["summary_crc"] == 0:
            problems.append({"file": fs.name, "issue": "Summary CRC 未启用"})
        elif fs.summary_crc_ok is False:
            problems.append({"file": fs.name, "issue": "Summary CRC 校验失败"})
        if fs.data_section_crc_ok is False:
            problems.append({"file": fs.name, "issue": "数据段 CRC 校验失败"})
        crc_info[fs.name] = {"chunks": fs.chunk_count, "chunk_crc_zero": fs.chunk_crc_zero,
                             "summary_crc": None if fs.footer is None else fs.footer["summary_crc"],
                             "data_section_crc": fs.data_section_crc}
    if problems:
        # S3 中断场景下 summary 缺失说明恢复流程没有补齐索引，由 SC-S3-001 判断恢复记录；这里如实报告
        return failed("Chunk 压缩、索引或 CRC 不合规", problems=first_n(problems), count=len(problems))
    return passed("全部 Chunk 为 zstd，索引与 statistics 齐全，Chunk/Summary CRC 启用且一致", crc=crc_info,
                  note="CRC 设置是否在 configs/ 中记录需人工确认（规范未定义字段名）")


@check("MC-003", "rosbag2 外层压缩关闭、storage_identifier=mcap、分片清单一致",
       spec_ref="第一篇 §1 metadata.yaml / 配置")
def rosbag2_metadata(ctx: RunContext) -> Outcome:
    if not (ctx.episode_dir / "metadata.yaml").is_file():
        return failed("缺少 metadata.yaml")
    info = rosbag_metadata(ctx.episode_dir)
    storage = info.get("storage_identifier")
    fmt = info.get("compression_format", "")
    mode = info.get("compression_mode", "")
    issues: dict = {}
    if storage != "mcap":
        issues["storage_identifier"] = storage
    if fmt not in ("", None):
        issues["compression_format"] = fmt
    if mode not in ("", None):
        issues["compression_mode"] = mode
    paths = info.get("relative_file_paths")
    listed = [normalize_rel_path(p) for p in paths] if isinstance(paths, list) else []
    actual = [p.relative_to(ctx.episode_dir).as_posix() for p in mcap_paths(ctx.episode_dir)]
    if not listed or sorted(listed) != sorted(actual):
        issues["relative_file_paths"] = {"metadata": paths, "actual": actual}
    if issues:
        return failed("rosbag2 存储配置或分片相对路径不一致", issues=issues)

    scan = scan_episode(ctx)
    unreadable = [f.name for f in scan.files if f.error or not f.reached_end or f.orphan_messages]
    if unreadable:
        return indeterminate("部分分片未能完整计数，见 MC-001/002", files=unreadable, reason="missing_evidence")
    count_by_file = {f.name: sum(f.counts.values()) for f in scan.files}
    total = sum(count_by_file.values())
    if type(info.get("message_count")) is not int or info["message_count"] != total:
        issues["message_count"] = {"metadata": info.get("message_count"), "mcap": total}

    declared: dict[str, int] = {}
    rows = info.get("topics_with_message_count")
    if not isinstance(rows, list):
        issues["topics_with_message_count"] = "缺少 topic 计数列表"
    else:
        for i, row in enumerate(rows):
            tm = row.get("topic_metadata") if isinstance(row, dict) else None
            name = tm.get("name") if isinstance(tm, dict) else None
            count = row.get("message_count") if isinstance(row, dict) else None
            if not isinstance(name, str) or not name or name in declared or type(count) is not int or count < 0:
                issues["topic_row"] = {"index": i, "topic": name, "issue": "topic 重复或字段无效"}
                continue
            declared[name] = count
        measured = scan.topic_message_counts()
        physical = {c.topic: measured[c.topic] for c in scan.channels()}
        different = [{"topic": t, "metadata": declared.get(t), "mcap": physical.get(t)}
                     for t in sorted(physical.keys() | declared.keys()) if declared.get(t) != physical.get(t)]
        if different:
            issues["topic_counts"] = first_n(different)
    if "files" in info:
        files = info["files"]
        if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
            issues["files"] = "分片统计列表格式错误"
        else:
            names = [normalize_rel_path(f.get("path")) for f in files]
            if names != listed:
                issues["files_order"] = {"files": names, "relative_file_paths": listed}
            wrong = [{"path": name, "metadata": f.get("message_count"), "mcap": count_by_file.get(name)}
                     for name, f in zip(names, files)
                     if type(f.get("message_count")) is not int or f["message_count"] != count_by_file.get(name)]
            if wrong:
                issues["file_counts"] = first_n(wrong)
    if issues:
        return failed("metadata.yaml 与 MCAP 物理计数或分片记录不一致", issues=issues)
    return passed("rosbag2 配置、分片路径、消息总数和逐 topic 计数一致",
                  shard_order=actual, message_count=total, topics=len(declared))
