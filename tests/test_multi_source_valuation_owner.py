"""Offline provider admission through the existing scenario/B2 owners.

The synthetic HTTP bodies are admitted by production readers. No Source job,
model, database, network, scheduling or delivery operation runs here.
"""
from copy import deepcopy
from datetime import datetime
import json
import socket
import sqlite3
from types import SimpleNamespace

from jsonschema import Draft202012Validator
from pydantic import TypeAdapter
import pytest

from app.services import integrated_investment_decision as integrated
from app.services import valuation_method_owner as owner
from app.services.completed_price_state import CurrentPriceState, SOURCE_FAILED
from app.services.current_fresh_valuation import CurrentMultiple, CurrentValuationView
from app.services.provider_native_valuation_snapshot import derive_provider_snapshots
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import BOOK, EARNINGS, FY1
from tests.test_provider_reported_value_inputs import AT, PRICE_SESSION, _case


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('offline owner tests forbid network and operating databases')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def admitted_view(provider='finnhub', *, values=None, price_basis='adjusted_close'):
    security, raw, snapshots, reference = _case(provider, values=values)
    price = dict(contract='current-price-context-v1', current_price=100.0,
                 currency=security['currency'], as_of_date=str(PRICE_SESSION), price_basis=price_basis)
    metrics = tuple(CurrentMultiple(metric=s.metric, status='QUALIFIED' if s.display_eligible else 'UNAVAILABLE',
        numerator=price['current_price'], numerator_role='CURRENT_PRICE_CONTEXT_ONLY', value=s.value,
        source_method='provider_native_latest_snapshot',
        input_hashes=(s.snapshot_sha256, s.raw_sha256, s.source_receipt_sha256),
        denial_reason=None if s.display_eligible else s.state, display_eligible=s.display_eligible,
        native_snapshot=s) for s in snapshots)
    view = CurrentValuationView(ticker=security['ticker'], security_id=security['canonical_security_id'],
        run_id='offline-provider-method', currency=security['currency'], price=price['current_price'],
        price_session=PRICE_SESSION, price_basis=price_basis, price_context_sha256=digest(price),
        security_sha256=digest(security), financial_projection_sha256=digest({'official': 'unavailable'}),
        owner_output_sha256=digest([s.model_dump(mode='json') for s in snapshots]), metrics=metrics,
        provider_reference_context=reference)
    # The fresh-stock bounded identity projection adds the issuer ID; native
    # snapshots retain the unmodified full SecurityMaster hash above.
    projected_security = dict(security, canonical_company_id='ISSUER:42')
    return view, projected_security, raw


def context_for(view):
    return dict(ticker=view.ticker,
        valuation_context=dict(security_id=view.security_id, run_id=view.run_id,
                               valuation_view_sha256=digest(view.model_dump(mode='json'))),
        source_evidence_binding=dict(source_generation=view.run_id, source_hash=digest('fictional-business')),
        r2_policy_capability=dict(positive=['business-driver'], negative=['business-risk']),
        accepted_fundamental_claims=[
            dict(claim_ref='business-driver', polarity='BULLISH', text='Operating profitability has improved.',
                 parent_source_refs=['filing:operations']),
            dict(claim_ref='business-risk', polarity='BEARISH', text='Cash conversion remains uncertain.',
                 parent_source_refs=['filing:cash'])])


def build_inputs(view, security, *, enabled=True, state=None):
    return owner.build_inputs(context=context_for(view), valuation_view=view, security=security,
        assessment_date=AT.date(), include_reported_eps=enabled, completed_price_state=state)


