from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.services.bounded_financial_projection import _sec_context_fields
from app.services.canonical_monitoring_input import a_input
from app.services.production_model_transport import render_prompt
from app.services.production_monitoring_session import ProductionMonitoringSession, verify_model_input_files
from app.services.reported_filing_context import extract_filing, select_observations
from app.services.unified_snapshot_contract import digest
from scripts.m12cq_two_pass_contract import pass_a_leakage_scan
from test_m12dj_source_authority_preflight import fixture
from test_m12ds_r1_pass_a_axis_refs import schema
from test_step2_filing_quality import FILING, PLAN, source


WINDOW = dict(source_query_cutoff='2026-11-28T05:00:00+00:00',
              business_availability_cutoff='2026-11-28T05:10:00+00:00')
PARENT = 'canonical:earnings_comparison:example'


def _prepare(*, foreign=False):
    view = source()
    view['market'] = 'us'
    view['packet']['source_time_domains'] = dict(business_window=WINDOW)
    stock = view['packet']['stocks'][0]
    stock['fact_catalog'][0]['fields'].update(issuer_id='CIK:123', source_ticker='EXAMPLE',
        period_start='2026-07-01', period_end=FILING['reportDate'], currency='TWD' if foreign else 'USD',
        statement_basis='consolidated' if foreign else 'sec_companyfacts_entity_wide')
    evidence = dict(ref_id=PARENT, category='earnings', label='earnings_comparison',
                    statement='No recurring-profit, security valuation or per-share authority.' if foreign
                    else 'Observed operating earnings fell.')
    chain = fixture(ticker=view['ticker'], grant=True, rows=[evidence],
                    parent_uses=[['CONTEXT', 'BUSINESS_CONTEXT', 'PASS_A_ARCHETYPE']])
    return view, stock, chain


def _absolute():
    current = dict(accn=FILING['accessionNumber'], end=FILING['reportDate'],
                   filed=FILING['filingDate'], form=FILING['form'], fp='Q3', fy=2026)
    gaap = {concept: {'units': {'USD': [dict(current, val=value, **period)]}}
            for concept, value, period in (
                ('NetCashProvidedByUsedInOperatingActivities', 127, {'start': '2026-01-01'}),
                ('PaymentsToAcquirePropertyPlantAndEquipment', 132, {'start': '2026-01-01'}),
                ('CashAndCashEquivalentsAtCarryingValue', 24, {}),
            )}
    raw = json.dumps(dict(cik=123, facts={'us-gaap': gaap})).encode()
    rows, _ = _sec_context_fields(PLAN, FILING, raw, True, business_analysis_fields=True)
    return rows


def _run(view, chain, assessment, *, prohibited=()):
    gate = a_input(view, chain['catalog'], chain['source_packet'], chain,
                   {'pass_a_visibility_exclusions': prohibited}, business_assessment=assessment)
    assert gate['receipt']['status'] == 'PASS', gate['receipt']
    return gate['model_context'], gate['receipt']


