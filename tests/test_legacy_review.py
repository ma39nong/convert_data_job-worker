"""Real MCAP/H264 previews and in-place annotation round trips."""
from copy import deepcopy
from collections import Counter
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import threading
import urllib.error
import urllib.request

import av
from mcap_ros2.writer import Writer
import numpy as np
import pytest
import yaml

from convest.legacy_review import media, model
from convest.legacy_review.server import Library, Server

START = 1_796_000_000_000_000_000


def seal(root):
    files = [{"path": p.name, "size": p.stat().st_size, "sha256": model.digest(p)}
             for p in sorted(root.iterdir()) if p.is_file() and p.name not in {"manifest.json", "checksums.sha256"}]
    (root / "manifest.json").write_bytes(model.encoded(dict(schema_version=2, status="complete", files=files)))
    (root / "checksums.sha256").write_text("".join(
        f"{model.digest(p)}  {p.name}\n" for p in sorted(root.iterdir())
        if p.is_file() and p.name != "checksums.sha256"))


def packets(fps):
    encoder = av.CodecContext.create("libx264", "w")
    encoder.width, encoder.height, encoder.pix_fmt = 64, 48, "yuv420p"
    encoder.time_base, encoder.framerate = Fraction(1, fps), Fraction(fps)
    encoder.options = {"preset": "ultrafast", "tune": "zerolatency", "bf": "0"}
    result = []
    for i in range(fps * 2):
        image = np.zeros((48, 64, 3), dtype=np.uint8)
        image[:, :, i % 3] = 150
        frame = av.VideoFrame.from_ndarray(image, format="rgb24")
        frame.pts = i
        result.extend(bytes(p) for p in encoder.encode(frame))
    result.extend(bytes(p) for p in encoder.encode(None))
    return result


def episode(root, *, grade="A", open_end=False, events=None, sidecar=False, record_events=True):
    root.mkdir(parents=True)
    with (root / "data.mcap").open("wb") as f:
        writer = Writer(f, chunk_size=2000)
        schema = writer.register_msgdef("foxglove_msgs/msg/CompressedVideo", """builtin_interfaces/Time timestamp
string frame_id
string format
uint8[] data
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
""")
        event_schema = writer.register_msgdef("std_msgs/msg/String", "string data")
        messages = []
        for i, role in enumerate(media.CAMERAS):
            fps = 20 if role == "cam0" else 30
            topic = next(t for t, r in media.TOPICS.items() if r == role)
            for j, packet in enumerate(packets(fps)):
                stamp = START + i * 10_000_000 + j * 1_000_000_000 // fps
                sec, ns = divmod(stamp, 10**9)
                messages.append((stamp, topic, schema,
                                 dict(timestamp=dict(sec=sec,nanosec=ns),frame_id=role,format="h264",data=packet)))
        if events is None:
            events = [(250_000_000, "human_start", 1), (800_000_000, "human_end", 1),
                      (1_200_000_000, "human_start", 2)]
            if not open_end:
                events.append((1_700_000_000, "human_end", 2))
        for stamp, kind, identifier in events:
            value = dict(event_type=kind, intervention_id=identifier, sides=["left"],
                         source_timestamp_ns=START + stamp, stage="harvest_1")
            if record_events:
                messages.append((START + stamp, media.EVENTS, event_schema, dict(data=json.dumps(value))))
        if record_events:
            messages.append((START, media.EVENTS, event_schema, dict(data=json.dumps(dict(event_type="gateway_status")))))
        for stamp, topic, sch, value in sorted(messages, key=lambda x: x[0]):
            writer.write_message(topic, sch, value, log_time=stamp + 1_000_000, publish_time=stamp)
        writer.finish()
    quality = dict(grade=grade, label="放弃" if grade == "D" else "优等", revision=1,
                   history=[dict(grade=grade, revision=1)], note="原始备注", run_id="original-run",
                   execution=dict(reason="operator stop", outcome="FINISHED", returncode=130))
    info = dict(episode_id=root.name, episode_uid="original-uid", recorder=dict(commit="original-commit"),
                start_time_ns=START, end_time_ns=START + 2_050_000_000,
                source_type="dagger", source_id="original-source", task_result="unknown",
                end_reason="operator stop", quality=quality, assets={}, run_summary={})
    (root / "episode.json").write_bytes(model.encoded(info))
    counts = Counter(topic for _, topic, _, _ in messages)
    metadata = dict(rosbag2_bagfile_information=dict(storage_identifier="mcap", relative_file_paths=["data.mcap"],
        message_count=len(messages), topics_with_message_count=[dict(topic_metadata=dict(name=topic), message_count=count)
        for topic, count in counts.items()]))
    (root / "metadata.yaml").write_text(yaml.safe_dump(metadata))
    (root / "channel_stats.json").write_bytes(model.encoded(dict(streams=[dict(topic=topic, message_count=count) for topic,count in counts.items()])))
    if sidecar:
        (root / "data_quality.json").write_bytes(model.encoded(quality))
    seal(root)
    return root


