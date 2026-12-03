"""Post-conversion S7 verdict, using the checks made on each physical media segment."""

from fractions import Fraction


CHECK_ID = "SC-S7-001"
RANK = {None: -1, "pass": 0, "unverified": 1, "fail": 2}


def relative_pts_error(pts, acquisition_ns, time_base):
    """Largest deviation in track ticks, relative to the first frame of this segment."""
    if not pts or len(pts) != len(acquisition_ns) or time_base <= 0:
        raise ValueError("MP4 帧数、归档采集时刻或时基无法对应")
    divisor = 1_000_000_000 * time_base.numerator
    worst = max(
        abs((p - pts[0]) * divisor - (t - acquisition_ns[0]) * time_base.denominator)
        for p, t in zip(pts, acquisition_ns)
    )
    return Fraction(worst, divisor)


class RemuxAudit:
    def __init__(self):
        self.segments = []
        self.results = {}
        self.unknown = []
        self.resize_candidates = set()
        self.confirmed_resize = set()
        self.have_inventory = False

    def expect(self, sources, actual_paths):
        self.have_inventory = isinstance(sources, list) and bool(sources)
        if not self.have_inventory:
            self.unknown.extend(sorted(actual_paths))
            return
        declared_paths = set()
        for i, source in enumerate(sources):
            if not isinstance(source, dict):
                self.unknown.append(f"platform_index.sources[{i}]")
                continue
            path = source.get("video_path")
            index_path = source.get("frame_index_path")
            if not isinstance(path, str) or not path:
                self.unknown.append(f"platform_index.sources[{i}].video_path")
                continue
            declared_paths.add(path)
            pub = source.get("publication", {})
            if not isinstance(pub, dict):
                self.unknown.append(path)
                continue
            size = pub.get("source_size")
            valid_size = (
                isinstance(size, list) and len(size) == 2 and all(type(v) is int and v > 0 for v in size)
            )
            if pub.get("mode") == "resize_transcode" and valid_size and max(size) > 640:
                self.resize_candidates.add(path)
                continue
            if pub.get("mode") != "remux" and not (valid_size and max(size) <= 640):
                self.unknown.append(path)
                continue
            coverage = str((source.get("source_episode_uid"), source.get("source_topic") or source.get("camera_id")))
            checks = [
                ("video.source", path),
                ("video.colour", path),
                ("source.rgb", path),
                ("source.hardware", path),
                ("source.frame_coverage", coverage),
                ("video.remux_timing", path),
                ("timing.pts_rounding", index_path if isinstance(index_path, str) else ""),
            ]
            self.segments.append((path, checks))
            for key in checks:
                self.results.setdefault(key, None)
            # frame_index records this diagnostic only for an unknown rounding method.
            self.results[checks[-1]] = "pass"
        self.unknown.extend(sorted(actual_paths - declared_paths))

    def confirm_resize(self, path):
        if path in self.resize_candidates:
            self.confirmed_resize.add(path)

    def observe(self, rule, location, status):
        key = rule, str(location)
        if key in self.results and RANK[status] > RANK[self.results[key]]:
            self.results[key] = status

    def finish(self, audit):
        if audit.profile == "native_indexed_v2":
            if not self.have_inventory and not self.unknown:
                audit.record(CHECK_ID, "unverified", "meta/platform_index.json", "缺少可核对的媒体段清单")
            for path in self.unknown:
                audit.record(CHECK_ID, "unverified", path, "媒体段的转换方式尚未确定")
            for path in sorted(self.resize_candidates - self.confirmed_resize):
                audit.record(
                    CHECK_ID,
                    "unverified",
                    path,
                    "未能用母版 SPS 和发布 MP4 的实际宽高证实缩小分支，详见 video.source 与 source.rgb",
                )
            for path, checks in self.segments:
                outcomes = [(rule, self.results[(rule, loc)] or "unverified") for rule, loc in checks]
                status = max((value for _, value in outcomes), key=RANK.get)
                detail = "，".join(f"{rule}={value}" for rule, value in outcomes if value != "pass")
                audit.record(CHECK_ID, status, path, detail)
        counts = audit.rules.get(CHECK_ID, {}).get("counts", {})
        status = (
            max(counts, key=RANK.get)
            if counts
            else ("not_applicable" if audit.profile in ("legacy", "native_indexed_v2") else "unverified")
        )
        return {
            "check_id": CHECK_ID,
            "status": status,
            "remux_segments": len(self.segments),
            "resize_transcode_segments": len(self.confirmed_resize),
            "unknown_mode_segments": len(self.unknown)
            + len(self.resize_candidates - self.confirmed_resize),
        }
