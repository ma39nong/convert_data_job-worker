"""Regression tests for recorder-conformance v2 (Foxglove RGB, three-tier assets, MCAP-native timing)."""
import hashlib
import json
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import yaml
from mcap.writer import Writer
from mcap_ros2._dynamic import serialize_dynamic

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_checks
from conformance import report, rvl
from conformance.checks import container, depth, identity, metadata, scenarios, structure, tactile, timing, video
from conformance.episode import COMPRESSED_IMAGE_TYPE, IMAGE_TYPE, RGB_TYPE
from conformance.h264 import StreamSummary
from conformance.model import CheckResult, RunContext, Severity, Status
from conformance.scan import EpisodeScan

DEPTH = "/devices/rig/cameras/head/depth/image_raw/compressedDepth"
RGB = "/devices/rig/cameras/head/color/image_h264"
TACTILE = "/devices/rig/tactile/finger_l/field/dist_force"
CLOCK = "/recording/clock_mapping"
EVENTS = "/recording/events"

DEFS = {
    RGB_TYPE: """builtin_interfaces/Time timestamp
string frame_id
uint8[] data
string format
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
""",
    COMPRESSED_IMAGE_TYPE: """std_msgs/Header header
string format
uint8[] data
================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
""",
    IMAGE_TYPE: """std_msgs/Header header
uint32 height
uint32 width
string encoding
uint8 is_bigendian
uint32 step
uint8[] data
================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
""",
    "std_msgs/msg/String": """string data
""",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Regressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session = self.root / "pick_place" / "2026-11-25" / "sess_01"
        self.shared = self.session / "_shared"
        self.ep = self.session / "ep_001"
        self.models = self.root / "assets" / "models" / "arm_v1"
        for d in (
            self.shared / "configs",
            self.shared / "calibration",
            self.ep,
            self.models / "meshes",
        ):
            d.mkdir(parents=True, exist_ok=True)
        (self.shared / "devices.yaml").write_text("devices: []\n")
        (self.shared / "configs" / "clock_mapping.yaml").write_text("rounding: nearest\n")
        (self.shared / "configs" / "encoder.yaml").write_text("preset: medium\n")
        (self.models / "meshes" / "link.stl").write_bytes(b"solid\n")
        (self.models / "arm.urdf").write_text(
            '<robot name="arm"><link name="base"><visual><geometry><mesh filename="meshes/link.stl"/>'
            '</geometry></visual></link></robot>\n'
        )
        (self.ep / "episode.json").write_text(json.dumps({
            "schema_version": "2.0",
            "episode_id": "ep_001",
            "episode_uid": "uid-001",
            "session_id": "sess_01",
            "recording_id": "rec-001",
            "task_id": "pick",
            "task_description": "pick cup",
            "task_result": "success",
            "source_type": "teleop",
            "source_id": "op_1",
            "start_time_ns": 1000,
            "end_time_ns": 5000,
            "end_reason": "normal",
            "recorder": {"name": "rec", "version": "2.0.0", "commit": "abc123"},
            "assets": {
                "model_ref": {"path": "../../../../assets/models/arm_v1"},
                "calibration_ref": {"path": "../_shared/calibration"},
                "devices_ref": {"path": "../_shared/devices.yaml", "sha256": _sha256(self.shared / "devices.yaml")},
                "config_ref": {"path": "../_shared/configs"},
            },
        }))
        self.target = {"target": {"recorder": {"name": "rec", "version": "2.0.0", "commit": "abc123"}}}
        self.run = {"run_id": "normal", "scenario": "S1", "episode_dir": str(self.ep)}

    def ctx(self, scenario: str = "S1"):
        run = dict(self.run, scenario=scenario)
        return RunContext("normal", scenario, self.ep, self.target, run)

    def write_mcap(self, filename: str = "data.mcap", *, with_bad_stamp: bool = False,
                   with_tactile_bad: bool = False, with_bad_clock_json: bool = False,
                   with_deprecated_custom: bool = False):
        path = self.ep / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            writer = Writer(handle)
            writer.start(profile="ros2")
            sids = {name: writer.register_schema(name, "ros2msg", schema.encode()) for name, schema in DEFS.items()}
            encs = {name: serialize_dynamic(name, schema)[name] for name, schema in DEFS.items()}
            ch_rgb = writer.register_channel(RGB, "cdr", sids[RGB_TYPE])
            ch_depth = writer.register_channel(DEPTH, "cdr", sids[COMPRESSED_IMAGE_TYPE])
            ch_tac = writer.register_channel(TACTILE, "cdr", sids[IMAGE_TYPE])
            ch_clk = writer.register_channel(CLOCK, "cdr", sids["std_msgs/msg/String"])
            if with_deprecated_custom:
                bad_sid = writer.register_schema("robot_data_msgs/msg/LegacyDummy", "ros2msg", b"string x\n")
                writer.register_channel("/legacy/dummy", "cdr", bad_sid)

            for i in range(2):
                pub = 1_000_000_000 + i * 33_000_000
                log = pub + 1_000_000
                st_ns = pub + (999 if with_bad_stamp and i == 1 else 0)
                rgb_msg = {
                    "timestamp": {"sec": st_ns // 1_000_000_000, "nanosec": st_ns % 1_000_000_000},
                    "frame_id": "head_optical",
                    "data": b"\x00\x00\x00\x01\x65\x88",
                    "format": "h264",
                }
                depth_msg = {
                    "header": {"stamp": {"sec": pub // 1_000_000_000, "nanosec": pub % 1_000_000_000}, "frame_id": "head"},
                    "format": "16UC1; compressedDepth rvl",
                    "data": struct.pack("<iffIII", 0, 0, 0, 2, 1, 0x20000000),
                }
                # 2x2 32FC3: width=2, height=2, step=2*3*4=24, data=48 bytes
                tac_data = b"\x00" * (12 if with_tactile_bad else 48)
                tac_msg = {
                    "header": {"stamp": {"sec": pub // 1_000_000_000, "nanosec": pub % 1_000_000_000}, "frame_id": "finger_l"},
                    "height": 2,
                    "width": 2,
                    "encoding": "32FC3",
                    "is_bigendian": 0,
                    "step": 24,
                    "data": tac_data,
                }
                writer.add_message(ch_rgb, log, encs[RGB_TYPE](rgb_msg), pub)
                writer.add_message(ch_depth, log, encs[COMPRESSED_IMAGE_TYPE](depth_msg), pub)
                writer.add_message(ch_tac, log, encs[IMAGE_TYPE](tac_msg), pub)

            clk_payload = "{bad json" if with_bad_clock_json else json.dumps({
                "source_clock_id": "cam_head",
                "method": "ptp",
                "valid_from_ns": 1_000_000_000,
                "raw_reference": 1_000_000_000,
                "unix_reference_ns": 1_000_000_000,
                "scale_ns_per_tick": 1.0,
                "sync_state": "locked",
                "uncertainty_ns": 5000,
            })
            writer.add_message(ch_clk, 1_000_000_000, encs["std_msgs/msg/String"]({"data": clk_payload}), 1_000_000_000)
            writer.finish()
        return path
    def test_three_tier_layout_single_mcap_and_shared_assets(self):
        self.write_mcap("data.mcap")
        (self.shared / "devices.yaml").write_text(yaml.safe_dump({
            "devices": [{
                "device_id": "rig",
                "model_ref": "../../../../assets/models/arm_v1/arm.urdf",
                "channels": [
                    {"topic": RGB, "type": RGB_TYPE, "recording": "enabled", "role": "head", "crf": 18,
                     "width": 640, "height": 480},
                    {"topic": TACTILE, "type": IMAGE_TYPE, "recording": "enabled",
                     "encoding": "32FC3", "width": 2, "height": 2,
                     "component_names": ["fx", "fy", "fz"], "component_units": ["N", "N", "N"]},
                ],
            }]
        }))
        # refresh devices_ref sha256 in episode.json
        ep_doc = json.loads((self.ep / "episode.json").read_text())
        ep_doc["assets"]["devices_ref"]["sha256"] = _sha256(self.shared / "devices.yaml")
        (self.ep / "episode.json").write_text(json.dumps(ep_doc))
        for fname in ("metadata.yaml", "manifest.json", "channel_stats.json", "checksums.sha256"):
            (self.ep / fname).write_text("{}" if fname.endswith(".json") else "a: 1\n")

        self.assertEqual(structure.required_layout(self.ctx()).status, Status.PASS)
        self.assertEqual(structure.episode_fields(self.ctx()).status, Status.PASS)
        self.assertEqual(structure.internal_references(self.ctx()).status, Status.PASS)

        # ID-002 resolves _shared/devices.yaml
        self.target["target"]["config_files"] = [
            {"path": "_shared/devices.yaml", "sha256": _sha256(self.shared / "devices.yaml")}
        ]
        self.assertEqual(identity.config_hashes(self.ctx()).status, Status.PASS)

        # Tamper devices.yaml -> ST-006 catches assets.devices_ref.sha256 mismatch
        (self.shared / "devices.yaml").write_text("devices: []\n")
        self.assertEqual(structure.internal_references(self.ctx()).status, Status.FAIL)

    def test_foxglove_rgb_zero_custom_msgs_and_mcap_native_timing(self):
        self.write_mcap("data.mcap")
        (self.ep / "events.jsonl").write_text(json.dumps({
            "event_id": "e1", "event_type": "mode_switch", "phase": "instant",
            "severity": "info", "stamp_ns": 1_000_000_000, "device_id": "rig",
            "topic": "/devices/rig/action/command", "error_code": "", "description": "teleop",
        }) + "\n")
        self.assertEqual(container.ros2_profile(self.ctx()).status, Status.PASS)
        self.assertEqual(timing.capture_time_consistency(self.ctx()).status, Status.PASS)
        self.assertEqual(timing.receive_time_validity(self.ctx()).status, Status.PASS)
        self.assertEqual(timing.clock_mapping_validity(self.ctx()).status, Status.PASS)
        self.assertEqual(tactile.tactile_arrays(self.ctx()).status, Status.PASS)
        self.assertEqual(video.annexb(self.ctx()).status, Status.PASS)

        # Stamp != publish_time on CompressedVideo triggers TM-001 failure
        self.write_mcap("data.mcap", with_bad_stamp=True)
        self.assertEqual(timing.capture_time_consistency(self.ctx()).status, Status.FAIL)

        # Bad tactile Image payload size triggers TC-001 failure
        self.write_mcap("data.mcap", with_tactile_bad=True)
        self.assertEqual(tactile.tactile_arrays(self.ctx()).status, Status.FAIL)

        # Malformed JSON on /recording/clock_mapping triggers TM-003 failure
        self.write_mcap("data.mcap", with_bad_clock_json=True)
        self.assertEqual(timing.clock_mapping_validity(self.ctx()).status, Status.FAIL)

        # Deprecated robot_data_msgs schema triggers MC-001 failure
        self.write_mcap("data.mcap", with_deprecated_custom=True)
        self.assertEqual(container.ros2_profile(self.ctx()).status, Status.FAIL)

    def test_dp003_excludes_tactile_32fc1_and_catches_quantized_depth(self):
        tactile_32fc1 = "/devices/rig/tactile/finger_l/field/pressure"
        float_depth_topic = "/devices/rig/cameras/head/depth/image_raw"
        (self.shared / "devices.yaml").write_text(yaml.safe_dump({
            "devices": [{
                "device_id": "rig",
                "channels": [
                    {"topic": tactile_32fc1, "type": IMAGE_TYPE, "recording": "enabled",
                     "encoding": "32FC1", "width": 2, "height": 2},
                ],
            }]
        }))
        path = self.ep / "data.mcap"
        with path.open("wb") as handle:
            writer = Writer(handle)
            writer.start(profile="ros2")
            sid = writer.register_schema(IMAGE_TYPE, "ros2msg", DEFS[IMAGE_TYPE].encode())
            enc = serialize_dynamic(IMAGE_TYPE, DEFS[IMAGE_TYPE])[IMAGE_TYPE]
            ch = writer.register_channel(tactile_32fc1, "cdr", sid)
            msg = {
                "header": {"stamp": {"sec": 1, "nanosec": 0}, "frame_id": "finger_l"},
                "height": 2, "width": 2, "encoding": "32FC1", "is_bigendian": 0,
                "step": 8, "data": b"\x00" * 16,
            }
            writer.add_message(ch, 1_000_000_000, enc(msg), 1_000_000_000)
            writer.finish()
        # Tactile 32FC1 must NOT be misclassified into DP-003; TC-001 validates it instead
        self.assertEqual(depth.float_depth(self.ctx()).status, Status.PASS)
        self.assertEqual(tactile.tactile_arrays(self.ctx()).status, Status.PASS)

        # Real camera float depth quantized to 16UC1 still triggers DP-003 failure
        (self.shared / "devices.yaml").write_text(yaml.safe_dump({
            "devices": [{
                "device_id": "rig",
                "channels": [
                    {"topic": tactile_32fc1, "type": IMAGE_TYPE, "recording": "enabled",
                     "encoding": "32FC1", "width": 2, "height": 2},
                    {"topic": float_depth_topic, "type": IMAGE_TYPE, "recording": "enabled",
                     "encoding": "32FC1", "width": 2, "height": 2},
                ],
            }]
        }))
        with path.open("wb") as handle:
            writer = Writer(handle)
            writer.start(profile="ros2")
            sid = writer.register_schema(IMAGE_TYPE, "ros2msg", DEFS[IMAGE_TYPE].encode())
            enc = serialize_dynamic(IMAGE_TYPE, DEFS[IMAGE_TYPE])[IMAGE_TYPE]
            ch_t = writer.register_channel(tactile_32fc1, "cdr", sid)
            ch_d = writer.register_channel(float_depth_topic, "cdr", sid)
            writer.add_message(ch_t, 1_000_000_000, enc({
                "header": {"stamp": {"sec": 1, "nanosec": 0}, "frame_id": "finger_l"},
                "height": 2, "width": 2, "encoding": "32FC1", "is_bigendian": 0,
                "step": 8, "data": b"\x00" * 16,
            }), 1_000_000_000)
            writer.add_message(ch_d, 1_000_000_000, enc({
                "header": {"stamp": {"sec": 1, "nanosec": 0}, "frame_id": "head"},
                "height": 2, "width": 2, "encoding": "16UC1", "is_bigendian": 0,
                "step": 4, "data": b"\x00" * 8,
            }), 1_000_000_000)
            writer.finish()
        res = depth.float_depth(self.ctx())
        self.assertEqual(res.status, Status.FAIL)
        self.assertIn(float_depth_topic, res.evidence["problems"])
        self.assertNotIn(tactile_32fc1, res.evidence["problems"])
    def test_vd005_objective_stream_attrs_no_distro_lock(self):
        (self.shared / "devices.yaml").write_text(yaml.safe_dump({
            "devices": [{
                "device_id": "rig",
                "channels": [{
                    "topic": RGB, "type": RGB_TYPE, "recording": "enabled",
                    "role": "head", "crf": 18, "width": 640, "height": 480,
                }],
            }]
        }))
        summary = StreamSummary(RGB)
        summary.frames.append(SimpleNamespace(index=0, file="data.mcap", log_time=100, is_idr=True))
        summary.sps_variants.append((0, {"width": 640, "height": 480, "chroma_format_idc": 1,
                                         "bit_depth_luma": 8, "bit_depth_chroma": 8}))
        summary.x264_variants.append((0, "core 164 r3108", {
            "keyint": "30", "scenecut": "0", "bframes": "0", "rc": "crf", "crf": "18.0", "psy_rd": "1.00:0.00",
        }))
        self.target["encoding_policy"] = {"gop_frames": 30, "expected_psy_rd": "1.00:0.00"}

        # Passes WITHOUT target.encoder.ffmpeg_version / x264_core / preset_fingerprint
        ctx = self.ctx()
        ctx.cache["scan"] = EpisodeScan(video={RGB: summary})
        self.assertEqual(video.x264_parameters(ctx).status, Status.PASS)

        # Still FAILS if native width/height mismatches SPS
        summary.sps_variants[0] = (0, {"width": 320, "height": 240, "chroma_format_idc": 1,
                                       "bit_depth_luma": 8, "bit_depth_chroma": 8})
        ctx = self.ctx()
        ctx.cache["scan"] = EpisodeScan(video={RGB: summary})
        self.assertEqual(video.x264_parameters(ctx).status, Status.FAIL)

        # Still FAILS if x264 SEI is stripped
        summary.sps_variants[0] = (0, {"width": 640, "height": 480, "chroma_format_idc": 1,
                                       "bit_depth_luma": 8, "bit_depth_chroma": 8})
        summary.x264_variants.clear()
        ctx = self.ctx()
        ctx.cache["scan"] = EpisodeScan(video={RGB: summary})
        self.assertEqual(video.x264_parameters(ctx).status, Status.FAIL)

    def test_vd007_topic_stats_without_sample_index_or_sequence_gap(self):
        summary = StreamSummary(RGB)
        summary.frames.extend([SimpleNamespace(index=i, file="data.mcap", log_time=100 + i) for i in range(3)])
        (self.ep / "channel_stats.json").write_text(json.dumps({
            "streams": [{
                "topic": RGB, "message_count": 3, "dropped_frames": 2,
                "encode_errors": 0, "decode_errors": 0, "actual_rate_hz": 30.0,
            }]
        }))
        ctx = self.ctx()
        ctx.cache["scan"] = EpisodeScan(
            video={RGB: summary},
            ffprobe={RGB: {"decoded_frames": 3, "fed_frames": 3, "error_lines": 0, "error_samples": []}},
        )
        # Passes even with dropped_frames=2 and NO sequence_gap events or sample_index.parquet
        self.assertEqual(video.frame_counts(ctx).status, Status.PASS)

    def test_dp002_advisory_default_pass_and_optional_spotcheck_and_rvl_unit(self):
        self.write_mcap("data.mcap")
        # Default without depth_raw_dir passes as advisory
        self.assertEqual(run_checks.REGISTRY["DP-002"].severity, Severity.ADVISORY)
        self.assertEqual(depth.rvl_lossless_spotcheck(self.ctx()).status, Status.PASS)

        # Offline RVL decoder unit verification
        payload = struct.pack("<iffIII", 0, 0, 0, 2, 1, 0x20000000)
        head, img = rvl.decode_payload(payload)
        self.assertEqual((head["cols"], head["rows"]), (2, 1))
        self.assertTrue(np.array_equal(img, np.zeros((1, 2), dtype=np.uint16)))

        # Optional spot-check with reference.depth_raw_dir
        refs = self.root / "refs" / "head"
        refs.mkdir(parents=True)
        np.save(refs / "0.npy", np.zeros((1, 2), dtype=np.uint16))
        self.run["reference"] = {"depth_raw_dir": str(refs.parent)}
        self.assertEqual(depth.rvl_lossless_spotcheck(self.ctx()).status, Status.PASS)

        np.save(refs / "0.npy", np.ones((1, 2), dtype=np.uint16))
        self.assertEqual(depth.rvl_lossless_spotcheck(self.ctx()).status, Status.FAIL)

    def test_metadata_counts_and_single_mcap(self):
        self.write_mcap("data.mcap")
        (self.ep / "metadata.yaml").write_text(yaml.safe_dump({
            "rosbag2_bagfile_information": {
                "storage_identifier": "mcap",
                "compression_format": "",
                "compression_mode": "",
                "relative_file_paths": ["data.mcap"],
                "message_count": 7,
                "topics_with_message_count": [
                    {"topic_metadata": {"name": RGB}, "message_count": 2},
                    {"topic_metadata": {"name": DEPTH}, "message_count": 2},
                    {"topic_metadata": {"name": TACTILE}, "message_count": 2},
                    {"topic_metadata": {"name": CLOCK}, "message_count": 1},
                ],
                "files": [{"path": "data.mcap", "message_count": 7}],
            }
        }))
        self.assertEqual(container.rosbag2_metadata(self.ctx()).status, Status.PASS)

    def test_default_required_scenarios_s1_only_and_optional_s2_s3_s4(self):
        self.assertEqual(run_checks.DEFAULT_REQUIRED, ["S1"])
        self.assertEqual(len(run_checks.REGISTRY), 30)
        runs = [{"run_id": "s1", "scenario": "S1"}]
        passed = [CheckResult("ID-001", "identity", "s1", "S1", Severity.BLOCKING,
                              True, "spec", Status.PASS, "ok", {})]
        # Certified with S1 only (S2/S3/S4 are optional, no waiver needed)
        self.assertEqual(report.compute_verdict(passed, runs, run_checks.DEFAULT_REQUIRED, False)["result"], "certified")

        # Optional S3/S4 failure does not block certification when only S1 is required
        opt_runs = runs + [{"run_id": "s4", "scenario": "S4"}]
        opt_results = passed + [CheckResult("SC-S4-001", "disconnect", "s4", "S4", Severity.BLOCKING,
                                            False, "spec", Status.FAIL, "optional fail", {})]
        verdict_opt = report.compute_verdict(opt_results, opt_runs, run_checks.DEFAULT_REQUIRED, False)
        self.assertEqual(verdict_opt["result"], "certified")
        self.assertEqual(verdict_opt["advisory_fail"], 1)

        # Removing default S1 without waiver marks S1 unwaived -> incomplete
        target_file, runs_file, out = self.root / "target.yaml", self.root / "runs.yaml", self.root / "out"
        self.target["required_scenarios"] = ["S2"]
        target_file.write_text(yaml.safe_dump(self.target))
        runs_file.write_text(yaml.safe_dump({"runs": [self.run]}))
        args = SimpleNamespace(target=target_file, runs=runs_file, out=out, only=["ID-001"])
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(run_checks.cmd_check(args), 2)
            saved = json.loads((out / "report.json").read_text())
            self.assertEqual(saved["verdict"]["unwaived_scenarios"], ["S1"])
            for opt in ("S2", "S3", "S4"):
                self.assertNotIn(opt, saved["verdict"]["unwaived_scenarios"])

    def test_s4_disconnect_without_sample_index(self):
        (self.ep / "manifest.json").write_text(json.dumps({"status": "complete", "files": []}))
        self.target["event_types"] = {"unavailable": ["channel_unavailable"]}
        self.target["scenario_params"] = {
            "S4": {"event_time_tolerance_s": 5, "baseline_window_s": 10, "min_rate_ratio": 0.8}
        }
        t0 = 1_700_000_020_000_000_000
        t1 = 1_700_000_040_000_000_000
        self.run["events"] = [
            {"type": "unplug", "device_id": "rig", "sensor_id": "head", "at_utc": t0},
            {"type": "replug", "device_id": "rig", "sensor_id": "head", "at_utc": t1},
        ]
        # Build synthetic EpisodeScan with RGB frames before unplug & IDR after replug, plus steady tactile channel
        from array import array
        from conformance.scan import ChannelInfo, FileScan
        fs = FileScan(name="data.mcap", path=self.ep / "data.mcap")
        fs.channels[1] = ChannelInfo("data.mcap", 1, RGB, "cdr", "foxglove_msgs/CompressedVideo", "ros2msg", b"", "rgb", True)
        fs.channels[2] = ChannelInfo("data.mcap", 2, TACTILE, "cdr", "sensor_msgs/Image", "ros2msg", b"", "tactile_image", True)
        rgb_times = [t0 - i * 1_000_000_000 for i in range(5, 0, -1)] + [t1 + i * 1_000_000_000 for i in range(1, 6)]
        tac_times = [t0 - 10_000_000_000 + i * 1_000_000_000 for i in range(45)]
        summary = StreamSummary(RGB)
        for i, lt in enumerate(rgb_times):
            summary.frames.append(SimpleNamespace(index=i, file="data.mcap", log_time=lt,
                                                  is_idr=(i in (0, 5)), params_before_vcl=(i in (0, 5))))
        scan = EpisodeScan(
            files=[fs],
            log_times={("data.mcap", 1): array("q", rgb_times), ("data.mcap", 2): array("q", tac_times)},
            video={RGB: summary},
            events=[
                {"event_id": "ev1", "event_type": "channel_unavailable", "phase": "start",
                 "topic": RGB, "device_id": "rig", "stamp_ns": t0, "log_time": t0},
                {"event_id": "ev1", "event_type": "channel_unavailable", "phase": "end",
                 "topic": RGB, "device_id": "rig", "stamp_ns": t1, "log_time": t1},
            ],
        )
        ctx = self.ctx("S4")
        ctx.cache["scan"] = scan
        self.assertEqual(scenarios.disconnect(ctx).status, Status.PASS)

        # If reconnect frame is NOT an IDR -> FAIL
        summary.frames[5] = SimpleNamespace(index=5, file="data.mcap", log_time=rgb_times[5],
                                            is_idr=False, params_before_vcl=False)
        self.assertEqual(scenarios.disconnect(ctx).status, Status.FAIL)


    def test_md002_aux_camera_default_crf16_18(self):
        aux_topic = "/devices/rig/cameras/chest/color/image_h264"
        for crf, want in ((18, Status.PASS), (16, Status.PASS), (23, Status.FAIL), (20, Status.FAIL)):
            (self.shared / "devices.yaml").write_text(yaml.safe_dump({
                "devices": [{
                    "device_id": "rig",
                    "channels": [{
                        "topic": aux_topic, "type": RGB_TYPE, "recording": "enabled",
                        "role": "aux_chest", "crf": crf, "width": 640, "height": 480,
                    }],
                }]
            }))
            self.assertEqual(metadata.rgb_role_and_crf(self.ctx()).status, want, f"aux crf={crf}")

if __name__ == "__main__":
    unittest.main()