@pytest.fixture
def sample(tmp_path):
    root = episode(tmp_path / "source/A/episode1")
    cache = tmp_path / "cache"
    data = media.build(root, cache)
    return root, cache, data


def request(doc):
    return dict(version=doc["version"], review=dict(segments=[
        dict(intervention_id=r["intervention_id"], failure_code="F01_early") for r in doc["intervals"]]))


@pytest.mark.parametrize("has_old_idle_report", [False, True])
def test_cached_preview_never_reopens_raw_for_idle_analysis(sample, monkeypatch, has_old_idle_report):
    root, cache, data = sample
    cached = cache / "previews" / data["cache_key"] / "media.json"
    if has_old_idle_report:
        # Existing caches from the previous GUI remain usable without migration.
        data["idle"] = dict(available=True, runs=[], deleted_seconds=0)
        cached.write_bytes(model.encoded(data))
    original_open = Path.open

    def metadata_only(path, *args, **kwargs):
        if path.suffix == ".mcap":
            pytest.fail("A cached preview must not reread raw MCAP data")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", metadata_only)
    progress = []
    reused = media.build(root, cache, progress.append)
    doc = model.document(root, reused)
    assert len(doc["videos"]) == 3 and len(doc["intervals"]) == 2
    assert not {"idle", "trimmed", "trim_summary"} & doc.keys()
    assert progress == [dict(stage="ready", fraction=1)]


def test_native_clock_preview_and_save_roundtrip(sample):
    root, cache, data = sample
    assert data["raw_hashes"]["data.mcap"] == model.digest(root / "data.mcap")
    assert [v["frames"] for v in data["videos"].values()] == [40, 60, 60]
    assert [v["first_seconds"] for v in data["videos"].values()] == [0, .01, .02]
    original = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    doc = model.document(root, data)
    assert [(r["intervention_id"], r["start_seconds"], r["end_seconds"]) for r in doc["intervals"]] == [(1, .25, .8), (2, 1.2, 1.7)]
    saved = model.save(root, data, request(doc), cache)
    assert saved["annotated"] and "outcomes" not in saved
    info = model.read_json(root / "episode.json")
    assert info["task_result"] == "unknown" and info["end_reason"] == "operator stop"
    assert info["dagger"]["end_failure_code"] is None
    assert info["execution_stop_reason"] == "operator stop"
    assert info["quality"]["annotation"] == {k: info[k] for k in ("task_result", "end_reason", "dagger")}
    assert info["annotation_revision"] == info["quality"]["revision"] == 2
    assert info["annotation_status"] == "NEEDS_TASK_SETUP"
    assert info["dagger"]["round"] is None
    assert info["run_summary"]["recording.json"]["intervention_ids"] == [1, 2]
    assert info["recorder"]["commit"] == "original-commit"
    assert info["source_id"] == "original-source" and info["quality"]["note"] == "原始备注"
    assert {p.name for p in root.iterdir()} == set(original)
    for name in ["data.mcap", "metadata.yaml", "channel_stats.json"]:
        assert (root / name).read_bytes() == original[name]
    model.integrity(root, data["raw_hashes"])
    assert media.build(root, cache) == data  # Annotation changes never invalidate native-video cache.
    changed = request(saved)
    changed["review"]["segments"][0]["failure_code"] = "F02_retry"
    reread = model.save(root, data, changed, cache)
    assert reread["intervals"][0]["failure_code"] == "F02_retry"
    with pytest.raises(ValueError, match="其他窗口"):
        model.save(root, data, changed, cache)


