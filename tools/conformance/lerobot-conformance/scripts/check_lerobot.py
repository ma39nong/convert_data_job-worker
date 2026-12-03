#!/usr/bin/env python3
"""Validate one LeRobot publication, leaving package and archives read-only."""

import argparse
import json
from importlib import import_module
import os
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

try:
    for dependency in ("av", "numpy", "pyarrow.parquet", "yaml", "PIL.Image"):
        import_module(dependency)
except ImportError as error:
    print(f"缺少依赖 {error}。请安装 scripts/requirements.txt。", file=sys.stderr)
    sys.exit(2)

from archive import archive_checks, archive_dir_map, resolve_block_indices
from common import (
    Audit,
    MissingEvidence,
    child,
    json_file,
    json_lines,
    require,
    required_keys,
    same_sets,
    take_snapshot,
    unique,
)
from indexed import read_sources, row_map, source_key
from media import feature_size, scan_movie
from package import (
    META,
    VECTORS,
    detect,
    eligible,
    evidence_refs,
    inspect_info,
    manifest,
    optional_features,
    read_episode,
    semantics,
)
from streams import load_numeric, split_intervals


def native_episodes(a, index, info, p, episodes):
    children = unique(index["training_episodes"], "episode_index")
    require(len({e["episode_uid"] for e in children.values()}) == len(children), "子 episode UID 重复")
    same_sets(episodes, children)
    source_ids = [
        (s["source_episode_uid"], s["camera_id"], s["media_segment_index"]) for s in index["sources"]
    ]
    require(len(source_ids) == len(set(source_ids)), "来源媒体段重复")
    groups = defaultdict(list)
    for uid, cam, n in source_ids:
        groups[(uid, cam)].append(n)
    require(
        all(sorted(seq) == list(range(len(seq))) for seq in groups.values()),
        "每母 episode/相机的媒体段编号须从零连续",
    )
    seen = {e["parquet_path"] for e in children.values()}
    require(len(seen) == len(children), "多个训练子段引用同一 Parquet")
    a.lineage = {e["source_episode_uid"] for e in children.values()}
    a.lineage.update(s["source_episode_uid"] for s in index["sources"] + index["numeric_streams"])
    require(all(isinstance(u, str) and u for u in a.lineage), "来源或训练 episode 血缘缺失")
    single = p.get("lineage", {}).get("source_episode_uid")
    if single is not None:
        require(a.lineage == {single}, "便利血缘 UID 与逐子段记录不同")
    return children


def inspect_mapping(a, index, children, captures, films, info, proto):
    maxes = defaultdict(int)
    verified_maps = 0
    declared_sources = {source_key(s) for s in index["sources"]}
    expected_videos = {k for k, v in info["features"].items() if v.get("dtype") == "video"}
    for i, ep in children.items():
        with a.section("mapping.cameras", i):
            features = []
            for m in ep["maps"]:
                key = source_key(m["source_ref"])
                require(key in declared_sources, f"映射指向未声明媒体段 {key}")
                if key not in films:
                    raise MissingEvidence(f"媒体段未能核实 {key}")
                features.append(films[key][0]["feature_key"])
                with a.section("mapping.rows", m["path"]):
                    require(i in captures, "参考行读取失败")
                    biggest = row_map(a, ep, m, films[key], captures[i], index)
                    maxes[key[1]] = max(maxes[key[1]], biggest)
                    verified_maps += 1
            require(len(features) == len(set(features)), "同一子段相机重复")
            same_sets(expected_videos, features)
    declared = proto.get("frame_indexing", {}).get("max_abs_delta_ns_by_camera")
    complete = verified_maps == sum(len(ep["maps"]) for ep in children.values())
    if complete:
        a.check(
            "mapping.camera_max",
            dict(maxes) == declared,
            "protocol.frame_indexing",
            "每相机最大偏差不符",
        )
    else:
        a.record(
            "mapping.camera_max",
            "unverified",
            "protocol.frame_indexing",
            "部分映射未能计算，包级最大偏差无法验证",
        )
    lookup = (proto.get("frame_indexing", {}), index, index.get("audit", {}))
    for name, groups in (("protocol", lookup[:1]), ("platform_index", lookup[1:])):
        global_values = [
            g[k]
            for g in groups
            if isinstance(g, dict)
            for k in ("max_abs_delta_ns", "global_max_abs_delta_ns", "max_abs_delta_ns_global")
            if k in g
        ]
        if global_values and complete:
            a.check(
                "mapping.global_max",
                bool(maxes) and all(v == max(maxes.values()) for v in global_values),
                name,
                "全局偏差统计不符",
            )
        else:
            a.record("mapping.global_max", "unverified", name, "检查全局最大偏差的存储位置与实测值")
    expected = {m["path"] for ep in children.values() for m in ep["maps"]}
    same_sets(
        expected, [k for k in a.snapshot if k.startswith("indices/episodes/") and k.endswith(".npy")]
    )