def test_sec_absolute_and_filing_context_survive_in_the_transmitted_request(tmp_path):
    view, stock, chain = _prepare()
    source_rows = stock['reported_absolute_context_fields'] = _absolute()
    excerpt = next(item['ref_id'] for item in stock['reported_filing_context']
                   if item['kind'] == 'FILING_EXCERPT_CONTEXT_ONLY')
    refs = {row['metric']: row['normalized_hash'] for row in source_rows}
    assessment = dict(facets=[dict(facet='CASH_AND_CAPITAL', reason='절대 현금흐름과 현금 관측을 확인했다.',
        evidence_refs=[*refs.values(), excerpt])], risk_materiality=[dict(observation_id='risk:report',
        assessment='CURRENT_MATERIAL', reason='영업 둔화를 검토하되 보유 현금도 고려한다.',
        evidence_refs=[PARENT, refs['cash_and_cash_equivalents']])])
    original = deepcopy(view)
    context, receipt = _run(view, chain, assessment)
    assert context['business_assessment'] == assessment and view == original
    observed = {row['ref_id']:row['observation'] for row in context['filing_context_only']}
    assert receipt['final_model_view_sha256'] == digest(context)
    assert set(refs.values()) <= set(observed)
    cash = observed[refs['operating_cashflow']]
    assert (cash['period_role'], cash['period_start'], cash['period_end']) == (
        'year_to_date_cumulative', '2026-01-01', '2026-09-30')
    assert (cash['source_document_id'], cash['provider_issuer_id'], cash['currency'], cash['unit']) == (
        FILING['accessionNumber'], PLAN['issuer'], 'USD', 'USD')
    assert cash['statement_basis'] == 'sec_companyfacts_entity_wide'
    assert cash['business_availability_cutoff'] == WINDOW['business_availability_cutoff']
    assert cash['valuation_or_recurring_profit_eligible'] is False
    ticker = view['ticker']
    meta = dict(catalog=chain['catalog'], chain=chain, source_metadata=chain['source_packet']['decision_evidence'],
                source_generation_id=chain['source_generation_id'], execution_generation_id=chain['execution_generation_id'])
    internal = schema(context, meta)
    branch, = internal['properties']['classifications']['properties'][ticker]['anyOf']
    fields = branch['properties']
    assert fields['valuation_regime_tier']['const'] == 'UNRESOLVED'
    assert set(refs.values()) <= set(fields['archetype_context_refs']['items']['enum'])
    assert fields['archetype_supporting_claim_refs']['items']['enum'] == ['claim:renamed']
    assert fields['tier_supporting_claim_refs']['maxItems'] == 0
    assert [row['ref_id'] for row in context['source_use_projection']['source_permissions']] == [PARENT]

    spec = dict(market='us', batch=1, subjects=[ticker])
    session = SimpleNamespace(market='us', gen=chain['execution_generation_id'],
        source_gen=chain['source_generation_id'], requests=tmp_path, batch_topology=lambda: [spec],
        decision_batch_topology=lambda: [spec], compact_model_input=True,
        _manual_source_owner=None, _verify_native_source=lambda: None)
    request = ProductionMonitoringSession.capture(session, 'pass-a', spec, {ticker: context}, internal, 'Classify')
    folder = tmp_path / 'pass-a' / 'us' / 'batch-01'
    assert verify_model_input_files(folder, request, internal) == {ticker: context}
    wire = request['payload']['input'][ticker]
    assert wire['filing_context_only'] == context['filing_context_only']
    assert wire['business_assessment'] == assessment
    prompt = render_prompt(request['payload'], 'A')
    assert all(ref.encode() in prompt for ref in refs.values()) and b'year_to_date_cumulative' in prompt


@pytest.mark.parametrize(('updates', 'reason'), [
    ({'source_document_id': '0000000123-26-000004'}, 'SEC_CONTEXT_PARENT_OR_SCOPE_UNBOUND'),
    ({'provider_issuer_id': '987'}, 'SEC_CONTEXT_ISSUER_MISMATCH'),
    ({'currency': 'TWD', 'unit': 'TWD'}, 'SEC_CONTEXT_CURRENCY_OR_UNIT_MISMATCH'),
    ({'filing_date': '2026-11-29'}, 'SEC_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'),
    ({'received_at': '2026-11-28T05:10:01+00:00'}, 'SEC_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'),
    ({'statement_basis': 'standalone'}, 'SEC_CONTEXT_PARENT_OR_SCOPE_UNBOUND'),
])
def test_mismatched_absolute_ref_cannot_be_dropped_from_a_derived_risk(updates, reason):
    view, stock, chain = _prepare()
    cash = next(row for row in _absolute() if row['metric'] == 'operating_cashflow')
    cash.update(updates)
    cash.pop('normalized_hash')
    ref = cash['normalized_hash'] = digest(cash)
    stock['reported_absolute_context_fields'] = [cash]
    assessment = dict(facets=[], risk_materiality=[dict(observation_id='risk:report',
        assessment='CURRENT_MATERIAL', reason='영업 둔화와 현금 완충을 함께 본다.', evidence_refs=[PARENT, ref])])
    context, receipt = _run(view, chain, assessment)
    assert context['business_assessment']['risk_materiality'] == []
    assert not any(row['ref_id'] == ref for row in context['filing_context_only'])
    assert receipt['business_context_exclusions'][ref] == reason
    assert receipt['business_context_exclusions']['risk:report'] == {ref: reason}


