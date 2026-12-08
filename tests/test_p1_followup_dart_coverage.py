"""Source-only diagnostics and independent FY1 chronology; no live I/O."""
from copy import deepcopy
import json

import pytest

from app.services import dart_batch2_context as comparison
from app.services import new_buyer_request_owner as b2
from app.services.business_quality_guidance import filing_coverage_guidance
from app.services.canonical_monitoring_input import economic_context, filing_observations, pass_a_filing_context
from app.services.dart_business_report import parse_dart_business_report
from app.services.detailed_stock_message_v2 import _cited_filing_rows
from app.services.model_input_projection import project_context
from app.services.new_buyer_v2_contract import economic_refs
from app.services.unified_snapshot_contract import digest
from scripts.m12cr_shadow_contract import _archetype_context_refs
from scripts import m12ds_r4_r4_policy as core_policy, m12ds_r4_r4_schemas as core_schemas
from test_dart_batch2_context import document_xml, proofs, vintage
from test_dart_batch2_integration import source
from test_newbuyer_b2_v2 import inputs as buyer_inputs
from test_phase2_business_assessment import inputs as core_inputs


def parsed(*, checked=True, comparison_proofs=None):
    return parse_dart_business_report(document_xml(), corp_code='12345678', report_code='11014',
        comparison_proofs=proofs() if comparison_proofs is None else comparison_proofs,
        comparison_diagnostics=checked)


def coverage_record(view):
    return next(r for r in view['packet']['stocks'][0]['reported_filing_context']
                if r['observation'].get('selection_version') == comparison.COVERAGE_VERSION)


def test_fy1_chronology_independent_marker_and_retained_table_behavior():
    context = vintage()
    retained_note = comparison.fy1_vintage_note(context)
    before = deepcopy(context)
    context['economic_context']['observations'] = []
    assert comparison.fy1_vintage_note(context) is None
    context['fy1_filing_chronology_version'] = comparison.FY1_CHRONOLOGY_VERSION
    assert comparison.fy1_vintage_note(context) == retained_note
    assert comparison.fy1_vintage_note(before) == retained_note
    assert 'fy1_filing_chronology_version' not in before
    # The marker supplies no missing estimate, date, security or denominator.
    context['economic_price_diagnostics']['official']['PER']['filing_observations'] = []
    assert comparison.fy1_vintage_note(context) is None


@pytest.mark.parametrize('marker', [None, '', 'FY1_FILING_CHRONOLOGY_V2'])
def test_unknown_fy1_chronology_marker_is_rejected(marker):
    context = vintage()
    context['fy1_filing_chronology_version'] = marker
    with pytest.raises(ValueError, match='fy1_filing_chronology_version_unknown'):
        comparison.fy1_vintage_note(context)


@pytest.mark.parametrize('compact', [False, True])
def test_new_b2_has_chronology_marker_without_business_tables(compact):
    data = buyer_inputs()
    old = b2.build_request(**data, compact_wire=compact)
    assert 'fy1_filing_chronology_version' not in b2.semantic_input(old)
    request = b2.build_request(**data, step2_quality=True, compact_wire=compact)
    context = b2.semantic_input(request)
    assert context['fy1_filing_chronology_version'] == comparison.FY1_CHRONOLOGY_VERSION
    assert not context.get('economic_context', {}).get('observations')
    payload = b2.provider_payload(request, expected_request_sha256=request['request_sha256'])
    assert payload['input']['fy1_filing_chronology_version'] == comparison.FY1_CHRONOLOGY_VERSION
    assert comparison.fy1_vintage_note(context) is None


def test_observed_coverage_preserves_selected_source_groups():
    legacy = parsed(checked=False)
    current = parsed()
    coverage = current.pop('comparison_coverage')
    assert current == legacy
    assert 'comparison_coverage' not in legacy
    assert comparison.verify_comparison_coverage(coverage) is coverage
    assert coverage['examined_table_count'] == 2
    assert coverage['tables_with_period_candidates'] == 2
    assert coverage['candidate_period_group_count'] == 2
    assert coverage['eligible_paired_group_count'] == coverage['selected_group_count'] == 1
    assert coverage['excluded_group_count'] == 0
    assert coverage['numeric_or_valuation_authority'] is False