def test_missing_duplicate_and_unregistered_reasons_do_not_write(sample):
    root, cache, data = sample
    doc = model.document(root, data)
    before = (root / "episode.json").read_bytes()
    variants = [request(doc), request(doc), request(doc), request(doc), request(doc)]
    variants[0]["review"]["segments"][0]["failure_code"] = ""
    variants[4]["review"]["outcome"] = "success"
    variants[1]["review"]["segments"].pop()
    variants[2]["review"]["segments"][1]["intervention_id"] = 1
    variants[3]["review"]["segments"][0]["failure_code"] = "F88_made_up"
    for invalid in variants:
        with pytest.raises(ValueError):
            model.save(root, data, invalid, cache)
        assert (root / "episode.json").read_bytes() == before


@pytest.mark.parametrize("existing_mask", range(8))
def test_only_missing_result_fields_get_null(sample, existing_mask):
    root, cache, data = sample
    info = model.read_json(root / "episode.json")
    expected = {}
    for bit, (name, value) in enumerate([
        ("task_result", "failure"), ("end_reason", "abort_unrecoverable"),
        ("end_failure_code", "F06_drop"),
    ]):
        obj = info.setdefault("dagger", {}) if name == "end_failure_code" else info
        obj.pop(name, None)
        if existing_mask & (1 << bit):
            obj[name] = value
        expected[name] = value if name in obj else None
    old_history = deepcopy(info["quality"]["history"])
    (root / "episode.json").write_bytes(model.encoded(info))
    seal(root)
    model.save(root, data, request(model.document(root, data)), cache)
    saved = model.read_json(root / "episode.json")
    for obj in (saved, saved["quality"]["annotation"]):
        assert obj["task_result"] == expected["task_result"]
        assert obj["end_reason"] == expected["end_reason"]
        assert obj["dagger"]["end_failure_code"] == expected["end_failure_code"]
    assert saved["quality"]["history"][:-1] == old_history
    model.integrity(root, data["raw_hashes"])


def test_existing_nulls_and_different_historical_copies_are_preserved(sample):
    root, cache, data = sample
    info = model.read_json(root / "episode.json")
    info.update(task_result=None, end_reason=None, dagger=dict(end_failure_code=None))
    info["quality"]["annotation"] = dict(task_result="failure", end_reason="timeout",
                                          dagger=dict(end_failure_code="F99_other"))
    info["quality"]["operator_review"] = dict(outcome="timeout", failure_code="F99_other")
    (root / "episode.json").write_bytes(model.encoded(info))
    seal(root)
    model.save(root, data, request(model.document(root, data)), cache)
    saved = model.read_json(root / "episode.json")
    assert saved["task_result"] is saved["end_reason"] is saved["dagger"]["end_failure_code"] is None
    annotation = saved["quality"]["annotation"]
    assert annotation["task_result"] == "failure" and annotation["end_reason"] == "timeout"
    assert annotation["dagger"]["end_failure_code"] == "F99_other"
    assert saved["quality"]["operator_review"]["outcome"] == "timeout"
    assert saved["quality"]["operator_review"]["failure_code"] == "F99_other"


@pytest.mark.parametrize("code", model.REASONS)
def test_each_current_reason_can_be_saved(sample, code):
    root, cache, data = sample
    req = request(model.document(root, data))
    for row in req["review"]["segments"]:
        row["failure_code"] = code
    saved = model.save(root, data, req, cache)
    assert {r["failure_code"] for r in saved["intervals"]} == {code}


