"""Current inputs survive an explicit history opt-out; saved contracts stay old."""
from copy import deepcopy
from hashlib import sha256

from app.services.integrated_valuation_policy import (
    CURRENT_ONLY, current_only_projection, history_enabled, without_historical_candidates,
)
from app.services.detailed_stock_message_v2 import (
    _economic_price_lines, _economic_price_projection, _historical_price_row,
)
from app.services.regular_summary_compact import _historical_method_lines, _independent_method_lines
from app.services.regular_summary_presentation import REGULAR_ACTION_SUMMARY_V6
from tests.test_regular_summary_v4 import checked, cohort
from tests.test_regular_summary_v6 import historical


def test_explicit_projection_retains_current_and_independent_inputs_without_mutation():
    value = dict(
        provider_reference_context=dict(direct=[dict(metric='PER', value=11.2, ref_id='current')],
            history=[dict(metric='PER', ref_id='past-distribution')]),
        qualified_usable_valuation_facts={'CURRENT_FY1_FPER': dict(value=14.7)},
        historical_price_context=dict(candidates=[dict(candidate_id='history-band')]),
        historical_pe_statistics=dict(median=9), retained_multiple_history={'PER': 'retained'},
        economic_context=dict(observations=[dict(period='2025', cash_flow=20)],
                              relationships=[dict(history='business earnings history')]),
        native_technical_context=dict(monthly=[1, 2, 3]),
        valuation_method_owner=dict(methods=['FY1_EPS_MULTIPLE', 'BOOK_VALUE_MULTIPLE']),
        official_price_diagnostics=dict(PER=dict(denominator_status='BASIS_UNRESOLVED',
            diagnostic_version='official-current-denominator-diagnostic-v1',
            current_reasons=['SOURCE_USE_RESTRICTED'], reasons=['SOURCE_USE_RESTRICTED', 'MISSING_HISTORICAL_PE'],
            history_status='MISSING', archive_history_sample={'valid_weeks': 0})))
    before = deepcopy(value)
    projected = current_only_projection(value)
    assert value == before
    assert history_enabled(value) and not history_enabled(projected)
    assert projected['provider_reference_context']['direct'] == value['provider_reference_context']['direct']
    assert projected['provider_reference_context']['history'] == []
    assert 'historical_price_context' not in projected and 'historical_pe_statistics' not in projected
    assert 'retained_multiple_history' not in projected
    for key in ('qualified_usable_valuation_facts', 'economic_context', 'native_technical_context',
                'valuation_method_owner'):
        assert projected[key] == value[key]
    diagnostic = projected['official_price_diagnostics']['PER']
    assert diagnostic['reasons'] == ['SOURCE_USE_RESTRICTED']
    assert 'history_status' not in diagnostic and 'archive_history_sample' not in diagnostic
    assert current_only_projection(projected) == projected


def test_candidate_filter_removes_only_history_based_methods():
    rows = [dict(candidate_id=name, method_family=family) for name, family in (
        ('past-pe', 'HISTORICAL_TRAILING_PE_QUANTILE'),
        ('past-pb', 'HISTORICAL_PB_QUANTILE'),
        ('forward-with-past-pe', 'FORWARD_EPS_HISTORICAL_TRAILING_PE'),
        ('forward-with-past-pb', 'FORWARD_BOOK_HISTORICAL_PB'),
        ('independent-fy1', 'FY1_EPS_MULTIPLE'), ('independent-book', 'BOOK_VALUE_MULTIPLE'),
        ('technical', 'STRUCTURAL_SUPPORT'))]
    original = deepcopy(rows)
    kept = without_historical_candidates(rows)
    assert [r['candidate_id'] for r in kept] == ['independent-fy1', 'independent-book', 'technical']
    assert rows == original


def test_new_detail_has_current_denominator_reason_without_history_failure():
    context = current_only_projection(dict(economic_price_diagnostics=dict(
        official=dict(PER=dict(denominator_status='BASIS_UNRESOLVED',
            diagnostic_version='official-current-denominator-diagnostic-v1',
            current_reasons=['FOUR_REPORTED_STANDALONE_QUARTERS_INCOMPLETE'],
            history_status='INSUFFICIENT', reasons=['INSUFFICIENT_HISTORICAL_SAMPLE'])),
        provider={}, archive_history={'PER': {'valid_weeks': 0}}, arithmetic_count=0)))
    output = dict(valuation_context={'business_evidence_refs': [], 'valuation_evidence_refs': []})
    projection = _economic_price_projection(context, output)
    lines = _economic_price_lines(projection)
    assert lines == ['현재 공시 EPS · 기준 미확정 · TTM을 구성할 개별 분기 EPS 네 개 미확보']
    row = _historical_price_row(context, output, None)
    assert row.row_id == 'valuation:current-denominator-context'
    assert row.formatting_contract == 'accepted-current-valuation-context-v1'
    assert '역사' not in row.text and '후보 미생성' not in row.text


def test_known_current_input_without_gap_emits_no_empty_detail_row():
    context = current_only_projection(dict(economic_price_diagnostics=dict(
        official={'PER': dict(denominator_status='QUALIFIED')}, provider={})))
    output = dict(valuation_context={'business_evidence_refs': [], 'valuation_evidence_refs': []})
    assert _historical_price_row(context, output, None) is None