def test_missing_comparison_proof_reports_observed_scope_not_absent_disclosure():
    coverage = parsed(comparison_proofs={})['comparison_coverage']
    assert coverage['examined_table_count'] == coverage['tables_without_period_candidates'] == 2
    assert coverage['candidate_period_group_count'] == coverage['selected_group_count'] == 0
    assert coverage['comparison_proof_status'] == 'UNAVAILABLE'
    text = comparison.display_comparison_coverage(coverage)
    assert '자료 부재나 전체 주석 검토 완료를 의미하지 않습니다' in text
    assert '기간·계정 대조 근거를 확정하지 못했습니다' in text
    assert not coverage['exclusion_reasons']


@pytest.mark.parametrize('limit,reason,label', [
    ('_MAX_GROUP_BYTES', 'GROUP_SOURCE_BYTE_LIMIT', '개별 원표 크기 한도'),
    ('_MAX_TOTAL_BYTES', 'TOTAL_SOURCE_BYTE_LIMIT', '원표 합계 크기 한도'),
    ('_MAX_MODEL_BYTES', 'TOTAL_MODEL_BYTE_LIMIT', '모델 전달 표 합계 크기 한도'),
])
def test_byte_exclusion_counts_whole_group_and_exact_limit(monkeypatch, limit, reason, label):
    monkeypatch.setattr(comparison, limit, 1)
    result = parsed()
    coverage = result['comparison_coverage']
    assert coverage['candidate_period_group_count'] == 2
    assert coverage['eligible_paired_group_count'] == coverage['excluded_group_count'] == 1
    assert coverage['selected_group_count'] == 0
    assert coverage['exclusion_reasons'] == {reason: 1}
    assert not [r for r in result['texts'] if r.get('selection_version') == comparison.VERSION]
    assert label in comparison.display_comparison_coverage(coverage)


def test_ambiguous_period_candidates_not_mislabelled_as_budget_exclusions():
    from test_dart_batch2_context import segment
    diagnostics = {}
    assert comparison.paired_groups(segment('P') + segment('C') + segment('C'), diagnostics=diagnostics) == []
    assert diagnostics['candidate_period_group_count'] == diagnostics['unpaired_period_group_count'] == 3
    assert diagnostics['period_candidate_exclusion_reasons'] == {'UNPAIRED_OR_AMBIGUOUS_PERIOD_GROUP': 3}
    assert diagnostics['eligible_paired_group_count'] == diagnostics['excluded_group_count'] == 0
    assert diagnostics['exclusion_reasons'] == {}


def test_source_bound_coverage_survives_core_a_b_b2_projection_and_render(tmp_path):
    view, group = source(tmp_path)
    record = coverage_record(view)
    ref = record['ref_id']
    assert ref == digest(record['observation'])
    assert record['observation']['classification'] == 'SOURCE_SELECTION_DIAGNOSTIC'
    assert 'numeric_registry_entry' not in record
    econ = economic_context(view, dict(decision_evidence=[], source_use_projection={'source_permissions': []}), {})
    assert ref in {r['ref_id'] for r in econ['observations']}
    grant = dict(ref_id='canonical:comparison:parent', allowed_uses=['PASS_A_ARCHETYPE'])
    blind = pass_a_filing_context(view, dict(eligible_non_price_evidence=[grant], source_use_projection={'source_permissions': [grant]}))
    assert ref in {r['ref_id'] for r in blind}
    for stage, context in [('CORE', {'TEST': {'economic_context': econ}}),
                           ('A', {'TEST': {'filing_context_only': blind}}),
                           ('B', {'TEST': {'economic_context': econ}})]:
        wire, _ = project_context(stage, context)
        assert comparison.COVERAGE_VERSION in json.dumps(wire)
        assert 'process diagnostics' in filing_coverage_guidance(context)
    data = buyer_inputs()
    data['v1_request']['subject']['economic_context'] = econ
    from app.services import new_buyer_base_contract as base
    data['v1_request']['output_schema'] = base.output_schema(data['v1_request']['subject'])
    data['v1_request']['request_sha256'] = digest({k: v for k, v in data['v1_request'].items() if k != 'request_sha256'})
    request = b2.build_request(**data, compact_wire=True, step2_quality=True)
    payload = b2.provider_payload(request, expected_request_sha256=request['request_sha256'])
    assert comparison.COVERAGE_VERSION in json.dumps(payload['input'])
    assert 'process diagnostics' in payload['prompt']
    context = b2.semantic_input(request)
    rows = _cited_filing_rows(context, {'valuation_context': {'business_evidence_refs': []}}, view)
    diagnostic_rows = [r for r in rows if ref in r.source_fact_ids]
    assert len(diagnostic_rows) == 1
    assert '표 2개' in diagnostic_rows[0].text and '1개를 전달' in diagnostic_rows[0].text
    assert not diagnostic_rows[0].numeric_registry_keys
    assert record['observation']['raw_artifact_sha256'] in diagnostic_rows[0].source_hashes
    assert group['ref_id'] in {r for row in rows for r in row.source_fact_ids}
    context['economic_context']['observations'] = [r for r in context['economic_context']['observations'] if r['ref_id'] != ref]
    assert not any(ref in r.source_fact_ids for r in _cited_filing_rows(context, {'valuation_context': {'business_evidence_refs': []}}, view))


