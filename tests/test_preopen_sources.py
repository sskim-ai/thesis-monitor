import asyncio
import json
from datetime import date, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.services import preopen_base, preopen_sources as sources
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


US_AT = datetime.fromisoformat('2026-11-30T08:30:00-05:00')
KR_AT = datetime.fromisoformat('2026-11-30T07:30:00+09:00')
OPEN = date.fromisoformat('2026-11-30')


def owned(ticker, *, provider, at, previous=(), cik=None, corp_code=None):
    watermark = dict(status='CHECKED', requested_at=at.isoformat(),
                     received_at=(at + timedelta(seconds=1)).isoformat(), ids=list(previous))
    return dict(ticker=ticker, preopen=dict(
        security=dict(ticker=ticker, canonical_security_id=f'sec:{ticker}',
                      canonical_company_id=f'corp:{ticker}', company_name=f'{ticker} Industries',
                      cik=cik, corp_code=corp_code),
        event_watermarks={provider: watermark}))


def execute(market, *, at, rows=(), handler=None, run_roots=None, window=timedelta(minutes=5), base_cutoff=None,
            capture_directory=None, prior_news_coverage=(),
            **settings):
    return asyncio.run(sources.collect_preopen_sources(market, opening_session=at.date(), rows=rows,
        cutoff=at + window, run_roots=run_roots or {}, base_cutoff=base_cutoff, settings=Settings(_env_file=None,
        ohlcv_base_url=settings.pop('ohlcv_base_url', ''), **settings),
        enable_network=handler is not None, clock=lambda: at,
        transport=httpx.MockTransport(handler) if handler is not None else None, capture_directory=capture_directory,
        prior_news_coverage=prior_news_coverage))


def coverage(result, *, ticker, provider):
    return next(row for row in result['coverage']
                if row.get('ticker') == ticker and row['provider'] == provider)


def test_limited_news_follows_frozen_same_security_coverage_across_openings(tmp_path):
    from app.services.preopen_delivery import freeze_opening, opening_guard, read_prior_news_coverage

    subjects = ['ALPHA', 'BETA', 'GAMMA', 'DELTA', 'EPSILON', 'ZETA']
    prior = US_AT - timedelta(days=3)
    rows = [owned(ticker, provider='google_news_rss', at=prior, cik=str(index))
            for index, ticker in enumerate(subjects, start=1)]
    completed = []
    for idx in range(3):
        at = US_AT + timedelta(days=idx)
        scope = dict(root=tmp_path, market='us', opening_session=at.date(), recipient_fingerprint=digest('recipient'))
        history = read_prior_news_coverage(**scope, before=at)
        assert len(history) == idx
        calls = []

        def send(request):
            if request.url.host == 'data.sec.gov':
                cik = request.url.path.removeprefix('/submissions/CIK').removesuffix('.json')
                calls.append(('filing', cik))
                return httpx.Response(200, json=dict(cik=cik, filings=dict(files=[], recent=dict(
                    form=[], accessionNumber=[], primaryDocument=[], filingDate=[]))))
            assert request.url.host == 'news.google.com'
            calls.append(('news', request.url.params['q']))
            if len(calls) == len(subjects) + 3:
                return httpx.Response(429)
            return httpx.Response(200, text='<rss><channel/></rss>')

        roster = list(reversed(rows)) if idx == 1 else rows
        output = execute('us', at=at, rows=roster, handler=send, sec_user_agent='fixture',
                         prior_news_coverage=history)
        assert [topic for topic, _ in calls] == ['filing'] * 6 + ['news'] * 3
        assert output['requests'] == {'sec_edgar': 6, 'google_news_rss': 3}
        news = [record for record in output['coverage'] if record['topic'] == 'news']
        assert {record['ticker'] for record in news} == set(subjects)
        assert [record['status'] for record in news] == [
            'PARTIAL', 'PARTIAL', 'UNAVAILABLE', *(['NOT_QUERIED'] * 3),
        ]
        assert all(record['coverage_gaps'] == ['NEWS_EMPTY_SEARCH_UNVERIFIED'] for record in news[:2])
        assert all(record['news_schedule']['last_checked_at'] is None for record in news[:2])
        assert news[2]['reason'] == 'HTTP_429'
        assert news[2]['news_schedule']['deferred_openings'] > 0
        assert all(record['news_schedule']['deferred_openings'] > 0 and record['reason'] == 'RATE_LIMITED'
                   for record in news[3:])
        assert all(record['prior_query_at'] == prior.isoformat() for record in news[:2])
        completed.extend(record['ticker'] for record in news[:2])
        with opening_guard(root=tmp_path, market='us', opening_session=at.date()) as opening:
            result = asyncio.run(freeze_opening(**scope, opening=opening,
                messages=[dict(message_id='SUMMARY_US', text='합성 테스트')],
                metadata=dict(generated_at=at.isoformat(), query_subjects=subjects,
                              source_coverage=output['coverage'])))
        assert result['status'] == 'COMPLETE' and not result['normal_messages_sent']

    assert len(completed) == len(set(completed)) == len(subjects)
    tomorrow = US_AT + timedelta(days=3)
    scope.update(opening_session=tomorrow.date())
    assert read_prior_news_coverage(**scope, before=US_AT) == ()
    assert read_prior_news_coverage(
        **{**scope, 'recipient_fingerprint': digest('other recipient')}, before=tomorrow) == ()
    pointer = tmp_path / 'openings' / 'us' / at.date().isoformat() / 'completed.json'
    pointer.write_text('{}')
    assert len(read_prior_news_coverage(**scope, before=tomorrow)) == 2


