"""Three native-clock video previews and recorded takeover events, outside the source.

H264 remuxing is adapted from convest.dagger.legacy_preview on dagger-convert-ui.
Unlike that inspection tool, this does not export joints, ownership or training data.
"""
from contextlib import ExitStack
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import shutil
import uuid

from .model import encoded, episode_lock, raw_signature, read_json

CAMERAS = {"cam0": "主视角", "cam2": "左腕", "cam1": "右腕"}
TOPICS = {f"/devices/{key}/cameras/color/color/image_h264": key for key in CAMERAS}
EVENTS = "/recording/events"
CACHE_VERSION = 1


class HashingStream:
    def __init__(self, stream, progress):
        self.stream, self.progress = stream, progress
        self.hash = hashlib.sha256()
        self.count = 0

    def read(self, size=-1):
        data = self.stream.read(size)
        self.hash.update(data)
        self.count += len(data)
        self.progress(self.count)
        return data


def remux(source, destination, stamps, origin):
    import av

    count = 0
    with av.open(str(source), format="h264") as native, av.open(
        str(destination), "w", options={"movflags": "+faststart"}
    ) as output:
        stream = output.add_stream_from_template(native.streams.video[0])
        for packet in native.demux(video=0):
            if not packet.size:
                continue
            if count >= len(stamps):
                raise ValueError("H264 包数量超过原始时间戳数量")
            stamp = stamps[count]
            if count and stamp <= stamps[count - 1]:
                raise ValueError("相机原始时间戳没有严格递增")
            packet.pts = packet.dts = (stamp - origin) // 1000
            packet.time_base = Fraction(1, 1_000_000)
            delta = (stamps[count + 1] - stamp if count + 1 < len(stamps)
                     else stamp - stamps[count - 1] if count else 33_333_333)
            packet.duration = max(1, delta // 1000)
            packet.stream = stream
            output.mux(packet)
            count += 1
    if count != len(stamps):
        raise ValueError("H264 帧与时间戳数量不匹配")
    decoded, last = 0, None
    with av.open(str(destination)) as check:
        check.streams.video[0].codec_context.thread_count = 2
        for frame in check.decode(video=0):
            if decoded >= len(stamps):
                raise ValueError("预览视频多出解码帧")
            last = float(frame.pts * frame.time_base)
            if abs(last - (stamps[decoded] - origin) / 1e9) > .002:
                raise ValueError("预览视频改变了原始时间轴")
            decoded += 1
    if decoded != len(stamps):
        raise ValueError("预览视频解码帧数不匹配")
    step = (stamps[-1] - stamps[-2]) / 1e9 if len(stamps) > 1 else 1 / 30
    return dict(frames=count, first_seconds=(stamps[0] - origin) / 1e9,
                last_seconds=last, end_seconds=last + step, file=destination.name)


def cache_key(directory):
    signature = [str(Path(directory).resolve()), raw_signature(directory), CACHE_VERSION]
    companion = Path(directory) / "events.jsonl"
    if companion.is_file():
        signature.append(["events.jsonl", companion.stat().st_size, companion.stat().st_mtime_ns])
    return hashlib.sha256(encoded(signature)).hexdigest()


def build(directory, cache, progress=lambda value: None):
    # Multiple GUI instances may share this cache. Only one extracts a source.
    with episode_lock(directory, cache):
        return _build(directory, cache, progress)


def _build(directory, cache, progress):
    from mcap.reader import NonSeekingReader
    from mcap_ros2.decoder import DecoderFactory

    root, cache = Path(directory).resolve(), Path(cache).resolve()
    if cache.is_relative_to(root):
        raise ValueError("预览缓存必须位于原样本目录之外")
    signature = raw_signature(root)
    companion = root / "events.jsonl"
    event_signature = [companion.stat().st_size, companion.stat().st_mtime_ns] if companion.is_file() else None
    key = cache_key(root)
    output = cache / "previews" / key
    if (output / "media.json").exists():
        result = read_json(output / "media.json")
        if (result.get("raw_signature") == signature and all(
            (output / v["file"]).is_file() for v in result["videos"].values()
        )):
            progress(dict(stage="ready", fraction=1))
            return result
        shutil.rmtree(output)
    temporary = output.with_name("." + key + "-" + uuid.uuid4().hex + ".partial")
    temporary.mkdir(parents=True)
    stamps = {role: [] for role in CAMERAS}
    events, hashes, event_messages = [], {}, 0
    total, done = sum(row[1] for row in signature), 0
    try:
        with ExitStack() as stack:
            files = {role: stack.enter_context((temporary / (role + ".h264")).open("wb")) for role in CAMERAS}
            for name, _, _ in signature:
                # GVFS/SFTP otherwise turns small MCAP record reads into many
                # remote round trips. Buffer sequential reads in larger blocks.
                with (root / name).open("rb", buffering=8 * 1024 * 1024) as native:
                    last_progress = -1

                    def report(count):
                        nonlocal last_progress
                        percent = int(100 * (done + count) / max(1, total))
                        if percent != last_progress:
                            progress(dict(stage="reading", fraction=(done + count) / max(1, total)))
                            last_progress = percent

                    stream = HashingStream(native, report)
                    reader = NonSeekingReader(stream, validate_crcs=True, decoder_factories=[DecoderFactory()])
                    for _, channel, message, value in reader.iter_decoded_messages(
                        topics=[*TOPICS, EVENTS], log_time_order=False
                    ):
                        if channel.topic in TOPICS:
                            role = TOPICS[channel.topic]
                            if value.format.lower() not in ("h264", "avc"):
                                raise ValueError("原相机流不是 H264：" + channel.topic)
                            files[role].write(bytes(value.data))
                            stamps[role].append(message.publish_time)
                        else:
                            event_messages += 1
                            event = json.loads(value.data)
                            kind = event.get("event_type", event.get("event"))
                            if kind not in ("human_start", "human_end"):
                                continue
                            stamp = event.get("source_timestamp_ns", event.get("stamp_ns", message.publish_time))
                            if type(stamp) is not int:
                                raise ValueError("原始接管事件时间戳无效")
                            events.append({k: event[k] for k in (
                                "event_type", "event", "intervention_id", "sides", "stage", "incomplete"
                            ) if k in event} | {"timestamp_ns": stamp})
                    # Include summary, footer and trailing magic in the source SHA256.
                    while stream.read(1024 * 1024):
                        pass
                    hashes[name] = stream.hash.hexdigest()
                    done += stream.count
        source_errors = []
        event_source = "mcap" if event_messages else None
        legacy = root / "events.jsonl"
        if not event_messages and legacy.is_file():
            declared = {r["path"] for r in read_json(root / "manifest.json")["files"]}
            if "events.jsonl" not in declared:
                source_errors.append("事件旁文件未纳入原包清单，不能据此猜测接管次数")
            else:
                event_source = "events.jsonl"
                for line in legacy.read_text().splitlines():
                    event = json.loads(line)
                    if event.get("event_type", event.get("event")) in ("human_start", "human_end"):
                        stamp = event.get("source_timestamp_ns", event.get("stamp_ns"))
                        if type(stamp) is not int:
                            raise ValueError("事件旁文件中的时间戳无效")
                        events.append({k: event[k] for k in (
                            "event_type", "event", "intervention_id", "sides", "stage", "incomplete"
                        ) if k in event} | {"timestamp_ns": stamp})
        if not event_source:
            source_errors.append("未记录接管事件流，无法确认接管次数；不能将缺失事件当成零次接管")
        if any(not values for values in stamps.values()):
            raise ValueError("缺少三路相机中的某一路：" + ", ".join(k for k, v in stamps.items() if not v))
        info = read_json(root / "episode.json")
        origin = min([values[0] for values in stamps.values()] + [info["start_time_ns"]])
        end_ns = max([values[-1] for values in stamps.values()] + [info["end_time_ns"]])
        videos = {}
        for index, role in enumerate(CAMERAS):
            progress(dict(stage="remux", camera=CAMERAS[role], fraction=index / 3))
            videos[role] = remux(temporary / (role + ".h264"), temporary / (role + ".mp4"), stamps[role], origin)
            videos[role]["label"] = CAMERAS[role]
            # Browser stepping uses the master's actual source timestamps, never a guessed FPS.
            (temporary / (role + "-times.json")).write_bytes(encoded([(t - origin) / 1e9 for t in stamps[role]]))
            (temporary / (role + ".h264")).unlink()
        if raw_signature(root) != signature:
            raise ValueError("读取期间原始 MCAP 已变化，请重试")
        result = dict(raw_signature=signature, raw_hashes=hashes, cache_key=key,
                      origin_ns=origin, end_ns=end_ns, events=events, videos=videos,
                      event_source=event_source, errors=source_errors,
                      event_file_signature=event_signature,
                      duration=max((end_ns - origin) / 1e9, *(v["end_seconds"] for v in videos.values())))
        (temporary / "media.json").write_bytes(encoded(result))
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary.rename(output)
        progress(dict(stage="ready", fraction=1))
        return result
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