def proposals_for(inputs):
    drivers = [r['ref_id'] for r in inputs['evidence'] if r['role'] == 'BUSINESS_DRIVER']
    counter = [r['ref_id'] for r in inputs['evidence'] if r['role'] == 'COUNTEREVIDENCE']
    if not drivers:
        drivers = [inputs['evidence'][0]['ref_id']]
    if not counter:
        counter = [inputs['evidence'][-1]['ref_id']]
    result = {}
    for denominator in inputs['denominators']:
        method = EARNINGS if denominator['kind'] == 'REPORTED_EPS' else BOOK
        values = (10.0, 12.0, 14.0) if method == EARNINGS else (1.0, 1.25, 1.5)
        result[method] = dict(proposal=dict(method_id=method,
            denominator_ref=denominator['ref_id'], period=denominator['period'], basis='BUSINESS_JUDGMENT',
            scenarios={key: dict(unit='MULTIPLE_X', value=value)
                       for key, value in zip(('low', 'base', 'high'), values, strict=True)},
            basis_refs=[], driver_refs=drivers, counterevidence_refs=counter,
            rationale='Operating durability and uncertain cash conversion support a conditional multiple range.',
            invalidators=['Sustained cash conversion deteriorates.'],
            boundary_rationales=dict(low='Margin pressure warrants the lower conditional multiple.',
                base='Existing operating durability supports the central assumption.',
                high='Improved cash conversion is required for the upper conditional multiple.')))
    return result


def reviewed_semantic(view, security):
    inputs = build_inputs(view, security)
    raw_reviews = proposals_for(inputs)
    assert Draft202012Validator(owner.review_schema(inputs)).is_valid(raw_reviews)
    accepted_b, context = {'ticker': view.ticker, 'fixture': 'accepted-business'}, context_for(view)
    bundle = owner.compile_review_bundle(inputs, raw_reviews, accepted_b=accepted_b, context=context)
    semantic = dict(ticker=view.ticker, security_id=view.security_id, source_generation=view.run_id,
        authority_digests=dict(accepted_b=digest(accepted_b), context=digest(context)),
        business_context=[dict(claim_ref='business-driver')],
        active_risk_context=[dict(claim_ref='business-risk')], typed_current_blockers=[],
        prompt_version='offline-fixture', schema_version='offline-fixture')
    owner.attach_semantic(semantic, bundle)
    return inputs, raw_reviews, bundle, semantic


def selection_for(semantic, method=EARNINGS, *, state='CONDITIONAL_PREFERRED'):
    candidate = next(row for row in semantic['valuation_method_catalog']['candidates'] if row['method_id'] == method)
    return dict(state=state, candidate_id=candidate['candidate_id'],
        boundary='base' if state == 'CONDITIONAL_PREFERRED' else None,
        rationale='Cash conversion must support the assumed durability.',
        counterevidence_refs=candidate['counterevidence_refs'])


def test_new_wire_omits_only_exact_subject_copies_and_keeps_explanations():
    from app.services.model_input_projection import project_context
    view, security, _ = admitted_view()
    _, _, _, semantic = reviewed_semantic(view, security)
    before = deepcopy(semantic)
    wire, receipt = project_context('B2', semantic)
    assert semantic == before
    original = semantic['valuation_method_catalog']
    assert wire['valuation_method_catalog']['subject'] == original['subject']
    for old, compact in zip(original['candidates'], wire['valuation_method_catalog']['candidates'], strict=True):
        assert 'subject' not in compact and 'subject' not in compact['denominator']
        assert all('subject' not in fact for fact in compact['evidence'])
        for key in ('candidate_id', 'assumptions', 'calculation', 'rationale', 'invalidators',
                    'counterevidence_refs'):
            assert compact[key] == old[key]
        assert compact['denominator']['evidence_refs'] == old['denominator']['evidence_refs']
    omitted = {path for path, reason in receipt['removed_fields'].items()
               if reason == 'EXACT_COPY_OF_VALUATION_CATALOG_SUBJECT'}
    assert len(omitted) == 8
    # Numeric validation and selection continue to use the untouched full catalog.
    assert owner.accept_selection(selection_for(semantic), semantic)['preferred_value'] == 66.0