@pytest.mark.parametrize('stops_at', [0, 2, 4])
def test_news_throttle_position_and_reversed_roster_keep_full_coverage(stops_at):
    rows = [owned(ticker, provider='google_news_rss', at=US_AT - timedelta(days=1))
            for ticker in ('ZETA', 'DELTA', 'GAMMA', 'ALPHA', 'BETA')]
    outputs = []
    for roster in (rows, rows[::-1]):
        calls = []

        def send(request):
            calls.append(request.url.params['q'])
            if len(calls) == stops_at + 1:
                return httpx.Response(429)
            return httpx.Response(200, text='<rss><channel/></rss>')

        result = execute('us', at=US_AT, rows=roster, handler=send)
        news = [row for row in result['coverage'] if row['topic'] == 'news']
        assert len(calls) == stops_at + 1 == result['requests']['google_news_rss']
        assert len(news) == len(rows)
        assert news[stops_at]['reason'] == 'HTTP_429'
        assert [row.get('reason') for row in news] == (
            [None] * stops_at + ['HTTP_429'] + ['RATE_LIMITED'] * (len(rows) - stops_at - 1))
        outputs.append(calls)
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize('with_watermark', [True, False])
def test_sec_metadata_retains_unsupported_form_as_incomplete_scope(with_watermark):
    row = owned('ACME', provider='sec_edgar', at=US_AT - timedelta(days=1), cik='123456')
    if not with_watermark:
        row['preopen']['event_watermarks'] = {}

    def send(request):
        if request.url.host == 'news.google.com':
            return httpx.Response(200, text='<rss><channel/></rss>')
        return httpx.Response(200, json=dict(cik='123456', filings=dict(files=[], recent=dict(
            form=['40-F', '40-F/A'], accessionNumber=['0000123456-26-000001', '0000123456-26-000002'],
            primaryDocument=['annual.htm', 'future.htm'], filingDate=['2026-11-30', '2026-11-30'],
            acceptanceDateTime=['2026-11-30T12:00:00Z', '2026-11-30T14:00:00Z']))))

    output = execute('us', at=US_AT, rows=[row], handler=send, sec_user_agent='fixture')
    scoped = coverage(output, ticker='ACME', provider='sec_edgar')
    assert scoped['status'] == 'PARTIAL'
    assert scoped['unsupported_filing_forms'] == ['40-F']
    assert 'FILING_FORM_OUTSIDE_SCOPE' in scoped['coverage_gaps']
    assert not scoped['material_change'] and not output['events']


def test_sec_uses_acceptance_timestamp_document_scope_and_amendment():
    older = '0000123456-26-000001'
    amendment = '0000123456-26-000002'
    routine = '0000123456-26-000003'
    future = '0000123456-26-000004'
    calls = []
    original = US_AT - timedelta(days=3)
    row = owned('ACME', provider='sec_edgar', at=original, previous=(older,), cik='123456')
    row['preopen']['event_watermarks']['google_news_rss'] = (
        row['preopen']['event_watermarks']['sec_edgar'].copy())
    row['preopen']['event_watermarks']['google_news_rss']['ids'] = []

    def send(request):
        calls.append(request)
        if request.url.host == 'news.google.com':
            return httpx.Response(200, text='<rss><channel></channel></rss>')
        assert request.url.path == '/submissions/CIK0000123456.json'
        assert request.headers['User-Agent'] == 'integration fixture'
        return httpx.Response(200, json=dict(cik='123456', filings=dict(files=[], recent=dict(
            form=['10-Q', '8-K/A', '8-K', '8-K'],
            accessionNumber=[older, amendment, routine, future],
            primaryDocument=['original.htm', 'amend.htm', 'routine.htm', 'future.htm'],
            filingDate=['2026-11-27', '2026-11-30', '2026-11-30', '2026-11-30'],
            acceptanceDateTime=['2026-11-27T14:30:03Z', '2026-11-30T12:00:00Z',
                                '2026-11-30T12:10:00Z', '2026-11-30T14:00:00Z'],
            items=['', '2.02, 9.01', '7.01', '4.02']))))

    result = execute('us', at=US_AT, rows=[row], handler=send, sec_user_agent='integration fixture')
    assert len(calls) == 2 and result['requests'] == {'google_news_rss': 1, 'sec_edgar': 1}
    corrected, ordinary = result['events']['ACME']
    assert corrected['id'] == amendment and corrected['material'] and corrected['revision']
    assert corrected['incremental'] == 'CONFIRMED'
    assert corrected['published_at'] == '2026-11-30T12:00:00+00:00'
    assert ordinary['id'] == routine and not ordinary['material']
    filing_scope = coverage(result, ticker='ACME', provider='sec_edgar')
    assert not filing_scope['material_change'] and filing_scope['filing_metadata_review']
    assert filing_scope['status'] == 'PARTIAL' and corrected['filing_items'] == ['2.02', '9.01']
    assert coverage(result, ticker='ACME', provider='google_news_rss')['status'] == 'PARTIAL'


def _opening_sec_submissions(cik, *, item='1.01', published='2026-11-30T12:00:00Z', duplicate=False):
    accession = f'{int(cik):010d}-26-000001'
    recent = dict(form=['8-K'], accessionNumber=[accession], primaryDocument=['issuer-8k.htm'],
        filingDate=['2026-11-30'], reportDate=['2026-11-30'], acceptanceDateTime=[published], items=[item])
    if duplicate:
        recent = {key: values * 2 for key, values in recent.items()}
    return dict(cik=cik, filings=dict(files=[], recent=recent))


def _opening_sec_primary(cik, *, prose=True):
    content = ('<p>Revenue increased by 18% due to higher shipments, partially offset by lower selling prices.</p>'
               if prose else '<p>Business details are incorporated in Exhibit 99.1.</p>')
    return (f'<html><ix:nonNumeric name="dei:EntityCentralIndexKey" contextRef="issuer">{cik}</ix:nonNumeric>'
            '<ix:nonNumeric name="dei:DocumentType" contextRef="issuer">8-K</ix:nonNumeric>'
            f'{content}</html>').encode()


