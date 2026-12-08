from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime

import pytest

from app.services import preopen_base as reader
from app.services.monitoring_summary import summary_message
from app.services.preopen_briefing import effective_view, preopen_window, render_briefing
from app.services.preopen_roster import roster_projection
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from tests.test_preopen_briefing import _terminal


DAY = date(2026, 11, 23)
OPEN = datetime.fromisoformat('2026-11-24T08:50:00-05:00')


def _stock(ticker, source_gen, *, acquired):
    security = dict(ticker=ticker, country='US', exchange='NASDAQ', cik='12345',
                    canonical_company_id='company-'+ticker, canonical_security_id='sec-'+ticker,
                    company_name='Company '+ticker)
    when = '2026-11-23T17:10:00-05:00'
    receipt = dict(request_started_at=when, source_query_cutoff=when,
                   canonical_security_id=security['canonical_security_id'])
    if acquired:
        receipt.update(received_at=when, source_receipt_sha256=digest(ticker))
    return dict(ticker=ticker, market='us', fresh_run_id=source_gen,
        valuation_view=dict(security_id=security['canonical_security_id']), preopen_source={'security':security},
        event_view=dict(binding=dict(provider='google_news_rss'), receipt=receipt))


def _partial(tmp_path, monkeypatch, *, cache):
    directory, original = _terminal(tmp_path, monkeypatch, completed=str(DAY), partial=True)
    term = reader.load_json(directory/'terminal.json')
    binding = term['child_binding']
    done = original[-1]['message_id']
    # The missing ticker belongs before an emitted peer.
    subjects = ['ZZZ', done]
    binding['message_ids'] = ['MARKET_US', 'SUMMARY_US', *subjects]
    stocks = {t:_stock(t, binding['source_generation'], acquired=True) for t in [*subjects, 'AUX']}
    src = dict(stocks=stocks, source_generation_id=binding['source_generation'])
    binding['consumed_source_sha256'] = digest(src)
    snap = dict(child_binding=binding, collection=dict(market='us', monitoring_input=src,
        production_envelope=dict(generation_id=binding['run_id'], subjects=subjects)))
    pin = digest(snap)
    original[1] = dict(summary_message(market='us', generation=binding['run_id'], subjects=subjects,
        messages=[original[-1]], omitted=term['unissued'], completed=str(DAY), cutoff=binding['cutoff']), NO_SEND=True)
    for m in original:
        m['snapshot_sha256'] = pin
    term.update(messages=original, messages_sha256=digest(original))
    if cache:
        term['preopen_roster'] = roster_projection(snap, pin)
    else:
        durable_json(directory/'results'/'unified-snapshot-runs'/binding['run_id']/'snapshots'/(pin+'.json'), snap)
    durable_json(directory/'terminal.json',term)
    return reader.read_preopen_base(tmp_path,'us',DAY), directory


@pytest.mark.parametrize('cache', [True, False])
def test_missing_lookup_uses_only_bound_roster_and_acquired_watermark(tmp_path, monkeypatch, cache):
    base, directory = _partial(tmp_path,monkeypatch,cache=cache)
    rows = base.query_rows()
    assert [r['ticker'] for r in rows] == list(base.subjects)
    owned = rows[0]['preopen']
    assert owned['security']['canonical_security_id'] == 'sec-ZZZ'
    assert owned['event_watermarks']['google_news_rss']['source_receipt_sha256'] == digest('ZZZ')
    assert base.rows[0]['status'] == 'B2_UNISSUED_TIMEOUT'
    assert replace(base, status='FAILED').query_rows() == ()
    if cache:
        term=reader.load_json(directory/'terminal.json')
        term['preopen_roster']['rows'][0]['preopen']['security']['cik']='modified'
        durable_json(directory/'terminal.json',term)
    else:
        path=next(directory.rglob('snapshots/*.json'))
        snap=reader.load_json(path);snap['collection']['monitoring_input']['stocks']['ZZZ']['ticker']='modified'
        durable_json(path,snap)
    fallback=reader.read_preopen_base(tmp_path,'us',DAY)
    assert fallback.query_rows()[0] == {'ticker':'ZZZ'}
    assert fallback.is_current and fallback.messages_sha256 == base.messages_sha256


