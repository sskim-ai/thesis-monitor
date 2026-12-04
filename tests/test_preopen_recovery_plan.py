"""An opening explains upstream omissions without minting dispatch authority."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from app.services.preopen_b2_supplement import complete_supplement, prepare_supplement
from app.services.preopen_recovery_plan import (
    CONTINUATION_UNAVAILABLE, NO_SAVED_REQUEST, earliest_stage, recovery_eligibility,
)
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest


START = datetime(2026, 12, 4, 7, 30, tzinfo=timezone(timedelta(hours=9)))


def fixtures(tmp_path):
    subjects = ('CORE_T', 'A_T', 'B_T', 'B2_T', 'B2_INITIAL', 'DONE', 'LIMITED')
    omitted = {t: dict(status=stage+'_UNISSUED_TIMEOUT') for t, stage in
               zip(subjects[:4], ('CORE', 'A', 'B', 'B2'), strict=True)}
    omitted['B2_INITIAL'] = dict(status='B2_NOT_ATTEMPTED_DEADLINE')
    omitted['LIMITED'] = dict(status='CORE_UNISSUED_TIMEOUT')
    base = SimpleNamespace(status='PARTIAL', is_current=True, subjects=subjects,
        session=date(2026, 12, 3), generation_id='original', source_generation_id='source',
        cutoff=START-timedelta(days=1), omitted=omitted, consumer_dir=tmp_path/'consumer',
        snapshot_pin=digest('snapshot'), terminal=dict(child_binding=dict(
            run_id='original', include_summary=True, limitation_subjects=['LIMITED']), stage_receipts=[]))
    window = SimpleNamespace(opening_session=START.date(), collection_start=START,
        collection_end=START+timedelta(minutes=15), delivery_end=START+timedelta(minutes=20))
    return base, window


def test_all_earliest_stages_are_diagnosed_with_existing_cutoff_and_no_authority(tmp_path):
    base, window = fixtures(tmp_path)
    report = recovery_eligibility(base, window, now=START)
    assert report['read_only'] and not report['dispatch_authorized']
    assert not report['collection_deadline_extended']
    assert report['remaining_collection_seconds'] == 900
    assert report['reserved_post_collection_finalization_seconds'] == 300
    assert list(report['subjects']) == list(base.subjects[:5])
    expected = {'CORE_T': (['CORE', 'A', 'B', 'B2'], 1365, False),
                'A_T': (['A', 'B', 'B2'], 1020, False),
                'B_T': (['B', 'B2'], 675, True), 'B2_T': (['B2'], 330, True)}
    for ticker, (stages, seconds, fits) in expected.items():
        row = report['subjects'][ticker]
        assert row['remaining_stages'] == stages
        assert row['reservation']['initial_seconds'] == seconds
        assert row['reservation']['fits_initial_window'] is fits
        assert not row['dispatch_authorized']
    assert report['subjects']['CORE_T']['reservation']['maximum_calls'] == 12
    assert report['subjects']['CORE_T']['reservation']['maximum_seconds'] == 4125
    assert CONTINUATION_UNAVAILABLE in report['subjects']['B_T']['reason_codes']
    assert NO_SAVED_REQUEST in report['subjects']['B2_INITIAL']['reason_codes']
    assert report['subjects']['B2_T']['reservation']['saved_b2_requires_original_timeout']
    assert list(tmp_path.iterdir()) == []


def test_remaining_time_updates_without_altering_base_and_all_attempts_may_not_fit(tmp_path):
    base, window = fixtures(tmp_path)
    original = deepcopy_json(base.terminal)
    report = recovery_eligibility(base, window, now=window.collection_end-timedelta(seconds=100))
    assert all(not r['reservation']['fits_initial_window'] for r in report['subjects'].values())
    assert all('INSUFFICIENT_PREPARATION_WINDOW' in r['reason_codes'] for r in report['subjects'].values())
    assert base.terminal == original
    expired = recovery_eligibility(base, window, now=window.collection_end+timedelta(seconds=1))
    assert expired['remaining_collection_seconds'] == 0


def deepcopy_json(value):
    return json.loads(json.dumps(value))


def test_saved_upstream_rows_are_verified_but_do_not_create_continuation_owner(tmp_path):
    base, window = fixtures(tmp_path)
    for name in ('MARKET', 'CORE'):
        row = dict(stage=name, status='PASS', errors=[], run_id='original', generation_id='original',
                   snapshot_sha256=base.snapshot_pin, request_sha256=digest(name),
                   output={'rows': [dict(subjects=['A_T'], output={'accepted': True})]})
        durable_json(base.consumer_dir/name.lower()/'response.json', row, exclusive=True)
        base.terminal['stage_receipts'].append(dict(stage=name, status='PASS',
            response_sha256=digest(row), logical_request_sha256=digest(name)))
    result = recovery_eligibility(base, window, now=START)['subjects']['A_T']
    assert all(r['status'] == 'BOUND_SAVED_STAGE' for r in result['saved_upstream'])
    assert result['executor'] == 'UNAVAILABLE' and not result['dispatch_authorized']
    (base.consumer_dir/'core/response.json').write_text('{}')
    changed = recovery_eligibility(base, window, now=START)['subjects']['A_T']
    assert changed['saved_upstream'][1]['status'] == 'SAVED_STAGE_UNAVAILABLE_OR_UNVERIFIED'
    assert 'UPSTREAM_ACCEPTED_STAGE_UNAVAILABLE_OR_UNVERIFIED' in changed['reason_codes']


def test_prepare_and_report_keep_non_b2_omissions_without_attempting_models(tmp_path, monkeypatch):
    from app.services import production_model_transport, stock_render_context
    base, window = fixtures(tmp_path)
    base.subjects = ('CORE_T', 'A_T', 'B_T', 'B2_INITIAL')
    opening = tmp_path/'opening'
    opening.mkdir()
    monkeypatch.setattr(stock_render_context, 'load_saved_render_context',
                        lambda **kw: pytest.fail('upstream omission cannot borrow a B2 context'))
    monkeypatch.setattr(production_model_transport, 'saved_b2_transport',
                        lambda **kw: pytest.fail('diagnostic plan cannot dispatch'))
    plan = prepare_supplement(opening, 'kr', window, base, tmp_path, now=START)
    assert not plan.frozen and not plan.contexts
    assert plan.statuses == dict(CORE_T=CONTINUATION_UNAVAILABLE, A_T=CONTINUATION_UNAVAILABLE,
                                B_T=CONTINUATION_UNAVAILABLE, B2_INITIAL=NO_SAVED_REQUEST)
    assert (opening/'recovery-eligibility.json').is_file()
    assert not (opening/'supplement-plan.json').exists()
    rows, report = asyncio.run(complete_supplement(plan, clock=lambda: START, runtime=None))
    assert set(rows) == set(base.subjects)
    assert report['planned'] == report['reserved'] == report['worker_dispatched'] == 0
    assert report['deferred'] == len(base.subjects)


@pytest.mark.parametrize('status,expected', [
    ('CORE_UNISSUED_TIMEOUT', 'CORE'), ('A_NOT_ATTEMPTED_BUDGET', 'A'),
    ('B_NOT_ATTEMPTED_DEADLINE', 'B'), ('B2_UNISSUED_TIMEOUT', 'B2'),
    ('NOT_ATTEMPTED_DEADLINE', 'CORE'), ('COMPLETE', None),
])
def test_earliest_stage_includes_unattempted_closures_without_matching_arbitrary_status(status, expected):
    assert earliest_stage({'status': status}) == expected


def test_recovery_planner_requires_zoned_clock(tmp_path):
    base, window = fixtures(tmp_path)
    with pytest.raises(ValueError, match='aware_clock'):
        recovery_eligibility(base, window, now=START.replace(tzinfo=None))
