from copy import deepcopy
from datetime import date, timedelta
from io import BytesIO
from zipfile import ZipFile

import pytest

from app.services.bounded_financial_acquisition import sec_base
from app.services.current_fresh_valuation import derive_current_valuation, official_current_bindings
from app.services.filing_per_share import weekly_price_basis
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded
from tests.test_official_filing_per_share import inputs


def _sec_documents(path, plan, metric):
    fin, scope = inputs(path, 2 if metric == 'PER' else -2)
    base_row = scope['candidate_occurrences'][0]['source_occurrence']
    doc = fin['acquisition']['documents'][0]
    doc['url'] = sec_base(plan, doc['filing']) + doc['filing']['primaryDocument']
    raw = (path/'annual').read_bytes().replace(b'>EXAMPLE<', ('>'+plan['ticker']+'<').encode())
    raw = raw.replace(b'>42<', ('>'+plan['issuer']+'<').encode())
    facts = {'EarningsPerShareDiluted': {'units': {'USD/shares': [base_row]}}}
    if metric == 'PBR':
        instant = dict(base_row, val=40)
        del instant['start']
        facts['StockholdersEquity'] = {'units': {'USD': [instant]}}
        facts['CommonStockSharesOutstanding'] = {'units': {'shares': [dict(instant, val=10)]}}
        cells = ''.join(f'<ix:nonFraction name="g:{name}" contextRef="end" unitRef="{unit}" decimals="0">{value}</ix:nonFraction>'
                        for name, unit, value in [('StockholdersEquity', 'd', 40),
                        ('PreferredStockSharesOutstanding', 's', 0), ('CommonStockSharesOutstanding', 's', 10)])
        ending = f'''<xbrli:context id="end"><xbrli:entity><xbrli:identifier scheme="https://www.sec.gov/CIK">
{plan['issuer']}</xbrli:identifier></xbrli:entity><xbrli:period><xbrli:instant>2025-12-31</xbrli:instant>
</xbrli:period></xbrli:context><xbrli:unit id="d"><xbrli:measure>iso:USD</xbrli:measure></xbrli:unit>
<xbrli:unit id="s"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>{cells}</html>'''
        raw = raw.replace(b'</html>', ending.replace('>\n', '>').encode())
    (path/'annual').write_bytes(raw)
    data = encoded(dict(cik=int(plan['issuer']),facts={'us-gaap':facts}))
    (path/'companyfacts').write_bytes(data)
    receipts = [dict(stage='document',artifact='annual',raw_sha256=sha256_bytes(raw)),
                dict(stage='companyfacts',artifact='companyfacts',raw_sha256=sha256_bytes(data))]
    return fin['acquisition'], receipts