@pytest.mark.parametrize('same_subject,enabled', [(False, True), (True, False)])
def test_wire_subject_inheritance_never_changes_distinct_or_legacy_subjects(same_subject, enabled):
    from app.services.model_input_projection import project_context
    view, security, _ = admitted_view()
    _, _, _, semantic = reviewed_semantic(view, security)
    # Projection-only negative cases; these altered semantic copies are not accepted.
    candidate = semantic['valuation_method_catalog']['candidates'][0]
    if not same_subject:
        candidate['subject']['security_id'] = 'DIFFERENT:SHARE'
    if not enabled:
        semantic['valuation_method_owner']['inputs'].pop('valuation_source_policy')
    wire, _ = project_context('B2', semantic)
    assert wire['valuation_method_catalog']['candidates'][0]['subject'] == candidate['subject']


@pytest.mark.parametrize('method,expected', [(EARNINGS, 66.0), (BOOK, 50.0)])
def test_admitted_provider_values_reach_selection_presentation_and_cold_readback(tmp_path, method, expected):
    view, security, _ = admitted_view()
    before = view.model_dump(mode='json')
    inputs, reviews, bundle, semantic = reviewed_semantic(view, security)
    assert view.official_per_share is None and view.security_basis_receipt is None
    assert {r['kind'] for r in inputs['denominators']} == {'REPORTED_EPS', 'BPS'}
    assert set(owner.review_schema(inputs)['properties']) == {BOOK, EARNINGS}
    assert all(r['origin'] == 'PROVIDER_REPORTED_VALUE' for r in inputs['denominators'])
    selected = selection_for(semantic, method)
    result = owner.accept_selection(selected, semantic)
    assert result['preferred_value'] == expected
    assert result['action_authority'] is False
    assert result['comparison']['state'] == 'CURRENT_PRICE_COMPARISON_UNAVAILABLE'
    lines = owner.presentation_lines(result, explain_outcome=True)
    text = '\n'.join(lines)
    assert 'finnhub' in text.lower()
    assert '현재가 비교 보류' in text
    for reason in reviews[method]['proposal']['boundary_rationales'].values():
        assert reason in text
    assert '공시 BPS' not in lines[0]
    if method == EARNINGS:
        assert 'TTM' in text and 'FY1 EPS 조건부' not in lines[0]
    path = tmp_path/'sealed-provider-selection.json'
    path.write_text(json.dumps(dict(semantic=semantic, selection=selected), ensure_ascii=False))
    cold = json.loads(path.read_text())
    assert owner.accept_selection(cold['selection'], cold['semantic']) == result
    assert owner.presentation_lines(result, explain_outcome=True) == lines
    assert owner.verify_bundle(bundle)['include_reported_eps'] is True
    assert view.model_dump(mode='json') == before


