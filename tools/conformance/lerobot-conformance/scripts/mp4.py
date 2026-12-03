"""Read physical AVC sample descriptions and MP4 timing tables."""

import struct

from common import MissingEvidence, require


def boxes(f, start, end):
    pos = start
    while pos < end:
        f.seek(pos)
        length, name = struct.unpack(">I4s", f.read(8))
        header = 8
        if length == 1:
            (length,) = struct.unpack(">Q", f.read(8))
            header = 16
        elif length == 0:
            length = end - pos
        require(header <= length <= end - pos, f"MP4 box 超界 {name}")
        yield name, pos + header, pos + length
        pos += length


def avc_sample_tables(f, begin, end):
    """Yield each AVC track's sample table and its AVC sample description entries."""
    for kind, lo, hi in boxes(f, begin, end):
        if kind in (b"moov", b"trak", b"mdia", b"minf"):
            yield from avc_sample_tables(f, lo, hi)
        elif kind == b"stbl":
            children = list(boxes(f, lo, hi))
            entries = [
                (x, y)
                for name, a, b in children
                if name == b"stsd"
                for entry, x, y in boxes(f, a + 8, b)
                if entry in (b"avc1", b"avc3")
            ]
            if entries:
                yield children, entries


def colour_boxes(path):
    results = []
    try:
        with path.open("rb") as f:
            for _, entries in avc_sample_tables(f, 0, path.stat().st_size):
                for x, y in entries:
                    tags = []
                    for ext, lo, hi in boxes(f, x + 78, y):
                        if ext == b"colr":
                            f.seek(lo)
                            payload = f.read(min(hi - lo, 11))
                            if len(payload) == 11 and payload[:4] == b"nclx":
                                p, t, m, r = struct.unpack(">HHHB", payload[4:])
                                tags.append(dict(primaries=p, transfer=t, matrix=m, range=r >> 7))
                    require(len(tags) == 1, "每个 AVC sample entry 应有一个 colr(nclx)")
                    results.extend(tags)
    except struct.error as e:
        raise ValueError("MP4 box 不完整") from e
    require(results, "未找到 AVC sample entry/colr(nclx)")
    return results


def trun_samples(f, lo, hi, default_duration):
    """Read explicit timings before the demuxer can substitute an estimated duration."""
    require(hi - lo >= 8, "trun 表头不完整")
    f.seek(lo)
    flags, count = struct.unpack(">II", f.read(8))
    require(flags >> 24 in (0, 1), "trun 版本不支持")
    has_duration = bool(flags & 0x100)
    has_offset = bool(flags & 0x800)
    optional_header = 4 * (bool(flags & 0x01) + bool(flags & 0x04))
    fields = sum(bool(flags & bit) for bit in (0x100, 0x200, 0x400, 0x800))
    require(hi - lo == 8 + optional_header + count * fields * 4, "trun 条目长度错误")
    if count and not has_duration:
        if default_duration is None:
            raise MissingEvidence("trun 样本缺少可核实的默认时长")
        require(default_duration > 0, "视频分片的默认样本时长为零")
    if has_duration or has_offset:
        f.seek(lo + 8 + optional_header)
        sample = struct.Struct(">" + "I" * fields)
        for _ in range(count):
            values = sample.unpack(f.read(sample.size))
            if has_duration:
                require(values[0] > 0, "trun 中存在非正样本时长")
            if has_offset:
                require(values[-1] == 0, "trun 中存在非零显示时间偏移")
    return count


def fragment_samples(f, top, track_id):
    default_duration = None
    for name, lo, hi in top:
        if name != b"moov":
            continue
        for box, x, y in boxes(f, lo, hi):
            if box != b"mvex":
                continue
            for tag, a, b in boxes(f, x, y):
                if tag == b"trex":
                    require(b - a == 24, "trex 条目长度错误")
                    f.seek(a + 4)
                    track, _, duration = struct.unpack(">III", f.read(12))
                    if track == track_id:
                        default_duration = duration
    samples = 0
    for name, lo, hi in top:
        if name != b"moof":
            continue
        for box, x, y in boxes(f, lo, hi):
            if box != b"traf":
                continue
            children = list(boxes(f, x, y))
            headers = [(a, b) for tag, a, b in children if tag == b"tfhd"]
            require(len(headers) == 1, "分片缺少唯一 tfhd")
            a, b = headers[0]
            require(b - a >= 8, "tfhd 表头不完整")
            f.seek(a)
            flags, track = struct.unpack(">II", f.read(8))
            if track != track_id:
                continue
            duration = default_duration
            if flags & 0x08:
                pos = a + 8 + (8 if flags & 0x01 else 0) + (4 if flags & 0x02 else 0)
                require(pos + 4 <= b, "tfhd 默认时长截断")
                f.seek(pos)
                (duration,) = struct.unpack(">I", f.read(4))
            for tag, begin, end in children:
                if tag == b"trun":
                    samples += trun_samples(f, begin, end, duration)
    return samples


def verify_remux_timing(path, track_id, frame_count):
    size = path.stat().st_size
    try:
        with path.open("rb") as f:
            top = list(boxes(f, 0, size))
            tables = list(avc_sample_tables(f, 0, size))
            require(len(tables) == 1, "MP4 缺少唯一 AVC 视频采样表")
            children, _ = tables[0]
            counts = {}
            for kind, lo, hi in children:
                if kind not in (b"stts", b"ctts"):
                    continue
                require(kind not in counts and hi - lo >= 8, "视频时间表重复或截断")
                f.seek(lo + 4)
                (entries,) = struct.unpack(">I", f.read(4))
                require(hi - lo == 8 + entries * 8, f"{kind.decode()} 条目长度错误")
                samples = 0
                for _ in range(entries):
                    count, value = struct.unpack(">II", f.read(8))
                    require(count > 0, "时间表条目未覆盖样本")
                    if kind == b"stts":
                        require(value > 0, "stts 中存在非正样本时长")
                    else:
                        require(value == 0, "ctts 中存在非零显示时间偏移")
                    samples += count
                counts[kind] = samples
            require(b"stts" in counts, "视频采样表缺少 stts")
            base = counts[b"stts"]
            require(counts.get(b"ctts", base) == base, "ctts 与 stts 样本数不符")
            fragments = fragment_samples(f, top, track_id) if any(k == b"moof" for k, _, _ in top) else 0
            require(base + fragments == frame_count, "容器时间表样本数与实际视频帧数不符")
    except struct.error as e:
        raise ValueError("MP4 视频时间表不完整") from e
