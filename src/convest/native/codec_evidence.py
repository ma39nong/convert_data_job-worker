"""Persist measured codec evidence, separately from publication certification."""
import json
from pathlib import Path

from .common import digest, write_json
from .exporter import seal


CODEC_RULES = ('video.codec_evidence', 'video.colour', 'video.rgb_independent',
               'video.remux_timing', 'source.rgb', 'source.frame_coverage')


def record(package, report_file, binding):
    package, report_file = Path(package).resolve(), Path(report_file).resolve()
    binding = json.loads(Path(binding).read_text())
    manifest_path = package/'meta/platform_manifest.json'
    if (Path(binding['package']).resolve() != package
            or binding['manifest_sha256'] != digest(manifest_path)):
        raise ValueError('Codec audit is not bound to this unchanged dataset')
    report = json.loads(report_file.read_text())
    if Path(report['package']).resolve() != package or report['profile'] != 'native_indexed_v2':
        raise ValueError('Codec report describes a different package/profile')
    index = json.loads((package/'meta/platform_index.json').read_text())
    count = len(index['sources'])
    # Frame coverage is reported per source topic; each current media source is
    # one complete track. Multiple parts share one topic, so count unique pairs.
    topic_count = len({(s['source_episode_uid'], s['source_topic']) for s in index['sources']})
    expected = {rule: topic_count if rule == 'source.frame_coverage' else count for rule in CODEC_RULES}
    expected['video.remux_timing'] = sum(s['publication']['mode']=='remux' for s in index['sources'])
    for rule in CODEC_RULES:
        counts = {'pass': expected[rule]} if expected[rule] else {}
        if report['rules'].get(rule, {}).get('counts', {}) != counts:
            raise ValueError(f'Codec scope not fully verified: {rule}')
    manifest = json.loads(manifest_path.read_text())
    files = {r['path']: r for r in manifest['files']}
    media = []
    for source in index['sources']:
        entry = files[source['video_path']]
        if digest(package/entry['path']) != entry['sha256']:
            raise ValueError('Video changed after codec audit')
        media.append(entry)
    evidence = dict(status='PASSED', scope='measured_codec_and_colour_only',
        publication_certified=False, human_approval_asserted=False,
        source_report_sha256=digest(report_file), source_report_result=report['result'],
        audited_manifest_sha256=binding['manifest_sha256'], rules={
            rule: report['rules'][rule] for rule in CODEC_RULES}, videos=media,
        attestation_code_sha256=digest(Path(__file__)))
    write_json(package/'processing/codec_compliance.json', evidence)
    proto = json.loads((package/'meta/platform_protocol.json').read_text())
    proto['config_compliance']['status'] = 'passed'
    proto['config_compliance']['evidence_ref'] = 'processing/codec_compliance.json'
    proto['integrity']['codec_report'] = 'processing/codec_compliance.json'
    for video in proto['video'].values():
        video['publication']['color_validation'] = 'passed'
    write_json(package/'meta/platform_protocol.json', proto)
    seal(package, proto['lineage']['generator']['commit'])
    return evidence
