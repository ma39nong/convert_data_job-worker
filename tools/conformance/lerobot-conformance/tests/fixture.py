"""Small self-contained ROS 2/MCAP and LeRobot v2 publication for integration tests."""

import hashlib
import io
import json
import struct
import subprocess
from pathlib import Path

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image
from mcap.reader import make_reader
from mcap_ros2.writer import Writer

from common import sha
from indexed import FRAME_TYPES, MAP_TYPES
from media import published_size
from package import file_fingerprint
from streams import SCHEMA

UID = "fixture-parent"
CAM = "rig_cam_head"
RGB = "observation.images.head"
BASE = 10_000_000_000
STEP = 40_000_000
VECTOR = "float32[] position\n"
IMAGE = "string format\nuint8[] data\n"
VIDEO = (
    "builtin_interfaces/Time timestamp\n"
    "string frame_id\n"
    "uint8[] data\n"
    "string format\n"
    "================================================================================\n"
    "MSG: builtin_interfaces/Time\n"
    "int32 sec\n"
    "uint32 nanosec\n"
)


def dump(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False))


def lines(p, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(row) + "\n" for row in rows))


def write_table(path, rows, schema=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)


def cli(args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True)


def enc():
    return [
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-g",
        "30",
        "-keyint_min",
        "30",
        "-sc_threshold",
        "0",
        "-bf",
        "0",
        "-pix_fmt",
        "yuv420p",
        "-x264-params",
        "open-gop=0:repeat-headers=1",
        "-colorspace",
        "bt709",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-color_range",
        "tv",
        "-f",
        "h264",
    ]


def seal(root):
    manifest = root / "meta/platform_manifest.json"
    entries = [
        {"path": p.relative_to(root).as_posix(), "size": p.stat().st_size, "sha256": sha(p)}
        for p in root.rglob("*")
        if p.is_file() and p != manifest and p.name != "_SUCCESS"
    ]
    desc = json.loads((root / "meta/info.json").read_text())
    paths = [e["path"] for e in entries]
    counts = dict(
        episodes=desc["total_episodes"],
        frames=desc["total_frames"],
        mp4=sum(p.endswith(".mp4") for p in paths),
        parquet=sum(p.endswith(".parquet") for p in paths),
        training_parquet=sum(p.startswith("data/") for p in paths),
        frame_indices=sum(p.startswith("indices/source/") for p in paths),
        numeric_stream_tables=sum(p.startswith("streams/") and p.endswith(".parquet") for p in paths),
    )
    dump(
        manifest,
        dict(
            schema_version=2,
            counts=counts,
            files=entries,
            generator_commit="b" * 40,
            fingerprint_algorithm="sha256:canonical-json-v1",
            dataset_fingerprint=file_fingerprint(entries),
        ),
    )
    (root / "_SUCCESS").touch()


