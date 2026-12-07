"""Selection and Source-only lookup boundaries; no suppliers, DB or models."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.services.monitoring_summary import summary_message
from app.services.preopen_base import read_preopen_base
from app.services.preopen_roster import roster_projection
from app.services.research_no_send_run import TERMINAL
from app.services.unified_run_artifacts import durable_json, load_json
from app.services.unified_snapshot_contract import digest
from tests.test_preopen_briefing import _terminal
from tests.test_preopen_supplement_view import _stock


DAY = date(2026, 11, 23)
OPEN = datetime.fromisoformat('2026-11-24T22:30:00+09:00')


def registered(root, monkeypatch, *, tag=None, partial=False, failed=False, bad_identity=False,
               complete_partial=False):
    initial = root / ('fixture-' + (tag or 'normal'))
    directory, _ = _terminal(initial, monkeypatch, completed=str(DAY), partial=partial)
    result = load_json(directory / 'terminal.json')
    original_detail = result['messages'][-1]
    subjects = tuple(result['child_binding']['message_ids'][2:])
    destination = root / 'one-shot' / '2026-11-24' / tag if tag else root / f'us-{DAY}'
    generation = f'local-us-{DAY}' + (f'-once-{tag}' if tag else '')
    cutoff = datetime.fromisoformat('2026-11-24T10:00:00+09:00' if tag else '2026-11-24T07:10:00+09:00')
    binding = dict(result['child_binding'], run_id=generation+'-consumer', source_generation=generation+'-source',
                   cutoff=cutoff.isoformat(), cohort_sha256=digest(subjects), plan_sha256=digest('plan'),
                   source_relationship_sha256=digest('relationship'))
    stock = {t: _stock(t, binding['source_generation'], acquired=True) for t in subjects}
    if bad_identity:
        stock[subjects[0]]['preopen_source']['security']['ticker'] = 'OTHER'
    source = dict(stocks=stock, source_generation_id=binding['source_generation'])
    binding['consumed_source_sha256'] = digest(source)
    snapshot = dict(child_binding=binding, collection=dict(market='us', monitoring_input=source,
                    production_envelope=dict(generation_id=binding['run_id'], subjects=list(subjects))))
    pin = digest(snapshot)
    detail = dict(original_detail, generation_id=binding['run_id'], snapshot_sha256=pin)
    details = [detail]
    if complete_partial:
        for ticker in result['unissued']:
            added = deepcopy(detail)
            added.update(message_id=ticker)
            added['summary_row'].update(ticker=ticker)
            details.append(added)
        result.update(status=TERMINAL, unissued={})
    summary = summary_message(market='us', generation=binding['run_id'], subjects=subjects,
        messages=details, omitted=result['unissued'], completed=str(DAY), cutoff=cutoff.isoformat())
    messages = [dict(result['messages'][0], generation_id=binding['run_id']), summary, *details]
    messages = [dict(m, snapshot_sha256=pin, NO_SEND=True) for m in messages]
    result.update(child_binding=binding, messages=messages, messages_sha256=digest(messages),
                  preopen_roster=roster_projection(snapshot, pin), completed_at=(cutoff+timedelta(minutes=20)).isoformat())
    if failed:
        result.update(status='FAILED_NO_SEND')
        result.pop('messages'); result.pop('messages_sha256')
    intent = dict(market='us', session=str(DAY), code_commit='c'*40, configuration_sha256='d'*64,
        basis='LOCAL_OPERATOR_SCHEDULED_NO_SEND', normal_messages_sent=False,
        consent_basis='LOCAL_USER_MANAGED_CONFIGURATION_NOT_EXTERNAL_OR_DAILY_HUMAN_SIGNATURE',
        roster_subject_count=len(subjects), max_http_basis='PENDING_FROZEN_SOURCE_PLAN')
    if tag:
        intent.update(one_shot_tag=tag, one_shot_date='2026-11-24')
    durable_json(destination/'intent.json', intent)
    durable_json(destination/'terminal.json', result)
    consumer = destination/'results'/'unified-snapshot-runs'/binding['run_id']
    durable_json(consumer/'terminal.json', result)
    durable_json(consumer/'snapshots'/(pin+'.json'), snapshot)
    if tag:
        audit = dict(contract='canonical-registration-eligibility-audit-v1', approval_subjects=list(subjects),
            captured_at=(cutoff-timedelta(minutes=1)).isoformat(), capture_receipt_sha256='a'*64,
            original_rows_sha256='b'*64, private_thesis_exported=False, source_or_economic_grant=False,
            subjects=[dict(ticker=t, canonical_eligible=True, detected_market='us', requested=True,
                           requested_markets=['us'], scope_denials=[], excluded_reasons=[]) for t in subjects],
            markets=dict(us=dict(eligible=list(subjects), requested=list(subjects), excluded=[], scope_denials=[])))
        durable_json(destination/'registration-eligibility.json', audit)
    return destination, result


def test_completed_backfill_preserves_failed_cycle_and_provides_current_analysis(tmp_path, monkeypatch):
    directory, _ = registered(tmp_path, monkeypatch, failed=True)
    before = (directory/'terminal.json').read_bytes()
    backfill, original = registered(tmp_path, monkeypatch, tag='us-20261124-b4a00001')
    read = read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN)
    assert read.status == read.expected_cycle_status == 'FAILED'
    assert read.selected_status == 'COMPLETE' and read.selected_kind == 'REGULAR_BACKFILL'
    assert read.is_current and read.generation_id == original['child_binding']['run_id']
    assert read.messages == tuple(original['messages'])
    assert all('preopen' in r for r in read.query_rows())
    assert read.source_snapshot()['child_binding'] == original['child_binding']
    assert (directory/'terminal.json').read_bytes() == before
    assert read.consumer_dir.is_relative_to(backfill)


def test_normal_complete_wins_and_partial_uses_complete_backfill(tmp_path, monkeypatch):
    registered(tmp_path, monkeypatch, tag='us-20261124-b4a00001')
    directory, _ = registered(tmp_path, monkeypatch)
    assert read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN).selected_kind == 'REGULAR'
    # Rebuild a true partial and same-cohort backfill (including omitted ticker).
    registered(tmp_path, monkeypatch, partial=True)
    backfill, complete = registered(tmp_path, monkeypatch, tag='us-20261124-b4a00001', partial=True)
    # Partial backfills are never a replacement for a current partial.
    read = read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN)
    assert read.selected_kind == 'REGULAR' and read.selected_status == 'PARTIAL'
    assert any(d['reason'] == 'preopen_backfill_not_complete' for d in read.selection_diagnostics)
    registered(tmp_path, monkeypatch, tag='us-20261124-b4a00001', partial=True, complete_partial=True)
    read = read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN)
    assert read.selected_kind == 'REGULAR_BACKFILL' and read.selected_status == 'COMPLETE'
    assert read.status == 'PARTIAL' and read.is_current and len(read.subjects) == 2


@pytest.mark.parametrize('fault,expected', [
    ('private', 'preopen_local_regular_provenance_gap'),
    ('snapshot', 'preopen_source_snapshot_drift'),
    ('registration', 'preopen_backfill_registration_gap'),
    ('consumer', 'preopen_backfill_consumer_terminal_drift'),
    ('future', 'preopen_base_not_available_at_opening'),
    ('stop', 'preopen_backfill_not_complete'),
    ('roster', 'preopen_backfill_roster_projection_drift'),
])
def test_ineligible_backfill_never_gains_decision_authority(tmp_path, monkeypatch, fault, expected):
    registered(tmp_path, monkeypatch, failed=True)
    directory, result = registered(tmp_path, monkeypatch, tag='us-20261124-b4a00001')
    consumer = directory/'results'/'unified-snapshot-runs'/result['child_binding']['run_id']
    if fault == 'private':
        p=directory/'intent.json'; v=load_json(p); v['basis']='AUTHENTICATED_MCP_RESEARCH'; durable_json(p,v)
    elif fault == 'snapshot':
        p=next((consumer/'snapshots').glob('*.json')); v=load_json(p); v['collection']['monitoring_input']['redacted']=True; durable_json(p,v)
    elif fault == 'registration':
        p=directory/'registration-eligibility.json'; v=load_json(p); v['markets']['us']['eligible']=[]; durable_json(p,v)
    elif fault == 'consumer':
        p=consumer/'terminal.json'; v=load_json(p); v['status']='FAILED_NO_SEND'; durable_json(p,v)
    elif fault == 'future':
        result['completed_at']=(OPEN+timedelta(seconds=1)).isoformat(); durable_json(directory/'terminal.json',result)
    elif fault == 'stop':
        (directory/'STOP').write_text('preserve')
    else:
        result['preopen_roster']['sha256']='0'*64
        durable_json(directory/'terminal.json',result); durable_json(consumer/'terminal.json',result)
    read = read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN, allow_reference=False)
    assert not read.is_current and not read.messages
    assert any(d['reason']==expected for d in read.selection_diagnostics)


def test_multiple_complete_backfills_are_explicitly_ambiguous(tmp_path, monkeypatch):
    registered(tmp_path, monkeypatch, failed=True)
    for tag in ('us-20261124-b4a00001','us-20261124-b4a00002'):
        registered(tmp_path, monkeypatch, tag=tag)
    read = read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN)
    assert not read.is_current and read.selected_kind == 'NONE'
    assert any(d['reason']=='preopen_backfill_multiple_complete_candidates' for d in read.selection_diagnostics)


def test_failed_current_source_lookup_is_independent_of_model_success(tmp_path, monkeypatch):
    registered(tmp_path, monkeypatch, failed=True, partial=True)
    read = read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN)
    assert not read.is_current and not read.messages and read.rows == ()
    assert len(read.query_rows())==2 and all('preopen' in r for r in read.query_rows())
    assert read.lookup_source['kind']=='CURRENT_REGULAR_SOURCE_ONLY'
    assert read.lookup_source['decision_authority'] is False
    assert all(set(r)=={'ticker','preopen'} for r in read.query_rows())
    assert all(set(r['preopen'])=={'security','event_watermarks'} for r in read.query_rows())


def test_bad_identity_limits_one_lookup_and_snapshot_drift_limits_all(tmp_path, monkeypatch):
    directory, result = registered(tmp_path, monkeypatch, failed=True, partial=True, bad_identity=True)
    read = read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN)
    rows=read.query_rows()
    assert len(rows)==2 and rows[0]=={'ticker':rows[0]['ticker']} and 'preopen' in rows[1]
    p=next(directory.rglob('snapshots/*.json')); s=load_json(p); s['collection']['market']='kr'; durable_json(p,s)
    bad=read_preopen_base(tmp_path, 'us', DAY, as_of=OPEN)
    assert bad.query_rows()==() and not bad.messages
    assert any(d['reason']=='preopen_source_snapshot_drift' for d in bad.selection_diagnostics)


def test_source_lookup_never_uses_future_snapshot_or_foreign_recovery_folder(tmp_path, monkeypatch):
    registered(tmp_path/'private-recovery', monkeypatch, failed=True)
    read=read_preopen_base(tmp_path,'us',DAY,as_of=OPEN)
    assert not read.query_rows() and not read.messages
    directory, _=registered(tmp_path,monkeypatch,failed=True)
    read=read_preopen_base(tmp_path,'us',DAY,as_of=datetime.fromisoformat('2026-11-24T07:09:00+09:00'))
    assert not read.query_rows() and not read.is_current


def test_reference_analysis_does_not_replace_current_lookup_cohort(tmp_path, monkeypatch):
    from tests.test_preopen_base import _terminal as legacy_terminal
    legacy_terminal(tmp_path, market='us', session='2026-11-20', include_summary=False,
                    details=[dict(message_id='OLD', text='old analysis', plan_sha256='saved')])
    registered(tmp_path, monkeypatch, failed=True, partial=True)
    read=read_preopen_base(tmp_path,'us',DAY,as_of=OPEN)
    assert read.session == date(2026,11,20) and read.selected_kind == 'HISTORICAL_REGULAR'
    assert not read.is_current and read.subjects == ('OLD',)
    assert len(read.query_rows()) == 2 and 'OLD' not in {r['ticker'] for r in read.query_rows()}
    assert read.lookup_source['session'] == DAY.isoformat() and read.lookup_source['decision_authority'] is False


@pytest.mark.parametrize('field',['completed_at','first_failure'])
def test_later_failure_receipt_is_not_used_at_earlier_opening(tmp_path,monkeypatch,field):
    directory,result=registered(tmp_path,monkeypatch,failed=True)
    future=(OPEN+timedelta(seconds=1)).isoformat()
    result[field]=dict(at=future) if field=='first_failure' else future
    durable_json(directory/'terminal.json',result)
    read=read_preopen_base(tmp_path,'us',DAY,as_of=OPEN)
    assert not read.query_rows()
    assert any(d['reason']=='preopen_base_not_available_at_opening' for d in read.selection_diagnostics)


def test_active_current_cycle_does_not_select_a_backfill(tmp_path, monkeypatch):
    directory,_=registered(tmp_path,monkeypatch)
    (directory/'terminal.json').unlink()
    registered(tmp_path,monkeypatch,tag='us-20261124-b4a00001')
    read=read_preopen_base(tmp_path,'us',DAY,as_of=OPEN)
    assert read.status=='IN_PROGRESS' and not read.is_current and read.selected_kind=='NONE'


def test_wrong_current_cohort_is_rejected_and_as_of_must_be_zoned(tmp_path, monkeypatch):
    registered(tmp_path,monkeypatch,failed=True,partial=True)
    registered(tmp_path,monkeypatch,tag='us-20261124-b4a00001')
    read=read_preopen_base(tmp_path,'us',DAY,as_of=OPEN)
    assert any(d['reason']=='preopen_backfill_current_cohort_mismatch' for d in read.selection_diagnostics)
    with pytest.raises(ValueError,match='unzoned_as_of'):
        read_preopen_base(tmp_path,'us',DAY,as_of=datetime(2026,11,24))


def test_current_regular_finished_after_freeze_is_not_reported_as_corrupt(tmp_path,monkeypatch):
    directory,result=registered(tmp_path,monkeypatch)
    result['completed_at']=(OPEN+timedelta(seconds=1)).isoformat()
    durable_json(directory/'terminal.json',result)
    read=read_preopen_base(tmp_path,'us',DAY,as_of=OPEN)
    assert read.status=='NOT_AVAILABLE_AT_OPENING' and not read.is_current
    assert any(d['reason']=='preopen_base_not_available_at_opening' for d in read.selection_diagnostics)


def test_unsafe_one_shot_root_does_not_block_current_partial(tmp_path,monkeypatch):
    registered(tmp_path,monkeypatch,partial=True)
    outside=tmp_path/'outside'; outside.mkdir()
    (tmp_path/'one-shot').symlink_to(outside,target_is_directory=True)
    read=read_preopen_base(tmp_path,'us',DAY,as_of=OPEN)
    assert read.selected_kind=='REGULAR' and read.selected_status=='PARTIAL' and read.is_current
    assert any(d['reason']=='preopen_backfill_unsafe_root' for d in read.selection_diagnostics)