def _dart_documents(path, plan):
    from app.services.dart_report_artifact import DART_REPORT_URL
    from app.services.fresh_valuation_capability import _CLASS_AXIS
    from tests.test_dart_business_report import report
    from tests.test_phase2_dart_denominator import FILING, RAW
    filing = dict(FILING,corp_code=plan['issuer'],ticker=plan['ticker'],report_code='11011',
        receipt_date='2026-02-01',receipt_no='20260201000001',report_name='사업보고서 (2025.12)',business_year=2025)
    data = encoded({'list':[dict(RAW, corp_code=plan['issuer'],rcept_no=filing['receipt_no'],
        reprt_code='11011',bsns_year='2025',thstrm_amount='2',thstrm_add_amount='')]})
    filing_id = dict(basis='CFS',receipt_no=filing['receipt_no'],role='current')
    req = dict(filing=filing_id,params=dict(corp_code=plan['issuer'],fs_div='CFS',bsns_year='2025',reprt_code='11011'))
    (path/'request-002.plan.json').write_bytes(encoded(req))
    (path/'statement').write_bytes(data)
    stmt=dict(stage='statement',artifact='statement',request_sha256=digest(req),filing=filing_id,
              raw_sha256=sha256_bytes(data),logical_id=plan['ticker']+':request-002')
    body=(f'<TABLE><TR><TH>구분</TH><TH>제7기</TH></TR><TR><TD>보통주 기본주당순이익 (단위: 원)</TD>'
          f'<TE ACODE="{RAW["account_id"]}" ACONTEXT="CFY2025dFY{_CLASS_AXIS}">2</TE></TR></TABLE>')
    section = f'<SECTION-1><TITLE>III. 재무에 관한 사항</TITLE><SECTION-2><TITLE>3. 연결재무제표 주석</TITLE>{body}</SECTION-2></SECTION-1>'
    xml=report('',after=section,end='20251231').replace(b'11013',b'11011').replace(b'20260101',b'20250101').replace(b'12345678',plan['issuer'].encode())
    archive=BytesIO()
    with ZipFile(archive,'w') as z:
        z.writestr(filing['receipt_no']+'.xml',xml)
    name='request-006-attempt-1.body'
    data=archive.getvalue()
    (path/name).write_bytes(data)
    doc_req=dict(method='GET',stage='dart_report',filing=filing,logical_id=plan['ticker']+':request-006',
                 plan_sha256=digest(plan),url=DART_REPORT_URL,params={'rcept_no':filing['receipt_no']})
    (path/'request-006.plan.json').write_bytes(encoded(doc_req))
    doc=dict(stage='dart_report',artifact=name,filing=filing,attempt=1,HTTP_status=200,
             finished_at=plan['cutoff'],logical_id=doc_req['logical_id'],plan_sha256=digest(plan),
             request_sha256=digest(doc_req),raw_sha256=sha256_bytes(data))
    return dict(selected_filings=[filing],documents=[dict(artifact='statement',filing=filing_id)],
                dart_report=dict(filing=filing,status='CAPTURED',artifact=name)),[stmt,doc]


def source_view(tmp_path, *, metric='PER', ticker='EXAMPLE', security_id='S', run_id='RUN',
                session='2026-02-09', currency='USD', price=20., security=None, quote=None, native_input=None, projection=None):
    """Synthetic complete acquisition lineage with no provider ratio unless explicitly supplied."""
    tmp_path.mkdir(parents=True,exist_ok=True)
    quote = quote or dict(contract='current-price-context-v1',currency=currency,current_price=price,
                          price_basis='adjusted_close',as_of_date=session)
    session, currency, price = str(quote['as_of_date']), quote['currency'], quote['current_price']
    kr = currency == 'KRW'
    security = security or dict(ticker=ticker,canonical_company_id='EX',canonical_security_id=security_id,
        company_name='Example Inc.',exchange='KRX' if kr else 'NASDAQ',security_type='common_stock',
        issuer_type='domestic_kr' if kr else 'domestic_us',cik=None if kr else '42',
        corp_code='00123456' if kr else None, country='KR' if kr else 'US')
    ticker=security['ticker']
    plan=dict(ticker=ticker,issuer=security['corp_code' if kr else 'cik'],provider='opendart' if kr else 'sec_edgar',
        market='kr' if kr else 'us',cutoff=session+'T23:00:00+00:00', security=security,run_id=run_id)
    if kr:
        plan.update(dart_business_report=True, identity_sha256=digest(security))
        acq,receipts=_dart_documents(tmp_path,plan)
    else:
        acq,receipts=_sec_documents(tmp_path,plan,metric)
    day=date.fromisoformat(session)
    rows=[]
    while day>=date(2025,12,14):
        rows.insert(0,dict(date=day.isoformat(),**{k:price for k in ('open','high','low','close')}))
        day-=timedelta(weeks=1)
    prices=encoded(rows)
    weekly={role:dict(status='CAPTURED',run_id=run_id,entry=dict(role=role,subject=ticker,
        adjusted=role=='adjusted_weekly',canonical_security_id=security['canonical_security_id'],latest_completed_session=session),
        normalized_artifact='bars',normalized_sha256=sha256_bytes(prices))
        for role in ('adjusted_weekly','unadjusted_weekly_valuation')}
    artifacts = {'bars': prices}
    if kr:
        from app.services.price_structure_wave_fibonacci_v3_service import _calendar_for_range
        completed = date.fromisoformat(session)
        start = completed - timedelta(days=completed.weekday())
        _, cal = _calendar_for_range('KR', start=start, end=completed)
        sessions = [d.date().isoformat() for d in cal.sessions_in_range(start, completed)]
        # Weekly source uses the first session of the week; daily closes prove the actual target day.
        days = encoded([dict(date=d, **{k:price for k in ('open','high','low','close')}) for d in sessions])
        prices = encoded([{**r, 'date':sessions[0]} if r['date']==session else r for r in rows])
        artifacts = {'bars':prices, 'daily':days}
        for receipt in weekly.values():
            receipt['entry']['market'] = 'kr'
            receipt['normalized_sha256'] = sha256_bytes(prices)
        weekly['adjusted_daily'] = dict(weekly['adjusted_weekly'], entry=dict(weekly['adjusted_weekly']['entry'],
            role='adjusted_daily'), normalized_artifact='daily', normalized_sha256=sha256_bytes(days))
    series=weekly_price_basis(dict(ticker=ticker,receipts=weekly,artifacts=artifacts))
    return derive_current_valuation(ticker=ticker,run_id=run_id,security=security,price=quote,native_input=native_input,
        projection=projection or dict(fields=[],snapshots=[],quality_bundles=[dict(source_generation_id=run_id,source_inputs=dict(ticker=ticker))]),
        denominator_source_inputs=dict(plan=plan,acquisition=acq,directory=tmp_path,receipts=receipts),
        price_basis_series=series)