@pytest.mark.parametrize('prose', [True, False])
def test_opening_sec_primary_uses_latest_exact_item_once_and_keeps_only_context(tmp_path, prose):
    from app.services.preopen_applicability import confirmed_material_event, primary_context_label

    baseline = US_AT - timedelta(days=2)
    rows = [owned(ticker, provider='sec_edgar', at=baseline, cik=str(index))
            for index, ticker in enumerate(('ACME', 'BETA', 'ZETA'), 1)]
    calls = []
    payloads = [
        _opening_sec_submissions('1'),
        _opening_sec_submissions('2', published='2026-11-30T12:10:00Z'),
        _opening_sec_submissions('3', item='9.01', published='2026-11-30T12:20:00Z'),
    ]
    raw = _opening_sec_primary('2', prose=prose)

    def send(request):
        calls.append(request.url.host)
        if request.url.host == 'data.sec.gov':
            cik = int(request.url.path.removeprefix('/submissions/CIK').removesuffix('.json'))
            return httpx.Response(200, json=payloads[cik - 1])
        if request.url.host == 'www.sec.gov':
            assert request.url.path == '/Archives/edgar/data/2/000000000226000001/issuer-8k.htm'
            assert request.headers['Accept-Encoding'] == 'identity'
            return httpx.Response(200, content=raw)
        assert request.url.host == 'news.google.com'
        return httpx.Response(200, text='<rss><channel/></rss>')

    output = execute('us', at=US_AT, rows=rows, handler=send, sec_user_agent='fixture',
                     capture_directory=tmp_path, base_cutoff=baseline)
    assert calls == ['data.sec.gov'] * 3 + ['www.sec.gov'] + ['news.google.com'] * 3
    assert output['requests']['sec_edgar'] == 4
    assert output['events']['ACME'][0]['evidence_scope'] == 'FILING_METADATA'
    body, = output['events']['BETA']
    assert body['evidence_scope'] == 'FILING_PRIMARY_CONTEXT' and not confirmed_material_event(body, US_AT)
    outcome = primary_context_label(body)
    assert '영향 미평가' in outcome
    assert ('표시 가능한 사업 문장 미확보' in outcome) == (not prose)
    assert body['document_review']['sha256'] == sha256_bytes(raw)
    assert bool(body['document_review']['observations']) == prose
    if prose:
        row, = body['document_review']['observations']
        assert 'partially offset by lower selling prices' in row['excerpt'] and '18%' not in row['excerpt']
    proof, = [row for row in output['coverage'] if row['topic'] == 'filing_document']
    assert proof['status'] == 'RETAINED_CONTEXT' and proof['security_id'] == 'sec:BETA'
    receipt, = proof['http_receipts']
    saved = json.loads((tmp_path / ('receipt-' + receipt['receipt_sha256'] + '.json')).read_bytes())
    assert digest(saved) == receipt['receipt_sha256'] == body['document_review']['document_receipt_sha256']
    assert saved['read_outcome'] == 'RESPONSE_CAPTURED'


@pytest.mark.parametrize('failure,expected', [
    ('duplicate', 'PRIMARY_SELECTION_UNAVAILABLE'),
    ('primary_429', 'HTTP_429'),
    ('submissions_429', 'RATE_LIMITED'),
    ('oversize', 'BODY_SIZE_LIMIT_EXCEEDED'),
    ('not_identity_encoding', 'BODY_ENCODING_UNSUPPORTED'),
    ('wrong_cover', 'OPENING_FILING_PRIMARY_COVER_MISMATCH'),
    ('receipt_write_failed', 'RECEIPT_WRITE_FAILED'),
    ('body_write_failed', 'BODY_WRITE_FAILED'),
    ('submissions_write_failed', 'PRIMARY_SELECTION_UNAVAILABLE'),
])
def test_opening_sec_primary_failure_does_not_remove_metadata(tmp_path, monkeypatch, failure, expected):
    from app.services import preopen_retained_filing
    from app.services.preopen_source_capture import OpeningSourceCapture

    baseline = US_AT - timedelta(days=2)
    rows = [owned('ACME', provider='sec_edgar', at=baseline, cik='1'),
            owned('BETA', provider='sec_edgar', at=baseline, cik='2')]
    primary_calls = 0
    if failure in {'receipt_write_failed', 'body_write_failed', 'submissions_write_failed'}:
        old_write = OpeningSourceCapture._write
        lost_topic = 'filings' if failure == 'submissions_write_failed' else 'filing_document'
        lost_prefix = 'body-' if 'receipt' not in failure else 'receipt-'

        def fail_capture(scope, name, body):
            if name.startswith(lost_prefix) and scope.scope['topic'] == lost_topic:
                return False
            return old_write(scope, name, body)

        monkeypatch.setattr(OpeningSourceCapture, '_write', fail_capture)
    if failure == 'oversize':
        monkeypatch.setattr(preopen_retained_filing, 'OPENING_SEC_BODY_LIMIT', 1000)

    def send(request):
        nonlocal primary_calls
        if request.url.host == 'data.sec.gov':
            cik = int(request.url.path.removeprefix('/submissions/CIK').removesuffix('.json'))
            if cik == 2 and failure == 'submissions_429':
                return httpx.Response(429)
            return httpx.Response(200, json=_opening_sec_submissions(str(cik), duplicate=failure == 'duplicate'))
        if request.url.host == 'www.sec.gov':
            primary_calls += 1
            if failure == 'primary_429':
                return httpx.Response(429)
            if failure == 'oversize':
                return httpx.Response(200, content=b'A' * 1500)
            if failure == 'not_identity_encoding':
                return httpx.Response(200, content=b'encoded', headers={'Content-Encoding': 'compress'})
            return httpx.Response(200, content=_opening_sec_primary('3' if failure == 'wrong_cover' else '2'))
        assert request.url.host == 'news.google.com'
        return httpx.Response(200, text='<rss><channel/></rss>')

    output = execute('us', at=US_AT, rows=rows, handler=send, sec_user_agent='fixture',
                     capture_directory=tmp_path, base_cutoff=baseline)
    coverage_row, = [row for row in output['coverage'] if row['topic'] == 'filing_document']
    assert coverage_row['reason'] == expected
    assert primary_calls == (0 if failure in {'duplicate', 'submissions_429', 'submissions_write_failed'} else 1)
    assert len(output['events']['ACME']) == 1
    assert all(row['evidence_scope'] == 'FILING_METADATA' and not row['document_checked']
               for events in output['events'].values() for row in events)


