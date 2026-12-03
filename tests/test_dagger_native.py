"""Regression coverage for the native exporter and load-time adapter."""
import hashlib
import subprocess
import re
from fractions import Fraction

import av
import numpy as np
import pytest
import yaml

from convest.dagger.native import cameras, media, nearest
from convest.dagger.native_loader import NativeLoader, rgb_array


def test_camera_identity_uses_recorded_serial_not_role(tmp_path):
    (tmp_path / 'devices.yaml').write_text(yaml.safe_dump({'devices': [{'device_id': 'rig', 'channels': [
        {'type': 'foxglove_msgs/msg/CompressedVideo', 'recording': 'enabled', 'topic': '/cam',
         'role': 'head', 'serial_number': 'camera-serial-123'}]}]}))
    result = cameras(tmp_path, {'assets': {'devices_ref': {'path': 'devices.yaml'}}})['/cam']
    assert result['camera_id'] == 'camera-serial-123'
    assert result['serial'] == 'camera-serial-123'


def test_nearest_tie_uses_earlier_capture():
    times = np.array([100, 200, 300], dtype=np.int64)
    assert nearest(times, np.array([0, 150, 251, 500], np.int64)).tolist() == [0, 0, 2, 2]


def test_action_chunk_cannot_cross_supervision_boundary():
    cols = {'action': np.ones((8, 58), np.float32),
            'dagger.action_mask': np.ones((8, 58), bool),
            'dagger.action_weight': np.ones((8, 58), np.float32),
            'dagger.max_horizon': np.tile([2, 0, 3, 1], (8, 1))}
    actions, mask, weights = NativeLoader.action_chunk(cols, 6, 6)
    assert actions.shape == (6, 58)
    assert not mask[2:].any()  # End of physical child: no following-episode data.
    assert not mask[:, 7:29].any()  # Disabled hand remains disabled.
    assert mask[:2, :7].all()
    assert not mask[1:, 36:].any()
    assert np.array_equal(weights > 0, mask)


def _annex_nals(data):
    return [n.rstrip(b'\0') for n in re.split(b'\x00\x00\x00?\x01', data) if n.rstrip(b'\0')]


def _avcc_sets(extra):
    offset = 6
    result = set()
    for count in (extra[5] & 31, None):
        if count is None:
            count = extra[offset]; offset += 1
        for _ in range(count):
            n = int.from_bytes(extra[offset:offset + 2], 'big'); offset += 2
            result.add(extra[offset:offset + n]); offset += n
    return result


def test_remux_preserves_original_parameter_sets_and_native_clock(tmp_path):
    raw = tmp_path / 'source.h264'
    with av.open(str(raw), 'w', format='h264') as out:
        stream = out.add_stream('libx264', rate=20)
        stream.width, stream.height, stream.pix_fmt = 64, 48, 'yuv420p'
        stream.options = {'preset': 'medium', 'crf': '18', 'bf': '0',
                          'x264-params': 'repeat-headers=1:annexb=1:keyint=30:scenecut=0'}
        stream.codec_context.color_range = 1
        stream.codec_context.colorspace = 1
        stream.codec_context.color_primaries = 1
        stream.codec_context.color_trc = 13
        for i in range(6):
            pixels = np.random.default_rng(i).integers(0, 256, (48, 64, 3), np.uint8)
            frame = av.VideoFrame.from_ndarray(pixels, format='rgb24')
            frame.pts = i
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
    captures = 1_700_000_000_000_000_000 + np.array([0, 50_001_001, 99_999_999,
                                                    150_031_115, 200_000_000, 250_040_040], np.int64)
    dest = tmp_path / 'native.mp4'
    frames, clock, size, mode, filt = media(raw, dest, captures, {
        'width': 64, 'height': 48, 'fps': 20, 'crf': 18,
        'color': {'range': 'limited', 'matrix': 'bt709', 'primaries': 'bt709', 'transfer': 'iec61966-2-1'}})
    source_sets = {n for n in _annex_nals(raw.read_bytes()) if n[0] & 31 in (7, 8)}
    with av.open(str(dest)) as container:
        assert _avcc_sets(container.streams.video[0].codec_context.extradata) == source_sets
        pixels_out = [hashlib.sha256(f.to_ndarray(format='yuv420p').tobytes()).hexdigest()
                      for f in container.decode(video=0)]
    with av.open(str(raw), format='h264') as container:
        pixels_in = [hashlib.sha256(f.to_ndarray(format='yuv420p').tobytes()).hexdigest()
                     for f in container.decode(video=0)]
    assert pixels_in == pixels_out
    reference = subprocess.check_output(['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1',
        '-i', str(dest), '-vf', 'scale=in_color_matrix=bt709:in_range=limited:out_range=full,format=rgb24',
        '-threads', '1', '-vsync', '0', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'])
    with av.open(str(dest)) as video:
        loaded = np.asarray([rgb_array(f, {'matrix': 'bt709', 'range': 'limited'}) for f in video.decode(video=0)])
    reference = np.frombuffer(reference, np.uint8).reshape(loaded.shape)
    assert np.abs(loaded.astype(np.int16)-reference).max() <= 2
    assert mode == 'remux' and filt is None and size == [64, 48]
    assert [r['capture_timestamp_ns'] for r in frames] == captures.tolist()
    assert [int(Fraction(r['pts']) * clock * 1_000_000_000) for r in frames] == (captures-captures[0]).tolist()


def test_recap_return_continues_across_camera_gap_children():
    loader = NativeLoader.__new__(NativeLoader)
    loader._recap = {}
    loader.index = {'training_episodes': [
        {'episode_index': 0, 'source_episode_uid': 'same-recording'},
        {'episode_index': 1, 'source_episode_uid': 'same-recording'}]}
    def child(ei, **kwargs):
        excluded = np.array([False, True, False] if ei == 0 else [True, False])
        return {'action': np.zeros((len(excluded), 58), np.float32), 'dagger.excluded': excluded}
    loader._sample_episode = child
    assert loader.sample_episode(0, purpose='recap')['dagger.steps_to_end'].tolist() == [2, 2, 1]
    assert loader.sample_episode(1, purpose='recap')['dagger.steps_to_end'].tolist() == [1, 0]


def test_reference_rate_is_measured_not_assumed():
    from convest.dagger.native import reference_timing
    measured = reference_timing(np.array([100, 33_000_100, 66_000_100, 99_000_100], np.int64))
    assert measured['nominal_fps'] == 30
    assert measured['exact_rate_hz'] == pytest.approx(1e9/33_000_000)
    assert measured['declared_device_rate_hz'] is None