def test_summary_keeps_current_gap_and_independent_method_reason_only_with_marker():
    row = historical(denominator='BASIS_UNRESOLVED', current_reasons=['SOURCE_USE_RESTRICTED'],
        past={'MISSING_FILED_VERSION_ORIGINAL': 261})
    row['economic_method'] = dict(method_review_audit=[dict(method_id='FY1_EPS_MULTIPLE',
        state='INSUFFICIENT_EVIDENCE', rationale='현재 이익은 있으나 대표성을 확인하지 못했다.',
        evidence_refs=['actual-evidence'])])
    before = deepcopy(row)
    legacy = '\n'.join(_historical_method_lines(row))
    assert '역사 유효 3/261주' in legacy
    row['valuation_history_policy'] = CURRENT_ONLY
    revised = '\n'.join(_historical_method_lines(row) + _independent_method_lines(row))
    assert '현재 공시 EPS · 기준 미확정 · 현재 분모 근거의 사용 범위 제한' in revised
    assert '독립 FY1 이익법' in revised and '현재 이익은 있으나 대표성을 확인하지 못했다.' in revised
    assert '역사' not in revised and '261' not in revised
    del row['valuation_history_policy']
    assert row == before and '\n'.join(_historical_method_lines(row)) == legacy


def test_rendered_v6_retains_per_pbr_fper_and_current_limit_with_no_history_warnings():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V6)
    row = details[0]['summary_row']
    row.update(historical(denominator='BASIS_UNRESOLVED', current_reasons=['SOURCE_USE_RESTRICTED']))
    row['valuation_history_policy'] = CURRENT_ONLY
    bound = dict(evidence_ref='metric-ref', registry_sha256='registry', source_fact_sha256='source')
    row['valuation_metrics'] = [dict(bound, metric='PER', display='11.20배', period='TTM'),
                               dict(bound, metric='PBR', display='1.30배')]
    row['fper_basis'] = 'fPER(FY1) 10.20배 · 2026.12E'
    row['economic_method'] = dict(method_review_audit=[
        dict(method_id='BOOK_VALUE_MULTIPLE', state='INSUFFICIENT_EVIDENCE',
             rationale='현재 장부가는 있지만 적정 ROE 근거가 부족하다.', evidence_refs=['actual-book'])])
    text = checked(details, market, args)['text']
    for phrase in ('PER 11.20배', 'PBR 1.30배', 'fPER(FY1) 10.20배', '현재 분모 근거의 사용 범위 제한',
                   '독립 장부가법', '현재 장부가는 있지만 적정 ROE 근거가 부족하다.'):
        assert phrase in text
    assert '역사' not in text


def test_unmarked_and_unknown_policy_preserve_legacy_behavior():
    assert history_enabled({})
    assert history_enabled({'valuation_history_policy': 'UNKNOWN_FUTURE_POLICY'})
    assert not history_enabled({'valuation_history_policy': CURRENT_ONLY})


def _prompt_cases():
    from app.services.new_buyer_v2_contract import (
        BUSINESS_METHOD_PROMPT_SUFFIX, QUALITY_CONTEXT_PROMPT_SUFFIX,
        ECONOMIC_REASON_SUFFIX, METHOD_REVIEW_PROSE_SUFFIX,
    )
    ordinary = dict(economic_context={}, provider_reference_context={},
        economic_price_diagnostics={}, historical_price_context={'candidates': []})
    complete = dict(economic_context={'business_assessment': {}, 'filing_scope': 'bound'},
        provider_reference_context={}, economic_price_diagnostics={},
        historical_price_context={'candidates': []}, valuation_method_owner={},
        step2_quality_version=1,
        prompt_version='-official-current' + BUSINESS_METHOD_PROMPT_SUFFIX + QUALITY_CONTEXT_PROMPT_SUFFIX
            + ECONOMIC_REASON_SUFFIX + METHOD_REVIEW_PROSE_SUFFIX,
        schema_version=ECONOMIC_REASON_SUFFIX + METHOD_REVIEW_PROSE_SUFFIX,
        decision_comparison_version='decision-comparison-v2')
    return [{}, ordinary, complete]


def test_unmarked_legacy_prompt_bytes_match_pre_refactor_baselines():
    from app.services.new_buyer_v2_contract import prompt_for
    # Captured before this refactor from public regular 942afb71. No model call
    # or financial fixture is used to establish these prompt byte baselines.
    expected = (
        '5e15dbc2ee3e3d3b21f4cb077226f69e052b19db99f00ff6bce960c4ba504a35',
        'b788e7042a7aaa5e6c3a90b04030e6feccb49896a414101ba445dfabee183d99',
        'bb20656b92c201ee5c13f1b4d68837520255f21d33aeb89eea90924123ecebd8',
    )
    for case, pin in zip(_prompt_cases(), expected, strict=True):
        assert sha256(prompt_for(case).encode()).hexdigest() == pin


def test_current_only_prompt_has_no_obligation_to_review_historical_methods():
    from app.services.new_buyer_v2_contract import prompt_for
    current = current_only_projection(_prompt_cases()[-1])
    text = prompt_for(current)
    for removed in ('Quarterly distributions are not own weekly PIT history',
                    'Historical price candidates are source-owned',
                    'In economic_price_review select', 'economic_price_review.method_reviews',
                    'If historical candidates are selectable', 'any adopted historical scenario',
                    'no historical candidate is chosen', 'current-price comparability or historical coverage'):
        assert removed not in text
    assert 'Current denominator limitations apply to their own source and method' in text
    assert 'PER, PBR, fPER or independent earnings/book scenario' in text
    assert 'Review the supplied independent valuation_method_catalog.' in text
    assert 'Keep the backend\'s source and numerical boundaries.' in text