def test_opening_sec_primary_received_after_cutoff_does_not_upgrade_metadata(tmp_path):
    cutoff = US_AT + timedelta(minutes=5)
    baseline = US_AT - timedelta(days=2)
    row = owned('ACME', provider='sec_edgar', at=baseline, cik='1')
    now = US_AT

    def send(request):
        nonlocal now
        if request.url.host == 'data.sec.gov':
            return httpx.Response(200, json=_opening_sec_submissions('1'))
        assert request.url.host == 'www.sec.gov'
        now = cutoff + timedelta(seconds=1)
        return httpx.Response(200, content=_opening_sec_primary('1'))

    output = asyncio.run(sources.collect_preopen_sources(
        'us', opening_session=US_AT.date(), rows=[row], cutoff=cutoff, run_roots={},
        base_cutoff=baseline, settings=Settings(_env_file=None, ohlcv_base_url='', sec_user_agent='fixture'),
        enable_network=True, clock=lambda: now, transport=httpx.MockTransport(send), capture_directory=tmp_path,
    ))
    event, = output['events']['ACME']
    assert event['evidence_scope'] == 'FILING_METADATA'
    document, = [r for r in output['coverage'] if r['topic'] == 'filing_document']
    assert document['status'] == 'TIMEOUT'
    attempt, = document['http_capture']['attempts']
    assert attempt['received_at'] == now.isoformat() and attempt['read_outcome'] == 'TIMEOUT'


def test_official_roster_checks_run_before_news_and_survive_provider_throttle(tmp_path):
    rows = [owned(ticker, provider='sec_edgar', at=US_AT - timedelta(days=1), cik=str(index))
            for index, ticker in enumerate(('ACME', 'BETA', 'ZETA'), 1)]
    for row in rows:
        watermarks = row['preopen']['event_watermarks']
        watermarks['google_news_rss'] = watermarks['sec_edgar']
    order = []

    def send(request):
        if request.url.host == 'data.sec.gov':
            cik = request.url.path.removeprefix('/submissions/CIK').removesuffix('.json')
            order.append(('sec', int(cik)))
            return httpx.Response(200, json=dict(cik=cik, filings=dict(files=[], recent=dict(
                form=[], accessionNumber=[], primaryDocument=[], filingDate=[]))))
        order.append(('news', request.url.host))
        if len(order) == 4:
            return httpx.Response(200, text='<rss><channel><item><title>Missing timestamp</title>'
                                  '<link>https://example.test/item</link></item></channel></rss>')
        return httpx.Response(429, text='rate limit', headers={'Retry-After': '900', 'Set-Cookie': 'secret=token'})

    result = execute('us', at=US_AT, rows=rows, handler=send, sec_user_agent='fixture',
                     capture_directory=tmp_path)
    assert order[:3] == [('sec', 1), ('sec', 2), ('sec', 3)]
    assert result['requests'] == {'sec_edgar': 3, 'google_news_rss': 2}
    partial, throttled, skipped = [coverage(result, ticker=ticker, provider='google_news_rss')
                                  for ticker in ('ACME', 'BETA', 'ZETA')]
    assert partial['status'] == 'PARTIAL' and partial['http_receipts']
    assert set(partial['coverage_gaps']) == {
        'NEWS_TIMESTAMP_OR_LINK_MISSING', 'NEWS_NO_IN_WINDOW_RESULT_UNVERIFIED',
    }
    assert throttled['status'] == 'UNAVAILABLE' and throttled['reason'] == 'HTTP_429'
    assert throttled['http_receipts'] and throttled['queried_at'] and throttled['received_at']
    assert skipped['status'] == 'NOT_QUERIED' and skipped['reason'] == 'RATE_LIMITED'
    assert 'queried_at' not in skipped and 'http_receipts' not in skipped
    assert skipped['http_capture'] == dict(status='NO_REQUEST', attempts=[])
    ref, = throttled['http_receipts']
    receipt = json.loads((tmp_path / ref['receipt_path'].removeprefix('source/')).read_bytes())
    assert digest(receipt) == ref['receipt_sha256']
    assert receipt['response_headers'] == {'content-type': 'text/plain; charset=utf-8', 'retry-after': '900'}


def test_dart_date_only_revisions_retain_uncertainty_and_429_stops_provider():
    seen = []
    rows = [owned(ticker, provider='opendart', at=KR_AT - timedelta(days=3), corp_code=corp)
            for ticker, corp in [('005001', '00005001'), ('005002', '00005002'), ('005003', '00005003')]]

    def send(request):
        seen.append(request.url.params['corp_code'])
        if request.url.params['corp_code'] == '00005002':
            return httpx.Response(429, text='private response body')
        return httpx.Response(200, json=dict(status='000', total_page=2, list=[
            dict(corp_code='00005001', rcept_dt='20261127', rcept_no='20261127000002',
                 report_nm='[기재정정] 단일판매 공급계약'),
            dict(corp_code='00005001', rcept_dt='20261128', rcept_no='20261128000003',
                 report_nm='[기재정정] 단일판매 공급계약'),
        ]))

    result = execute('kr', at=KR_AT, rows=rows, handler=send, opendart_api_key='test secret')
    assert seen == ['00005001', '00005002']
    same_day, later_day = result['events']['005001']
    assert same_day['incremental'] == 'UNCONFIRMED' and same_day['timestamp_uncertain']
    assert later_day['incremental'] == 'CONFIRMED' and later_day['published_at'] is None
    assert later_day['material'] and later_day['revision']
    assert coverage(result, ticker='005001', provider='opendart')['status'] == 'PARTIAL'
    assert coverage(result, ticker='005002', provider='opendart')['reason'] == 'HTTP_429'
    assert coverage(result, ticker='005003', provider='opendart')['reason'] == 'RATE_LIMITED'
    assert 'test secret' not in str(result) and 'private response body' not in str(result)


