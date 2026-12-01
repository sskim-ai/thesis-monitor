from datetime import datetime, timezone

from app.services.fresh_publication_replay import replay_fresh_publications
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
    result = project_key_stats([
        row('한국은행 기준금리', '3.25', '20260924'),
        row('국고채수익률(3년)', '3.674', '20260925'),
        row('국고채수익률(5년)', '3.726', '20260925'),
        row('원/달러 환율(종가)', '1,324.8', '20260925', '원'),
    ])
    context = result['context']
    source = result['packet']['market_context']
    expected = {'BOK_BASE_RATE': ('policy_rate_level', 3.25, '2026-09-24'),
                'KR_GOVT_3Y': ('nominal_yield_level', 3.674, '2026-09-25'),
                'KR_GOVT_5Y': ('nominal_yield_level', 3.726, '2026-09-25')}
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
    assert source['coverage']['rates']['missing_series'] == ['KR_GOVT_3Y', 'KR_GOVT_5Y']