def test_missing_completed_quote_keeps_conditional_value_independent():
    view, security, native = admitted_view()
    from app.services.unavailable_price_valuation import derive
    body = dict(contract='completed-current-price-state-v1', ticker=view.ticker, security_id=view.security_id,
        source_generation=view.run_id, target_session=str(PRICE_SESSION), state=SOURCE_FAILED,
        required_owner_contract='kiwoom-us-completed-session-price-v2',
        required_source_role='COMPLETED_REGULAR_SESSION_CLOSE', planner_slot_ref=digest('slot'),
        provider_plan_sha256=digest('plan'), source_input_sha256=digest('source'), request_ref=digest('request'),
        attempt_refs=[digest('attempt')], source_receipt_ref=digest('source-receipt'), raw_sha256=None,
        provider_result='TRANSPORT_OR_HTTP_FAILURE', observation_time=TypeAdapter(datetime).dump_python(AT, mode='json'),
        temporal_provenance={'target_session': str(PRICE_SESSION)}, decision_version='completed-price-availability-v1',
        field_eligibility={'current_price': False, 'technical_injection': False}, scope='SUBJECT_PRICE_CURRENT_SESSION',
        does_not_affect_other_subjects=True, reason_code='NO_USABLE_RESPONSE_ACQUIRED', numeric_owner=None)
    state = CurrentPriceState.model_validate(dict(body, receipt_sha256=digest(body)))
    regular, _, _ = admitted_view(price_basis='regular_close')
    unavailable_inputs = build_inputs(regular, security, state=state)
    assert all(not r['source_context']['comparison_eligible'] for r in unavailable_inputs['denominators'])
    assert {r['status'] for r in unavailable_inputs['current_prices'].values()} == {'UNAVAILABLE'}
    full_security = {key: value for key, value in security.items() if key != 'canonical_company_id'}
    price = dict(contract='current-price-context-v2', current_price=None, currency=view.currency,
                 price_state=state.model_dump(mode='json'))
    missing = derive(ticker=view.ticker, run_id=view.run_id, security=full_security, price=price,
        projection={'official': 'unavailable'}, price_state=state, native_input=native)
    assert missing.price is None
    inputs = build_inputs(missing, security, state=state)
    assert {r['kind'] for r in inputs['denominators']} == {'REPORTED_EPS', 'BPS'}
    assert all(not r['source_context']['comparison_eligible'] for r in inputs['denominators'])
    _, _, _, semantic = reviewed_semantic(missing, security)
    selected = owner.accept_selection(selection_for(semantic), semantic)
    assert selected['preferred_value'] == 66.0
    assert selected['comparison']['state'] == 'CURRENT_PRICE_COMPARISON_UNAVAILABLE'


def test_unknown_kiwoom_period_keeps_observations_but_never_preferred_selection():
    view, security, _ = admitted_view('kiwoom')
    inputs, _, _, semantic = reviewed_semantic(view, security)
    assert {r['source_context']['period_basis'] for r in inputs['denominators']} == {'PROVIDER_PERIOD_UNSPECIFIED'}
    assert {r['status'] for r in semantic['valuation_method_catalog']['candidates']} == {'SENSITIVITY_ONLY'}
    with pytest.raises(ValueError, match='selection_authority_denied'):
        owner.accept_selection(selection_for(semantic), semantic)
    result = owner.accept_selection(selection_for(semantic, state='SENSITIVITY_ONLY'), semantic)
    assert result['preferred_value'] is None and result['prices']['base'] == 66.0


@pytest.mark.parametrize('eps', [0.0, -2.0])
def test_nonpositive_earnings_remains_visible_and_does_not_remove_book_method(eps):
    view, security, _ = admitted_view(values={'epsTTM': eps})
    inputs = build_inputs(view, security)
    assert [r['kind'] for r in inputs['denominators']] == ['BPS']
    assert view.provider_reference_context['direct'][0]['value'] == eps
    assert set(owner.review_schema(inputs)['properties']) == {BOOK}
    registry = {r['method_id']: r for r in inputs['methods']}
    assert registry[EARNINGS]['state'] == 'UNAVAILABLE'
    assert registry[BOOK]['state'] == 'PROPOSAL_REVIEW_REQUIRED'


def test_raw_mutation_period_relabel_and_unowned_proposal_are_rejected():
    view, security, native = admitted_view()
    broken_raw = dict(native, raw=native['raw'].replace(b'5.5', b'6.5'))
    full_security = {key: value for key, value in security.items() if key != 'canonical_company_id'}
    with pytest.raises(ValueError):
        derive_provider_snapshots(broken_raw, security=full_security, run_id=view.run_id)
    changed = view.model_dump(mode='json')
    changed['provider_reference_context']['direct'][0]['period'] = 'FY1'
    with pytest.raises(ValueError, match='provider_reported_direct_semantic_mismatch'):
        build_inputs(CurrentValuationView.model_validate(changed), security)
    inputs = build_inputs(view, security)
    proposals = proposals_for(inputs)
    proposals[EARNINGS]['proposal']['period'] = 'FY1'
    assert not Draft202012Validator(owner.review_schema(inputs)).is_valid(proposals)


