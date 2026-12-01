import json

import pytest

from app.services.retained_dart_pit import (catalog_filings, check_independent_codex_capture, discovery_windows,
    retained_split_proof, verified_codex_discovery_page, verified_discovery_page, verified_statement)
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest
from scripts.build_kr_pit_archive import _weekly_observations


SECURITY = dict(ticker='123456',corp_code='12345678')


def _receipt(raw, request):
    return dict(raw_sha256=sha256_bytes(raw),request_sha256=digest(request),HTTP_status=200,
                finished_at='2026-01-01T21:05:00+09:00')


def _page(number, accession, name):
    request = dict(method='GET',url='https://opendart.fss.or.kr/api/list.json',params=dict(
        corp_code=SECURITY['corp_code'],pblntf_ty='A',last_reprt_at='N',bgn_de='20250101',end_de='20251231',
        page_no=number,page_count=1))
    row=dict(corp_code=SECURITY['corp_code'],stock_code=SECURITY['ticker'],rcept_no=accession,
             rcept_dt=accession[:8],report_nm=name)
    raw = json.dumps(dict(status='000',page_no=number,total_page=2,total_count=2,list=[row])).encode()
    return verified_discovery_page(raw,request,_receipt(raw,request),security=SECURITY)


def test_discovery_completeness_and_exact_correction_accession():
    original = _page(1,'20251114000001','분기보고서 (2025.09)')
    correction = _page(2,'20251120000002','[기재정정]분기보고서 (2025.09)')
    incomplete = discovery_windows([original])[0]
    assert not incomplete['complete']
    assert incomplete['missing_pages'] == [2]
    assert discovery_windows([original,correction])[0]['complete']
    versions = catalog_filings(SECURITY,[original,correction])
    assert versions['20251120000002']['original_receipt_no'] == '20251114000001'


def test_statement_must_return_requested_filing_version():
    filing = dict(corp_code=SECURITY['corp_code'],receipt_no='20250814000001',report_code='11012',
                  business_year=2025,receipt_date='2025-08-14')
    request = dict(method='GET',url='https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json',params=dict(
        corp_code=filing['corp_code'],reprt_code='11012',bsns_year=2025,fs_div='CFS'),
        filing=dict(basis='CFS',receipt_no=filing['receipt_no']))
    row = dict(rcept_no=filing['receipt_no'],corp_code=filing['corp_code'],reprt_code='11012',bsns_year='2025',fs_div='CFS')
    raw = json.dumps(dict(status='000',list=[row])).encode()
    receipt = dict(_receipt(raw,request),filing=request['filing'])
    assert verified_statement(raw,request,receipt,security=SECURITY,filing=filing)['rows'] == [row]
    amended = json.dumps(dict(status='000',list=[dict(row,rcept_no='20250903000001')])).encode()
    with pytest.raises(ValueError,match='archive_statement_returned_filing_mismatch'):
        verified_statement(amended,request,dict(_receipt(amended,request),filing=request['filing']),
                           security=SECURITY,filing=filing)


def test_previously_active_stock_keeps_its_latest_preserved_capture(monkeypatch):
    def rows(technical, *_args, **_kw):
        return [dict(session='2025-12-19',price=technical['price'],source_sha256='a',opening=5,high=15,low=4)],{}
    monkeypatch.setattr('scripts.build_kr_pit_archive.retained_weekly_prices',rows)
    source=dict(technical=dict(price=10),raw_pages={},locators={'unadjusted_weekly_valuation':dict(
        source_seal_sha256='seal',receipt_path='price.receipt',raw_paths={'a':'price.body'})})
    corpus=[('2025-12-22T18:00:00+09:00',{'123456':source}),('2026-01-01T18:00:00+09:00',{})]
    historical,_=_weekly_observations(corpus,'123456','2026-01-02','2026-01-02T18:00:00+09:00')
    assert historical[0]['source_locator']['source_path']=='price.body'


def test_independent_discovery_preserves_wire_and_labels_derived_hashes():
    params = dict(corp_code=SECURITY['corp_code'],bgn_de='20250101',end_de='20251231',
                  pblntf_ty='A',last_reprt_at='N',page_no='1',page_count='100')
    accession='20251114000001'
    row=dict(corp_code=SECURITY['corp_code'],stock_code=SECURITY['ticker'],rcept_no=accession,
             rcept_dt=accession[:8],report_nm='분기보고서 (2025.09)')
    raw=json.dumps(dict(status='000',page_no=1,total_page=1,total_count=1,list=[row])).encode()
    shared=dict(number=1,endpoint='list.json',subject=SECURITY['ticker'])
    attempt=dict(shared,event='ATTEMPT',params=params,attempt=1,retry=False,at='2026-01-01T20:05:00+09:00')
    result=dict(shared,event='RESULT',at='2026-01-01T20:05:01+09:00',http=200,provider_status='000',error=None,
                transport_outcome='RESPONSE_CONFIRMED',bytes=len(raw),raw=dict(bytes=len(raw),sha256=sha256_bytes(raw)))
    wire=dict(attempt=attempt,result=result)
    check_independent_codex_capture(raw,wire,endpoint='list.json',ticker=SECURITY['ticker'],params=params)
    page=verified_codex_discovery_page(raw,wire,security=SECURITY)
    assert page['rows']==[row] and page['received_at']==result['at']
    assert page['receipt_sha256']==digest(wire) and page['derived_receipt_sha256']!=digest(wire)
    with pytest.raises(ValueError,match='archive_codex_original_capture_mismatch'):
        check_independent_codex_capture(raw+b' ',wire,endpoint='list.json',ticker=SECURITY['ticker'],params=params)


def test_exact_split_proof_needs_a_single_identity_bound_action_and_complete_queries():
    from scripts.kis_exact_action_guard import ACTION, VARIANTS
    from scripts.kis_eps_wire_calibration import sealed

    row=dict(sht_cd=SECURITY['ticker'],record_date='20260211',list_dt='2026/02/13',
             td_stop_dt='2026/02/10 ~ 2026/02/12',inter_bf_face_amt='6000',inter_af_face_amt='2000')
    families={name:dict(state='COMPLETE_QUERY',returned_exact_security_rows=[]) for name in VARIANTS}
    families['rev_split'].update(guard_envelope=dict(start='2025-10-13'),returned_exact_security_rows=[row],
                                 source_hashes=['a'*64],pages=[dict(retrieved_at='2026-03-01T15:00:00+09:00')])
    action=dict(contract=ACTION,query_status='COMPLETE',variants=families,security_code=SECURITY['ticker'],
                price_date='2026-02-27',canonical_security_id='a-security')
    basis=retained_split_proof(sealed(action))
    assert (basis['ratio_numerator'],basis['ratio_denominator'],basis['first_new_quote_session'])==(3,1,'2026-02-13')
    families['bonus_issue']['state']='SOURCE_INCOMPLETE'
    assert retained_split_proof(sealed(action)) is None
