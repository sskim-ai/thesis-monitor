"""Offline arithmetic/owner and display tests; no actual KIS evidence is created."""
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.services.completed_session_current_price import BAR_FIELDS, canonical_fingerprint
from app.services.preopen_applicability import assess_stock
from app.services.preopen_base import PreopenBase
from app.services.preopen_briefing import PREOPEN_COMPACT_V3, preopen_window, render_briefing
from app.services.preopen_regular_close import regular_close_references
from app.services.unified_snapshot_contract import digest, encoded
from tests.test_batch4_render_compact import AT, DAY, fixture


def seal(row, field):
    row[field] = digest({k: v for k, v in row.items() if k != field})
    return row


def synthetic_state(security):
    """Minimal valid value for the actual typed state and projection validators."""
    sid, ticker = security['canonical_security_id'], security['ticker']
    x = '1' * 64
    row = dict(date=str(DAY), open=91, high=94, low=89, close=92, volume=1)
    return seal(dict(
        contract='completed-current-price-state-v1', ticker=ticker, security_id=sid, source_generation='test-source',
        target_session=str(DAY), state='AVAILABLE', required_owner_contract='kiwoom-us-completed-session-price-v2',
        required_source_role='COMPLETED_REGULAR_SESSION_CLOSE', planner_slot_ref='test-slot', provider_plan_sha256=x,
        source_input_sha256=x, request_ref='test-request', attempt_refs=['test-attempt'], source_receipt_ref='test-receipt',
        raw_sha256=x, provider_result='ACQUIRED_SUCCESS_BODY', observation_time='2026-12-04T21:10:00Z',
        temporal_provenance={}, decision_version='completed-price-availability-v1',
        field_eligibility={'current_price':True,'technical_injection':False}, scope='SUBJECT_PRICE_CURRENT_SESSION',
        does_not_affect_other_subjects=True, reason_code='LOCKED_COMPLETED_CLOSE_OWNER_QUALIFIED',
        numeric_owner=seal(dict(
            contract='kiwoom-us-completed-session-price-v2', generation_id='test-source', acquisition_id='price-test',
            ticker=ticker, canonical_security_id=sid, market='us', exchange='ND', currency='USD',
            source_role='usa20590_completed_daily', adjustment_basis='regular_close', target_session=str(DAY),
            calendar_receipt={}, source_plan_sha256=x, source_receipt_sha256=x, raw_sha256=[x], normalized_sha256=digest(row),
            availability='AVAILABLE', denial_reasons=[], selected_row=row,
            selected_row_fingerprint=canonical_fingerprint({k:row.get(k) for k in BAR_FIELDS}),
            current_price=92.0, price_as_of=str(DAY), target_integrity={'valid':True,'bar_count':1},
            source_integrity={'valid':True,'bar_count':1}, out_of_scope_rows=[],
            price_role='COMPLETED_REGULAR_SESSION_CLOSE', basis='PROVIDER_HISTORICAL_DAILY_CLOSE',
            supplement_generation_id='test-source', supplement_requested_at='2026-12-04T21:09:59+00:00',
            supplement_source_sha256=x, documentation_sha256=x,
            technical_compatibility={'raw_price_display_allowed':True,'technical_target_injection_allowed':False}),
            'projection_sha256')), 'receipt_sha256')


def make_case(tmp_path, edit_state=lambda s:None, edit_row=lambda s:None):
    legacy, sources = fixture()
    row = legacy.rows[0]
    sec = dict(ticker='AAA', canonical_company_id='issuer', canonical_security_id='security',
               country='US', exchange='NASDAQ', security_type='common_stock')
    row.update(economic='ATTRACTIVE', entry_quality='SUPPORTED', action_class='REVIEW_NOW')
    row['preopen'].update(security=sec, security_id='security', active_material_risk=False,
        technical_state='SUPPORTIVE', support=dict(candidate_id='s', low=95, high=105),
        support_scenario=dict(target=120, target_basis='canonical', intersection='DISPLAYABLE',
                              rr2_low=95, rr2_high=100),
        economics=dict(candidate_id='e',side='LOW',price=100,status='CONDITIONAL',price_basis='adjusted_close'))
    row['preopen']['current_scenario'].update(status='intact', applicable_from=100)
    owner = synthetic_state(sec)
    edit_state(owner)
    edit_row(row)
    prepared = {'AAA':{'view':{'packet':{'stocks':[{'ticker':'AAA','current_price_state':owner}]}}}}
    monitoring = dict(source_generation_id='test-source',prepared=prepared)
    binding = dict(market='us', run_id='test-consumer',source_generation='test-source',
        consumed_source_sha256=digest(monitoring))
    snapshot = dict(child_binding=binding, collection=dict(market='us',monitoring_input=monitoring,
        production_envelope=dict(generation_id='test-consumer',subjects=['AAA'])))
    pin = digest(snapshot)
    folder = tmp_path / 'snapshots'
    folder.mkdir()
    (folder / (pin+'.json')).write_bytes(encoded(snapshot))
    messages = tuple(dict(m,snapshot_sha256=pin) for m in legacy.messages)
    base = PreopenBase(DAY, 'COMPLETE', session=DAY, cutoff=datetime.fromisoformat('2026-12-04T21:11:00Z'),
        messages=messages, rows=(row,), terminal={'child_binding':binding}, subjects=('AAA',),
        source_generation_id='test-source', generation_id='test-consumer', consumer_dir=tmp_path,
        selected_status='COMPLETE', selected_kind='REGULAR')
    # Hypothetical, already validated input at comparator boundary. The mock is
    # never published or passed to custody or a provider.
    quote = dict(market='us',security_id='security',adjustment_basis='unadjusted',
        evidence_class='PROVIDER_LIVE',currency='USD',share_basis_comparable=True,value=96.6,
        market_session='pre_market',observation_timestamp='2026-12-07T08:30:45-05:00',
        retrieved_at=AT.isoformat(),max_age_seconds=60,latency_seconds=15,source='UNIT_TEST')
    window=preopen_window('us',AT)
    return base, sources, window, quote