def test_absent_policy_marker_retains_old_method_inputs_and_default_opt_out():
    view, security, _ = admitted_view()
    default = owner.build_inputs(context=context_for(view), valuation_view=view,
        security=security, assessment_date=AT.date())
    explicit = build_inputs(view, security, enabled=False)
    assert default == explicit
    # Captured with the unmodified exported Mac owner (local baseline cfaf4d44).
    assert default['receipt_sha256'] == 'a2a0dc9a65491d9867888d891eddbfb11907bb964caaf873d13403b9e124e3f1'
    assert digest(owner.model_inputs(default)) == '7be567a8a78e2704d813ab9d74b05ebb91134b18b4296fc4d4cb57eec778b6da'
    assert digest(owner.review_schema(default)) == 'd746974fa9afd5e951f76f9af38954b0ad7f436f2120dc974da65e5ee39f856f'
    assert 'valuation_source_policy' not in default
    assert default['denominators'] == []
    assert owner.method_ids(default) == (FY1, BOOK)
    assert owner.review_schema(default)['properties'] == {}
    assert owner._typed(default)['include_reported_eps'] is False
    unknown = {key: value for key, value in default.items() if key != 'receipt_sha256'}
    unknown['valuation_source_policy'] = 'UNRECOGNIZED_POLICY'
    unknown = owner._seal(unknown)
    with pytest.raises(ValueError, match='source_policy_unknown'):
        owner.review_schema(unknown)


def integrated_session(view, security):
    economic = dict(observations=[dict(ref_id='filing:operations', text='Operating profitability improved.'),
                                  dict(ref_id='filing:cash', text='Cash conversion is uncertain.')])
    return SimpleNamespace(source_gen=view.run_id, market='us' if view.currency == 'USD' else 'kr', source={},
        fresh_stocks={view.ticker: dict(preopen_source={'security': security}, valuation_view=view.model_dump(mode='json'))},
        prepared={view.ticker: dict(core_input={'economic_context': economic})},
        projected={('us' if view.currency == 'USD' else 'kr'): {'packet': {'assessment_date': str(AT.date())}}},
        valuation_context=lambda _: context_for(view)['valuation_context'], integrated_valuation_inputs={})


def test_production_session_opt_in_changes_only_new_price_blind_business_requests():
    from app.services.integrated_business_core import require_business_input_isolation
    from app.services.integrated_monitoring_session import IntegratedMonitoringSession
    view, security, _ = admitted_view()
    session = integrated_session(view, security)
    legacy = integrated.prepare_business_valuation(session, view.ticker)
    assert legacy['inputs']['denominators'] == []
    assert 'valuation_source_policy' not in legacy['model_context']
    runtime = IntegratedMonitoringSession.__new__(IntegratedMonitoringSession)
    runtime.__dict__.update(session.__dict__)
    assert runtime.multi_source_valuation is True
    prepared = integrated.prepare_business_valuation(runtime, view.ticker)
    assert set(prepared['schema']['properties']) == {BOOK, EARNINGS}
    assert prepared['model_context']['scope'] == 'BUSINESS_ASSUMPTIONS_WITHOUT_MARKET_PRICE'
    require_business_input_isolation(prepared['model_context'])
    for row in prepared['model_context']['denominators']:
        assert 'comparison_eligible' not in row['source_context']
        assert 'CURRENT_PRICE_DIRECT_COMPARISON_UNAVAILABLE' not in row['source_context']['limitation_codes']
    runtime.integrated_valuation_inputs[view.ticker] = prepared['inputs']
    raw = proposals_for(prepared['inputs'])
    result = integrated.validate_business_valuation(runtime, view.ticker, raw,
        core_output_sha256=digest('fictional-business-output'))
    assert {r['method_id'] for r in result['catalog']['candidates']} == {BOOK, EARNINGS}
    assert result['accepted_b_present'] is False and result['model_stage'] == 'BUSINESS_CORE'
    session.multi_source_valuation = False
    assert integrated.prepare_business_valuation(session, view.ticker) == legacy