def test_selection_diagnostic_cannot_become_business_risk_or_investment_ref(tmp_path):
    view, group = source(tmp_path)
    diag = next(r for r in filing_observations(view) if r['ref_id'] == coverage_record(view)['ref_id'])
    ref = diag['ref_id']
    rows, authority, economic, raw = core_inputs(True)
    economic['observations'].append(diag)
    observed = core_policy.observations(rows, authority)
    assert ref not in core_policy.business_refs(economic, observed)
    ctx = dict(metadata=rows, authority=authority, observed_propositions=observed,
               economic_context=economic, business_assessment_version=1)
    schema = core_schemas.core_schema({'FICTIONAL': ctx})
    assert ref not in json.dumps(schema)
    mutated = deepcopy(raw)
    mutated['business_assessment']['facets'][0]['evidence_refs'] = [ref]
    with pytest.raises(ValueError, match='core_business_context_ref'):
        core_policy.materialize_core('FICTIONAL', mutated, rows, authority, economic_context=economic)
    assert ref not in _archetype_context_refs({'business_assessment': {'facets': [], 'risk_materiality': []}, 'filing_context_only': [diag]})
    context = dict(business_context=[{'claim_ref': 'original-business'}], economic_context=economic)
    assert ref not in economic_refs(context)
    assert 'original-business' in economic_refs(context)


@pytest.mark.parametrize('change', ['foreign_owner', 'changed_count', 'invalid_count_with_new_digest'])
def test_selection_coverage_requires_source_owner_and_intact_counts(tmp_path, change):
    view, _ = source(tmp_path)
    record = coverage_record(view)
    if change == 'foreign_owner':
        view['selected_financial_owner']['owner_type'] = 'direct_sec'
    else:
        record['observation']['comparison_coverage']['selected_group_count'] += 1
        if change == 'invalid_count_with_new_digest':
            record['ref_id'] = digest(record['observation'])
    assert record['ref_id'] not in {r['ref_id'] for r in filing_observations(view)}


def test_diagnostic_only_report_does_not_acquire_business_eligibility(tmp_path):
    from test_dart_business_report_consumer import _RAW, source_rows
    xml = (_RAW[:_RAW.index('<SECTION-1>')]
           + '<SECTION-1><TITLE>II. 사업의 내용</TITLE><SECTION-2><TITLE>영업 현황</TITLE>'
           + '<P>해당사항 없음.</P></SECTION-2></SECTION-1></BODY></DOCUMENT>')
    diagnostic = {}
    rows = source_rows(tmp_path, xml, diagnostic=diagnostic)
    diagnostics = [r for r in rows if r['observation'].get('classification') == 'SOURCE_SELECTION_DIAGNOSTIC']
    assert len(diagnostics) == 1
    assert diagnostic['status'] == 'UNAVAILABLE'
    assert diagnostic['reason'] == 'DART_REPORT_NO_ELIGIBLE_OBSERVATIONS'
    assert all(r['kind'] == 'REPORTED_OPERATING_CONTEXT_ONLY' for r in rows if r not in diagnostics)
