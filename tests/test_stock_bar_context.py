"""Stock observation labels cannot become completed-session authority."""

from copy import deepcopy
from types import SimpleNamespace

from app.services.stock_bar_context import CONTRACT, project_stock_bar_context


def reference():
    return dict(source=dict(bar_as_of_label='2026-12-10'), evidence=[
        dict(evidence_id='summary', kind='summary', timeframe='daily',
             bar_as_of_label='2026-12-10', data=dict(
                 latest={tf: dict(date=day) for tf, day in (
                     ('daily', '2026-12-10'), ('weekly', '2026-12-07'), ('monthly', '2026-12-01'))},
                 history={tf: dict(bar_completion='NOT_VERIFIED') for tf in ('daily', 'weekly', 'monthly')})),
        dict(evidence_id='daily-facts', kind='structure_facts', timeframe='daily',
             bar_as_of_label='2026-12-10', data=dict(structure_facts=[dict(
                 timeframe='daily', current_bar_label='2026-12-10',
                 current_known_in_progress=True, confirmation_eligible=False)])),
    ])


def test_observed_progress_keeps_stock_completion_unknown_without_date_arithmetic():
    raw = reference()
    before = deepcopy(raw)
    result = project_stock_bar_context(raw)
    assert result['observed_bar_label'] == '2026-12-10'
    assert result['bar_state'] == 'IN_PROGRESS'
    assert result['completed_session'] is None
    assert result['completion_verified'] is False
    assert result['timeframes']['weekly']['observed_bar_label'] == '2026-12-07'
    assert result['timeframes']['weekly']['bar_state'] == 'COMPLETION_UNVERIFIED'
    assert raw == before


def test_false_progress_and_completion_word_do_not_certify_an_ended_bar():
    raw = reference()
    raw['evidence'][0]['data']['history']['daily']['bar_completion'] = 'COMPLETED'
    raw['evidence'][1]['data']['structure_facts'][0]['current_known_in_progress'] = False
    result = project_stock_bar_context(raw)
    assert result['bar_state'] == 'COMPLETION_UNVERIFIED'
    assert result['timeframes']['daily']['completion_claims'] == ['COMPLETED']
    assert result['completed_session'] is None
    assert result['completion_verified'] is False


def test_old_or_different_axis_progress_does_not_change_current_daily_state():
    raw = reference()
    fact = raw['evidence'][1]['data']['structure_facts'][0]
    fact['current_bar_label'] = '2026-12-09'
    assert project_stock_bar_context(raw)['bar_state'] == 'COMPLETION_UNVERIFIED'
    fact.update(timeframe='weekly', current_bar_label='2026-12-07')
    result = project_stock_bar_context(raw)
    assert result['bar_state'] == 'COMPLETION_UNVERIFIED'
    assert result['timeframes']['weekly']['bar_state'] == 'IN_PROGRESS'


def test_conflicting_source_and_summary_labels_remain_visible_without_selection():
    raw = reference()
    raw['evidence'][0]['data']['latest']['daily']['date'] = '2026-12-09'
    result = project_stock_bar_context(raw)
    assert result['observed_bar_label'] == '2026-12-10'
    assert result['bar_state'] == 'CONFLICTING_LABELS'
    assert result['timeframes']['daily']['observed_bar_label'] is None
    assert result['timeframes']['daily']['observed_labels'] == ['2026-12-09', '2026-12-10']
    assert result['completed_session'] is None


