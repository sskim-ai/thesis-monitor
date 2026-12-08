from io import BytesIO
import json
from zipfile import ZipFile

from app.services.retained_dart_annual import prior_annual_filing, retain_prior_annual, verified_prior_annual
from app.services.retained_dart_reports import DartReportStore, document_proof
from app.services.unified_run_artifacts import sha256_bytes


def test_latest_annual_correction_is_reused_from_exact_archive_and_tamper_is_denied(tmp_path):
    plan = dict(ticker='111111', issuer='12345678', provider='opendart', cutoff='2026-12-01T07:00:00+00:00')
    current = dict(report_code='11014', business_year=2026)
    original = dict(stock_code=plan['ticker'], corp_code=plan['issuer'], corp_name='예시',
                    report_nm='사업보고서 (2025.12)', rcept_dt='20260320', rcept_no='20260320000001')
    correction = dict(original, report_nm='[기재정정]사업보고서 (2025.12)', rcept_dt='20260401',
                      rcept_no='20260401000002')
    future = dict(correction,rcept_dt='20261202',rcept_no='20261202000003')
    rows = [future, correction, original]
    annual = prior_annual_filing(rows,plan,current)
    assert annual['receipt_no'] == correction['rcept_no']
    store = DartReportStore(tmp_path)
    destination = tmp_path/'source'
    destination.mkdir()
    state = {}
    retain_prior_annual(store,plan,current,rows,destination,state)
    assert state['dart_prior_annual']['status']=='UNAVAILABLE'

    def save(filing):
        xml = b'<DOCUMENT><DOCUMENT-NAME ACODE="11011"/><COMPANY-NAME AREGCIK="12345678"></COMPANY-NAME></DOCUMENT>'
        buffer = BytesIO()
        with ZipFile(buffer,'w') as z:
            z.writestr(filing['receipt_no']+'.xml',xml.replace(b'11011"/>',b'11011">Annual</DOCUMENT-NAME>'))
        raw = buffer.getvalue()
        at = '2026-04-02T01:00:00+00:00'
        params = {'rcept_no':filing['receipt_no']}
        origin = dict(kind='independent',attempt=dict(event='ATTEMPT',number=1,endpoint='document.xml',
            subject=plan['ticker'],params=params,at=at),result=dict(event='RESULT',number=1,endpoint='document.xml',
            subject=plan['ticker'],http=200,error=None,bytes=len(raw),at=at,transport_outcome='RESPONSE_CONFIRMED'))
        store.save(filing,raw,document_proof(filing,raw,origin,at))

    save(prior_annual_filing([original],plan,current))
    retain_prior_annual(store,plan,current,rows,destination,state)
    assert state['dart_prior_annual']['status']=='UNAVAILABLE'
    save(annual)
    retain_prior_annual(store,plan,current,rows,destination,state)
    inventory = json.dumps(dict(list=rows)).encode()
    (destination/'discovery.body').write_bytes(inventory)
    receipts = [dict(stage='discovery',artifact='discovery.body',raw_sha256=sha256_bytes(inventory))]
    _, source = verified_prior_annual(plan,state,destination,receipts,current)
    assert source['receipt_no']==correction['rcept_no'] and source['filing_date']=='2026-04-01'
    (destination/'dart-prior-annual.zip').write_bytes(b'corrupted')
    assert verified_prior_annual(plan,state,destination,receipts,current) is None