def test_dart_date_only_material_filing_is_reviewable_without_timed_confirmation():
    row = owned('005001', provider='opendart', at=KR_AT - timedelta(days=3), corp_code='00005001')

    def send(_request):
        return httpx.Response(200, json=dict(status='000', total_page=1, list=[
            dict(corp_code='00005001', rcept_dt='20261130', rcept_no='20261130000002',
                 report_nm='[기재정정] 단일판매 공급계약'),
        ]))

    result = execute('kr', at=KR_AT, rows=[row], handler=send, opendart_api_key='fixture')
    event, = result['events']['005001']
    assert event['official'] and event['revision'] and event['material']
    assert event['incremental'] == 'CONFIRMED' and event['timestamp_uncertain']
    filing_scope = coverage(result, ticker='005001', provider='opendart')
    assert filing_scope['status'] == 'FILING_REVIEW'
    assert not filing_scope['material_change']
    assert event['evidence_scope'] == 'FILING_METADATA' and event['document_checked'] is False
    assert event['materiality_basis'] == 'FILING_TITLE_CATEGORY'


def test_naver_separates_relevant_headline_from_issuer_facts_and_ambiguous_timestamps():
    row = owned('005001', provider='naver_news', at=KR_AT - timedelta(days=3))
    row['preopen']['security']['company_name'] = 'Acme Industries'

    def send(request):
        assert request.url.params['sort'] == 'date' and request.headers['X-Naver-Client-Id'] == 'client'
        return httpx.Response(200, json=dict(total=3, items=[
            dict(title='Acme Industries awarded large order supply contract signed',
                 description='Acme Industries supply contract signed',
                 originallink='https://example.test/contract', pubDate=format_datetime(KR_AT - timedelta(hours=1))),
            dict(title='Acme Industries awarded major order', description='Acme Industries awarded a major order',
                 originallink='https://example.test/ambiguous', pubDate='unavailable'),
            dict(title='Other Industries announced equity offering', description='Acme Industries comparisons',
                 originallink='https://example.test/other', pubDate=format_datetime(KR_AT - timedelta(hours=2))),
        ]))

    result = execute('kr', at=KR_AT, rows=[row], handler=send,
                     naver_client_id='client', naver_client_secret='secret')
    headline, = result['events']['005001']
    assert headline['url'].endswith('/contract') and headline['incremental'] == 'CONFIRMED'
    assert not headline['official'] and not headline['material']
    assert coverage(result, ticker='005001', provider='naver_news')['status'] == 'PARTIAL'


def test_missing_provider_watermark_excludes_old_reports_and_leaves_newness_unconfirmed():
    row = owned('ACME', provider='sec_edgar', at=US_AT - timedelta(days=3), cik='123456')
    row['preopen']['event_watermarks'].clear()

    def send(request):
        if request.url.host == 'news.google.com':
            return httpx.Response(200, text='<rss><channel></channel></rss>')
        return httpx.Response(200, json=dict(cik='123456', filings=dict(files=[], recent=dict(
            form=['10-Q', '8-K'], accessionNumber=['0000123456-26-000001', '0000123456-26-000002'],
            primaryDocument=['old.htm', 'update.htm'], filingDate=['2026-11-27', '2026-11-30'],
            acceptanceDateTime=['2026-11-27T14:00:00Z', '2026-11-30T12:00:00Z'], items=['', '2.02']))))

    result = execute('us', at=US_AT, rows=[row], handler=send, sec_user_agent='fixture',
                     base_cutoff=datetime.fromisoformat('2026-11-27T15:00:00Z'))
    update, = result['events']['ACME']
    assert update['id'] == '0000123456-26-000002' and update['incremental'] == 'UNCONFIRMED'
    assert coverage(result, ticker='ACME', provider='sec_edgar')['status'] == 'PARTIAL'


def test_deadline_preserves_completed_sources_and_prevents_new_requests(monkeypatch):
    monkeypatch.setattr(sources, 'is_exchange_session_date', lambda *_: True)
    at = US_AT
    rows = [owned(ticker, provider='google_news_rss', at=at - timedelta(days=1), cik='123456')
            for ticker in ('ACME', 'BETA', 'ZETA')]
    seen = []

    async def send(request):
        seen.append(str(request.url))
        if 'BETA' in str(request.url):
            await asyncio.sleep(30)
        return httpx.Response(200, text='<rss><channel></channel></rss>')

    result = execute('us', at=at, rows=rows, handler=send, window=timedelta(seconds=0.08))
    assert len(seen) == 2
    assert coverage(result, ticker='ACME', provider='google_news_rss')['status'] == 'PARTIAL'
    assert coverage(result, ticker='BETA', provider='google_news_rss')['status'] == 'TIMEOUT'
    assert coverage(result, ticker='ZETA', provider='google_news_rss')['status'] == 'TIMEOUT'


def test_kr_uses_exact_saved_etf_and_only_eligible_completed_others(monkeypatch, tmp_path):
    us_path = tmp_path / 'us'
    kr_path = tmp_path / 'kr'
    captures = []
    reads = []

    def read_preopen_base(root, market, day, *, allow_reference, as_of):
        assert not allow_reference
        assert as_of == KR_AT
        reads.append((root, market, day.isoformat()))
        return SimpleNamespace(is_current=market == 'us', cutoff=None, completed_at=None, messages=[dict(preopen_market=[
            dict(series='SPY', provider='kiwoom', observed_date='2026-11-27', value=100,
                 unit='USD', change_pct=1.0, source_ref='original')
        ])])

    def send(request):
        series = request.url.params['symbol']
        captures.append(series)
        latest = '2026-11-26' if series == 'IWM' else '2026-11-27'
        assert request.url.path == '/ohlcv' and request.url.params['count'] == '2'
        return httpx.Response(200, json=dict(
            resolved_symbol={'code': series}, meta={'provider': 'ohlcv_analyst', 'adjusted': True},
            periods={'daily': [dict(date='2026-11-25', close=100.0), dict(date=latest, close=101.0)]}))

    monkeypatch.setattr(preopen_base, 'read_preopen_base', read_preopen_base)
    run_roots = {'us': us_path, 'kr': kr_path}
    result = execute('kr', at=KR_AT, handler=send, run_roots=run_roots,
                     ohlcv_base_url='https://ohlcv.test')
    assert captures == ['QQQ', 'IWM', 'RSP', 'SOXX']
    assert reads == [(us_path, 'us', '2026-11-27'), (kr_path, 'kr', '2026-11-27')]
    observed = {row['series']: row for row in result['market']}
    assert set(observed) == {'SPY', 'QQQ', 'RSP', 'SOXX'}
    assert observed['SPY']['source_ref'] == 'original'
    assert observed['SOXX']['observed_date'] == '2026-11-27'
    offline = execute('kr', at=KR_AT, run_roots=run_roots)
    assert offline['market'] == [observed['SPY']] and offline['requests'] == {}