def test_old_reasons_require_explicit_reselection(sample):
    root, cache, data = sample
    info = model.read_json(root / "episode.json")
    info["dagger"] = dict(task_card_ref=model.LEGACY_BUILTIN["task_card_ref"],
                          segments=[dict(intervention_id=i, failure_code="F01_pick_offset") for i in (1, 2)])
    (root / "episode.json").write_bytes(model.encoded(info))
    seal(root)
    doc = model.document(root, data)
    assert all(r["previous_reason"] == "抓偏／没对准／空抓" for r in doc["intervals"])
    invalid = request(doc)
    invalid["review"]["segments"][0]["failure_code"] = "F01_pick_offset"
    with pytest.raises(ValueError, match="每次接管"):
        model.save(root, data, invalid, cache)
    model.save(root, data, request(doc), cache)
    assert all(r["previous_reason"] is None for r in model.document(root, data)["intervals"])


def test_d_preserves_existing_results_and_updates_existing_sidecar(tmp_path):
    root = episode(tmp_path / "source/D/episode2", grade="D", sidecar=True)
    data = media.build(root, tmp_path / "cache")
    doc = model.document(root, data)
    assert doc["grade_label"] == "无效"
    model.save(root, data, request(doc), tmp_path / "cache")
    info = model.read_json(root / "episode.json")
    assert info["quality"]["label"] == "无效" and info["end_reason"] == "operator stop"
    assert model.read_json(root / "data_quality.json") == info["quality"]
    model.integrity(root, data["raw_hashes"])


@pytest.mark.parametrize("events,open_end,expected", [([], False, 0), (None, True, 2)])
def test_zero_and_unclosed_interventions(tmp_path, events, open_end, expected):
    root = episode(tmp_path / "A/episode1", events=events, open_end=open_end)
    data = media.build(root, tmp_path / "cache")
    doc = model.document(root, data)
    assert len(doc["intervals"]) == expected
    if open_end:
        assert doc["intervals"][-1]["open_end"] and doc["intervals"][-1]["end_seconds"] == 2.05
    model.save(root, data, request(doc), tmp_path / "cache")


def test_bad_event_pair_is_diagnostic_and_blocks_save(sample):
    root, cache, data = sample
    malformed = deepcopy(data)
    malformed["events"][1]["intervention_id"] = 7
    doc = model.document(root, malformed)
    assert doc["errors"] and not doc["intervals"]
    with pytest.raises(ValueError, match="配对"):
        model.save(root, malformed, request(doc), cache)


def test_missing_event_stream_is_not_misreported_as_zero_takeovers(tmp_path):
    root = episode(tmp_path / "source/A/episode1", record_events=False)
    data = media.build(root, tmp_path / "cache")
    doc = model.document(root, data)
    assert any("缺失事件" in e for e in doc["errors"])
    with pytest.raises(ValueError, match="接管次数"):
        model.save(root, data, request(doc), tmp_path / "cache")


def test_hashed_legacy_event_companion(tmp_path):
    root = episode(tmp_path / "source/A/episode1", record_events=False)
    events = [dict(event_type=k, intervention_id=1, sides=["left"], stamp_ns=START+t)
              for k, t in [("human_start", 200_000_000), ("human_end", 600_000_000)]]
    (root / "events.jsonl").write_text("".join(json.dumps(e)+"\n" for e in events))
    seal(root)
    data = media.build(root, tmp_path / "cache")
    doc = model.document(root, data)
    assert not doc["errors"] and len(doc["intervals"]) == 1
    assert data["event_source"] == "events.jsonl"
    model.save(root, data, request(doc), tmp_path / "cache")


def test_tamper_and_raw_change_are_rejected(sample):
    root, cache, data = sample
    doc = model.document(root, data)
    with (root / "metadata.yaml").open("a") as f:
        f.write("changed: true\n")
    with pytest.raises(ValueError, match="校验和"):
        model.save(root, data, request(doc), cache)
    with (root / "data.mcap").open("ab") as f:
        f.write(b"changed")
    with pytest.raises(ValueError, match="MCAP 已变化"):
        model.document(root, data)


