"""Real MCAP admission and conservative handling of original recorder evidence."""
import ast
import json
from copy import deepcopy
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from dagger_fixture import episode, seal
from test_dagger_workflow import config, engine
from convest import mcap_input
from convest.dagger import input_policy as policy
from convest.dagger.common import digest, write_json
from convest.dagger.conformance import TOOLS


def status(path, value):
    marker=json.loads((path/'manifest.json').read_text());marker['status']=value
    write_json(path/'manifest.json',marker)
    files=[p for p in sorted(path.rglob('*')) if p.is_file() and p.name!='checksums.sha256']
    (path/'checksums.sha256').write_text(''.join(digest(p)+'  '+p.relative_to(path).as_posix()+'\n' for p in files))


@pytest.mark.parametrize('group',list('ABCD'))
def test_scan_uses_folder_not_old_review_or_completion_labels(tmp_path,group):
    raw=episode(tmp_path/'raw',grade=group,interventions=1)
    info=json.loads((raw/'episode.json').read_text())
    info['quality'].update(grade='D' if group!='D' else 'A',review_ready=False)
    info.pop('end_reason');info.pop('task_result')
    write_json(raw/'episode.json',info);seal(raw);status(raw,'recording')
    e=engine(tmp_path,config(tmp_path,tmp_path/'raw'));e.scan()
    item=next(iter(e.state['items'].values()))
    assert item['state']=='ready' and item['group']==group
    if group in 'CD':
        e.convert(item);assert item['state']=='archive_only' and not item['outputs']


def test_missing_labels_allow_real_legacy_conversion_without_modifying_raw(tmp_path):
    raw=episode(tmp_path/'raw',interventions=1)
    info=json.loads((raw/'episode.json').read_text());info.pop('end_reason');info.pop('task_result')
    info['quality'].update(grade='D',review_ready=False)
    write_json(raw/'episode.json',info)
    write_json(raw/'collection_state.json',dict(state='interrupted',finalized=False,failures=['old error']))
    seal(raw);status(raw,'failed')
    before={str(p):digest(p) for p in raw.rglob('*') if p.is_file()}
    with pytest.raises(ValueError,match='manifest.status'):mcap_input.integrity(raw)
    assert policy.integrity(raw)['messages']>0
    e=engine(tmp_path,config(tmp_path,tmp_path/'raw'));e.tick()
    item=next(iter(e.state['items'].values()))
    assert item['state']=='converted',item
    assert set(item['outputs'])=={'BC','RECAP'}
    rows=pq.read_table(Path(item['outputs']['RECAP'])/'data/chunk-000/episode_000000.parquet').to_pydict()
    assert not any(rows['recap.result_known']) and not any(rows['recap.value_mask'])
    assert before=={str(p):digest(p) for p in raw.rglob('*') if p.is_file()}
    # A genuine container CRC failure remains blocking, even with updated hashes.
    data=bytearray((raw/'data.mcap').read_bytes());data[-12]^=1
    (raw/'data.mcap').write_bytes(data);seal(raw);status(raw,'failed')
    with pytest.raises(Exception):policy.integrity(raw)


def report():
    return dict(verdict={'result':'rejected'},partial_run=False,results=[
        dict(check_id='ST-001',status='pass',counts_toward_verdict=True),
        dict(check_id='ST-002',status='fail',counts_toward_verdict=True,
             evidence=dict(missing=['task_result','end_reason'],empty=[])),
        dict(check_id='ST-003',status='fail',counts_toward_verdict=True,evidence={'expected':'complete','actual':'failed'}),
        dict(check_id='MC-001',status='pass',counts_toward_verdict=True)])


def metadata():
    return {**dict.fromkeys(policy.REQUIRED_FIELDS,'recorded'),
            'recorder':dict(name='recorder',version='1',commit='abc')}


def test_label_admission_keeps_rejection_and_checks_hidden_st002_requirements():
    raw=report();before=deepcopy(raw)
    accepted=policy.recorder_admission(raw,metadata(),self_contained=True)
    assert accepted['original_result']=='rejected' and accepted['format_certification']=='NOT_ASSERTED'
    assert accepted['ignored_label_checks']==['ST-002','ST-003'] and raw==before
    for field in ('task_id','recorder'):
        info=metadata();info.pop(field)
        with pytest.raises(ValueError):policy.recorder_admission(raw,info,self_contained=True)
    with pytest.raises(ValueError):policy.recorder_admission(raw,metadata(),self_contained=False)


@pytest.mark.parametrize('fault',['integrity','indeterminate','partial','other_field','missing_check','missing_scenario'])
def test_admission_never_waives_other_failures(fault):
    raw=report()
    if fault=='integrity':raw['results'][-1]['status']='fail'
    if fault=='indeterminate':raw['results'][1]['status']='indeterminate'
    if fault=='partial':raw['partial_run']=True
    if fault=='other_field':raw['results'][1]['evidence']['missing'].append('source_id')
    if fault=='missing_check':raw['results']=raw['results'][:1]
    if fault=='missing_scenario':raw['verdict']['missing_scenarios']=['S1']
    with pytest.raises(ValueError):policy.recorder_admission(raw,metadata(),self_contained=True)


def test_policy_remaining_fields_match_original_checker():
    tree=ast.parse((TOOLS/'recorder-conformance/scripts/conformance/checks/structure.py').read_text())
    original=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign)
                  and any(isinstance(t,ast.Name) and t.id=='EPISODE_FIELDS' for t in n.targets))
    assert set(original)-policy.OUTCOME_FIELDS==set(policy.REQUIRED_FIELDS)


@pytest.mark.parametrize('change',[None,'report','metadata','group','proof'])
def test_admission_proof_binds_original_report_metadata_and_folder(tmp_path,change):
    source=tmp_path/'A/episode1';source.mkdir(parents=True)
    info=metadata();write_json(source/'episode.json',info)
    (source/'devices.yaml').write_text('fixture: true');(source/'configs').mkdir()
    raw=report();raw['runs']=[dict(episode_dir=str(source))]
    file=tmp_path/'audit/report.json';write_json(file,raw)
    original=file.read_bytes();accepted=policy.admission_file(file,source)
    assert file.read_bytes()==original
    group='A'
    if change=='report':raw['results'][-1]['status']='fail';write_json(file,raw)
    if change=='metadata':info['task_id']='different'
    if change=='group':group='B'
    if change=='proof':accepted['ignored_label_checks']=[]
    if change:
        with pytest.raises(ValueError):policy.verify_admission(accepted,file,info,group)
    else:policy.verify_admission(accepted,file,info,group)