def test_kr_excludes_unfinished_etf_prices_and_disallowed_lineage():
    def send(request):
        series = request.url.params['symbol']
        prior = dict(date='2026-11-25', close=100.0)
        latest = dict(date='2026-11-27', close=101.0)
        meta = dict(provider='ohlcv_analyst', adjusted=True, upstream_provider='kiwoom')
        if series == 'QQQ':
            latest['bar_state'] = 'PARTIAL'
        elif series == 'IWM':
            prior['complete'] = False
        elif series == 'RSP':
            latest['completion_state'] = 'UNCONFIRMED'
        elif series == 'SOXX':
            meta['upstream_provider'] = 'alpha_vantage'
        return httpx.Response(200, json=dict(meta=meta, resolved_symbol={'code': series},
            periods={'daily': [prior, latest]}))

    result = execute('kr', at=KR_AT, handler=send, ohlcv_base_url='https://ohlcv.test')
    observation, = result['market']
    assert observation['series'] == 'SPY' and observation['value'] == 101.0
    assert result['requests'] == {'ohlcv_analyst': 5}
    states = {r['series']: r['status'] for r in result['coverage'] if r['provider'] == 'ohlcv_analyst'}
    assert states == {'SPY': 'OBSERVED', 'QQQ': 'UNAVAILABLE', 'IWM': 'UNAVAILABLE',
                      'RSP': 'UNAVAILABLE', 'SOXX': 'UNAVAILABLE'}


def _completed_etf_response(series):
    return httpx.Response(200, json=dict(resolved_symbol={'code': series},
        meta={'provider': 'ohlcv_analyst', 'adjusted': True}, periods={'daily': [
            dict(date='2026-11-25', close=100.0), dict(date='2026-11-27', close=101.0)]}))


def test_completed_etfs_get_longer_request_and_collection_timeout(tmp_path, monkeypatch):
    # Scale only the real asyncio timeout, preserving production limits and cancellation order.
    timeout = asyncio.timeout
    limits = []
    calls = []

    def scaled_timeout(seconds):
        limits.append(seconds)
        return timeout(seconds / 100)

    monkeypatch.setattr(asyncio, 'timeout', scaled_timeout)

    async def send(request):
        phases = request.extensions['timeout']
        if request.url.host == 'ohlcv.test':
            series = request.url.params['symbol']
            calls.append(series)
            assert dict(request.url.params) == dict(symbol=series, market='US', periods='daily', count='2',
                include_indicators='false', indicator_limit='0', adjusted='true')
            assert phases == {phase: 45 for phase in ('connect', 'read', 'write', 'pool')}
            if series == 'SPY':
                await asyncio.sleep(12 / 100)
            elif series == 'QQQ':
                await asyncio.sleep(46 / 100)
            return _completed_etf_response(series)
        calls.append('DART')
        assert phases == {phase: 8 for phase in ('connect', 'read', 'write', 'pool')}
        await asyncio.sleep(12 / 100)
        return httpx.Response(200, json={'status': '013', 'list': []})

    row = owned('005001', provider='opendart', at=KR_AT - timedelta(days=3), corp_code='00005001')
    result = execute('kr', at=KR_AT, rows=[row], handler=send, ohlcv_base_url='https://ohlcv.test',
                     opendart_api_key='fixture-key', capture_directory=tmp_path / 'source')
    assert calls == [*sources.US_ETFS, 'DART']
    assert limits == [45] * 5 + [8]
    assert result['requests'] == {'ohlcv_analyst': 5, 'opendart': 1}
    market = {row['series']: row for row in result['coverage'] if row['provider'] == 'ohlcv_analyst'}
    assert [r['series'] for r in result['market']] == ['SPY', 'IWM', 'RSP', 'SOXX']
    assert market['SPY']['status'] == 'OBSERVED' and market['QQQ']['status'] == 'TIMEOUT'
    assert coverage(result, ticker='005001', provider='opendart')['status'] == 'TIMEOUT'
    success, = market['SPY']['http_capture']['attempts']
    elapsed, = market['QQQ']['http_capture']['attempts']
    assert success['requested_at'] == success['received_at'] == KR_AT.isoformat()
    assert success['body_status'] == 'RETAINED' and success['read_outcome'] == 'PARSED'
    assert elapsed['requested_at'] == KR_AT.isoformat() and 'received_at' not in elapsed
    assert elapsed['body_status'] == 'NOT_RECEIVED' and elapsed['read_outcome'] == 'TIMEOUT'
    receipt = json.loads((tmp_path / elapsed['receipt_path']).read_bytes())
    assert digest(receipt) == elapsed['receipt_sha256'] and receipt['read_outcome'] == 'TIMEOUT'


def test_completed_etf_timeouts_use_remaining_collection_window(tmp_path):
    seen = []

    async def send(request):
        seen.append(request.url.params['symbol'])
        phases = request.extensions['timeout']
        assert set(phases) == {'connect', 'read', 'write', 'pool'}
        assert len(set(phases.values())) == 1 and 0 < phases['read'] <= 0.17
        await asyncio.sleep(1)
        return _completed_etf_response(seen[-1])

    result = execute('kr', at=KR_AT, handler=send, window=timedelta(seconds=0.17),
                     capture_directory=tmp_path / 'source', ohlcv_base_url='https://ohlcv.test')
    etfs = [row for row in result['coverage'] if row['provider'] == 'ohlcv_analyst']
    assert seen == ['SPY'] and result['requests'] == {'ohlcv_analyst': 1}
    assert [row['status'] for row in etfs] == ['TIMEOUT'] * 5
    assert len(etfs[0]['http_receipts']) == 1
    assert all(row['http_capture']['status'] == 'NO_REQUEST' for row in etfs[1:])