def legacy_videos(a, info, episodes):
    wanted = set()
    features = info.get("features", {})
    for i, e in episodes.items():
        for key, desc in features.items():
            if desc.get("dtype") != "video":
                continue
            with a.section("legacy.video", f"{i}/{key}"):
                rel = info["video_path"].format(
                    episode_index=i, episode_chunk=i // info["chunks_size"], video_key=key
                )
                require(rel not in wanted, "旧包多个视频实例指向同一路径")
                wanted.add(rel)
                film = scan_movie(child(a.root, rel), False)
                a.metrics["decoded_videos"] += 1
                a.metrics["decoded_video_frames"] += len(film.pts)
                require(
                    len(film.pts) == e["length"] and feature_size(desc) == film.size,
                    "旧包实际视频帧数/宽高与声明不符",
                )
    a.check(
        "legacy.video_inventory",
        wanted == {k for k in a.snapshot if k.startswith("videos/") and k.endswith(".mp4")},
        "videos",
        "清单存在漏件或多余视频",
    )
    if "total_videos" in info:
        a.check("legacy.video_count", len(wanted) == info["total_videos"], "info", "total_videos 不符")


def stats_counts(a, stats, children, numeric, films, proto):
    for i, c in children.items():
        with a.section("stats.native_counts", i):
            payload = stats[i]["stats"]
            lo, hi = c["source_time_range_ns"]
            uid = c["source_episode_uid"]
            results = {}
            for m in c["maps"]:
                k = source_key(m["source_ref"])
                if k not in films:
                    raise MissingEvidence("帧索引未能核实，无法复算原生统计")
                s, d, _ = films[k]
                results[s["feature_key"]] = sum(lo <= t < hi for t in d["capture_timestamp_ns"])
            for feature, entry in proto["numeric_sources"].items():
                blocks = entry if isinstance(entry, list) else ([entry] if isinstance(entry, dict) else [])
                if not blocks:
                    continue
                if len(blocks) == 1:
                    block = blocks[0]
                    key = (uid, block.get("stream_id"))
                    if key not in numeric and block.get("topic"):
                        matches = [
                            k for k, (d, _) in numeric.items()
                            if k[0] == uid and d.get("topic") == block["topic"]
                        ]
                        if len(matches) == 1:
                            key = matches[0]
                    if key in numeric:
                        results[feature] = sum(
                            lo <= r["capture_timestamp_ns"] < hi for r, _ in numeric[key][1].values()
                        )
                else:
                    block_counts = []
                    missing = []
                    for b in blocks:
                        sid = b.get("stream_id")
                        key = (uid, sid) if sid else None
                        if key not in numeric and b.get("topic"):
                            matches = [
                                k for k, (d, _) in numeric.items()
                                if k[0] == uid and d.get("topic") == b["topic"]
                            ]
                            if len(matches) == 1:
                                key = matches[0]
                        if key not in numeric:
                            missing.append(sid or b.get("topic") or "?")
                        else:
                            block_counts.append(
                                sum(lo <= r["capture_timestamp_ns"] < hi for r, _ in numeric[key][1].values())
                            )
                    require(not missing, f"{feature} 缺少对应原生流 {missing}")
                    stat_entry = payload[feature]
                    raw_count = stat_entry["count"]
                    spec_key = (
                        "state_spec"
                        if feature == "observation.state"
                        else ("action_spec" if feature == "action" else None)
                    )
                    total_dim = len(proto[spec_key]) if spec_key and spec_key in proto else None
                    if isinstance(raw_count, list) and total_dim is not None and len(raw_count) == total_dim:
                        groups = resolve_block_indices(proto, feature, blocks)
                        if groups is not None:
                            for cnt, idxs in zip(block_counts, groups):
                                require(
                                    all(raw_count[idx] == cnt for idx in idxs),
                                    f"{feature} 逐维 count 与各分块原生样本数不符",
                                )
                        else:
                            require(
                                set(raw_count) <= set(block_counts),
                                f"{feature} 逐维 count 含非法样本数",
                            )
                    elif isinstance(raw_count, list) and len(raw_count) == len(blocks):
                        require(
                            raw_count == block_counts,
                            f"{feature} 分块 count {raw_count} 与原生样本数 {block_counts} 不符",
                        )
                    else:
                        count = raw_count[0] if isinstance(raw_count, list) and len(raw_count) == 1 else raw_count
                        allowed = (
                            {block_counts[0]}
                            if len(set(block_counts)) == 1
                            else {min(block_counts), max(block_counts), c["length"], *block_counts}
                        )
                        require(
                            count in allowed,
                            f"{feature} 统计样本数 {count} 不在多流有效原生计数 {sorted(allowed)} 中",
                        )
                    # 若可选附带 block_counts / stream_counts，也逐块严格核对
                    for extra_k in ("block_counts", "stream_counts"):
                        extra = stat_entry.get(extra_k)
                        if isinstance(extra, list):
                            require(extra == block_counts, f"{feature}.{extra_k} 与原生样本数不符")
                        elif isinstance(extra, dict):
                            for b, cnt in zip(blocks, block_counts):
                                bkey = b.get("block") or b.get("stream_id") or b.get("topic")
                                if bkey in extra:
                                    require(extra[bkey] == cnt, f"{feature}.{extra_k}[{bkey}] 与原生样本数不符")
            for key, n in results.items():
                count = payload[key]["count"]
                if isinstance(count, list) and len(count) == 1:
                    count = count[0]
                require(count == n, f"{key} 应有 {n} 个原生统计样本")
            require(set(VECTORS) <= payload.keys(), "缺状态/动作原生统计")