@pytest.mark.parametrize('scope,category', [
    ('METRIC_SCOPED', ['VALUATION_SOURCE_QUALITY']),
    ('BUSINESS_GLOBAL', ['BUSINESS_SOURCE_QUALITY']),
])
def test_frozen_source_use_restriction_applies_before_business_denominator_aliases(scope, category):
    view, security, _ = admitted_view()
    session = integrated_session(view, security)
    session.multi_source_valuation = True
    row = dict(ticker=view.ticker, canonical_security_id=view.security_id, source_generation=view.run_id,
               scope_level=scope, category=category,
               affected_metric_refs=[f'current-valuation:{view.security_id}:PER'])
    session.source['census'] = {'rows': [row]}
    before = deepcopy(session.source)
    prepared = integrated.prepare_business_valuation(session, view.ticker)
    assert [d['kind'] for d in prepared['inputs']['denominators']] == ['BPS']
    assert set(prepared['schema']['properties']) == {BOOK}
    registry = {r['method_id']: r for r in prepared['model_context']['methods']}
    assert registry[EARNINGS]['reasons'] == ['SOURCE_USE_RESTRICTED']
    assert session.source == before
    session.source['census']['rows'][0]['ticker'] = 'OTHER'
    assert {d['kind'] for d in integrated.prepare_business_valuation(session, view.ticker)['inputs']['denominators']} == {
        'REPORTED_EPS', 'BPS'}


@pytest.mark.parametrize('edit,error', [
    ({'canonical_security_id': 'NYSE:OTHER'}, 'v2_blocker_subject_binding'),
    ({'source_generation': 'OTHER'}, 'v2_blocker_subject_binding'),
    ({'scope_level': 'UNREVIEWED_SCOPE'}, 'v2_unreviewed_blocker_role'),
])
def test_unbound_census_role_cannot_hide_or_promote_provider_inputs(edit, error):
    view, security, _ = admitted_view()
    session = integrated_session(view, security)
    session.multi_source_valuation = True
    row = dict(ticker=view.ticker, canonical_security_id=view.security_id, source_generation=view.run_id,
               scope_level='METRIC_SCOPED', category=['VALUATION_SOURCE_QUALITY'],
               affected_metric_refs=[f'current-valuation:{view.security_id}:PER'])
    session.source['census'] = {'rows': [row | edit]}
    with pytest.raises(ValueError, match=error):
        integrated.prepare_business_valuation(session, view.ticker)


def test_catalog_metadata_tampering_fails_cold_readback():
    view, security, _ = admitted_view()
    _, _, _, semantic = reviewed_semantic(view, security)
    changed = deepcopy(semantic)
    changed['valuation_method_catalog']['candidates'][0]['denominator']['source_context']['official_reproof'] = True
    with pytest.raises(ValueError, match='visible_catalog_changed'):
        owner.accept_selection(selection_for(semantic), changed)


