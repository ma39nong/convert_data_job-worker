"""Late cleaned spans must not repeatedly decode their recording's prefix."""
import av
import numpy as np
import pytest

from convest.dagger.native_loader import NativeLoader, rgb_array
from convest.dagger.training import VideoWriter


@pytest.fixture
def indexed_video(tmp_path):
    path = tmp_path / 'camera.mp4'
    writer = VideoWriter(path, 10)
    for i in range(300):
        image = np.zeros((48, 64, 3), np.uint8)
        image[:, :, 0] = i % 256
        image[:, i % 64, 1] = 255
        writer.add(image)
    writer.close()
    color = {'matrix': 'bt709', 'range': 'limited'}
    pts, preceding, pixels = [], [], []
    with av.open(str(path)) as video:
        for i, frame in enumerate(video.decode(video.streams.video[0])):
            if frame.key_frame:
                key = i
            pts.append(frame.pts)
            preceding.append(key)
            pixels.append(rgb_array(frame, color))
    loader = NativeLoader.__new__(NativeLoader)
    loader.root = tmp_path
    loader.index = {
        'training_episodes': [{'source_episode_uid': 'one'}],
        'sources': [{'source_episode_uid': 'one', 'camera_id': 'head',
                     'feature_key': 'observation.images.head',
                     'frame_index_path': 'frames.parquet', 'video_path': path.name,
                     'sampling_period_ns': 100_000_000}],
    }
    loader.protocol = {'video': {'observation.images.head': {'color': color}}}
    loader._frames = {'frames.parquet': {
        'capture_timestamp_ns': np.arange(300) * 100_000_000,
        'pts': pts, 'preceding_keyframe_index': preceding,
    }}
    return loader, pixels


def count_decoder(monkeypatch):
    from convest.dagger import native_loader
    original = av.open
    counts = {'seek': [], 'frames': 0, 'decode': 0}

    class Video:
        def __init__(self, *args, **kwargs):
            self.video = original(*args, **kwargs)
            self.streams = self.video.streams

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.video.close()

        def seek(self, *args, **kwargs):
            counts['seek'].append(args[0])
            return self.video.seek(*args, **kwargs)

        def decode(self, stream):
            counts['decode'] += 1
            for frame in self.video.decode(stream):
                counts['frames'] += 1
                yield frame

    monkeypatch.setattr(native_loader.av, 'open', Video)
    return counts


def test_late_span_matches_full_decode_and_skips_prefix(indexed_video, monkeypatch):
    loader, full = indexed_video
    counts = count_decoder(monkeypatch)
    indices = [270, 270, 271, 299]
    stamps = np.array([-300_000_000, *[i * 100_000_000 for i in indices]])
    result = list(loader.image_sequence(0, 'head', stamps))
    assert result[0] == (None, {'available': False, 'delta_ns': 300_000_000})
    for i, (pixels, audit) in zip(indices, result[1:]):
        np.testing.assert_array_equal(pixels, full[i])
        assert audit == {'available': True, 'source_frame_index': i,
                         'capture_timestamp_ns': i * 100_000_000, 'delta_ns': 0}
    assert counts['seek'] == [loader._frames['frames.parquet']['pts'][270]]
    assert counts['decode'] == 1 and counts['frames'] == 30


@pytest.mark.parametrize('stamps', [[], [-300_000_000, -200_000_000]])
def test_no_decode_for_empty_or_unavailable_span(indexed_video, monkeypatch, stamps):
    loader, _ = indexed_video
    counts = count_decoder(monkeypatch)
    result = list(loader.image_sequence(0, 'head', np.array(stamps, np.int64)))
    assert len(result) == len(stamps)
    assert all(pixels is None and not audit['available'] for pixels, audit in result)
    assert counts == {'seek': [], 'frames': 0, 'decode': 0}


def test_seek_does_not_relax_exact_pts_check(indexed_video):
    loader, _ = indexed_video
    loader._frames['frames.parquet']['pts'][271] += 1
    with pytest.raises(ValueError, match='PTS differs'):
        list(loader.image_sequence(0, 'head', np.array([27_100_000_000])))