def audit_package(a, choice, phase, archive_paths):
    root = a.root
    a.snapshot = take_snapshot(root)
    protocol_path = child(root, META + "protocol.json")
    p = json_file(protocol_path) if protocol_path.is_file() else {}
    a.profile = detect(root, p, choice)
    native = a.profile == "native_indexed_v2"
    published = phase == "published"
    if published:
        a.check("release.marker", "_SUCCESS" in a.snapshot, "_SUCCESS", "正式交付缺少完成标记")
    a.check("protocol.present", bool(p), protocol_path.name, "缺发布协议，须按相应口径补证")
    info = json_file(child(root, "meta/info.json"))
    episodes = unique(json_lines(child(root, "meta/episodes.jsonl")), "episode_index")
    tasks = unique(json_lines(child(root, "meta/tasks.jsonl")), "task_index")
    stats = {}
    with a.section("metadata.stats_file", "meta/episodes_stats.jsonl"):
        stats = unique(json_lines(child(root, "meta/episodes_stats.jsonl")), "episode_index")
    features = info["features"]
    with a.section("release.training_eligible", "info/protocol"):
        for record in (info, p, p.get("lineage", {}), p.get("lineage", {}).get("derivation", {})):
            if isinstance(record, dict):
                eligible(record)
    if native and p:
        with a.section("protocol.evidence", "meta/platform_protocol.json"):
            evidence_refs(a, p)
        with a.section("time.nominal_fps", "meta/info.json"):
            require(
                info["fps"] == p["time"]["nominal_fps"]
                or bool(p["time"].get("fps_rounding") and p["time"].get("exact_nominal_fps")),
                "info.fps 与参考流 nominal_fps 不符",
            )
    stages = {}
    stagepath = child(root, "meta/stages.jsonl")
    if stagepath.exists() or any(k.startswith("stage.") for k in features):
        with a.section("metadata.stages", "meta/stages.jsonl"):
            for s in json_lines(stagepath):
                required_keys(s, "kind index vocab_id text", "stage")
                key = (s["kind"], s["index"])
                require(
                    key not in stages and s["kind"] in ("coarse", "fine") and s.get("text"),
                    "阶段词表项非法",
                )
                stages[key] = s
    with a.section("metadata.info", "meta"):
        inspect_info(a, info, episodes, tasks, stats, native)
    if p:
        with a.section("protocol.semantics", protocol_path.name):
            semantics(a, p, features, native)
    with a.section("manifest.present", META + "manifest.json"):
        manifest(a, a.snapshot, info, native, published)
    index = {}
    children = {}
    films = {}
    numeric = {}
    if native:
        with a.section("index.present", META + "index.json"):
            index = json_file(child(root, META + "index.json"))
            require(
                index.get("schema_version") == 2 and not index.get("example_only"),
                "来源索引版本或示例标记非法",
            )
            required_keys(index, "sources training_episodes numeric_streams", "index")
            actual_mp4s = {p for p in a.snapshot if p.startswith("videos/") and p.endswith(".mp4")}
            a.remux.expect(index["sources"], actual_mp4s)
            children = native_episodes(a, index, info, p, episodes)
        if index and p:
            with a.section("protocol.feature_layout", "meta/platform_index.json"):
                optional_features(a, info, p, index)
        if index.get("sources"):
            with a.section("video.sources", "meta/platform_index.json"):
                films = read_sources(a, index, info, p)
        else:
            a.record("video.sources", "fail", "meta/platform_index.json", "缺少可用来源媒体记录")
        for s in index.get("numeric_streams", []):
            with a.section("numeric.stream", s.get("path", "<stream>")):
                key = s["source_episode_uid"], s["stream_id"]
                require(key not in numeric, "重复原生流")
                numeric[key] = (s, load_numeric(a, s))
        with a.section("numeric.coverage", "streams"):
            same_sets(
                [s["path"] for s in index["numeric_streams"]],
                [k for k in a.snapshot if k.startswith("streams/") and k.endswith(".parquet")],
            )
            for uid in a.lineage:
                for key, entry in p["numeric_sources"].items():
                    for b in entry if isinstance(entry, list) else [entry]:
                        require(
                            any(
                                u == uid
                                and (
                                    sid == b.get("stream_id")
                                    if b.get("stream_id")
                                    else desc["topic"] == b.get("topic")
                                )
                                for (u, sid), (desc, _) in numeric.items()
                            ),
                            f"原生流未导出 {uid}/{key}",
                        )
        with a.section("segments.physical", META + "segments.jsonl"):
            segments = json_lines(child(root, META + "segments.jsonl"))
            segment_uids = {s["source_episode_uid"] for s in segments}
            a.lineage.update(segment_uids)
            require(segment_uids == a.lineage, "存在缺少训练段及排除记录的母 episode")
            split_intervals(a, children, segments, numeric, p)
    else:
        legacy_videos(a, info, episodes)
    paths = set()
    ranges = []
    captures = {}
    for i, e in sorted(episodes.items()):
        with a.section("parquet.episode", i):
            rel = info["data_path"].format(episode_chunk=i // info["chunks_size"], episode_index=i)
            if native:
                require(children[i]["parquet_path"] == rel, "info 与子段 Parquet 路径不符")
            require(rel not in paths, "训练子段共用同一 Parquet")
            paths.add(rel)
            begin, times = read_episode(
                a, child(root, rel), info, e, tasks, stages, native, p, children.get(i, {})
            )
            ranges.append((begin, begin + e["length"]))
            captures[i] = times
    same_sets(paths, [f for f in a.snapshot if f.startswith("data/") and f.endswith(".parquet")])
    ranges.sort()
    a.check(
        "parquet.global_index",
        bool(ranges) and ranges[0][0] == 0 and all(x[1] == y[0] for x, y in zip(ranges, ranges[1:])),
        "data",
        "全局训练行范围发生间断或重叠",
    )
    if native:
        with a.section("mapping.inventory", META + "index.json"):
            inspect_mapping(a, index, children, captures, films, info, p)
        with a.section("feature_statistics", "meta/episodes_stats.jsonl"):
            stats_counts(a, stats, children, numeric, films, p)
        with a.section("source.archives", "--archive"):
            a.archive_roots = archive_dir_map(archive_paths)
        for uid in sorted(a.lineage):
            if uid not in a.archive_roots:
                a.record(
                    "source.archive",
                    "unverified",
                    uid,
                    "提供含匹配 episode_uid 的 MCAP 归档后可核对来源像素、时刻与原生载荷",
                )
                continue
            with a.section("source.archive", uid), tempfile.TemporaryDirectory() as temp:
                source_root = a.archive_roots[uid]
                before = take_snapshot(source_root)
                archive_checks(a, uid, source_root, films, numeric, children, p, Path(temp), stats)
                require(before == take_snapshot(source_root), "核验期间母版文件发生变化，须重试")
    require(a.snapshot == take_snapshot(root), "校验期间包内容发生变化，请待写入完成后重试")


def split_plan(a, path):
    """Optional full cross-package manifest: each line identifies one child in one split."""
    parents = {}
    seen = set()
    covered = set()
    for entry in json_lines(path):
        required_keys(entry, "package episode_index split", "划分记录")
        require(entry["split"] in ("train", "val", "test"), "未知数据划分")
        base = Path(entry["package"])
        root = (base if base.is_absolute() else path.parent / base).resolve()
        if root not in seen:
            seen.add(root)
        ident = root, entry["episode_index"]
        require(ident not in covered, "划分计划中重复 episode")
        covered.add(ident)
        if root not in parents:
            records = json_lines(child(root, META + "segments.jsonl"))
            segments = unique([r for r in records if r.get("kind") == "segment"], "episode_index")
            parents[root] = {i: r["source_episode_uid"] for i, r in segments.items()}
            index = json_file(child(root, META + "index.json"))
            from_index = {
                i: r["source_episode_uid"]
                for i, r in unique(index["training_episodes"], "episode_index").items()
            }
            require(parents[root] == from_index, "划分依据的 segments 与 platform_index 不符")
        uid = parents[root][entry["episode_index"]]
        require(uid, "缺母 UID")
        if entry.get("source_episode_uid"):
            require(entry["source_episode_uid"] == uid, "计划与包内来源不同")
        previous = a.splits.setdefault(uid, entry["split"])
        require(previous == entry["split"], f"母 episode {uid} 跨 {previous}/{entry['split']}")
    require(a.root in seen, "划分计划未含待验包")
    for root, rows in parents.items():
        same_sets(rows, [i for p, i in covered if p == root])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("package", type=Path)
    ap.add_argument("--profile", choices=["auto", "legacy", "native_indexed_v2"], default="auto")
    ap.add_argument(
        "--phase",
        choices=["published", "staging"],
        default="published",
        help="staging 允许暂存区尚未写 _SUCCESS",
    )
    ap.add_argument(
        "--archive",
        action="append",
        type=Path,
        default=[],
        help="一个母 ROS 2/MCAP episode 目录，可重复",
    )
    ap.add_argument("--split-plan", type=Path, help="跨包实际训练/验证划分 JSONL")
    ap.add_argument("--report", type=Path, help="将 JSON 报告写入数据包外的新文件，否则输出到 stdout")
    args = ap.parse_args()
    a = Audit(args.package)
    archive_roots = [v.resolve() for v in args.archive]
    if args.report:
        target = args.report.resolve()
        if any(target.is_relative_to(r) for r in [a.root, *archive_roots]) or target.exists():
            ap.error("报告必须是数据包和母版之外的新文件")
    try:
        with a.section("package.read", a.root):
            audit_package(a, args.profile, args.phase, args.archive)
        if args.split_plan:
            a.splits = {}
            with a.section("dataset.split", args.split_plan):
                split_plan(a, args.split_plan.resolve())
    except Exception as exc:
        a.record("tool.runtime", "unverified", a.root, f"{type(exc).__name__}: {exc}")
    post_conversion = a.remux.finish(a)
    result = a.report()
    result.update(
        post_conversion=post_conversion,
        phase=args.phase,
        split_evaluated=bool(args.split_plan),
        quality_thresholds="not_evaluated",
        scope="LeRobot 发布包静态检查及所传母版、划分计划的交叉核验",
        external_checks=[
            "生产加载器及 GUI 的实际行为",
            "录制器设备语义与标定、外部审批",
            "发布顺序、训练 norm 及跨包划分计划的外部完整性",
        ],
    )
    data = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    if args.report:
        tempname = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=target.parent, encoding="utf-8", mode="w", delete=False
            ) as stream:
                tempname = Path(stream.name)
                stream.write(data + "\n")
            os.link(tempname, target)
        except OSError as exc:
            print(f"无法写入独立报告 {target}: {exc}", file=sys.stderr)
            return 2
        finally:
            if tempname:
                tempname.unlink(missing_ok=True)
        print(f"{result['result']}  {target}")
    else:
        print(data)
    return {"pass": 0, "fail": 1, "unverified": 2}[result["result"]]


if __name__ == "__main__":
    sys.exit(main())