@pytest.mark.parametrize(('currency','metric','denominator'), [('USD','PER',2),('USD','PBR',4),('KRW','PER',2)])
def test_official_ratio_has_independent_filing_and_close_bindings(tmp_path,currency,metric,denominator):
    view=source_view(tmp_path,currency=currency,metric=metric)
    result=official_current_bindings(view)
    assert set(result)=={metric}
    assert all(m.status=='UNAVAILABLE' for m in view.metrics)
    fact, registry = result[metric]['fact'], result[metric]['registry']
    assert registry['registered'] and registry['unit']=='x' and 'provider_snapshot' not in fact
    proof=fact['official_current_multiple']
    assert fact['fact_id']==f'official-current-valuation:{view.security_id}:{metric}'
    assert proof['value']==20/denominator and proof['denominator_unit']==currency+'/share'
    assert proof['filing_accessions'] and len(proof['price_basis_receipts'])==(3 if currency == 'KRW' else 2)


def test_pre_fix_source_and_mutated_source_cutoff_do_not_gain_facts(tmp_path):
    view=source_view(tmp_path)
    data=view.model_dump(mode='json')
    del data['denominator_scope_receipt']['source_cutoff']
    assert official_current_bindings(data)=={}
    data=deepcopy(view.model_dump(mode='json'))
    data['denominator_scope_receipt']['source_cutoff']='2026-01-01T05:00:00Z'
    assert official_current_bindings(data)=={}


def test_modified_official_calculation_cannot_reuse_the_original_filing_receipt(tmp_path):
    data = source_view(tmp_path).model_dump(mode='json')
    row = data['official_per_share']['PER']
    row.update(value=4.,simple_multiple=data['price']/4.)
    assert official_current_bindings(data) == {}


@pytest.mark.parametrize('alter', ['after_cutoff','unbound_weekly_role'])
def test_unusable_official_input_does_not_produce_a_numeric_ref(tmp_path,alter):
    data=source_view(tmp_path).model_dump(mode='json')
    scope=data['denominator_scope_receipt']
    if alter=='after_cutoff':
        scope['source_cutoff']='2026-01-30T23:00:00+00:00'
    else:
        data['official_per_share']['PER']['price_basis_evidence']['role_receipts'].pop('unadjusted_weekly_valuation')
        scope['metrics']['PER']['official_calculation_sha256']=digest(data['official_per_share']['PER'])
    scope['receipt_sha256']=digest({k:v for k,v in scope.items() if k!='receipt_sha256'})
    assert official_current_bindings(data)=={}