def test_completed_etfs_stop_after_provider_429_without_retry(tmp_path):
    seen = []

    def send(request):
        series = request.url.params['symbol']
        seen.append(series)
        return _completed_etf_response(series) if series == 'SPY' else httpx.Response(429)

    result = execute('kr', at=KR_AT, handler=send, capture_directory=tmp_path / 'source',
                     ohlcv_base_url='https://ohlcv.test')
    etfs = [row for row in result['coverage'] if row['provider'] == 'ohlcv_analyst']
    assert seen == ['SPY', 'QQQ'] and result['requests'] == {'ohlcv_analyst': 2}
    assert [row['status'] for row in etfs] == ['OBSERVED', 'UNAVAILABLE', *(['NOT_QUERIED'] * 3)]
    assert etfs[1]['reason'] == 'HTTP_429'
    attempt, = etfs[1]['http_capture']['attempts']
    assert attempt['http_status'] == 429 and attempt['read_outcome'] == 'HTTP_429'
    assert all(row['reason'] == 'RATE_LIMITED' and row['http_capture']['status'] == 'NO_REQUEST'
               for row in etfs[2:])


def test_market_producer_keeps_only_registry_bound_values():
    from app.services.market_display_plan import DisplayBinding, DisplayItem

    item = DisplayItem(block_id='style', display_order=0, label='동일가중', text='text ignored',
        status='AVAILABLE', format_id='display', bindings=(DisplayBinding(fact_id='fund',
        field_path='fields.return_pct', value=1.0, unit='pct', registry_row_sha256='registry',
        fact_sha256='fact'),))
    accepted = SimpleNamespace(market='us', items=[item])
    retained = sources.saved_market_rows(accepted, dict(fact_catalog=[dict(fact_id='fund',
        as_of_date='2026-11-27', fields=dict(series_code='RSP', value=993, provider='kiwoom'))]))
    assert retained[0]['value'] is None and retained[0]['change_pct'] == 1.0


def test_opening_evidence_reuses_bodies_and_times_across_direct_and_macro_reads(tmp_path):
    hits, bodies = {}, {}
    fx = dict(KeyStatisticList=dict(row=[dict(KEYSTAT_NAME='원/달러 환율(종가)', DATA_VALUE='1468.00',
                                             CYCLE='20261127', UNIT_NAME='원')]))
    keys = dict(fred_api_key='private-fred-credential', ecos_api_key='private-ecos-credential',
                ohlcv_api_key='private-chart-credential')

    def send(request):
        if request.url.host == 'ecos.bok.or.kr':
            name, status, body = 'USDKRW', 200, json.dumps(fx, ensure_ascii=False).encode()
            assert keys['ecos_api_key'] in request.url.path
        elif request.url.host == 'api.stlouisfed.org':
            assert request.url.params['api_key'] == keys['fred_api_key']
            name, status, body = request.url.params['series_id'], 200, b'{"observations":[{"date":"2026-11-27","value":"4.35"}]}'
            if name == 'DGS5':
                status, body = 502, b'{"upstream":"bad gateway"}'
        else:
            name, status, body = request.url.params['symbol'], 502, b'bad gateway'
            assert request.headers['X-API-Key'] == keys['ohlcv_api_key']
            if name == 'QQQ':
                body = b'{"credential":"an-unadvertised-secret"}'
            if name == 'IWM':
                hits[name] = hits.get(name, 0) + 1
                raise httpx.ConnectError('test-only', request=request)
        hits[name] = hits.get(name, 0) + 1
        bodies[name] = body
        return httpx.Response(status, content=body)

    result = execute('kr', at=KR_AT, handler=send, capture_directory=tmp_path / 'source',
                     ohlcv_base_url='https://ohlcv.test', **keys)
    assert hits == {s: 1 for s in (*sources.US_ETFS, *sources.US_MACRO, 'USDKRW')}
    receipts = {}
    for ref in result['source_receipts']:
        path = tmp_path / ref['receipt_path']
        rec = json.loads(path.read_bytes())
        assert digest(rec) == ref['receipt_sha256']
        assert rec['requested_at'] == KR_AT.isoformat()
        receipts[rec['series']] = rec
        if rec['body_status'] == 'RETAINED':
            raw = (tmp_path / rec['body_path']).read_bytes()
            assert raw == bodies[rec['series']] and sha256_bytes(raw) == rec['raw_sha256']
            assert rec['received_at'] == KR_AT.isoformat()
    assert receipts.keys() == hits.keys()
    assert receipts['DGS5']['http_status'] == receipts['SPY']['http_status'] == 502
    assert receipts['IWM']['body_status'] == 'NOT_RECEIVED' and 'http_status' not in receipts['IWM']
    assert receipts['QQQ']['body_status'] == 'WITHHELD_SENSITIVE_CONTENT' and 'body_path' not in receipts['QQQ']
    assert all(value not in str(receipts) for value in (*keys.values(), 'an-unadvertised-secret'))
    assert {item['topic'] for item in result['coverage'] if 'http_receipts' in item} == {'market'}
    by_series = {row['series']: row for row in result['coverage'] if 'series' in row}
    waiting, = by_series['IWM']['http_capture']['attempts']
    assert waiting['body_status'] == 'NOT_RECEIVED' and waiting['receipt_status'] == 'RETAINED'
    assert 'http_status' not in waiting and 'body_path' not in waiting
    held, = by_series['QQQ']['http_capture']['attempts']
    assert held['body_status'] == 'WITHHELD_SENSITIVE_CONTENT' and 'body_path' not in held
    assert held['http_status'] == 502 and held['read_outcome'] == 'HTTP_502'