def reference(case):
    base, _, window, quote = case
    refs = regular_close_references(base,window=window,rows=base.rows,quotes={'AAA':quote},cutoff=AT)
    return refs.get('AAA')


def test_raw_difference_keeps_chart_and_accepted_row_unmodified(tmp_path):
    case=make_case(tmp_path)
    base, _, window, quote=case
    original=deepcopy(base.rows)
    ref=reference(case)
    assert ref.value==92 and ref.session==DAY
    for amount in (90,96.6,100,120):
        q=dict(quote,value=amount)
        result=assess_stock(base.rows[0],opening_session=window.opening_session,cutoff=AT,
                           quote=q,raw_reference=ref,coverage='CHECKED')
        assert result.price.status=='RAW_CLOSE_ONLY'
        assert result.price.close_change_pct==(Decimal(str(amount))-92)/92*100
        assert result.price.reference_rr is None and not result.price.in_rr2
        assert result.price.preference_relation=='UNCONFIRMED'
        assert result.review=='UNCONFIRMED'
    assert base.rows==original


@pytest.mark.parametrize('edit_state,edit_row',[
    (lambda x:x['numeric_owner'].update(current_price=99),lambda row:None),
    (lambda x:x.update(state='DENIED_TARGET_ROW_INTEGRITY'),lambda row:None),
    (lambda x:seal(dict(x),'receipt_sha256'),lambda row:row['preopen'].update(close_session='2026-12-03')),
    (lambda x:None,lambda row:row['preopen']['security'].update(security_type='ads')),
    (lambda x:None,lambda row:row['preopen']['security'].update(exchange='NYSE')),
    (lambda x:None,lambda row:row['preopen'].update(currency='KRW')),
    (lambda x:None,lambda row:row['preopen'].update(security_id='different')),
])
def test_disqualified_owner_does_not_grant_comparison(tmp_path,edit_state,edit_row):
    assert reference(make_case(tmp_path,edit_state,edit_row)) is None


def test_missing_snapshot_is_optional(tmp_path):
    case=make_case(tmp_path)
    base, _, _, _=case
    (tmp_path/'snapshots'/(base.snapshot_pin+'.json')).unlink()
    assert reference(case) is None


@pytest.mark.parametrize('update,event',[
    ({'evidence_class':'SYNTHETIC_CONTRACT_FIXTURE'},None),
    ({'evidence_class':'PROVIDER_RETAINED'},None),
    ({'share_basis_comparable':False},None),
    ({'observation_timestamp':'2026-12-07T08:29:00-05:00'},None),
    ({},dict(title='Issuer announces a stock split')),
])
def test_raw_difference_does_not_override_observation_and_event_limits(tmp_path,update,event):
    case=make_case(tmp_path)
    base, _, window, quote=case
    ref=reference(case)
    assert ref
    result=assess_stock(base.rows[0],opening_session=window.opening_session,cutoff=AT,
                    quote=dict(quote,**update),raw_reference=ref,coverage='CHECKED',
                    events=[event] if event else ())
    assert result.price.close_change_pct is None and result.price.reference_rr is None
    assert result.review!='CONFIRMED'


def test_non_unit_material_event_keeps_raw_arithmetic_and_blocks_action(tmp_path):
    case=make_case(tmp_path)
    base,_,window,quote=case
    event=dict(official=True,material=True,title='8-K', incremental='CONFIRMED',
               published_at='2026-12-07T08:20:00-05:00')
    result=assess_stock(base.rows[0],opening_session=window.opening_session,cutoff=AT,
                    quote=quote,raw_reference=reference(case),coverage='CHECKED',events=[event])
    assert result.price.close_change_pct==5
    assert result.price.reference_rr is None and result.review=='UNCONFIRMED'
    assert '공시' in result.state


def test_display_uses_comparison_basis_and_counts_without_rewriting_base(tmp_path,monkeypatch):
    from app.services import preopen_briefing as briefing
    from app.services.investor_report_html import _opening_card
    case=make_case(tmp_path)
    base,sources,window,quote=case
    original=deepcopy(base.messages)
    monkeypatch.setattr(briefing,'_quote_from_capture',lambda *a:quote)
    messages=render_briefing('us',window,base,sources,AT,presentation_version=PREOPEN_COMPACT_V3)
    summary=messages[1]['text']
    assessment=messages[2]['report_opening']
    assert '무조정 종가 비교 1종목 · 차트 기준 비교 0종목' in summary
    assert '장전 신규 검토 미확인' in summary
    assert '무조정 정규 종가 92.0 USD 대비 +5.00%' in messages[2]['text']
    assert '권리변동 미반영' in messages[2]['text']
    assert assessment['comparison_reference']['scope']=='RAW_PRICE_DIFFERENCE_ONLY'
    assert assessment['close_change_pct']==5 and assessment['reference_rr'] is None
    assert '무조정 정규 종가 대비' in _opening_card(dict(opening_assessment=assessment,opening_observation=assessment))
    assert base.messages==original
