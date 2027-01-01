"""Combined response tests use the actual CORE and A owners with fictional sources."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.services import integrated_business_core as combined
from app.services import canonical_monitoring_domain as domain
from app.services.contract_schema_validation import validate_json_schema
from app.services.model_subject_partition import ResponseValidationError
from app.services.unified_snapshot_contract import digest
from scripts.m12cr_r1_typed_quality_contract import project_business_evidence_quality
from tests.test_m12ds_r2_judgment_policy import bind
from tests.test_phase2_business_assessment import inputs


def classification(*, tier='UNRESOLVED'):
    return dict(archetype='EXECUTION_DEPENDENT_GROWTH', archetype_confidence='MEDIUM',
        archetype_supporting_claim_slots=[0],
        archetype_rationale='현재 사업의 실행 성과와 자본 투입에 따라 이익의 지속성이 달라진다.',
        valuation_regime_tier=tier, tier_supporting_claim_slots=[] if tier == 'UNRESOLVED' else [0],
        tier_rationale='지속적인 사업 이익을 증명할 독립 근거가 부족하다.',
        directional_data_quality_judgment=dict(effect='NONE', reason_class='NOT_APPLICABLE',
                                               reason=None, evidence_refs=[]),
        classification_summary='사업 실행과 수익 지속성을 함께 확인한다.',
        archetype_context_refs=[])


def session_fixture(monkeypatch, *, ticker='FICTIONAL', market='kr', active=False):
    rows, authority, economic, raw = inputs(active)
    from app.services.cross_market_decision_engine_service import _compact
    fields = json.loads(rows[0]['statement'])
    rows[0]['statement'] = _compact(fields)
    facts = {rows[0]['ref_id']: dict(fields=fields, fact_sha256=digest(fields))}
    observations = domain.c.policy.observations(rows, authority, facts)
    observation = next(iter(observations.values()))
    raw['claims'][0]['observation_ids'] = [observation['observation_id']]
    raw['business_assessment']['risk_materiality'][0]['observation_id'] = observation['observation_id']
    context = dict(metadata=rows, authority=authority, frozen_fact_fields=facts,
        observed_propositions=observations,
        economic_context=economic, business_assessment_version=1)
    quality = project_business_evidence_quality({'business_quality_expected': False})
    session = SimpleNamespace(gen='execution', source_gen='source', market=market,
        projected={market: {'packet': {'assessment_date': '2026-12-10'}}},
        prepared={ticker: dict(view={'ticker': ticker}, source_authority={'pass_a_visibility_exclusions': []},
                               core_input=context, mode='EVIDENCE_BASED')},
        cores={}, arows={}, chains={}, catalogs={}, subjects={}, limitation_subjects=frozenset(),
        fresh_stocks={ticker: {}}, source={}, valuation_context=lambda _: None)

    def chain(t, atomic=()):
        core = dict(atomic_claims=list(atomic), effects={row['claim_ref']: {} for row in atomic})
        session.chains[t], session.catalogs[t] = bind(core, rows, ticker=t)
        session.subjects[t] = dict(ticker=t, decision_evidence=rows,
                                  business_evidence_quality_state=quality)

    session.chain = chain
    session.args = lambda subjects: domain.CanonicalMonitoringDomain.args(session, subjects)
    session.chain(ticker)
    # This test has no document adapter/owned filing body. Classification still
    # uses real Source-use bindings, ordinary A admission and all semantic owners.
    monkeypatch.setattr(combined.pre, 'pass_a_filing_context', lambda *a, **k: [])
    return session, context, raw


@pytest.mark.parametrize('market', ['kr', 'us'])
@pytest.mark.parametrize('active', [False, True])
def test_single_response_preserves_core_and_pass_a_semantics(monkeypatch, tmp_path, market, active):
    session, context, raw = session_fixture(monkeypatch, market=market, active=active)
    choice = classification()
    before = deepcopy((raw, choice, context))
    result = combined.materialize_subject(session, 'FICTIONAL', raw, choice, context, tmp_path)
    core = result['core']
    assert core == domain.c.policy.materialize_core('FICTIONAL', raw, context['metadata'],
        context['authority'], context['frozen_fact_fields'], economic_context=context['economic_context'])
    ref = core['atomic_claims'][0]['claim_ref']
    assert result['classification']['archetype_supporting_claim_refs'] == [ref]
    assert result['classification']['valuation_regime_tier'] == 'UNRESOLVED'
    assert result['slot_binding']['slot_to_claim_ref'] == {'0': ref}
    assert result['derived_from_stage'] == 'BUSINESS_CORE' and result['model_calls'] == 0
    assert result['slot_binding']['original_classification_sha256'] == digest(choice)
    assert (raw, choice, context) == before
    assert not session.cores and not session.arows  # caller commits both together
    for name in ('classification-input-validation', 'classification-materialization',
                 'classification-semantic', 'classification-language'):
        assert json.loads((tmp_path / (name + '.json')).read_bytes())['status'] == 'PASS'


@pytest.mark.parametrize('slots', [[True], [-1], [1], [0, 0], ['0'], None])
def test_slot_aliases_cannot_select_absent_or_duplicate_claims(monkeypatch, tmp_path, slots):
    session, context, raw = session_fixture(monkeypatch)
    choice = classification()
    choice['archetype_supporting_claim_slots'] = slots
    with pytest.raises(ResponseValidationError, match='business_core_claim_slot_invalid'):
        combined.materialize_subject(session, 'FICTIONAL', raw, choice, context, tmp_path)
    assert not session.cores and not session.arows


def test_resolved_tier_cannot_inherit_archetype_only_permission(monkeypatch, tmp_path):
    session, context, raw = session_fixture(monkeypatch)
    with pytest.raises(ResponseValidationError, match='classification_legacy_schema_reject'):
        combined.materialize_subject(session, 'FICTIONAL', raw, classification(tier='BASE'), context, tmp_path)
    assert not session.arows


def test_adverse_core_materiality_is_not_relaxed_for_combined_stage(monkeypatch, tmp_path):
    session, context, raw = session_fixture(monkeypatch, active=True)
    raw['business_assessment']['risk_materiality'] = []
    with pytest.raises(ResponseValidationError, match='core_business_risk_coverage'):
        combined.materialize_subject(session, 'FICTIONAL', raw, classification(), context, tmp_path)
    assert not session.cores and not session.arows


def test_business_classification_cannot_recommend_trade(monkeypatch, tmp_path):
    session, context, raw = session_fixture(monkeypatch)
    choice = classification()
    choice['archetype_rationale'] = '사업은 개선되므로 신규 매수를 권고한다.'
    with pytest.raises(ResponseValidationError):
        combined.materialize_subject(session, 'FICTIONAL', raw, choice, context, tmp_path)
    assert not session.arows


def test_raw_source_context_is_available_before_model_claims(monkeypatch):
    session, _, _ = session_fixture(monkeypatch)
    result = combined.classification_input(session, 'FICTIONAL')
    assert result['classification_source_permissions']['archetype_source_refs'] == ['source:business']
    assert result['classification_source_permissions']['tier_source_refs'] == []
    assert result['eligible_non_price_evidence'][0]['ref_id'] == 'source:business'
    assert 'accepted_fundamental_claims' not in result
    assert not session.cores and not session.arows


def test_wire_schema_keeps_same_response_claim_bounds_and_600_limit(monkeypatch):
    session, _, _ = session_fixture(monkeypatch)
    context = combined.classification_input(session, 'FICTIONAL')
    schema = combined.classification_row_schema(context)
    assert len(schema['anyOf']) == 1  # no eligible tier parent in this source
    assert schema['anyOf'][0]['properties']['archetype_rationale']['maxLength'] == 600
    assert not validate_json_schema(classification(), schema)
    bad = classification()
    bad['archetype_supporting_claim_slots'] = [8]
    assert validate_json_schema(bad, schema)
    assert '350–500' in combined.PROMPT and 'complete Korean sentences' in combined.PROMPT


@pytest.mark.parametrize('leak', [
    {'current_price': 100}, {'native_technical_context': {'RSI': 50}},
    {'personal_holder_context': {'quantity': 10}},
    {'statement': '{"technical_context":{"resistance":100}}'},
])
def test_business_input_refuses_price_chart_or_position_subtrees(leak):
    with pytest.raises(ValueError, match='business_core_price_technical_personal_input_leak'):
        combined.require_business_input_isolation({'source': leak})


def test_business_input_preserves_financial_history_and_assumed_economics():
    value = dict(observations=[{'period': '2026-09-30', 'operating_income': 500,
                               'prior_operating_income': 400}],
        valuation_assumptions=dict(denominators=[{'kind': 'BPS', 'value': 30}],
                                  required_return=0.12, sustainable_roe=0.16))
    before = deepcopy(value)
    combined.require_business_input_isolation(value)
    assert value == before


def test_context_citation_is_not_promoted_without_owned_assessment(monkeypatch, tmp_path):
    session, context, raw = session_fixture(monkeypatch)
    choice = classification()
    choice['archetype_context_refs'] = ['filing:expense']
    with pytest.raises(ResponseValidationError, match='context_refs_without_owned_context'):
        combined.materialize_subject(session, 'FICTIONAL', raw, choice, context, tmp_path)


def test_legacy_claim_ids_are_not_an_alternative_new_wire_channel(monkeypatch, tmp_path):
    session, context, raw = session_fixture(monkeypatch)
    choice = classification()
    choice['archetype_supporting_claim_refs'] = ['claim:invented']
    with pytest.raises(ResponseValidationError, match='legacy_claim_refs_on_wire'):
        combined.materialize_subject(session, 'FICTIONAL', raw, choice, context, tmp_path)


@pytest.mark.parametrize('limited_first', [False, True])
def test_combined_provider_schema_preserves_keyed_facets_and_limited_partition(monkeypatch, limited_first):
    from app.services import core_business_facets_wire as wire
    from scripts.m12cs_r1_provider_schema import scan_provider_structured_output_schema
    from tests.test_r2b_r2_contract import unknown_fixture
    session, _, raw = session_fixture(monkeypatch)
    limit, recovery, _ = unknown_fixture()
    session.prepared['LIMIT'] = dict(mode='UNKNOWN_LIMIT', recovery=recovery)
    session.limitation_subjects = frozenset({'LIMIT'})
    session.limit_context = lambda t: dict(ticker=t, decision_mode='UNKNOWN_LIMIT', recovery=recovery)
    subjects = ['LIMIT', 'FICTIONAL'] if limited_first else ['FICTIONAL', 'LIMIT']
    contexts, schema, prompt = combined.build_request_parts(session,
        dict(market='kr', batch=1, subjects=subjects))
    assert list(schema['properties']['cores']['properties']) == ['FICTIONAL']
    assert list(schema['properties']['classifications']['properties']) == ['FICTIONAL']
    assert list(schema['properties']['limits']['properties']) == ['LIMIT']
    assert 'valuation_method_reviews' not in schema['properties']
    actual_wire, projection = wire.project_schema(schema)
    assert scan_provider_structured_output_schema(actual_wire)['status'] == 'PASS'
    canonical = dict(cores={'FICTIONAL': raw}, classifications={'FICTIONAL': classification()},
                     limits={'LIMIT': limit})
    original = deepcopy(canonical)
    facets = {row['facet']: {k: v for k, v in row.items() if k != 'facet'}
              for row in raw['business_assessment']['facets']}
    provider = deepcopy(canonical)
    provider['cores']['FICTIONAL']['business_assessment']['facets'] = {
        name: facets.get(name) for name in wire.BUSINESS_FACETS}
    assert not validate_json_schema(provider, actual_wire)
    expanded, _ = wire.expand_output(provider, projection=projection['output_projection'])
    assert expanded == original and not validate_json_schema(expanded, schema)
    assert contexts['LIMIT']['decision_mode'] == 'UNKNOWN_LIMIT'
    assert prompt.startswith('BUSINESS_CORE')
    assert 'Return the requested JSON' in prompt
    assert 'only subjects with decision_mode UNKNOWN_LIMIT' in prompt
    assert canonical == original


def runtime_fixture(monkeypatch, tmp_path, *, subjects=('ALPHA', 'BETA', 'GAMMA'), limited=()):
    """Real integrated capture/accept; source installation is outside this test."""
    from app.services.integrated_monitoring_session import IntegratedMonitoringSession
    from app.services.analysis_topology import BUSINESS
    from tests.test_r2b_r2_contract import unknown_fixture
    ordinary = [t for t in subjects if t not in limited]
    seed = ordinary[0] if ordinary else 'SEED'
    base_session, context, raw = session_fixture(monkeypatch, ticker=seed)
    session = IntegratedMonitoringSession.__new__(IntegratedMonitoringSession)
    session.__dict__.update(base_session.__dict__)
    session.requests, session.sealed = tmp_path/'requests', tmp_path/'sealed'
    session._verify_native_source = lambda: None
    session._manual_source_owner = None
    session._active_local_read = lambda: None
    session.batch_local_dependencies = True
    session._accepted_batches, session._failed_batches = {('MARKET', 1)}, set()
    session.captured = {'MARKET': [dict(market='kr', batch=1, subjects=[])]}
    session.limits = {key: {} for key in ('market', 'core', 'pass-a', 'pass-b')}
    session.integrated_valuation_inputs, session.integrated_valuation_reviews = {}, {}
    session.integrated_decisions, session.integrated_decision_requests, session.integrated_raw = {}, {}, {}
    session.valuation_method_bundles, session.brows, session.unissued = {}, {}, {}
    session.actx, session.bctx, session.caps, session.ranges, session.entries = {}, {}, {}, {}, {}
    session.limitation_subjects = frozenset(limited)
    session._pending_output = None
    session.batch_topology = lambda: [dict(market='kr', batch=1, subjects=list(subjects))]
    session.cohort_subjects = lambda: tuple(subjects)
    session.core_recovery_enabled = False
    for ticker in ordinary:
        session.prepared[ticker] = deepcopy(session.prepared[seed])
        session.prepared[ticker]['view']['ticker'] = ticker
        session.fresh_stocks[ticker] = {}
    limit_rows = {}
    for ticker in limited:
        row, recovery, _ = unknown_fixture()
        session.prepared[ticker] = dict(mode='UNKNOWN_LIMIT', recovery=recovery, view_receipt={})
        limit_rows[ticker] = row
    if not ordinary:
        session.prepared.pop(seed)
    request, = session.build(BUSINESS)
    output = dict(cores={t: deepcopy(raw) for t in ordinary},
                  classifications={t: classification() for t in ordinary})
    for row in output['cores'].values():
        selected = {r['facet']: {k: v for k, v in r.items() if k != 'facet'}
                    for r in row['business_assessment']['facets']}
        from app.services.core_business_facets_wire import BUSINESS_FACETS
        row['business_assessment']['facets'] = {key: selected.get(key) for key in BUSINESS_FACETS}
    if limited:
        output['limits'] = limit_rows
    return session, request, output