def test_fpi_issuer_filing_can_cross_reporting_periods_with_its_own_binding():
    view, stock, chain = _prepare(foreign=True)
    annual = dict(FILING, accessionNumber='0000000123-26-000022', filingDate='2026-04-20',
                  reportDate='2025-12-31', form='20-F', primaryDocument='annual.htm')
    raw = b'<p>Gross margin increased primarily due to higher production utilization.</p>'
    item, = select_observations(*extract_filing(PLAN, annual, 'annual.htm', raw))
    stock['reported_filing_context'] = [item]
    raw_hash = item['observation']['raw_artifact_sha256']
    node = dict(accession=annual['accessionNumber'], form='20-F', purpose='FINANCIAL_RESULTS_OR_EARNINGS',
                document_identity='https://www.sec.gov/Archives/edgar/data/123/000000012326000022/annual.htm',
                raw_sha256=raw_hash)
    graph = dict(contract='fpi-filing-document-graph-v1', financial_plan_sha256='frozen-plan', nodes=[node], conflicts=[])
    view['projection'].update(fpi_document_graph=dict(graph, receipt_sha256=digest(graph)), plan_sha256='frozen-plan')
    view['selected_financial_owner']['selected_projection_sha256'] = digest(view['projection'])
    ref = item['ref_id']
    assessment = dict(facets=[dict(facet='EARNINGS_QUALITY', reason='직전 연간의 가동률 설명을 참고한다.',
                   evidence_refs=[PARENT, ref])], risk_materiality=[])
    context, _ = _run(view, chain, assessment)
    assert context['business_assessment'] == assessment
    assert [row['ref_id'] for row in context['eligible_non_price_evidence']] == [PARENT]
    [observation] = context['filing_context_only']
    assert observation['observation']['issuer_scope'] == 'issuer_business_only'
    assert observation['observation']['report_end'] == '2025-12-31'
    assert observation['observation']['valuation_or_recurring_profit_eligible'] is False
    context, receipt = _run(view, chain, assessment, prohibited=[ref])
    assert 'filing_context_only' not in context and 'business_assessment' not in context
    assert receipt['business_context_exclusions'][ref] == 'A_EXPLICIT_SOURCE_EXCLUSION'

    node['document_identity'] = node['document_identity'].replace('/123/', '/987/')
    view['projection']['fpi_document_graph']['receipt_sha256'] = digest(graph)
    view['selected_financial_owner']['selected_projection_sha256'] = digest(view['projection'])
    context, receipt = _run(view, chain, assessment)
    assert 'filing_context_only' not in context and 'business_assessment' not in context
    assert receipt['business_context_exclusions'][ref] == 'FPI_ISSUER_DOCUMENT_NOT_APPROVED'


def test_reported_units_and_facet_enum_do_not_relax_valuation_leakage_guard():
    reported = [dict(facet='PER_SHARE'), dict(excerpt='Average cost per unit decreased.'),
                dict(excerpt='Revenue per Digital Services Active Customer increased.'),
                dict(statement='The reported comparison has no per-share authority.')]
    assert pass_a_leakage_scan(reported)['status'] == 'PASS'
    leakage = [dict(excerpt='The actual per is 17 per share.'), dict(statement='PBR 0.9.'),
               dict(excerpt='The cost per unit and the price target declined.')]
    assert all(pass_a_leakage_scan([row])['status'] == 'FAIL' for row in leakage)