def test_absent_lookup_rows_and_unfulfilled_plans_are_not_check_receipts(tmp_path, monkeypatch):
    base,_ = _partial(tmp_path,monkeypatch,cache=False)
    snap = deepcopy(base.source_snapshot())
    snap['collection']['monitoring_input']['stocks']['ZZZ'] = _stock('ZZZ', base.source_generation_id, acquired=False)
    record = roster_projection(snap, digest(snap))
    assert record['rows'][0]['preopen']['event_watermarks'] == {}
    snap['collection']['monitoring_input']['stocks']['ZZZ']['event_view'] = 'unavailable'
    malformed = roster_projection(snap, digest(snap))
    assert malformed['rows'][0] == {'ticker':'ZZZ'}
    assert malformed['rows'][1]['preopen']['security']['ticker'] == base.subjects[1]
    legacy=replace(base,rows=(), terminal={'child_binding':{}})
    assert legacy.query_rows()==tuple({'ticker':t} for t in base.subjects)


def test_supplement_effective_view_preserves_order_originals_and_today_event(tmp_path, monkeypatch):
    base,directory = _partial(tmp_path,monkeypatch,cache=True)
    raw = (directory/'terminal.json').read_bytes()
    orig = base.messages[-1]
    detail = deepcopy(orig)
    detail.update(message_id='ZZZ',text='보충 결과',content_sha256=digest('보충 결과'),status='PASS')
    detail['summary_row'].update(ticker='ZZZ')
    view = effective_view('us',base,{'ZZZ':dict(status='RENDERED_COMPLETED',message=detail,completed_at=OPEN.isoformat())})
    assert [m['message_id'] for m in view.messages] == ['MARKET_US','SUMMARY_US',*base.subjects]
    assert view.messages[-1] is orig and view.rows[0]['status']=='COMPLETE' and base.rows[0]['status']=='B2_UNISSUED_TIMEOUT'
    assert view.metadata['effective_completed']==2 and view.metadata['base_completed']==1
    event=dict(incremental='CONFIRMED',official=True,material=True,title='새 공식 공시',
               published_at=OPEN.isoformat(),provider='sec_edgar',
               evidence_scope='FILING_DOCUMENT',document_checked=True)
    msgs=render_briefing('us',preopen_window('us',OPEN),base,dict(market=[],events={'ZZZ':[event]},coverage=[]),OPEN,effective=view)
    assert base.messages[1]['text'] not in msgs[1]['text']
    assert '장전 보충 완료 1종목 · 현재 완료 2/2종목' in msgs[1]['text']
    assert '원래 분석 기준' in msgs[2]['text'] and '새 공식 근거' in msgs[2]['text']
    assert msgs[1]['base_content_sha256']==digest(base.messages[1]['text'])
    assert msgs[1]['effective_content_sha256']==view.metadata['effective_summary_sha256']
    assert msgs[-1]['base_content_sha256']==digest(orig['text']) and orig['text'] in msgs[-1]['text']
    assert (directory/'terminal.json').read_bytes() == raw
    detail['snapshot_sha256'] = digest('different source')
    drift = effective_view('us',base,{'ZZZ':dict(status='RENDERED_COMPLETED',message=detail,completed_at=OPEN.isoformat())})
    assert drift.messages is base.messages and drift.supplements['ZZZ']['status'] == 'RENDER_REJECTED'


@pytest.mark.parametrize('status',['TIMEOUT','RENDERED_COMPLETED'])
def test_failed_or_corrupt_supplement_keeps_original_summary_and_details(tmp_path,monkeypatch,status):
    base,_ = _partial(tmp_path,monkeypatch,cache=True)
    attempt = dict(status=status,message=dict(message_id='ZZZ'),completed_at=OPEN.isoformat())
    view=effective_view('us',base,{'ZZZ':attempt})
    assert view.messages is base.messages and view.metadata['rendered_completed']==0
    assert view.supplements['ZZZ']['status']==('RENDER_REJECTED' if status=='RENDERED_COMPLETED' else status)
    assert view.metadata['effective_unissued']==['ZZZ']
    summary = render_briefing('us',preopen_window('us',OPEN),base,dict(market=[],events={},coverage=[]),OPEN,effective=view)[1]
    assert base.messages[1]['text'] not in summary['text']
    assert summary['base_content_sha256'] == digest(base.messages[1]['text'])
    assert '본 분석 시간 초과 · 상세 미완료' in summary['text'] and '장전 보충' in summary['text']
