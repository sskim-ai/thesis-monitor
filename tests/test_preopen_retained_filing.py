import asyncio
from datetime import date, datetime
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.jobs.preopen_briefing import run_preopen
from app.services.preopen_applicability import confirmed_material_event
from app.services.preopen_retained_filing import RetainedSecFiling, attach_retained_sec_filing
from app.services.preopen_source_capture import OpeningSourceCapture
from app.services.unified_snapshot_contract import digest


TICKER, SECURITY, CIK = 'SYN', 'security:synthetic', '0001234567'
ACCESSION = '0001234567-26-000053'
SELECTION_AT = datetime.fromisoformat('2026-12-01T08:32:00-05:00')
NOW = datetime.fromisoformat('2026-12-01T08:36:00-05:00')
BASE = datetime.fromisoformat('2026-11-30T17:00:00-05:00')
METADATA_URL = f'https://data.sec.gov/submissions/CIK{CIK}.json'
PRIMARY_URL = f'https://www.sec.gov/Archives/edgar/data/{int(CIK)}/{ACCESSION.replace("-", "")}/opening-8k.htm'
HTML = b"""<html>
  <ix:nonNumeric name="dei:EntityCentralIndexKey" contextRef="issuer">0001234567</ix:nonNumeric>
  <ix:nonNumeric name="dei:DocumentType" contextRef="issuer">8-K</ix:nonNumeric>
  <p>Revenue increased by 18% due to higher shipments, partially offset by lower selling prices.</p>
  <p>The company separately confirms that regulatory approval remains an open condition for contract completion.</p>
</html>"""


def _rows():
    watermark = dict(status='CHECKED', requested_at=BASE.isoformat(), received_at=BASE.isoformat(), ids=[])
    security = dict(ticker=TICKER, canonical_security_id=SECURITY, cik=CIK)
    return [dict(ticker=TICKER, preopen=dict(security=security, event_watermarks={'sec_edgar': watermark}))]


def _capture(dirpath, *, primary_url=PRIMARY_URL, body=HTML, item='1.01', doc_at=SELECTION_AT,
             duplicate=False, document_security=SECURITY):
    recent = dict(form=['8-K'], accessionNumber=[ACCESSION], primaryDocument=['opening-8k.htm'],
        filingDate=['2026-12-01'], reportDate=['2026-11-30'], items=[item],
        acceptanceDateTime=['2026-12-01T13:00:00Z'])
    if duplicate:
        recent = {key: values * 2 for key, values in recent.items()}
    submissions = json.dumps(dict(cik=CIK, filings=dict(recent=recent, files=[]))).encode()

    async def simulate():
        refs = []
        for topic, url, content, clock, security in (
            ('filings', METADATA_URL, submissions, SELECTION_AT, SECURITY),
            ('filing_document', primary_url, body, doc_at, document_security),
        ):
            capture = OpeningSourceCapture(dirpath, clock=lambda: clock, settings=SimpleNamespace())
            capture.start(dict(topic=topic, provider='sec_edgar', ticker=TICKER,
                               security_id=security, **({'accession': ACCESSION} if topic == 'filing_document' else {})))
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, content=content)), event_hooks=capture.hooks) as client:
                assert (await client.get(url)).content == content
            (ref,), _ = capture.finish('PARSED')
            refs.append(ref['receipt_sha256'])
        return RetainedSecFiling(dirpath, *refs)

    return asyncio.run(simulate())