def test_r13_multi_axis_envelope_does_not_borrow_daily_date_for_weekly_fact():
    raw = dict(source=dict(bar_as_of_label='2026-12-10'), evidence=[
        dict(kind='summary', timeframe='daily', data=dict(input_basis=[
            dict(kind='daily', last_input_bar_label='2026-12-10', bar_completion='NOT_VERIFIED'),
            dict(kind='weekly', last_input_bar_label='2026-12-07', bar_completion='NOT_EXPOSED')])),
        dict(kind='structure_facts', timeframe='multiple', bar_as_of_label='2026-12-10',
             data=dict(structure_facts=[dict(timeframe='weekly', current_known_in_progress=True)])),
    ])
    result = project_stock_bar_context(raw)
    assert result['timeframes']['weekly']['observed_bar_label'] == '2026-12-07'
    assert result['timeframes']['weekly']['bar_state'] == 'COMPLETION_UNVERIFIED'
    assert result['timeframes']['monthly']['bar_state'] == 'NOT_PROVIDED'


def test_absent_and_legacy_label_only_references_stay_distinct():
    absent = project_stock_bar_context(None)
    legacy = project_stock_bar_context(dict(source=dict(bar_as_of_label='2026-11-13')))
    assert absent['bar_state'] == 'NOT_PROVIDED'
    assert legacy['observed_bar_label'] == '2026-11-13'
    assert legacy['bar_state'] == 'COMPLETION_UNVERIFIED'
    assert legacy['completed_session'] is None


def test_unadmitted_observation_copy_cannot_supply_progress_authority():
    raw = reference()
    raw['observations'] = dict(structure_events=deepcopy(raw['evidence'][1]['data']['structure_facts']))
    raw['evidence'] = raw['evidence'][:1]
    assert project_stock_bar_context(raw)['bar_state'] == 'COMPLETION_UNVERIFIED'


def test_marker_corrects_only_new_holder_finding_and_retains_legacy_chart(monkeypatch):
    from app.services import monitoring_summary
    from app.services.exact_research_holder import project_holder
    from app.services.exact_research_holder_review import build_context
    from app.services.unified_snapshot_contract import digest
    from tests.test_exact_research_holder_review import reviewed_output
    from tests.test_exact_research_runtime import transport

    common = dict(holder='HOLD', economic='WAIT', action_class='WAIT', technical='MIXED', action='조건 확인')
    monkeypatch.setattr(monitoring_summary, 'accepted_stock_summary', lambda *a: common)
    frame = transport(with_holder=True)
    raw = reference()
    raw['instrument'] = frame['stock_reference']['handoff']['instrument']
    frame['stock_reference']['handoff'] = raw
    projection = frame['holder_context']
    projection['context']['stock'].update(handoff_sha256=digest(raw), evidence_ids=['summary', 'daily-facts'])
    projection['sha256'] = digest(projection['context'])
    before = deepcopy(frame)
    findings = []
    for version in (None, CONTRACT):
        private = build_context(projection, frame['stock_reference'], ticker='XACT',
            completed_session='2026-12-09', analysis_as_of=frame['request_scope']['analysis_as_of'],
            stock_bar_context_version=version)
        output = reviewed_output(private)
        plan = SimpleNamespace(base=SimpleNamespace(accepted_calibration=SimpleNamespace(
            decision={'holder_reason': '수락한 이유'})),
            b2_result=dict(output=dict(new_buyer_shadow=dict(active_risk_refs=[], personal_holder_review=output))),
            b2_request=dict(provider_request=dict(input=dict(personal_holder_context=private))),
            acceptance_sha256='d'*64)
        findings.append(project_holder(projection, frame['stock_reference'], packet=SimpleNamespace(ticker='XACT'),
            plan=plan, entry_context={}, company_text_sha256='e'*64))
    legacy, current = [f['chart'] for f in findings]
    assert legacy['stock_completed_session'] == '2026-12-10'
    assert 'stock_bar_context' not in legacy
    assert current['stock_observed_bar_label'] == '2026-12-10'
    assert current['stock_bar_state'] == 'IN_PROGRESS'
    assert current['stock_completed_session'] is None
    assert current['canonical_completed_session'] == '2026-12-09'
    assert current['independent_view'] == legacy['independent_view']
    assert current['review_evidence_ids'] == legacy['review_evidence_ids']
    assert findings[0]['text'] == findings[1]['text']
    assert frame == before