@pytest.mark.parametrize('blocked,remaining', [
    ('per_fact', {BOOK}), ('pbr_fact', {EARNINGS}),
    ('per_snapshot', {BOOK}), ('pbr_snapshot', {EARNINGS}),
    ('raw', set()), ('receipt', set()), ('other_security', {BOOK, EARNINGS}),
])
def test_existing_metric_blocker_still_excludes_only_affected_provider_method(blocked, remaining):
    view, security, _ = admitted_view()
    _, _, bundle, semantic = reviewed_semantic(view, security)
    snapshots = {m.metric: m.native_snapshot for m in view.metrics}
    refs = dict(per_fact=f'current-valuation:{view.security_id}:PER',
        pbr_fact=f'current-valuation:{view.security_id}:PBR',
        per_snapshot=snapshots['PER'].snapshot_sha256, pbr_snapshot=snapshots['PBR'].snapshot_sha256,
        raw=snapshots['PER'].raw_sha256, receipt=snapshots['PER'].source_receipt_sha256,
        other_security='current-valuation:NYSE:OTHER:PER')
    fresh = {key: deepcopy(value) for key, value in semantic.items()
             if key not in ('valuation_method_owner', 'valuation_method_catalog')}
    fresh['typed_current_blockers'] = [dict(affected_metric_refs=[refs[blocked]])]
    owner.attach_semantic(fresh, bundle)
    assert {r['method_id'] for r in fresh['valuation_method_catalog']['candidates']} == remaining
    assert fresh['valuation_method_catalog']['excluded'] == [dict(method_id=method,
        state='UNAVAILABLE', reason='valuation_method_denominator_not_owned')
        for method in sorted({BOOK, EARNINGS} - remaining)]
    if BOOK in remaining:
        selected = owner.accept_selection(selection_for(fresh, BOOK), fresh)
        assert selected['preferred_value'] == 50.0


def test_owned_regular_quote_comparison_does_not_replace_reported_provider_multiple():
    view, security, _ = admitted_view(price_basis='regular_close')
    original = view.model_dump(mode='json')
    inputs, _, _, semantic = reviewed_semantic(view, security)
    assert all(d['source_context']['comparison_eligible'] for d in inputs['denominators'])
    result = owner.accept_selection(selection_for(semantic), semantic)
    assert result['comparison']['state'] == 'CURRENT_PRICE_COMPARISON_QUALIFIED'
    assert result['comparison']['relation'] == 'ABOVE'
    quote = next(r for r in result['economic_review_context']['quote_diagnostics'] if r['kind'] == 'REPORTED_EPS')
    assert quote['arithmetic_multiple'] == pytest.approx(18.1818)
    assert next(m for m in view.metrics if m.metric == 'PER').value == 15.0
    assert view.model_dump(mode='json') == original


def test_official_annual_eps_and_provider_ttm_remain_distinct_method_inputs(tmp_path):
    from tests.test_official_current_multiple_binding import source_view
    security, native, _, _ = _case(security_changes={'canonical_company_id': 'ISSUER:42'})
    view = source_view(tmp_path, metric='PER', security=security,
        run_id='offline-provider-method', session=str(PRICE_SESSION), native_input=native)
    original = view.model_dump(mode='json')
    assert view.official_per_share['PER']['qualified'] is True
    inputs = build_inputs(view, security)
    earnings = [r for r in inputs['denominators'] if r['kind'] == 'REPORTED_EPS']
    official = next(r for r in earnings if r['origin'] == 'DERIVED_VERIFIED_VALUE')
    provider = next(r for r in earnings if r['origin'] == 'PROVIDER_REPORTED_VALUE')
    assert official['ref_id'] != provider['ref_id']
    assert official['value'] == 2.0 and provider['value'] == 5.5
    assert official['source_context']['period_basis'] == 'ANNUAL'
    assert official['source_context']['official_reproof'] is True
    assert official['source_context']['comparison_eligible'] is True
    assert provider['source_context']['period_basis'] == 'PROVIDER_TTM'
    assert provider['source_context']['official_reproof'] is False
    reviews = proposals_for(inputs)
    reviews[EARNINGS]['proposal'].update(denominator_ref=official['ref_id'], period=official['period'])
    assert Draft202012Validator(owner.review_schema(inputs)).is_valid(reviews)
    bundle = owner.compile_review_bundle(inputs, reviews, accepted_b=None, context=None)
    candidate = next(r for r in bundle['catalog']['candidates'] if r['method_id'] == EARNINGS)
    assert candidate['calculation']['prices']['base'] == 24.0
    assert candidate['denominator']['value_kind'] == 'DERIVED'
    assert owner.verify_bundle(bundle)['include_reported_eps'] is True
    assert view.model_dump(mode='json') == original
