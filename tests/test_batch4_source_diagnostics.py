"""Offline boundary checks for existing preopen reads and their new diagnostics."""

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest

from app.config import Settings
from app.services import preopen_sources as sources
from app.services.preopen_collection_report import collection_report


def _collect(market, at, tmp_path, handler, *, rows=(), **settings):
    return asyncio.run(sources.collect_preopen_sources(
        market, opening_session=at.date(), rows=rows, cutoff=at + timedelta(minutes=5),
        run_roots={}, base_cutoff=None,
        settings=Settings(_env_file=None, ohlcv_base_url='https://offline.invalid',
                          fred_api_key='', ecos_api_key='', kis_kr_night_rest_enabled=False,
                          **settings),
        enable_network=True, clock=lambda: at, transport=httpx.MockTransport(handler),
        capture_directory=tmp_path,
    ))


@pytest.mark.parametrize('market,at,expected', [
    ('us', '2026-12-07T08:30:00-05:00', 0),
    ('kr', '2026-12-08T07:30:00+09:00', 5),
])
def test_empty_roster_does_not_disable_existing_kr_market_reads(market, at, expected, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(503, json={'synthetic': True})

    result = _collect(market, datetime.fromisoformat(at), tmp_path, handler)
    report = result['collection_report']
    assert len(requests) == expected
    assert report['network_requested'] and report['network_client_ready']
    assert report['lookup_roster_count'] == report['verified_identity_count'] == 0
    assert report['captured_http_attempts'] == expected
    assert report['http_count_status'] == 'CAPTURED'
    issuer_coverage = [r for r in result['coverage'] if r['topic'] in {'news', 'filings'}]
    assert len(issuer_coverage) == 2
    assert all(r['status'] == 'NOT_QUERIED' and r['reason'] == 'LOOKUP_ROSTER_EMPTY'
               for r in issuer_coverage)
    if market == 'us':
        assert result['requests'] == {}
        assert {'LOOKUP_ROSTER_EMPTY', 'US_MARKET_RETAINED_ONLY', 'US_NIGHT_RETAINED_ONLY'} <= set(
            report['zero_http_reasons'])
    else:
        assert result['requests'] == {'ohlcv_analyst': 5}
        assert report['zero_http_reasons'] == []


def test_no_analysis_watermark_retains_bounded_official_filing_as_unconfirmed(tmp_path):
    at = datetime.fromisoformat('2026-12-07T08:30:00-05:00')
    row = dict(ticker='ACME', preopen=dict(security=dict(
        ticker='ACME', canonical_security_id='sec:ACME', canonical_company_id='corp:ACME',
        company_name='ACME Industries', cik='123456'), event_watermarks={}))

    def handler(request):
        if request.url.host == 'news.google.com':
            return httpx.Response(200, text='<rss><channel/></rss>')
        assert request.url.host == 'data.sec.gov'
        return httpx.Response(200, json=dict(cik='123456', filings=dict(files=[], recent=dict(
            form=['8-K', '8-K', '8-K'],
            accessionNumber=['0000123456-26-000001', '0000123456-26-000002', '0000123456-26-000003'],
            primaryDocument=['recent.htm', 'old.htm', 'future.htm'],
            filingDate=['2026-12-07', '2026-12-01', '2026-12-07'],
            acceptanceDateTime=['2026-12-07T12:00:00Z', '2026-12-01T12:00:00Z', '2026-12-07T14:00:00Z'],
            items=['2.02', '2.02', '2.02'],
        ))))

    result = _collect('us', at, tmp_path, handler, rows=[row], sec_user_agent='offline fixture')
    events = result['events']['ACME']
    assert [e['id'] for e in events] == ['0000123456-26-000001']
    assert events[0]['official'] and events[0]['incremental'] == 'UNCONFIRMED'
    assert events[0]['evidence_scope'] == 'FILING_METADATA'
    assert not events[0]['document_checked']
    coverage = next(r for r in result['coverage'] if r['provider'] == 'sec_edgar')
    assert coverage['status'] == 'PARTIAL'
    assert {'PRIOR_WATERMARK_UNAVAILABLE', 'EVENT_NEWNESS_UNCONFIRMED',
            'EVENT_AFTER_QUERY_CUTOFF'} <= set(coverage['coverage_gaps'])
    assert result['requests'] == {'sec_edgar': 1, 'google_news_rss': 1}
    assert result['collection_report']['captured_http_attempts'] == 2


def test_logical_reads_and_captured_transport_attempts_are_distinct():
    result = dict(requests={'sec_edgar': 1, 'kis_night_rest': 3}, coverage=[
        dict(status='OBSERVED', queried_at='2026-12-07T13:30:00+00:00',
             http_capture=dict(attempts=[{'receipt_sha256': 'a'}, {'receipt_sha256': 'b'}])),
        dict(status='SAVED', http_capture=dict(attempts=[])),
    ], night_futures=dict(physical_http=3))
    report = collection_report('kr', result, network_requested=True, network_client_ready=True,
                               capture_configured=True, roster_count=1, identity_count=1)
    assert report['logical_read_attempts'] == {'sec_edgar': 1, 'kis_night_rest': 3}
    assert report['captured_http_attempts'] == 5
    assert report['saved_coverage_count'] == report['queried_coverage_count'] == 1
    assert report['zero_http_reasons'] == []


def test_missing_capture_cannot_turn_logical_read_count_into_transport_count():
    report = collection_report('us', dict(requests={'sec_edgar': 1}, coverage=[]),
                               network_requested=True, network_client_ready=True,
                               capture_configured=False, roster_count=1, identity_count=1)
    assert report['captured_http_attempts'] is None
    assert report['http_count_status'] == 'CAPTURE_NOT_CONFIGURED'
    assert report['zero_http_reasons'] == []


def test_initial_query_includes_midnight_but_existing_watermark_is_exclusive():
    at = datetime.fromisoformat('2026-12-07T08:30:00-05:00')
    midnight = at.replace(hour=0, minute=0)
    candidate = dict(id='midnight', title='Filed at query start', official=True,
        published_at=midnight.isoformat(), published_date=at.date().isoformat())
    options = dict(base_cutoff=None, previous=(), checked=at, zone=at.tzinfo,
                   queried_from=at.date())
    initial = sources._incremental([candidate], lower=None, **options)
    assert len(initial) == 1 and initial[0]['incremental'] == 'UNCONFIRMED'
    assert sources._incremental([candidate], lower=midnight, **options) == []