def test_offline_job_attaches_primary_context_and_keeps_decision_authority(tmp_path, monkeypatch):
    from app.jobs import preopen_briefing as job

    reference = _capture(tmp_path / 'source')
    messages = [
        dict(message_id='MARKET_US', text='보존 시장'),
        dict(message_id='SUMMARY_US', text='보존 요약', summary_binding={}),
        dict(message_id=TICKER, text='보존 확정 판단'),
    ]
    base = SimpleNamespace(is_current=True, status='COMPLETE', query_rows=_rows, session=date(2026, 11, 30),
        cutoff=BASE, completed_at=BASE, generation_id='fixture-regular', source_generation_id='fixture-source',
        code_commit='fixture', messages=messages, subjects=(TICKER,), messages_sha256=digest(messages),
        omitted={}, rows=(dict(ticker=TICKER, status='COMPLETE', economic='ATTRACTIVE', holder='HOLD'),))
    monkeypatch.setattr(job, 'read_preopen_base', lambda *_, **_kwargs: base)

    args = dict(run_roots={'us': tmp_path / 'us', 'kr': tmp_path / 'kr'}, preview_root=tmp_path / 'preview',
                clock=lambda: NOW, retained_sec_filing=reference)
    result = asyncio.run(run_preopen('us', **args))
    preview = json.loads(Path(result['preview_path']).read_bytes())
    metadata = preview['metadata']
    assert preview['mode'] == 'NO_SEND' and result['normal_messages_sent'] is False
    assert metadata['model_calls'] == 0 and metadata['source_requests'] == {}
    document, = metadata['event_references'][TICKER]
    assert document['document_checked'] and document['evidence_scope'] == 'FILING_PRIMARY_CONTEXT'
    assert not confirmed_material_event(document, NOW)
    review = document['document_review']
    excerpt, = review['observations']
    assert excerpt['classification'] == 'MANAGEMENT_EXPLANATION' and not excerpt['literal']
    assert 'partially offset by lower selling prices.' in excerpt['excerpt'] and '18%' not in excerpt['excerpt']
    assert review['document_receipt_sha256'] == reference.primary_receipt_sha256
    assert review['submissions_receipt_sha256'] == reference.submissions_receipt_sha256
    assert '영향 미평가' in preview['messages'][1]['text']
    detail = preview['messages'][2]
    assert '회사 설명 · 요지 · Revenue increased due to higher shipments' in detail['text']
    assert '중요 공식 변경 확인' not in detail['text']
    assert detail['base_content_sha256'] == digest(messages[2]['text'])
    assert detail['presentation_version'] == 'PREOPEN_COMPACT_V1'
    assert not detail['text'].endswith(messages[2]['text'])
    assert asyncio.run(run_preopen('us', **args))['duplicate']


@pytest.mark.parametrize('changes,reason', [
    ({'primary_url': PRIMARY_URL.replace('opening-8k', 'other-8k')}, 'OPENING_FILING_NOT_SELECTED'),
    ({'duplicate': True}, 'OPENING_FILING_NOT_SELECTED'),
    ({'item': '9.01'}, 'OPENING_FILING_NOT_SELECTED'),
    ({'doc_at': datetime.fromisoformat('2026-12-01T08:56:00-05:00')}, 'OPENING_FILING_CAPTURE_TIME_MISMATCH'),
    ({'body': HTML.replace(b'0001234567', b'0001234568')}, 'OPENING_FILING_PRIMARY_COVER_MISMATCH'),
    ({'document_security': 'security:other'}, 'OPENING_FILING_SECURITY_MISMATCH'),
])
def test_unbound_primary_has_no_context(changes, reason, tmp_path):
    reference = _capture(tmp_path / 'source', **changes)
    sources = dict(events={}, coverage=[])
    attach_retained_sec_filing(sources, _rows(), reference, base_cutoff=BASE, cutoff=NOW)
    assert sources['events'] == {}
    coverage, = sources['coverage']
    assert coverage['status'] == 'UNAVAILABLE' and coverage['reason'] == reason


def test_primary_bytes_cannot_change_after_the_capture_pin(tmp_path):
    directory = tmp_path / 'source'
    reference = _capture(directory)
    receipt = json.loads((directory / f'receipt-{reference.primary_receipt_sha256}.json').read_bytes())
    (directory / Path(receipt['body_path']).name).write_bytes(HTML.replace(b'18%', b'19%'))
    sources = dict(events={}, coverage=[])
    attach_retained_sec_filing(sources, _rows(), reference, base_cutoff=BASE, cutoff=NOW)
    assert not sources['events']
    assert sources['coverage'][0]['reason'] == 'OPENING_FILING_BODY_HASH_MISMATCH'
