from app.services.fresh_valuation_capability import (
    _dart_column_contexts, _dart_filing_context, _dart_official_eps, _dart_official_bps, _dart_parent_filing)
from app.services.unified_snapshot_contract import digest
import json
from decimal import Decimal


SECURITY = {'security_type':'common_stock', 'exchange':'KRX'}
FILING = dict(corp_code='00123456', receipt_no='20261116000001', role='current', ticker='EXAMPLE',
              receipt_date='2026-11-16', report_code='11014', report_name='분기보고서 (2026.09)', business_year=2026)
RAW = dict(corp_code=FILING['corp_code'], rcept_no=FILING['receipt_no'], reprt_code='11014',
           bsns_year='2026', sj_div='IS', account_detail='-', currency='KRW',
           account_id='ifrs-full_BasicEarningsLossPerShare', thstrm_amount=0, thstrm_add_amount='23')


def test_dart_parent_requires_actual_request_and_exact_receipt(tmp_path):
    descriptor = dict(basis='CFS', receipt_no=FILING['receipt_no'], role='current')
    req = dict(filing=descriptor, params=dict(corp_code=FILING['corp_code'], fs_div='CFS', bsns_year='2026', reprt_code='11014'))
    receipt = dict(filing=descriptor, artifact='one.body', logical_id='EXAMPLE:request-002', request_sha256=digest(req))
    (tmp_path/'request-002.plan.json').write_text(json.dumps(req))
    args = dict(plan=dict(ticker='EXAMPLE', issuer=FILING['corp_code'], cutoff='2026-11-30'), directory=tmp_path,
        acquisition=dict(selected_filings=[FILING], documents=[dict(filing=descriptor,artifact='one.body')]))
    assert _dart_parent_filing(args,receipt) == FILING
    assert _dart_parent_filing(args,dict(receipt, filing=dict(descriptor, basis='OFS'))) is None
    assert _dart_parent_filing(args,dict(receipt, filing=dict(descriptor, receipt_no='20261116000002'))) is None
    assert _dart_parent_filing(dict(args,plan=dict(args['plan'],cutoff='2026-11-15')),receipt) is None


def test_dart_interim_zero_ordinary_share_match_is_separate_from_annual_denominator():
    note = dict(start='2026-01-01',end='2026-09-30',receipt_no=FILING['receipt_no'],xml_sha256='a'*64,
                values={(RAW['account_id'],'TQQ'):{Decimal(0)}, (RAW['account_id'],'TQA'):{Decimal(99)}})
    ctx = _dart_filing_context(RAW,'basic_eps',FILING,'CFS',note)
    q,y = ctx['observations']
    assert (q['value'],q['subject_class'],q['period_type'],q['period_start']) == (0,'ORDINARY','QUARTER','2026-07-01')
    assert (y['value'],y.get('subject_class'),y['period_type']) == (23,None,'INTERIM_CUMULATIVE')
    rows = [dict(metric='basic_eps',source_occurrence=RAW,filing_context=c) for c in _dart_column_contexts(ctx)]
    method = _dart_official_eps(rows,SECURITY)
    assert not method['qualified']
    assert len({o['occurrence_id'] for o in method['observations']}) == 2
    assert _dart_filing_context(dict(RAW,fs_div='OFS'),'basic_eps',FILING,'CFS',note) == {}


def test_dart_selected_annual_eps_and_instant_bps_require_separate_evidence():
    filing = dict(FILING,report_code='11011',report_name='사업보고서 (2026.12)',receipt_date='2027-03-01')
    raw = dict(RAW,reprt_code='11011',thstrm_amount='2',thstrm_add_amount='')
    note = dict(start='2026-01-01',end='2026-12-31',receipt_no=filing['receipt_no'],xml_sha256='a'*64,
        values={(raw['account_id'],'FY'):{Decimal(2)}}, won_per_share={(raw['account_id'],'FY')},
        book={'ifrs-full_EquityAttributableToOwnersOfParent':{120},'ifrs-full_NumberOfSharesOutstanding':{30}})
    ctx = _dart_filing_context(raw,'basic_eps',filing,'CFS',note)
    row = dict(metric='basic_eps',source_occurrence=raw,filing_context=ctx)
    assert _dart_official_eps([row],SECURITY)['value'] == 2
    raw = dict(raw,sj_div='BS',account_id='ifrs-full_EquityAttributableToOwnersOfParent',thstrm_amount='120')
    eq = dict(metric='owners_parent_equity',source_occurrence=raw,
              filing_context=_dart_filing_context(raw,'owners_parent_equity',filing,'CFS',note))
    assert _dart_official_bps([eq],SECURITY,note)['value'] == 4
    del note['book']['ifrs-full_EquityAttributableToOwnersOfParent']
    assert not _dart_official_bps([eq],SECURITY,note)['qualified']
