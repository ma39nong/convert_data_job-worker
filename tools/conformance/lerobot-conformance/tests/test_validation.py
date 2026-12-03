"""End-to-end checks use actual Parquet, AVC/MP4 and ROS 2 MCAP in temporary directories."""

import io
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from fixture import BASE, CAM, STEP, cli, dump, enc, lines, make_fixture, seal
from common import Audit
from media import published_size
from mp4 import boxes
from remux import relative_pts_error


def load(path):
    return json.loads(path.read_text())


def rewrite_table(path, transform):
    table = pq.read_table(path)
    rows = table.to_pylist()
    transform(rows)
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)


class PublicationChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.base.cleanup)
        work = Path(cls.base.name)
        cls.copy, cls.source = make_fixture(work / "master")
        cls.scaled, cls.large = make_fixture(work / "scaled", resized=True)

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.work = Path(self.scratch.name)
        self.package = self.work / "publication"
        shutil.copytree(self.copy, self.package)
        self.index_path = self.package / "meta/platform_index.json"
        self.protocol_path = self.package / "meta/platform_protocol.json"

    def check(self, code=0, rule=None, archive=True, extra=(), package=None):
        args = [
            sys.executable,
            "-B",
            str(SCRIPTS / "check_lerobot.py"),
            str(package or self.package),
            *map(str, extra),
        ]
        if archive:
            args += ["--archive", str(self.source if archive is True else archive)]
        proc = subprocess.run(args, capture_output=True, text=True)
        try:
            result = json.loads(proc.stdout)
        except ValueError:
            self.fail(f"退出 {proc.returncode}: {proc.stdout} {proc.stderr}")
        issues = {k: v for k, v in result["rules"].items() if v["examples"]}
        self.assertEqual(proc.returncode, code, issues)
        self.assertEqual(result["result"], {0: "pass", 1: "fail", 2: "unverified"}[code], issues)
        self.assertNotIn("tool.runtime", result["rules"], issues)
        if rule:
            self.assertGreater(
                result["rules"][rule]["counts"].get({0: "pass", 1: "fail", 2: "unverified"}[code], 0),
                0,
                issues,
            )
        return result

    def test_remux_source_and_shared_media(self):
        report = self.check(0, "SC-S7-001")
        metrics = report["metrics"]
        self.assertEqual(report["post_conversion"], {
            "check_id": "SC-S7-001", "status": "pass", "remux_segments": 1,
            "resize_transcode_segments": 0, "unknown_mode_segments": 0,
        })
        self.assertEqual(report["rules"]["SC-S7-001"]["counts"], {"pass": 1})
        self.assertEqual(metrics["max_remux_pts_deviation_ticks"], 0)
        self.assertEqual(
            (
                metrics["source_remux_frames"],
                metrics["source_depth_frames"],
                metrics["source_cdr_samples"],
            ),
            (6, 6, 18),
        )
        self.assertEqual(
            (metrics["decoded_videos"], metrics["parquet_rows_checked"], metrics["mapped_rows_checked"]),
            (1, 4, 4),
        )

    def test_resize_source_objective_verification(self):
        r = self.check(package=self.scaled, archive=self.large)
        self.assertEqual(r["metrics"]["verified_resize_frames"], 6)
        self.assertEqual(r["post_conversion"]["status"], "not_applicable")
        self.assertEqual(r["post_conversion"]["resize_transcode_segments"], 1)
        self.assertNotIn("SC-S7-001", r["rules"])

    def test_geometry_landscape_portrait_and_ties(self):
        examples = {
            (848, 530): (640, 400),
            (1920, 1080): (640, 360),
            (1080, 1920): (360, 640),
            (640, 480): (640, 480),
            (320, 240): (320, 240),
            (1280, 802): (640, 400),
            (1280, 806): (640, 404),
            (1280, 2): (640, 2),
        }
        for size, want in examples.items():
            self.assertEqual(published_size(size), want)

    def test_missing_mother(self):
        r = self.check(2, "source.archive", archive=False)
        self.assertEqual(r["post_conversion"]["status"], "unverified")
        self.assertEqual(r["rules"]["SC-S7-001"]["counts"], {"unverified": 1})

    def test_remux_different_payload_with_matching_timestamps(self):
        movie = self.package / load(self.index_path)["sources"][0]["video_path"]
        raw = self.work / "different.h264"
        cli(["-f", "lavfi", "-i", "color=black:size=80x48:rate=25", "-frames:v", "6",
             *enc(), str(raw)])
        cli(["-r", "25", "-f", "h264", "-i", str(raw), "-c:v", "copy", "-video_track_timescale",
             "1000", "-movflags", "+write_colr", str(movie)])
        seal(self.package)
        r = self.check(1, "SC-S7-001")
        self.assertEqual(r["post_conversion"]["status"], "fail")
        self.assertEqual(r["rules"]["video.source"]["counts"], {"pass": 1})
        self.assertEqual(r["rules"]["video.colour"]["counts"], {"pass": 1})
        self.assertIn("VCL", r["rules"]["source.rgb"]["examples"][0]["detail"])

    def test_remux_zero_last_duration(self):
        movie = self.package / load(self.index_path)["sources"][0]["video_path"]
        buf = bytearray(movie.read_bytes())
        source = io.BytesIO(buf)
        lo, hi = 0, len(buf)
        ancestors = []
        for wanted in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stts"):
            lo, hi = next((a, b) for name, a, b in boxes(source, lo, hi) if name == wanted)
            ancestors.append(lo - 8)
        self.assertEqual(struct.unpack_from(">III", buf, lo + 4), (1, 6, 40))
        struct.pack_into(">II", buf, lo + 4, 2, 5)
        for pos in ancestors:
            old_size = struct.unpack_from(">I", buf, pos)[0]
            struct.pack_into(">I", buf, pos, old_size + 8)
        buf[hi:hi] = struct.pack(">II", 1, 0)
        movie.write_bytes(buf)
        seal(self.package)
        r = self.check(1, "SC-S7-001")
        self.assertEqual(r["rules"]["video.remux_timing"]["counts"], {"fail": 1})

    def test_remux_relative_pts_in_track_ticks(self):
        epoch = 1_800_000_000_000_000_000
        origin = 9_000_000_000_000_000
        pts = [origin, origin + 40]
        for delta, expected in ((0, 0), (1_000_000, 1), (1_000_001, Fraction(1_000_001, 1_000_000))):
            with self.subTest(delta=delta):
                self.assertEqual(relative_pts_error(pts, [epoch, epoch + 40_000_000 + delta],
                                                      Fraction(1, 1000)), expected)

    def test_remux_actual_clock_drift_over_one_tick(self):
        ix = load(self.index_path)
        s = ix["sources"][0]
        movie = self.package / s["video_path"]
        data = bytearray(movie.read_bytes())
        stts = data.index(b"stts") + 4
        self.assertEqual(struct.unpack_from(">III", data, stts + 4), (1, 6, 40))
        struct.pack_into(">I", data, stts + 12, 41)
        movie.write_bytes(data)
        # The MP4 and its own index agree. The independent archive clock reveals the drift.
        def drift(rows):
            for i, row in enumerate(rows):
                row["pts"] = 41 * i
        rewrite_table(self.package / s["frame_index_path"], drift)
        s["pts_rounding"] = "unspecified_device_rule"
        dump(self.index_path, ix)
        seal(self.package)
        r = self.check(1, "SC-S7-001")
        self.assertEqual(r["metrics"]["max_remux_pts_deviation_ticks"], 5)
        self.assertIn("母版采集时间", r["rules"]["source.rgb"]["examples"][0]["detail"])

    def test_undeclared_movie_cannot_give_complete_s7(self):
        movie = self.package / load(self.index_path)["sources"][0]["video_path"]
        shutil.copyfile(movie, movie.with_name("unindexed.mp4"))
        seal(self.package)
        r = self.check(1, "video.inventory")
        self.assertEqual(r["post_conversion"]["status"], "unverified")
        self.assertEqual(r["post_conversion"]["unknown_mode_segments"], 1)

    def test_mixed_segments_keep_stream_coverage_scoped_to_each_mother(self):
        audit = Audit(self.work)
        audit.profile = "native_indexed_v2"
        sources = [
            dict(video_path=uid + ".mp4", frame_index_path=uid + ".parquet", source_episode_uid=uid,
                 source_topic="cam0", publication=dict(mode=mode, source_size=size))
            for uid, mode, size in (("a", "remux", [80, 48]), ("b", "remux", [80, 48]),
                                    ("c", "resize_transcode", [848, 530]))
        ]
        audit.remux.expect(sources, {s["video_path"] for s in sources})
        for s in sources[:2]:
            for rule in ("video.source", "video.colour", "source.rgb", "source.hardware", "video.remux_timing"):
                audit.record(rule, "pass", s["video_path"])
            uid = s["source_episode_uid"]
            audit.record("source.frame_coverage", "pass" if uid == "a" else "fail", (uid, "cam0"))
        audit.remux.confirm_resize("c.mp4")
        scope = audit.remux.finish(audit)
        self.assertEqual((scope["status"], scope["remux_segments"], scope["resize_transcode_segments"]), ("fail", 2, 1))
        self.assertEqual(audit.rules["SC-S7-001"]["counts"], {"pass": 1, "fail": 1})
        self.assertEqual(audit.rules["SC-S7-001"]["examples"][0]["location"], "b.mp4")

    def test_remux_missing_camera_colour_evidence(self):
        archive = self.work / "archive"
        shutil.copytree(self.source, archive)
        devices = load(archive / "devices.yaml")
        del devices["devices"][0]["channels"][0]["color"]
        dump(archive / "devices.yaml", devices)
        r = self.check(2, "SC-S7-001", archive=archive)
        self.assertEqual(r["rules"]["source.hardware"]["counts"], {"unverified": 1})
        devices["devices"][0]["channels"][0]["color"] = dict(range="limited", matrix="bt709", primaries="bt709")
        dump(archive / "devices.yaml", devices)
        r = self.check(2, "SC-S7-001", archive=archive)
        self.assertIn("transfer", r["rules"]["source.hardware"]["examples"][0]["detail"])
        devices["devices"][0]["channels"][0]["color"]["matrix"] = "bt470bg"
        dump(archive / "devices.yaml", devices)
        r = self.check(1, "SC-S7-001", archive=archive)
        self.assertIn("matrix", r["rules"]["source.hardware"]["examples"][0]["detail"])

    def test_fragmented_remux_checks_actual_trun_durations(self):
        movie = self.package / load(self.index_path)["sources"][0]["video_path"]
        fragmented = self.work / "fragmented.mp4"
        cli(["-i", str(movie), "-c:v", "copy", "-video_track_timescale", "1000", "-movflags",
             "+empty_moov+default_base_moof+frag_keyframe+write_colr", str(fragmented)])
        shutil.copyfile(fragmented, movie)
        seal(self.package)
        self.check(0, "SC-S7-001")  # positive default duration from tfhd
        original = fragmented.read_bytes()
        moof = original.index(b"moof") - 4
        traf = original.index(b"traf", moof) - 4
        trun = original.index(b"trun", traf) - 4
        flags, count, offset = struct.unpack_from(">III", original, trun + 8)
        self.assertEqual((flags, count), (0x205, 6))
        first = trun + 24
        sizes = struct.unpack_from(">6I", original, first)
        for last_duration in (40, 0):
            with self.subTest(last_duration=last_duration):
                buf = bytearray(original)
                for pos in (moof, traf, trun):
                    box_size = struct.unpack_from(">I", buf, pos)[0]
                    struct.pack_into(">I", buf, pos, box_size + 4 * count)
                struct.pack_into(">I", buf, trun + 8, flags | 0x100)
                struct.pack_into(">I", buf, trun + 16, offset + 4 * count)
                durations = [40] * (count - 1) + [last_duration]
                buf[first:first + 4 * count] = b"".join(struct.pack(">II", d, s) for d, s in zip(durations, sizes))
                movie.write_bytes(buf)
                seal(self.package)
                r = self.check(0 if last_duration else 1, "SC-S7-001")
                if not last_duration:
                    self.assertIn("trun", r["rules"]["video.remux_timing"]["examples"][0]["detail"])

    def test_wrong_branch(self):
        ix = load(self.index_path)
        ix["sources"][0]["publication"].update(mode="resize_transcode", reencoded=True)
        dump(self.index_path, ix)
        seal(self.package)
        self.check(1, "video.source")

    def test_resize_exemption_needs_physical_source_and_output_geometry(self):
        ix = load(self.index_path)
        ix["sources"][0]["publication"].update(mode="resize_transcode", reencoded=True,
                                               source_size=[848, 530], output_size=[640, 400])
        dump(self.index_path, ix)
        seal(self.package)
        r = self.check(1, "video.source")
        self.assertEqual(r["post_conversion"]["status"], "unverified")
        self.assertEqual(r["post_conversion"]["resize_transcode_segments"], 0)
        self.assertEqual(r["post_conversion"]["unknown_mode_segments"], 1)

    def test_wrong_index_timing(self):
        s = load(self.index_path)["sources"][0]
        rewrite_table(self.package / s["frame_index_path"], lambda rows: rows[2].update(pts=81))
        seal(self.package)
        self.check(1, "video.source")

    def test_map_wrong_source_frame(self):
        ep = load(self.index_path)["training_episodes"][0]
        path = self.package / ep["maps"][0]["path"]
        arr = np.load(path)
        arr["source_frame_index"][1] = 0
        np.save(path, arr)
        seal(self.package)
        self.check(1, "mapping.rows")

    def test_tie_resolves_to_earlier_and_half_is_inclusive(self):
        from types import SimpleNamespace
        from common import Audit
        from indexed import MAP_TYPES, row_map

        local = "indices/episodes/episode_000002/cam/row_to_frame.npy"
        path = self.work / local
        path.parent.mkdir(parents=True)
        dt = [(k, "<" + v) for k, v in MAP_TYPES.items()]
        arr = np.array([(0, 0, 0, 0, 0, -5, 10)], dtype=dt)
        np.save(path, arr)
        dump(self.work / "camera.json", dict(sampling_period_ns=10))
        s = dict(
            source_episode_uid="p",
            camera_id="cam",
            media_segment_index=0,
            sampling_period_ns=10,
            period_source="nominal_config",
            period_config_ref="camera.json",
        )
        ep = dict(source_episode_uid="p", episode_index=2, source_time_range_ns=[0, 11], length=1)
        m = dict(camera_id="cam", path=local, dtype=dt, rows=1, max_abs_delta_ns=5)
        source = (
            s,
            dict(capture_timestamp_ns=[0, 10], preceding_keyframe_index=[0, 0]),
            SimpleNamespace(pts=[0, 1]),
        )
        self.assertEqual(row_map(Audit(self.work), ep, m, source, [5], {}), 5)
        arr["source_frame_index"][0] = 1
        np.save(path, arr)
        with self.assertRaises(ValueError):
            row_map(Audit(self.work), ep, m, source, [5], {})

    def test_nominal_period_ref_has_wrong_value(self):
        ix = load(self.index_path)
        ix["sources"][0]["period_config_ref"] = "configs/camera.json"
        dump(self.index_path, ix)
        dump(self.package / "configs/camera.json", dict(sampling_period_ns=80_000_000))
        seal(self.package)
        self.check(1, "timing.period")

    def vfr(self, claimed):
        ix = load(self.index_path)
        s = ix["sources"][0]
        s.update(
            period_source="measured_median",
            sampling_period_ns=claimed,
            period_estimation=dict(
                window=[BASE, BASE + 6 * STEP],
                valid_interval_count=5,
                median_ns=claimed,
                quantiles={"p50": claimed},
                algorithm_version="median-v1",
                exclusion_rule="none",
            ),
        )
        dump(self.index_path, ix)
        seal(self.package)

    def test_vfr_real_median_recomputed(self):
        self.vfr(STEP)
        self.check(0, "timing.period")

    def test_vfr_fabricated_period(self):
        self.vfr(10 * STEP)
        self.check(1, "timing.period")

    def test_depth_source_geometry(self):
        ix = load(self.index_path)
        depth = next(r for r in ix["numeric_streams"] if r["stream_id"] == "depth")
        buf = io.BytesIO()
        Image.fromarray(np.arange(1, 7, dtype=np.uint16).reshape(3, 2)).save(buf, format="PNG")
        rewrite_table(
            self.package / depth["path"], lambda rows: [r.update(payload=buf.getvalue()) for r in rows]
        )
        depth["shape"] = [3, 2]
        dump(self.index_path, ix)
        seal(self.package)
        self.check(1, "source.numeric_payload")

    def test_depth_pixel_tampering(self):
        ix = load(self.index_path)
        depth = next(r for r in ix["numeric_streams"] if r["stream_id"] == "depth")
        buf = io.BytesIO()
        Image.fromarray(np.zeros((2, 3), dtype=np.uint16)).save(buf, format="PNG")
        rewrite_table(self.package / depth["path"], lambda rows: rows[0].update(payload=buf.getvalue()))
        seal(self.package)
        self.check(1, "source.numeric_payload")

    def test_forged_async_vector(self):
        proto = load(self.protocol_path)
        proto["numeric_sources"]["observation.state"].update(stream_id="command", topic="/command")
        dump(self.protocol_path, proto)
        seal(self.package)
        self.check(1, "source.archive")

    def test_prefilled_async_action(self):
        path = self.package / load(self.index_path)["training_episodes"][0]["parquet_path"]
        rewrite_table(path, lambda r: r[0].update(action=[0.0, 0.0]))
        seal(self.package)
        self.check(1, "parquet.episode")

    def test_release_marker_and_staging(self):
        (self.package / "_SUCCESS").unlink()
        self.check(1, "release.marker")
        self.assertEqual(self.check(extra=["--phase", "staging"])["phase"], "staging")

    def test_distribution_copy_forbidden(self):
        proto = load(self.protocol_path)
        proto.update(artifact_role="external_distribution_derivative", training_source_allowed=False)
        dump(self.protocol_path, proto)
        seal(self.package)
        self.check(1, "release.training_eligible")

    def test_cannot_force_legacy_to_downgrade(self):
        self.check(1, "package.read", extra=["--profile", "legacy"])

    def test_unknown_fingerprint_algorithm(self):
        path = self.package / "meta/platform_manifest.json"
        m = load(path)
        m["fingerprint_algorithm"] = "unsupported"
        dump(path, m)
        self.check(2, "manifest.fingerprint")

    def test_wrong_digest_on_real_file(self):
        path = self.package / "meta/tasks.jsonl"
        data = path.read_bytes()
        path.write_bytes(data + b" ")
        self.check(1, "manifest.file")

    def test_missing_optional_report(self):
        proto = load(self.protocol_path)
        proto["integrity"]["index_report"] = "meta/index_validation.json"
        dump(self.protocol_path, proto)
        seal(self.package)
        self.check(1, "protocol.evidence_ref")

    def test_failed_configuration(self):
        p = load(self.protocol_path)
        p["config_compliance"]["status"] = "failed"
        dump(self.protocol_path, p)
        seal(self.package)
        self.check(1, "protocol.evidence")

    def test_missing_excluded_rows(self):
        path = self.package / "meta/platform_segments.jsonl"
        rows = [json.loads(v) for v in path.read_text().splitlines()]
        lines(path, [r for r in rows if r["kind"] == "segment"])
        seal(self.package)
        self.check(1, "segments.physical")

    def test_split_leak(self):
        plan = self.work / "split.jsonl"
        lines(
            plan,
            [
                dict(package=str(self.package), episode_index=i, split=label)
                for i, label in enumerate(("train", "val"))
            ],
        )
        self.check(1, "dataset.split", extra=["--split-plan", plan])

    def test_colr_mismatch(self):
        path = self.package / load(self.index_path)["sources"][0]["video_path"]
        data = bytearray(path.read_bytes())
        start = data.index(b"nclx")
        data[start + 9] = 6
        path.write_bytes(data)
        seal(self.package)
        r = self.check(1, "video.colour")
        self.assertEqual(r["rules"]["SC-S7-001"]["counts"], {"fail": 1})

    def test_omitted_archive_message(self):
        ix = load(self.index_path)
        cmd = next(r for r in ix["numeric_streams"] if r["stream_id"] == "command")
        rewrite_table(self.package / cmd["path"], lambda rows: rows.pop())
        cmd["sample_count"] -= 1
        dump(self.index_path, ix)
        seal(self.package)
        self.check(1, "source.numeric_payload")

    def test_swapped_archive_payloads(self):
        ix = load(self.index_path)
        cmd = next(r for r in ix["numeric_streams"] if r["stream_id"] == "command")

        def swap(rows):
            rows[0]["payload"], rows[1]["payload"] = rows[1]["payload"], rows[0]["payload"]

        rewrite_table(self.package / cmd["path"], swap)
        seal(self.package)
        self.check(1, "source.numeric_payload")

    def test_wrong_audit_camera_time(self):
        ix = load(self.index_path)
        info_path = self.package / "meta/info.json"
        info = load(info_path)
        col = "audit." + CAM + ".capture_timestamp_ns"
        info["features"][col] = dict(dtype="int64", shape=[1], names=None)
        dump(info_path, info)
        for e in ix["training_episodes"]:
            path = self.package / e["parquet_path"]
            table = pq.read_table(path)
            pq.write_table(
                table.append_column(col, pa.array([-123] * len(table), type=pa.int64())), path
            )
        seal(self.package)
        self.check(1, "mapping.rows")

    def test_optional_source_probe_must_match_decode(self):
        ix = load(self.index_path)
        ix["sources"][0]["actual_probe_ref"] = "meta/probe.json"
        dump(self.index_path, ix)
        dump(self.package / "meta/probe.json", dict(codec_name="h264", width=82, height=48, frame_count=6, time_base="1/1000"))
        seal(self.package)
        self.check(1, "video.source_evidence")

    def test_wrong_vector_statistics(self):
        path = self.package / "meta/episodes_stats.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0]["stats"]["observation.state"]["min"] = [-2.0, -2.0]
        lines(path, rows)
        seal(self.package)
        self.check(1, "stats.numeric_values")

    def test_unknown_pts_rule_requires_evidence(self):
        ix = load(self.index_path)
        ix["sources"][0]["pts_rounding"] = "custom_rule"
        dump(self.index_path, ix)
        seal(self.package)
        self.check(2, "timing.pts_rounding")

    def test_ceil_pts_rule(self):
        ix = load(self.index_path)
        ix["sources"][0]["pts_rounding"] = "ceil"
        dump(self.index_path, ix)
        seal(self.package)
        self.check(0, "video.source")

    def test_slim_package_shared_storage_permissions_and_three_tier_archive(self):
        # Non-0644/0755 permissions (common on RAID/NFS group sharing) must pass cleanly
        (self.package / "meta/info.json").chmod(0o664)
        (self.package / "meta").chmod(0o775)
        r = self.check(0)
        self.assertNotIn("release.permissions", r["rules"])
        # Three-tier archive (_shared/devices.yaml + assets.devices_ref) must pass cleanly
        pkg3, arch3 = make_fixture(self.work / "three_tier", three_tier=True)
        r3 = self.check(0, package=pkg3, archive=arch3)
        self.assertEqual(r3["post_conversion"]["status"], "pass")

    def test_orphan_new_uid(self):
        ix = load(self.index_path)
        proto = load(self.protocol_path)
        del proto["lineage"]["source_episode_uid"]
        dump(self.protocol_path, proto)
        num = dict(ix["numeric_streams"][0], source_episode_uid="orphan")
        old = self.package / num["path"]
        num["path"] = "streams/orphan/" + old.name
        (self.package / num["path"]).parent.mkdir(parents=True)
        shutil.copyfile(old, self.package / num["path"])
        ix["numeric_streams"].append(num)
        dump(self.index_path, ix)
        seal(self.package)
        self.check(1, "segments.physical")

    def test_standard_image_tactile_decodes_typed_bytes(self):
        from archive import get_values
        from types import SimpleNamespace

        raw = np.array([1.5, -4.5], dtype=">f8").tobytes()
        obj = SimpleNamespace(
            height=1, width=2, encoding="64FC1", is_bigendian=1, step=16, data=list(raw)
        )
        block = dict(
            unit_conversion="identity", field_selector=[dict(element_index=1)]
        )
        self.assertEqual(get_values(obj, block).tolist(), [-4.5])
    def test_legacy_and_forbidden_legacy_derivative(self):
        from fixture import write_table

        old = self.work / "legacy"
        meta = old / "meta"
        info = load(self.package / "meta/info.json")
        ix = load(self.index_path)
        info.update(
            total_episodes=1,
            total_frames=6,
            total_videos=1,
            video_path="videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
        )
        info["features"].pop("observation.depths.head", None)
        dump(meta / "info.json", info)
        lines(meta / "episodes.jsonl", [dict(episode_index=0, length=6, tasks=["pick a fruit"])])
        summary = {
            "count": [6],
            "min": [0.0, 0.0],
            "max": [5.0, 0.0],
            "mean": [2.5, 0.0],
            "std": [float(np.std(np.arange(6))), 0.0],
        }
        actions = {
            "count": [6],
            "min": [1.0, 2.0],
            "max": [1.0, 2.0],
            "mean": [1.0, 2.0],
            "std": [0.0, 0.0],
        }
        lines(
            meta / "episodes_stats.jsonl",
            [dict(episode_index=0, stats={"observation.state": summary, "action": actions})],
        )
        shutil.copyfile(self.package / "meta/tasks.jsonl", meta / "tasks.jsonl")
        s = ix["sources"][0]
        path = old / info["video_path"].format(
            video_key=s["feature_key"], episode_index=0, episode_chunk=0
        )
        path.parent.mkdir(parents=True)
        shutil.copyfile(self.package / s["video_path"], path)
        train = old / info["data_path"].format(episode_chunk=0, episode_index=0)
        schema = pq.read_schema(self.package / ix["training_episodes"][0]["parquet_path"])
        write_table(
            train,
            [
                dict(
                    frame_index=i,
                    index=i,
                    episode_index=0,
                    task_index=0,
                    timestamp=i / 25,
                    source_timestamp_ns=BASE + i * STEP,
                    **{"observation.state": [float(i), 0.0], "action": [1.0, 2.0]},
                )
                for i in range(6)
            ],
            schema,
        )
        p = load(self.protocol_path)
        p["schema_version"] = 1
        p["protocol_id"] = "historic_rig/v1"
        p["lineage"]["status"] = "unresolved"
        p["integrity"]["validation_profile"] = "legacy_migrated"
        dump(meta / "platform_protocol.json", p)
        seal(old)
        report = self.check(package=old, archive=False)
        self.assertEqual(report["profile"], "legacy")
        self.assertEqual(report["post_conversion"]["status"], "not_applicable")
        p["artifact_role"] = "external_distribution_derivative"
        dump(meta / "platform_protocol.json", p)
        seal(old)
        self.check(1, "release.training_eligible", package=old, archive=False)

    def test_read_only_new_report(self):
        before = {
            p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.package.rglob("*") if p.is_file()
        }
        report = self.work / "report.json"
        args = [
            sys.executable,
            "-B",
            str(SCRIPTS / "check_lerobot.py"),
            str(self.package),
            "--archive",
            str(self.source),
            "--report",
            str(report),
        ]
        self.assertEqual(subprocess.run(args, capture_output=True).returncode, 0)
        contents = report.read_bytes()
        self.assertEqual(subprocess.run(args, capture_output=True).returncode, 2)
        self.assertEqual(report.read_bytes(), contents)
        self.assertEqual(
            before,
            {
                p: (p.stat().st_mtime_ns, p.stat().st_size)
                for p in self.package.rglob("*")
                if p.is_file()
            },
        )


    def test_optional_firmware_aligned_with_mcap(self):
        p = load(self.protocol_path)
        p["hardware"].pop("firmware", None)
        dump(self.protocol_path, p)
        seal(self.package)
        self.check(0)

        p["hardware"]["firmware"] = None
        dump(self.protocol_path, p)
        seal(self.package)
        self.check(0)

        p["hardware"]["firmware"] = {"left_arm": "v2.1", "right_arm": "v2.1"}
        dump(self.protocol_path, p)
        seal(self.package)
        self.check(0)

        p["hardware"].pop("calibration_version", None)
        dump(self.protocol_path, p)
        seal(self.package)
        self.check(1, "protocol.semantics")
    def test_aux_camera_default_crf18_passes_and_rejects_out_of_tier(self):
        aux_key = "observation.images.aux_chest"
        old_key = "observation.images.head"
        src = self.work / "archive_aux"
        shutil.copytree(self.source, src)

        info = load(self.package / "meta/info.json")
        info["features"][aux_key] = info["features"].pop(old_key)
        dump(self.package / "meta/info.json", info)

        p = load(self.protocol_path)
        p["cameras"] = {"aux_chest": aux_key}
        hw = p["cameras_hardware"].pop(old_key)
        hw["role"] = "aux_chest"
        p["cameras_hardware"][aux_key] = hw
        p["video"][aux_key] = p["video"].pop(old_key)
        dump(self.protocol_path, p)

        old_vdir = self.package / "videos/chunk-000" / old_key
        new_vdir = self.package / "videos/chunk-000" / aux_key
        old_vdir.rename(new_vdir)

        ix = load(self.index_path)
        for s in ix["sources"]:
            if s["feature_key"] == old_key:
                s["feature_key"] = aux_key
                s["video_path"] = s["video_path"].replace(old_key, aux_key)
        for ep in ix["training_episodes"]:
            for m in ep["maps"]:
                if m.get("feature_key") == old_key:
                    m["feature_key"] = aux_key
        dump(self.index_path, ix)

        stats_path = self.package / "meta/episodes_stats.jsonl"
        srows = [json.loads(ln) for ln in stats_path.read_text().splitlines() if ln.strip()]
        for row in srows:
            row["stats"][aux_key] = row["stats"].pop(old_key)
        lines(stats_path, srows)

        import yaml
        dev_path = src / "devices.yaml"
        dev = yaml.safe_load(dev_path.read_text())
        dev["devices"][0]["channels"][0]["role"] = "chest"
        dev["devices"][0]["channels"][0]["crf"] = 18
        dev_path.write_text(yaml.safe_dump(dev))

        seal(self.package)
        r = self.check(0, archive=src)
        self.assertEqual(r["result"], "pass")

        # Unapproved CRF 22 on aux camera must FAIL
        p = load(self.protocol_path)
        p["video"][aux_key]["crf"] = 22
        dump(self.protocol_path, p)
        seal(self.package)
        self.check(1, "video.source", archive=src)
    def test_dual_arm_dual_hand_multistream_state_and_action_stats(self):
        import hashlib
        from fixture import UID, VECTOR, write_table
        from mcap.reader import make_reader
        from mcap.writer import Writer as LowWriter
        from mcap_ros2._dynamic import serialize_dynamic
        src = self.work / "archive_dual"
        shutil.copytree(self.source, src)

        split_streams = [
            ("left_arm_state", "/devices/left_arm/state/joints", "left_arm", 2, 6, 1.0),
            ("right_arm_state", "/devices/right_arm/state/joints", "right_arm", 2, 6, 10.0),
            ("left_hand_state", "/devices/left_hand/state/joints", "left_hand", 1, 3, 100.0),
            ("right_hand_state", "/devices/right_hand/state/joints", "right_hand", 1, 3, 200.0),
            ("left_arm_cmd", "/devices/left_arm/action/command", "left_arm", 2, 6, 2.0),
            ("right_arm_cmd", "/devices/right_arm/action/command", "right_arm", 2, 6, 20.0),
            ("left_hand_cmd", "/devices/left_hand/action/command", "left_hand", 1, 3, 300.0),
            ("right_hand_cmd", "/devices/right_hand/action/command", "right_hand", 1, 3, 400.0),
        ]
        preserved = []
        with (src / "data.mcap").open("rb") as f:
            for schema, ch, msg in make_reader(f).iter_messages(log_time_order=False):
                if ch.topic not in ("/state", "/command"):
                    preserved.append(
                        (schema.name, schema.data.decode("utf-8"), ch.topic, msg.data, msg.log_time, msg.publish_time, msg.sequence)
                    )

        stream_rows = {sid: [] for sid, *_ in split_streams}
        stream_vals = {}
        enc_vec = serialize_dynamic("fixture/msg/JointValues", VECTOR)["fixture/msg/JointValues"]
        with (src / "data.mcap").open("wb") as out:
            lw = LowWriter(out)
            lw.start(profile="ros2")
            sids = {}
            cids = {}
            for sname, sdef, topic, data, lt, pt, seq in preserved:
                if sname not in sids:
                    sids[sname] = lw.register_schema(sname, "ros2msg", sdef.encode())
                if topic not in cids:
                    cids[topic] = lw.register_channel(topic, "cdr", sids[sname])
                lw.add_message(cids[topic], lt, data, pt, seq)
            vec_sid = lw.register_schema("fixture/msg/JointValues", "ros2msg", VECTOR.encode())
            vec_hash = hashlib.sha256(VECTOR.encode()).hexdigest()
            for sid, topic, _blk, dim, n_msg, base_v in split_streams:
                cid = lw.register_channel(topic, "cdr", vec_sid)
                step_ns = STEP if n_msg == 6 else STEP * 2
                vals = []
                for i in range(n_msg):
                    t = BASE + i * step_ns
                    pos = [float(base_v + i + d * 0.5) for d in range(dim)]
                    payload = enc_vec({"position": pos})
                    lw.add_message(cid, t + 100, payload, t, i)
                    vals.append((t, pos))
                    stream_rows[sid].append(
                        dict(sample_index=i, capture_timestamp_ns=t, receive_timestamp_ns=t + 100, payload=payload)
                    )
                stream_vals[sid] = vals
            lw.finish()

        # Write streams/*.parquet for all 8 split streams (keeping depth stream intact)
        ix = load(self.index_path)
        num_schema = pa.schema(
            [
                ("sample_index", pa.uint64()),
                ("capture_timestamp_ns", pa.int64()),
                ("receive_timestamp_ns", pa.int64()),
                ("payload", pa.binary()),
            ]
        )
        # Remove old single state/command streams
        kept_streams = [s for s in ix["numeric_streams"] if s["stream_id"] == "depth"]
        for old in ix["numeric_streams"]:
            if old["stream_id"] != "depth":
                (self.package / old["path"]).unlink(missing_ok=True)
        for sid, topic, _blk, _dim, _n, _bv in split_streams:
            rel = f"streams/{UID}/{sid}.parquet"
            write_table(self.package / rel, stream_rows[sid], num_schema)
            kept_streams.append(
                dict(
                    source_episode_uid=UID,
                    stream_id=sid,
                    path=rel,
                    topic=topic,
                    schema_name="fixture/msg/JointValues",
                    schema_sha256="sha256:" + vec_hash,
                    payload_encoding="ros2_cdr",
                    sample_count=len(stream_rows[sid]),
                )
            )
        ix["numeric_streams"] = kept_streams
        dump(self.index_path, ix)

        # Update info.json (6-dim state & action)
        dim_names = [
            "left_arm.j0", "left_arm.j1",
            "right_arm.j0", "right_arm.j1",
            "left_hand.j0",
            "right_hand.j0",
        ]
        dim_blocks = ["left_arm", "left_arm", "right_arm", "right_arm", "left_hand", "right_hand"]
        info = load(self.package / "meta/info.json")
        for k in ("observation.state", "action"):
            info["features"][k]["shape"] = [6]
            info["features"][k]["names"] = dim_names
        dump(self.package / "meta/info.json", info)

        # Update training parquet files: deferred load_time -> observation.state and action are null
        train_schema = pa.schema(
            [
                ("frame_index", pa.int64()),
                ("episode_index", pa.int64()),
                ("index", pa.int64()),
                ("task_index", pa.int64()),
                ("timestamp", pa.float32()),
                ("source_timestamp_ns", pa.int64()),
                ("observation.state", pa.list_(pa.float32())),
                ("action", pa.list_(pa.float32())),
            ]
        )
        for ep in ix["training_episodes"]:
            p_path = self.package / ep["parquet_path"]
            old_rows = pq.read_table(p_path).to_pylist()
            for r in old_rows:
                r["observation.state"] = None
                r["action"] = None
            write_table(p_path, old_rows, train_schema)

        # Update protocol.json with 4-block list for both observation.state and action
        p = load(self.protocol_path)
        p["hardware"].pop("firmware", None)
        p["time"]["reference_stream"] = "left_arm_state"
        p["joint_blocks"] = [
            {"name": "left_arm", "size": 2},
            {"name": "right_arm", "size": 2},
            {"name": "left_hand", "size": 1},
            {"name": "right_hand", "size": 1},
        ]
        spec_rows = [
            dict(index=i, name=dim_names[i], class_="joint_pos", unit="rad", frame="joint", reference="absolute", block=dim_blocks[i])
            for i in range(6)
        ]
        for r in spec_rows:
            r["class"] = r.pop("class_")
        p["state_spec"] = spec_rows
        p["action_spec"] = [dict(r) for r in spec_rows]
        p["numeric_sources"]["observation.state"] = [
            dict(block="left_arm", stream_id="left_arm_state", topic="/devices/left_arm/state/joints",
                 field_selector=["position[0:2]"], assembly="load_time", payload_encoding="ros2_cdr",
                 unit_conversion="identity_rad", training_dtype="float32"),
            dict(block="right_arm", stream_id="right_arm_state", topic="/devices/right_arm/state/joints",
                 field_selector=["position[0]", "position[1]"], assembly="load_time", payload_encoding="ros2_cdr",
                 unit_conversion="identity_rad", training_dtype="float32"),
            dict(block="left_hand", stream_id="left_hand_state", topic="/devices/left_hand/state/joints",
                 field_selector=["position[0]"], assembly="load_time", payload_encoding="ros2_cdr",
                 unit_conversion="identity_rad", training_dtype="float32"),
            dict(block="right_hand", stream_id="right_hand_state", topic="/devices/right_hand/state/joints",
                 field_selector=["position[0]"], assembly="load_time", payload_encoding="ros2_cdr",
                 unit_conversion="identity_rad", training_dtype="float32"),
        ]
        p["numeric_sources"]["action"] = [
            dict(block="left_arm", stream_id="left_arm_cmd", topic="/devices/left_arm/action/command",
                 field_selector=["position[0:2]"], assembly="load_time", payload_encoding="ros2_cdr",
                 unit_conversion="identity_rad", training_dtype="float32", action_stage="command"),
            dict(block="right_arm", stream_id="right_arm_cmd", topic="/devices/right_arm/action/command",
                 field_selector=["position[0:2]"], assembly="load_time", payload_encoding="ros2_cdr",
                 unit_conversion="identity_rad", training_dtype="float32", action_stage="command"),
            dict(block="left_hand", stream_id="left_hand_cmd", topic="/devices/left_hand/action/command",
                 field_selector=["position[0]"], assembly="load_time", payload_encoding="ros2_cdr",
                 unit_conversion="identity_rad", training_dtype="float32", action_stage="command"),
            dict(block="right_hand", stream_id="right_hand_cmd", topic="/devices/right_hand/action/command",
                 field_selector=["position[0]"], assembly="load_time", payload_encoding="ros2_cdr",
                 unit_conversion="identity_rad", training_dtype="float32", action_stage="command"),
        ]
        dump(self.protocol_path, p)

        # Recompute episodes_stats.jsonl per block over each training sub-episode [lo, hi)
        stats_path = self.package / "meta/episodes_stats.jsonl"
        srows = [json.loads(ln) for ln in stats_path.read_text().splitlines() if ln.strip()]
        for ep, srow in zip(ix["training_episodes"], srows):
            lo, hi = ep["source_time_range_ns"]
            for feat, sids_order in (
                ("observation.state", ["left_arm_state", "right_arm_state", "left_hand_state", "right_hand_state"]),
                ("action", ["left_arm_cmd", "right_arm_cmd", "left_hand_cmd", "right_hand_cmd"]),
            ):
                mins, maxs, means, stds, cnts = [], [], [], [], []
                for sid in sids_order:
                    arr = np.asarray([pos for t, pos in stream_vals[sid] if lo <= t < hi], dtype="float64")
                    mins.extend(arr.min(axis=0).tolist())
                    maxs.extend(arr.max(axis=0).tolist())
                    means.extend(arr.mean(axis=0).tolist())
                    stds.extend(arr.std(axis=0).tolist())
                    cnts.append(len(arr))
                # Standard LeRobot v2.1 scalar [N] count (using reference length)
                srow["stats"][feat] = dict(
                    count=[ep["length"]], min=mins, max=maxs, mean=means, std=stds
                )
        lines(stats_path, srows)
        seal(self.package)
        rep = self.check(0, archive=src)
        self.assertEqual(rep["result"], "pass")
        self.assertGreaterEqual(rep["metrics"]["source_vector_stats_checked"], 4)

        # Tamper right_hand mean in multi-stream stats -> FAIL on stats.numeric_values
        srows[0]["stats"]["observation.state"]["mean"][5] += 5.0
        lines(stats_path, srows)
        seal(self.package)
        self.check(1, "stats.numeric_values", archive=src)

if __name__ == "__main__":
    unittest.main()