def test_save_preserves_background_and_versions_archived_taxonomy(sample):
    root, cache, data = sample
    model.save(root, data, request(model.document(root, data)), cache)
    info = model.read_json(root / "episode.json")
    for obj in (info["dagger"], info["quality"]["annotation"]["dagger"]):
        obj.update(round=3, scenario_tag="OOD", operator_id="operator-1")
    card = deepcopy(model.LEGACY_BUILTIN)
    card["failure_codes"]["F08_custom"] = "历史自定义原因"
    card["max_duration_s"] = 300
    card_path = root.parent.parent / "_shared/custom.yaml"
    card_path.write_text(yaml.safe_dump(card, allow_unicode=True))
    asset = dict(path="../../_shared/custom.yaml", sha256=model.digest(card_path))
    info["assets"]["task_card_ref"] = info["quality"]["task_card_asset"] = asset
    (root / "episode.json").write_bytes(model.encoded(info))
    seal(root)
    doc = model.document(root, data)
    assert {r["value"] for r in doc["reasons"]} == set(model.REASONS)
    original_card = card_path.read_bytes()
    req = request(doc)
    model.save(root, data, req, cache)
    saved = model.read_json(root / "episode.json")
    assert saved["dagger"]["round"] == 3 and saved["dagger"]["scenario_tag"] == "OOD"
    assert saved["dagger"]["operator_id"] == "operator-1" and saved["annotation_status"] == "COMPLETE"
    assert card_path.read_bytes() == original_card
    current_card, new_path = model.task_card(root, saved)
    assert new_path != card_path and current_card["failure_codes"] == model.REASONS
    assert current_card["max_duration_s"] == 300
    assert current_card["task_card_ref"] != card["task_card_ref"]
    model.integrity(root, data["raw_hashes"])


def test_failed_write_restores_original_files(sample, monkeypatch):
    root, cache, data = sample
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    original = model.atomic_write
    failed = False

    def fail_manifest(path, content):
        nonlocal failed
        if Path(path).name == "manifest.json" and not failed:
            failed = True
            raise OSError("test disk failure")
        return original(path, content)
    monkeypatch.setattr(model, "atomic_write", fail_manifest)
    with pytest.raises(OSError, match="disk failure"):
        model.save(root, data, request(model.document(root, data)), cache)
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before


def test_library_discovers_nested_old_and_new_samples(sample, tmp_path):
    root, _, _ = sample
    old = tmp_path / "source/统一标准前的采集/D/episode22"
    episode(old, grade="D")
    lib = Library([tmp_path / "source"], tmp_path / "cache2")
    assert len(lib.catalog()["episodes"]) == 2
    assert any(e["relative"] == "统一标准前的采集/D/episode22" for e in lib.catalog()["episodes"])
    with pytest.raises(ValueError):
        lib.path("../../etc/passwd")
    with pytest.raises(ValueError, match="超出"):
        model.safe_member(root, "../../outside")


