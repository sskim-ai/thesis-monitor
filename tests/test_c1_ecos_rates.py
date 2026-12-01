from datetime import datetime, timezone

import pytest

from app.services.fresh_publication_replay import replay_fresh_publications
from app.services.market_display_plan import build_display_plan
from app.services.preopen_briefing import _market_line
from app.services.preopen_sources import saved_market_rows
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import encoded
from tests.test_c51_kr_fx import projection
from tests.test_r9_rev8_fresh_publications import publication_sources


def project_key_stats(rows):
    start = datetime(2026, 9, 27, 8, tzinfo=timezone.utc)
    kwargs = publication_sources(start, 'c51-fx')
    request = kwargs['providers']['ecos']
    receipt = request['receipts'][0]
    name = receipt['artifact']
    raw = encoded({'KeyStatisticList': {'row': rows}})
    request['bodies'][name] = raw
    request['body_hashes'][name] = receipt['artifact_sha256'] = sha256_bytes(raw)
    kwargs.update(providers={'ecos': request}, market_scope='SELECTED_KR')
    return projection(replay_fresh_publications(**kwargs))


def row(name, value, period, unit='%'):
    return dict(KEYSTAT_NAME=name, DATA_VALUE=value, CYCLE=period, UNIT_NAME=unit)


def test_ecos_rates_bound_to_market_payload_and_numeric_registry_without_direction():
    rows = [
        row('한국은행 기준금리', '3.25', '20260924'),
        row('국고채수익률(3년)', '3.674', '20260925'),
        row('국고채수익률(5년)', '3.726', '20260925'),
        row('회사채수익률(3년,AA-)', '4.334', '20260925'),
        row('원/달러 환율(종가)', '1,324.8', '20260925', '원'),
    ]
    result = project_key_stats(rows)
    context = result['context']
    source = result['packet']['market_context']
    expected = {'BOK_BASE_RATE': ('policy_rate_level', 3.25, '2026-09-24'),
                'KR_GOVT_3Y': ('nominal_yield_level', 3.674, '2026-09-25'),
                'KR_GOVT_5Y': ('nominal_yield_level', 3.726, '2026-09-25'),
                'KR_CORP_3Y_AA_MINUS': ('nominal_yield_level', 4.334, '2026-09-25')}
    assert source['coverage']['rates']['available_series'] == sorted(expected)
    for code, (semantic, value, period) in expected.items():
        ref, fact = next((ref, fact) for ref, fact in context['macro_context'].items() if fact['series_code'] == code)
        assert fact['observation_date'] == period
        assert fact['values'] == {'level_pct': {'value': value, 'unit': 'pct'}}
        assert ref not in context['request_eligible_refs']
        registry, = [entry for entry in source['numeric_registry'] if entry['fact_id'] == ref]
        assert registry['semantic_type'] == semantic and registry['canonical_label']
    dollar, = [fact for fact in context['macro_context'].values() if fact['series_code'] == 'USDKRW']
    assert dollar['values'] == {'value': {'value': 1324.8, 'unit': 'KRW'}}
    plan = build_display_plan(source, market='kr', assessment_date=result['packet']['assessment_date'],
        eligible_refs=context['request_eligible_refs'], display_view=result['views']['display'])
    label = '회사채 3년물 AA- 수익률'
    display, = [item for item in plan.items if item.label == label]
    assert display.text == label + ': 4.334% (2026-09-25 관측)'
    ref, = [part.fact_id for part in display.bindings]
    fact, = [fact for fact in source['fact_catalog'] if fact['fact_id'] == ref]
    assert fact['fact_type'] == 'market_nominal_yield'
    assert fact['fields']['publication_context']['response_sha256'] == sha256_bytes(encoded({'KeyStatisticList': {'row': rows}}))
    saved, = [item for item in saved_market_rows(plan, source) if item['series'] == 'KR_CORP_3Y_AA_MINUS']
    assert saved['source_ref'] == ref and saved['source_sha256'] == fact['fields']['publication_context']['response_sha256']
    assert saved['change_pct'] is None and saved['change_bp'] is None
    assert _market_line(saved) == label + ' 4.334% (2026-09-25 · ecos)'


def test_ecos_rate_duplicate_wrong_unit_and_monthly_precision():
    result = project_key_stats([
        row('한국은행 기준금리', '3.25', '202609'),
        row('국고채수익률(3년)', '3.674', '20260925', '원'),
        row('국고채수익률(5년)', '3.726', '20260925'),
        row('국고채수익률(5년)', '3.733', '20260925'),
        row('국고채수익률(3년) 전망', '3.5', '20260925'),
    ])
    source = result['packet']['market_context']
    fact, = [f for f in source['fact_catalog'] if f['fields'].get('series_code') == 'BOK_BASE_RATE']
    temporal = fact['fields']['publication_context']
    assert temporal['observation_precision'] == 'monthly'
    assert temporal['observation_period'] == '202609'
    assert fact['as_of_date'] == '2026-09-01'
    assert source['coverage']['rates']['missing_series'] == ['KR_CORP_3Y_AA_MINUS', 'KR_GOVT_3Y', 'KR_GOVT_5Y']


@pytest.mark.parametrize('rows', [
    [row('회사채수익률(3년,AA-)', '4.334', '20260925', '원')],
    [row('회사채수익률(3년,AA-)', '4.334', '202609')],
    [row('회사채수익률(3년,AA-)', '4.334', '20260931')],
    [row('회사채수익률(3년,BBB-)', '4.334', '20260925')],
    [row('회사채수익률(3년,AA-)', '4.334', '20260925'),
     row('회사채수익률(3년,AA-)', '4.335', '20260925')],
])
def test_corporate_yield_rejects_wrong_unit_cadence_rating_and_duplicate(rows):
    result = project_key_stats(rows)
    assert all(x['series_code'] != 'KR_CORP_3Y_AA_MINUS' for x in result['context']['macro_context'].values())
    assert 'KR_CORP_3Y_AA_MINUS' in result['packet']['market_context']['coverage']['rates']['missing_series']
