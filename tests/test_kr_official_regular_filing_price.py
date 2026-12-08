from copy import deepcopy
import json

from app.services.filing_per_share import (_kis_daily_basis, _kr_regular_basis, KIS_FILING_CLOSE_BASIS)
from app.services.historical_valuation_service import kr_daily_observation, _own_weekly_history
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


def sample():
    session='2026-11-24'
    ohlc = dict(open=91, high=110, low=85, close=100)
    current = dict(open=99, high=110, low=96, close=100)
    previous = dict(open=91,high=103,low=85,close=96)
    weeks = {date:ohlc for date in ('2026-11-02','2026-11-09','2026-11-16','2026-11-23')}
    kr = dict(currency='KRW',current_price=103,price_basis='adjusted_close',as_of_date=session)
    wire = [dict(zip(('stck_oprc','stck_hgpr','stck_lwpr','stck_clpr'),values),
                 stck_bsop_date=day) for day,values in [('20261123',previous.values()),
                                                      ('20261124',current.values())]]
    raw = json.dumps({'output':wire}).encode()
    receipt = dict(contract='CurrentFY1PriceReceipt',state='QUALIFIED',security_code='111111',
        canonical_security_id='security',session_date=session,market='KRX',currency='KRW',
        fid_org_adj_prc='0',price_basis='KIS_UNADJUSTED_COMPLETED_SESSION_CLOSE',current_session_complete=True,
        raw_response_sha256=sha256_bytes(raw),source_receipt_sha256='f'*64,close='100')
    receipt['receipt_sha256'] = digest(receipt)
    selected = _kis_daily_basis(dict(raw=raw,receipt=receipt),('111111','security','generation',session))
    series = dict(market='kr',target_session=session,kis_daily=selected,
        adjusted_weekly=('a'*64,{**weeks,'2026-11-23':dict(ohlc,close=103)}),
        unadjusted_weekly_valuation=('b'*64,weeks),
        adjusted_daily=('c'*64,{'2026-11-23':dict(previous,close=97),session:dict(current,close=103)}),
        role_receipts={r:'0'*64 for r in ('adjusted_weekly','adjusted_daily','unadjusted_weekly_valuation')})
    return kr, series, raw


def test_close_comes_from_same_completed_regular_ohlc_and_price_is_only_for_the_multiple():
    kr,series,_=sample()
    row=dict(period_end='2026-11-20',currency='KRW')
    assert _kr_regular_basis(row,kr,series) is None
    proof=row['price_basis_evidence']
    assert proof['method']==KIS_FILING_CLOSE_BASIS and proof['numerator']==100
    assert kr['current_price']==103

    view=dict(ticker='111111',security_id='security',currency='KRW',price_session=kr['as_of_date'],
        price=kr['current_price'],price_context_sha256='b'*64,metrics=[],
        official_per_share=dict(PBR=dict(row,qualified=True,quote_basis_comparable=True,simple_multiple=2,
            evidence_refs=['e'],publication_date='2026-11-21',method='BOOK',value=50)))
    item = kr_daily_observation(view)
    assert item['official']['PBR']['price']==100 and item['price']==103
    audit = _own_weekly_history([item],view=view,metric='PBR',proof={'method':'BOOK'})
    assert audit['observation_sha256'] != digest([])


def test_conflicting_raw_week_incomplete_days_and_unbound_raw_payload_are_denied():
    kr,series,raw=sample()
    row=dict(period_end='2026-11-20',currency='KRW')
    alternative=deepcopy(series)
    alternative['unadjusted_weekly_valuation'][1]['2026-11-23']['close']=101
    assert _kr_regular_basis(row,kr,alternative)=='KIS_REGULAR_DAILY_AND_KIWOOM_RAW_WEEK_OHLC_CONFLICT'
    series['kis_daily'][1].pop('2026-11-23')
    assert _kr_regular_basis(row,kr,series)=='KIS_KIWOOM_COMPLETED_REGULAR_SESSIONS_NOT_ALIGNED'
    assert not _kis_daily_basis(dict(raw=raw+b' ',receipt=series['kis_daily'][0]),
                                ('111111','security','generation',kr['as_of_date']))