def test_http_load_save_ranges_and_request_guards(sample):
    root, cache, data = sample
    server = Server(("127.0.0.1", 0), [root], cache)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def call(path, body=None, headers=None):
        req = urllib.request.Request(base + path, data=model.encoded(body) if body is not None else None,
                                     headers=headers or {})
        return urllib.request.urlopen(req, timeout=20)
    try:
        boot = json.load(call("/api/bootstrap"))
        id_ = boot["episodes"][0]["id"]
        with pytest.raises(urllib.error.HTTPError) as exc:
            call("/api/save", {})
        assert exc.value.code == 403
        with pytest.raises(urllib.error.HTTPError):
            call("/api/folder", {"path": str(root)}, {"X-Review-Token": boot["token"], "Origin": "https://evil.invalid"})
        server.library.media[id_] = data
        headers = {"X-Review-Token": boot["token"]}
        with pytest.raises(urllib.error.HTTPError) as exc:
            call("/api/trim", {"id": id_, "confirm": True}, headers)
        assert exc.value.code == 404
        saved = json.load(call("/api/save", dict(id=id_, **request(model.document(root, data))), headers))
        assert saved["annotated"]
        with call(f"/api/video?id={id_}&camera=cam0", headers={"Range": "bytes=0-15"}) as response:
            assert response.status == 206 and len(response.read()) == 16
        with pytest.raises(urllib.error.HTTPError) as exc:
            call(f"/api/video?id={id_}&camera=cam0", headers={"Range": "bytes=999999999-"})
        assert exc.value.code == 416
        assert "旧样本字段补全" in call("/").read().decode()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_browser_three_videos_timeline_keyboard_and_save(sample, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    chrome = os.environ.get("LEGACY_REVIEW_TEST_CHROME", "/usr/bin/google-chrome")
    if not Path(chrome).is_file():
        pytest.skip("Set LEGACY_REVIEW_TEST_CHROME to run the real-browser check")
    root, cache, _ = sample
    # A second episode exercises unsaved-change navigation without touching real data.
    episode(root.parent / "episode2", events=[])
    server = Server(("127.0.0.1", 0), [root.parent], cache)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=True, args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{server.server_port}")
            page.get_by_role("button", name="episode1 · A", exact=False).click()
            page.wait_for_selector("#review:not([hidden])")
            assert page.locator("video").count() == 3
            assert page.locator("#skipIdle, #idleTimeline, #trim, #trimDialog").count() == 0
            assert page.get_by_text("共 2 次", exact=True).is_visible()
            page.wait_for_function("() => [...document.querySelectorAll('video')].every(v=>v.readyState>=2)")
            page.locator("h1").click()
            page.keyboard.press("Space")
            page.wait_for_function("() => [...document.querySelectorAll('video')].every(v=>!v.paused)")
            page.wait_for_timeout(180)
            page.keyboard.press("Space")
            assert page.locator("video").evaluate_all("vs=>vs.every(v=>v.paused)")
            page.keyboard.press("Shift+ArrowRight")
            assert page.locator("#seek").input_value() == "2.05"
            page.keyboard.press("Shift+ArrowLeft")
            assert float(page.locator("#seek").input_value()) == 0
            page.keyboard.press("ArrowRight")
            assert float(page.locator("#seek").input_value()) == .05
            page.get_by_role("button", name="跳到该段").nth(1).click()
            assert float(page.locator("#seek").input_value()) == 1.2
            page.get_by_label("接管 1 原因", exact=True).select_option("F02_retry")
            page.get_by_label("接管 2 原因", exact=True).select_option("F01_early")
            assert page.locator("#outcome, #failure, #failureField").count() == 0
            assert page.get_by_label("接管 1 原因", exact=True).locator("option").all_text_contents() == ["请选择接管原因", "early", "retry", "roll", "other"]
            page.get_by_role("button", name="下一条", exact=True).click()
            assert page.locator("#leaveDialog").is_visible()
            page.get_by_role("button", name="继续编辑", exact=True).click()
            assert page.get_by_label("接管 1 原因", exact=True).input_value() == "F02_retry"
            # Save hotkey must also work while a dropdown has focus.
            page.get_by_label("接管 1 原因", exact=True).focus()
            page.keyboard.press("Control+s")
            playwright.expect(page.locator("#saveState")).to_have_text("已保存")
            assert model.read_json(root / "episode.json")["dagger"]["end_failure_code"] is None
            page.get_by_role("button", name="重新加载", exact=True).click()
            page.wait_for_selector("#review:not([hidden])")
            assert page.get_by_label("接管 1 原因", exact=True).input_value() == "F02_retry"
            page.screenshot(path=str(tmp_path / "legacy-review-wide.png"), full_page=True)
            page.set_viewport_size({"width": 700, "height": 1000})
            assert page.locator("body").evaluate("e=>e.scrollWidth<=window.innerWidth")
            page.screenshot(path=str(tmp_path / "legacy-review-narrow.png"), full_page=True)
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