def make_fixture(work, resized=False, depth=True, three_tier=False):
    work = Path(work)
    work.mkdir(exist_ok=True, parents=True)
    root = work / "package"
    if three_tier:
        session = work / "session_01"
        shared = session / "_shared"
        archive = session / "ep_001"
        shared.mkdir(parents=True)
        archive.mkdir(parents=True)
    else:
        shared = None
        archive = work / "archive"
        archive.mkdir()
    root.mkdir()
    meta = root / "meta"
    camtopic = "/devices/rig/cameras/rig_cam_head/color/image_h264"
    topics = {"rgb": camtopic, "state": "/state", "command": "/command", "depth": "/depth"}
    source = work / "master.h264"
    w, h = (848, 530) if resized else (80, 48)
    ow, oh = published_size((w, h))
    cli(
        [
            "-f",
            "lavfi",
            "-i",
            f"color=black:size={w}x{h}:rate=25",
            "-frames:v",
            "6",
            "-vf",
            "geq=lum='if(mod(N,2),235,16)':cb=128:cr=128",
            *enc(),
            str(source),
        ]
    )
    with av.open(str(source), format="h264") as c:
        aus = [bytes(pkt) for pkt in c.demux(video=0) if pkt.size]
    assert len(aus) == 6
    target_stream = source
    if resized:
        target_stream = work / "smaller.h264"
        cli(
            [
                "-f",
                "h264",
                "-i",
                str(source),
                "-vf",
                f"scale={ow}:{oh}:flags=bilinear",
                *enc(),
                str(target_stream),
            ]
        )
    vpath = f"videos/chunk-000/{RGB}/episode_000000_part_000000.mp4"
    movie = root / vpath
    movie.parent.mkdir(parents=True)
    cli(
        [
            "-r",
            "25",
            "-f",
            "h264",
            "-i",
            str(target_stream),
            "-c:v",
            "copy",
            "-video_track_timescale",
            "1000",
            "-movflags",
            "+write_colr",
            str(movie),
        ]
    )
    color = dict(matrix="bt709", range="limited", primaries="bt709", transfer="bt709")
    camera = dict(topic=camtopic, sensor_id=CAM, device_id="rig", role="head", serial="fx", color=color)
    devices_doc = dict(
        devices=[
            dict(
                device_id="rig",
                channels=[camera, dict(topic="/depth", unit="mm", invalid_policy="zero")],
            )
        ]
    )
    if three_tier:
        dump(shared / "devices.yaml", devices_doc)
        dump(
            archive / "episode.json",
            dict(episode_uid=UID, assets={"devices_ref": {"path": "../_shared/devices.yaml"}}),
        )
    else:
        dump(archive / "devices.yaml", devices_doc)
        dump(archive / "episode.json", dict(episode_uid=UID))

    numeric = {"state": [], "command": []}
    if depth:
        numeric["depth"] = []
    png = io.BytesIO()
    Image.fromarray(np.arange(1, 7, dtype=np.uint16).reshape(2, 3)).save(png, format="PNG")
    rvl_bytes = struct.pack("<iffIII", -1, 0, 0, 3, 2, 0x06222222)
    with (archive / "data.mcap").open("wb") as out:
        writer = Writer(out)
        schemas = {
            k: writer.register_msgdef(n, text)
            for k, n, text in (
                ("video", "foxglove_msgs/msg/CompressedVideo", VIDEO),
                ("image", "sensor_msgs/msg/CompressedImage", IMAGE),
                ("vector", "fixture/msg/JointValues", VECTOR),
            )
        }
        for sid in ["rgb", *numeric]:
            for i in range(12 if sid == "command" else 6):
                t = BASE + i * (STEP // 2 if sid == "command" else STEP)
                if sid == "rgb":
                    kind = "video"
                    obj = dict(
                        timestamp=dict(sec=t // 1_000_000_000, nanosec=t % 1_000_000_000),
                        frame_id="head_optical",
                        data=aus[i],
                        format="h264",
                    )
                elif sid == "depth":
                    kind, obj = "image", dict(format="16UC1; compressedDepth rvl", data=rvl_bytes)
                else:
                    kind, obj = "vector", dict(position=[float(i), float(i + 1)])
                writer.write_message(topics[sid], schemas[kind], obj, log_time=t + 100, publish_time=t, sequence=i)
                if sid in numeric:
                    numeric[sid].append(
                        dict(
                            sample_index=i,
                            capture_timestamp_ns=t,
                            receive_timestamp_ns=t + 100,
                        )
                    )
        writer.finish()

    schema_hashes = {}
    with (archive / "data.mcap").open("rb") as f:
        r = make_reader(f)
        for schema, ch, msg in r.iter_messages(log_time_order=False):
            sid = next((k for k, v in topics.items() if v == ch.topic), None)
            if sid in numeric:
                numeric[sid][msg.sequence]["payload"] = png.getvalue() if sid == "depth" else msg.data
                schema_hashes[sid] = hashlib.sha256(schema.data).hexdigest()

    srcrel = f"indices/source/{UID}/{CAM}/part_000000/frames.parquet"
    frames = [
        dict(
            frame_index=i,
            pts=i * 40,
            capture_timestamp_ns=BASE + i * STEP,
            is_keyframe=i == 0,
            preceding_keyframe_index=0,
        )
        for i in range(6)
    ]
    write_table(root / srcrel, frames, pa.schema(FRAME_TYPES))

    num = []
    for stream, rows in numeric.items():
        payload_encoding = "png" if stream == "depth" else "ros2_cdr"
        f = dict(
            source_episode_uid=UID,
            stream_id=stream,
            path=f"streams/{UID}/{stream}.parquet",
            sample_count=len(rows),
            schema_name="sensor_msgs/msg/CompressedImage" if stream == "depth" else "fixture/msg/JointValues",
            schema_sha256=schema_hashes[stream],
            topic=topics[stream],
            payload_encoding=payload_encoding,
        )
        if stream == "depth":
            f.update(unit="mm", invalid_policy="zero", shape=[2, 3], dtype="uint16")
        cols = pa.schema({**SCHEMA, "payload": pa.binary()})
        write_table(root / f["path"], rows, cols)
        num.append(f)

    text = (Path(__file__).resolve().parents[1] / "references/published-contract.md").read_text()
    marker = chr(96) * 3 + "json\n"
    proto = json.loads(text.split("## E.1 schema_version=2")[-1].split(marker)[1].split(chr(96) * 3)[0])
    proto.pop("example_only", None)
    proto["protocol_id"] = "arm_fixture_joint_absolute/v2"
    proto["embodiment"] = "two_joint"
    proto["lineage"].update(source_episode_uid=UID, status="verified", source_dataset_id="fixture-source")
    proto["lineage"].pop("per_episode_ref", None)
    proto["lineage"]["generator"] = dict(name="fixture", version="1", commit="b" * 40)
    proto["time"].update(reference_stream="state", native_fps={CAM: 25}, nominal_fps=25)
    proto["frame_indexing"].update(max_abs_delta_ns_by_camera={CAM: 0}, global_max_abs_delta_ns=0, audit_status="passed")
    proto["preprocessing"]["stored_resize"] = resized
    proto["cameras_hardware"][RGB] = dict(camera, camera_id=CAM)
    proto["config_compliance"]["status"] = "passed"
    proto["numeric_sources"]["observation.state"].update(stream_id="state", topic="/state")
    proto["numeric_sources"]["action"].update(
        stream_id="command", topic="/command", field_selector=["position[0]", "position[1]"]
    )
    if depth:
        proto["numeric_sources"]["observation.depths.head"] = dict(
            stream_id="depth", topic="/depth", assembly="load_time", field_selector=["data"]
        )
    proto["load_sampling"].update(plan_id="fixture-plan", plan_version="1")
    mode = "resize_transcode" if resized else "remux"
    proto["lineage"]["derivation"]["rgb"] = mode
    vid = proto["video"][RGB]
    vid.update(color=color, width=w, height=h, encoder_version="fixture-x264")
    vid["publication"].update(
        max_long_edge=640,
        allow_upscale=False,
        sources_ref="meta/platform_index.json#/sources",
        mode=mode,
        reencoded=resized,
        color_validation="passed",
    )
    vid["publication"].pop("validation_ref", None)
    proto["hardware"].update(robot_model="test_rig", firmware="1.0", calibration_version="calib-1")
    proto["compatibility"]["loader_version"] = "fixture-1"
    # 按瘦身规范：不在训练包内塞入 CI 校验报告文件
    proto["integrity"] = dict(
        validation_profile="native_indexed_v2",
        manifest="meta/platform_manifest.json",
    )

    s = dict(
        source_episode_uid=UID,
        camera_id=CAM,
        feature_key=RGB,
        source_video_index=0,
        media_segment_index=0,
        source_topic=camtopic,
        video_path=vpath,
        frame_index_path=srcrel,
        time_base_num=1,
        time_base_den=1000,
        capture_origin_ns=BASE,
        pts_origin=0,
        pts_rounding="nearest_ties_to_even",
        frame_count=6,
        native_rate_hz=25,
        sampling_period_ns=STEP,
        period_source="nominal_config",
        capture_time_range_ns=[BASE, BASE + 6 * STEP],
        publication=dict(
            source_size=[w, h],
            output_size=[ow, oh],
            mode=mode,
            reencoded=resized,
            resize_filter="bilinear" if resized else None,
        ),
    )

    features = {
        k: dict(dtype=t, shape=[1], names=None)
        for k, t in (
            ("index", "int64"),
            ("episode_index", "int64"),
            ("frame_index", "int64"),
            ("task_index", "int64"),
            ("timestamp", "float32"),
            ("source_timestamp_ns", "int64"),
        )
    }
    for name, spec in [("observation.state", "state_spec"), ("action", "action_spec")]:
        features[name] = dict(dtype="float32", shape=[2], names=[x["name"] for x in proto[spec]])
    features[RGB] = dict(dtype="video", shape=[oh, ow, 3], names=["height", "width", "channel"])
    if depth:
        features["observation.depths.head"] = dict(
            dtype="uint16", shape=[2, 3], names=["height", "width"]
        )

    dtype = np.dtype([(k, "<" + v) for k, v in MAP_TYPES.items()])
    es = []
    children = []
    segments = []
    stats = []
    for ix, start in [(0, 0), (1, 4)]:
        ep = f"episode_{ix:06d}"
        path = f"data/chunk-000/{ep}.parquet"
        mp = f"indices/episodes/{ep}/{CAM}/row_to_frame.npy"
        entry = dict(
            episode_index=ix,
            episode_uid=f"child-{ix}",
            source_episode_uid=UID,
            parquet_path=path,
            length=2,
            global_index_start=2 * ix,
            source_reference_row_start=start,
            source_reference_row_end_exclusive=start + 2,
            timestamp_origin_ns=BASE + start * STEP,
            source_time_range_ns=[BASE + start * STEP, BASE + (start + 2) * STEP],
            maps=[
                dict(
                    camera_id=CAM,
                    source_ref={
                        k: s[k] for k in ("source_episode_uid", "camera_id", "media_segment_index")
                    },
                    path=mp,
                    rows=2,
                    max_abs_delta_ns=0,
                    dtype_ref="mapping_dtypes.row_to_frame_v2",
                )
            ],
        )
        children.append(entry)
        seg = dict(
            kind="segment",
            episode_index=ix,
            episode_uid=f"child-{ix}",
            source_episode_uid=UID,
            source_reference_rows=[start, start + 2],
            source_time_range_ns=entry["source_time_range_ns"],
        )
        segments.append(seg)
        es.append(dict(episode_index=ix, length=2, tasks=["pick a fruit"]))
        stats.append(
            dict(
                episode_index=ix,
                stats={
                    f: {"count": [4 if f == "action" else 2]} for f in (RGB, *proto["numeric_sources"])
                },
            )
        )
        for feature, indices in (
            ("observation.state", range(start, start + 2)),
            ("action", range(start * 2, (start + 2) * 2)),
        ):
            vectors = np.array([[i, i + 1] for i in indices], dtype=np.float64)
            stats[-1]["stats"][feature].update(
                min=vectors.min(axis=0).tolist(),
                max=vectors.max(axis=0).tolist(),
                mean=vectors.mean(axis=0).tolist(),
                std=vectors.std(axis=0).tolist(),
            )
        arr = np.zeros(2, dtype=dtype)
        rows = []
        for j in range(2):
            i = start + j
            rows.append(
                dict(
                    index=ix * 2 + j,
                    episode_index=ix,
                    frame_index=j,
                    task_index=0,
                    timestamp=j * STEP / 1e9,
                    source_timestamp_ns=BASE + i * STEP,
                    **{"observation.state": [float(i), float(i + 1)], "action": None},
                )
            )
            arr[j] = (j, i, i * 40, 0, BASE + i * STEP, 0, STEP)
        (root / mp).parent.mkdir(parents=True)
        np.save(root / mp, arr)
        write_table(
            root / path,
            rows,
            pa.schema(
                {
                    k: (
                        pa.list_(pa.float32())
                        if k in ("action", "observation.state")
                        else pa.float32()
                        if k == "timestamp"
                        else pa.int64()
                    )
                    for k in rows[0]
                }
            ),
        )
    segments.append(
        dict(
            kind="excluded",
            source_episode_uid=UID,
            source_reference_rows=[2, 4],
            gap_start_ns=BASE + 2 * STEP,
            gap_end_ns=BASE + 4 * STEP,
            reason="fixture event",
            affected_stream_ids=["command"],
            camera_ids=[],
            last_valid_reference_sample=1,
            next_valid_reference_sample=4,
        )
    )
    dump(
        meta / "info.json",
        dict(
            codebase_version="v2.1",
            fps=25,
            total_episodes=2,
            total_frames=4,
            total_tasks=1,
            total_videos=1,
            chunks_size=1000,
            features=features,
            data_path="data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
            video_path="videos/chunk-{episode_chunk:03d}/{video_key}/episode_{source_video_index:06d}_part_{media_segment_index:06d}.mp4",
        ),
    )
    lines(meta / "episodes.jsonl", es)
    lines(meta / "tasks.jsonl", [dict(task_index=0, task="pick a fruit")])
    lines(meta / "episodes_stats.jsonl", stats)
    lines(meta / "platform_segments.jsonl", segments)
    dump(meta / "platform_protocol.json", proto)
    dump(
        meta / "platform_index.json",
        dict(
            schema_version=2,
            sources=[s],
            training_episodes=children,
            numeric_streams=num,
            global_max_abs_delta_ns=0,
            mapping_dtypes={"row_to_frame_v2": dtype.descr},
        ),
    )
    seal(root)
    return root, archive