@pytest.mark.parametrize('fail_body,fail_receipt', [(False, False), (True, False), (False, True), (True, True)])
def test_opening_capture_failure_does_not_change_parsing_or_request_count(tmp_path, monkeypatch,
                                                                    fail_body, fail_receipt):
    from app.services import preopen_source_capture as capture

    write = capture.durable_bytes

    def write_with_failure(path, body, **kwargs):
        if (fail_body and path.name.startswith('body-') or fail_receipt and path.name.startswith('receipt-')):
            raise PermissionError('private path fixture')
        return write(path, body, **kwargs)

    monkeypatch.setattr(capture, 'durable_bytes', write_with_failure)
    prior = US_AT - timedelta(days=1)
    rows = [owned(ticker, provider='google_news_rss', at=prior) for ticker in ('ACME', 'BETA')]
    rss = ('<rss><channel><item><title>ACME Industries signed a large supply contract</title>'
           '<link>https://example.test/contract</link>'
           f'<pubDate>{format_datetime(US_AT - timedelta(hours=1))}</pubDate>'
           '</item></channel></rss>')
    bodies = (rss.encode(), b'<rss><malformed>')
    calls = []

    def send(request):
        calls.append(request.url.host)
        return httpx.Response(200, content=bodies[len(calls)-1], headers={'set-cookie': 'hidden-cookie'})

    result = execute('us', at=US_AT, rows=rows, handler=send, capture_directory=tmp_path / 'source')
    parsed, invalid = (coverage(result, ticker=ticker, provider='google_news_rss') for ticker in ('ACME', 'BETA'))
    assert (parsed['status'], invalid['status']) == ('HEADLINE_REVIEW', 'UNAVAILABLE')
    event, = result['events']['ACME']
    assert event['incremental'] == 'CONFIRMED' and event['url'] == 'https://example.test/contract'
    assert invalid['reason'] == 'SOURCE_OR_PAYLOAD_UNAVAILABLE'
    assert len(calls) == 2 and result['requests'] == {'google_news_rss': 2}
    for row, outcome, body in zip((parsed, invalid), ('PARSED', 'SOURCE_OR_PAYLOAD_UNAVAILABLE'), bodies, strict=True):
        assert row['http_capture']['status'] == 'ATTEMPTED'
        attempt, = row['http_capture']['attempts']
        assert attempt['read_outcome'] == outcome and attempt['http_status'] == 200
        assert attempt['raw_sha256'] == sha256_bytes(body) and attempt['raw_bytes'] == len(body)
        assert attempt['requested_at'] == attempt['received_at'] == US_AT.isoformat()
        assert len(attempt['request_sha256']) == 64
        assert attempt['body_status'] == ('BODY_WRITE_FAILED' if fail_body else 'RETAINED')
        assert attempt['receipt_status'] == ('RECEIPT_WRITE_FAILED' if fail_receipt else 'RETAINED')
        assert ('body_path' in attempt) is not fail_body
        assert ('receipt_path' in attempt) is not fail_receipt
        assert ('http_receipts' in row) is not fail_receipt
        if not fail_body:
            assert (tmp_path / attempt['body_path']).read_bytes() == body
        if not fail_receipt:
            assert (tmp_path / attempt['receipt_path']).is_file()
    assert len(result['source_receipts']) == (0 if fail_receipt else 2)
    assert 'private path fixture' not in str(result) and 'hidden-cookie' not in str(result)


def test_saved_c1_rates_keep_opening_reuse_and_historical_krx_night_only_renders_archive(monkeypatch, tmp_path):
    from app.services.market_display_plan import DisplayBinding, DisplayItem
    from app.services.night_futures import NIGHT_COMPARISON_SEMANTIC
    from app.services.night_futures_session_mapping_service import US_MORNING_NIGHT_REFERENCE_DATE_CONTRACT

    def retained(market, fields, day, kind=None):
        item = DisplayItem(block_id='rate', display_order=0, label='관측', text='원문', status='AVAILABLE',
            format_id='display', bindings=(DisplayBinding(fact_id='source', field_path='fields.value',
                value=3.05, unit='percent', registry_row_sha256='registry', fact_sha256='fact'),))
        return sources.saved_market_rows(SimpleNamespace(market=market, items=[item]), dict(fact_catalog=[dict(
            fact_id='source', as_of_date=day, fields=fields, fact_type=kind)]))

    kr_rate = retained('kr', dict(series_code='KR_GOVT_3Y', provider='ecos'), '2026-11-27')[0]
    corporate_rate = retained('kr', dict(series_code='KR_CORP_3Y_AA_MINUS', provider='ecos',
        publication_context={'response_sha256': 'a' * 64}), '2026-11-27')[0]
    night_basis = dict(series_code='KRX_KOSPI200_NIGHT_FUT', exchange='XKRX', session_type='NIGHT',
        reference_session='DAY', contract_code='KOSPI200-202612', contract_maturity='2026-12',
        reference_date_contract=US_MORNING_NIGHT_REFERENCE_DATE_CONTRACT, comparison_semantic=NIGHT_COMPARISON_SEMANTIC,
        finality_valid=True, reference_date_match=True, night_trade_date='2026-11-28',
        provider_raw_bas_dd='2026-11-28', regular_reference_date='2026-11-27', observation_time_kst='2026-11-28T06:05:00+09:00')
    assert not retained('us', dict(night_basis, provider_raw_bas_dd='2026-11-27'), '2026-11-27', 'night_futures')
    assert not retained('us', dict(night_basis, observation_time_kst='2026-11-28T05:59:00+09:00'), '2026-11-27', 'night_futures')
    good = retained('us', night_basis, '2026-11-27', 'night_futures')[0]
    monkeypatch.setattr(preopen_base, 'read_preopen_base', lambda root, market, day, **_: SimpleNamespace(
        is_current=True, cutoff=None, completed_at=None,
        messages=[dict(preopen_market=[kr_rate, corporate_rate] if market == 'kr' else [good])]))
    result = execute('kr', at=KR_AT, run_roots={market: tmp_path / market for market in ('us', 'kr')})
    assert [r['series'] for r in result['market']] == ['KR_GOVT_3Y', 'KR_CORP_3Y_AA_MINUS']
    assert result['market'][1]['source_sha256'] == 'a' * 64
    assert result['market'][1]['observation_origin'] == 'SAVED_REGULAR'
    from app.services.preopen_briefing import _completed_night_market_line

    assert good['night_end_date'] == '2026-11-28'
    assert '11/27 18:00~11/28 06:00 KST 완료' in _completed_night_market_line(good)
    assert not result.get('quotes') and not result['requests']
