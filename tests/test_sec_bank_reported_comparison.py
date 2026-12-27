"""Fresh SEC bank reporting uses the existing comparison owner and review route."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone, date
import json

import httpx
import pytest

from app.services.bounded_financial_acquisition import BoundedReader, collect, make_plan
from app.services.bounded_financial_projection import project, comparison_applicability
from app.services.bounded_financial_stock_owner import reported_comparisons, build_shadow_numeric_registry
from app.services.canonical_business_quality_owner import derive_fresh
from app.services.sec_bank_reported_comparison import METRICS, _qualify, errors
from app.services.sec_financial_snapshot_service import _companyfacts_snapshots
from app.services.sec_business_field_quality_service import reported_comparison_quality
from app.services.unified_run_artifacts import sha256_bytes
from app.services.investor_report_data import project_financial_pairs
from app.services.dart_financial_sector import has_financial_sector_context
from app.services.business_quality_guidance import filing_coverage_guidance
from tests.test_bounded_financial_acquisition import submission


def fixture():
    # Deliberately not a JPM plan, CIK, accession, name or reported amounts.
    plan=make_plan({'ticker':'BANKFIX','canonical_company_id':'co','canonical_security_id':'security',
        'identity_provider':'local','cik':'123','issuer_type':'domestic_us'},
        market='us',cutoff=datetime(2026,12,23,tzinfo=timezone.utc),run_id='synthetic-bank',
        exact_financial_owner=True)
    f=dict(form='10-Q',accessionNumber='0000000123-26-000111',primaryDocument='primary.htm',
           filingDate='2026-11-02', reportDate='2026-09-30',role='current')
    prior={**f,'accessionNumber':'0000000123-25-000111','filingDate':'2025-11-02',
           'reportDate':'2025-09-30','role':'prior'}
    periods=(('2026-07-01','2026-09-30'),('2025-07-01','2025-09-30'))
    amounts=((120,65,55,40,9,71),(100,60,40,32,8,60))
    concepts=dict(zip(METRICS.values(),zip(*amounts)))
    concepts['NetIncomeLoss']=(51,40)
    def occurrence(period,val):
        return dict(start=period[0],end=period[1],val=val,accn=f['accessionNumber'],
            form='10-Q',fy=2026,fp='Q3',filed=f['filingDate'])
    payload=dict(cik=123,facts={'us-gaap':{tag:{'units':{'USD':[occurrence(p,v) for p,v in zip(periods,vals)]}}
                               for tag,vals in concepts.items()}})
    contexts=''.join(
        f'<xbrli:context id="p{i}"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">0000000123</xbrli:identifier></xbrli:entity><xbrli:period><xbrli:startDate>{p[0]}</xbrli:startDate><xbrli:endDate>{p[1]}</xbrli:endDate></xbrli:period></xbrli:context>'
        for i,p in enumerate(periods))
    cells=''.join(
        f'<ix:nonFraction id="{m}-{i}" unitRef="usd" contextRef="p{i}" name="us-gaap:{tag}" scale="0" decimals="0" format="ixt:num-dot-decimal">{amounts[i][m]}</ix:nonFraction>'
        for m, tag in enumerate(METRICS.values()) for i in range(2))
    raw=('<html xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
        'xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" xmlns:us-gaap="http://fasb.org/us-gaap/2026" '
        'xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2020-02-12">'
        '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        +contexts+cells+'</html>').encode()
    return plan,f,prior,payload,raw


def test_same_filing_bank_revenue_comparison_through_existing_owner(tmp_path):
    p,f,prior,payload,raw=fixture()
    calls=[]
    def respond(request):
        calls.append(str(request.url))
        if '/submissions/' in str(request.url):
            return httpx.Response(200,json=submission([f,prior]))
        if '/companyfacts/' in str(request.url):
            return httpx.Response(200,json=payload)
        return httpx.Response(200,content=raw)
    reader=BoundedReader(p,tmp_path,transport=httpx.MockTransport(respond))
    acquisition=asyncio.run(collect(reader))
    assert not acquisition['denials']
    projection=project(p,acquisition,tmp_path,reader.receipts,field_semantics=True)
    assert projection['comparison_applicability']['state']=='QUALITY_RECORD_PRESENT'
    assert projection['comparison_applicability']==comparison_applicability(projection)
    facts,denied=reported_comparisons(p,projection)
    assert len(facts)==1 and not denied
    fact=facts[0]
    assert fact['fields']['metric']=='bank_net_revenue'
    assert fact['fields']['current_value']==120 and fact['fields']['prior_comparable_value']==100
    assert fact['fields']['recurrence_verified'] is False
    assert all(r['revenue'] is None and r['operating_income'] is None for r in projection['snapshots'])
    assert {r['field_path'] for r in build_shadow_numeric_registry(facts) if r['registered']}=={
        'fields.current_value','fields.prior_comparable_value','fields.delta','fields.growth_pct'}
    quality=derive_fresh(projection=projection,facts=facts,ticker=p['ticker'],security_id='security',run_id=p['run_id'])
    assert quality['receipt']['state']=='verified_usable'
    assert quality['receipt']['owner_outputs'][0]['values']=={'latest_bank_net_revenue':120}
    assert not quality['receipt']['security_valuation_transfer']
    assert not projection['valuation_eligible']
    report=project_financial_pairs(source_view={'projection':projection})
    assert report and report[0]['label']=='은행 순수익(이자비용 차감 후)'
    obs=dict(kind='REPORTED_COMPARISON',observation={'metric':'bank_net_revenue'})
    assert has_financial_sector_context([obs])
    assert 'not industrial sales' in filing_coverage_guidance({'economic_context':{'observations':[obs]}})


@pytest.mark.parametrize('defect', ['no_net_interest','wrong_amount','duplicate_occurrence','alternate_unit',
    'wrong_issuer','wrong_filing','not_current_period','dimensioned_context','duplicate_context','unsupported_namespace',
    'nonreconciliation','missing_primary','future_filing'])
def test_unqualified_bank_amount_does_not_authorize_comparison(defect):
    p,f,prior,payload,raw=fixture()
    tag='RevenuesNetOfInterestExpense'; entries=payload['facts']['us-gaap'][tag]['units']['USD']
    if defect=='no_net_interest': del payload['facts']['us-gaap']['InterestIncomeExpenseNet']
    elif defect=='wrong_amount': entries[0]['val']+=1
    elif defect=='duplicate_occurrence': entries.append(deepcopy(entries[0]))
    elif defect=='alternate_unit': payload['facts']['us-gaap'][tag]['units']['EUR']=[deepcopy(entries[0])]
    elif defect=='wrong_issuer': payload['cik']=124
    elif defect=='wrong_filing': entries[1]['accn']='another-filing'
    elif defect=='not_current_period': entries[0]['start']='2026-01-01'
    elif defect=='dimensioned_context': raw=raw.replace(b'<xbrli:entity>',b'<xbrli:entity><xbrli:segment/>')
    elif defect=='duplicate_context': raw=raw.replace(b'id="p1"',b'id="p0"')
    elif defect=='unsupported_namespace': raw=raw.replace(b'http://fasb.org/us-gaap/2026',b'https://example.org/us-gaap/2026')
    elif defect=='nonreconciliation':
        entries[0]['val']=121
        raw=raw.replace(b'>120</ix:nonFraction>',b'>121</ix:nonFraction>')
    elif defect=='missing_primary': raw=b''
    cutoff=date(2026,10,1) if defect=='future_filing' else date(2026,12,23)
    assert _qualify(payload,companyfacts_sha=sha256_bytes(json.dumps(payload).encode()),primary_bytes=raw,
                    filing=f,issuer=p['issuer'],cutoff=cutoff)=={}


def test_normal_industrial_comparison_is_not_rewritten():
    from app.services.sec_bank_reported_comparison import attach
    from app.services.bounded_financial_acquisition import sec_base
    p,f,prior,payload,raw=fixture()
    facts=payload['facts']['us-gaap']
    facts['Revenues']=deepcopy(facts['RevenuesNetOfInterestExpense'])
    facts['OperatingIncomeLoss']=deepcopy(facts['NetIncomeLoss'])
    rows=_companyfacts_snapshots(payload,p['ticker'])
    before=[r.model_dump(mode='json') for r in rows]
    attach(rows,payload,companyfacts_raw=json.dumps(payload).encode(),
        documents=[dict(filing=f,raw=raw,url=sec_base(p,f)+f['primaryDocument'])],plan=p)
    assert before==[r.model_dump(mode='json') for r in rows]


def test_witness_tamper_and_original_taint_do_not_pass():
    from app.services.sec_bank_reported_comparison import attach
    from app.services.bounded_financial_acquisition import sec_base
    p,f,prior,payload,raw=fixture()
    rows=_companyfacts_snapshots(payload,p['ticker'])
    attach(rows,payload,companyfacts_raw=json.dumps(payload).encode(),
        documents=[dict(filing=f,raw=raw,url=sec_base(p,f)+f['primaryDocument'])],plan=p)
    a,b=sorted(rows,key=lambda r:r.financial_period_end,reverse=True)[:2]
    assert reported_comparison_quality(formal=a,comparison=b,ticker=p['ticker'],cutoff=date(2026,12,23))['status']=='PASS'
    edited=deepcopy(a)
    values=json.loads(edited.raw_financial_fields)
    next(r for r in values if r['field']=='bank_net_revenue')['source_reported_value']+=1
    edited.raw_financial_fields=json.dumps(values)
    assert errors(edited,'bank_net_revenue')==['sec_bank_lineage_unverified']
    assert reported_comparison_quality(formal=edited,comparison=b,ticker=p['ticker'],cutoff=date(2026,12,23))['status']=='FAIL'
    a.financial_hard_errors='["sec_business_occurrence_conflict"]'
    assert errors(a,'bank_net_revenue')==['sec_business_occurrence_conflict']
    assert reported_comparison_quality(formal=a,comparison=b,ticker=p['ticker'],cutoff=date(2026,12,23))['status']=='FAIL'


def test_bank_comparison_uses_existing_source_authority_in_observed_core_proposition():
    from app.services.cross_market_decision_engine_service import _compact
    from scripts.m12dr_financial_source_authority import FAMILY, CONTRACT as COMPARISON_CONTRACT
    from scripts import m12ds_r2_judgment_policy as policy
    from scripts import r2b_r2_contract as common
    fields=dict(metric='bank_net_revenue',current_value=120,prior_comparable_value=100,
                period_type='single_quarter',period_end='2026-09-30')
    ref='canonical:earnings_comparison:BANKFIX:bank'
    metadata=[dict(ref_id=ref,category='earnings',label='earnings_comparison',
        statement=_compact(fields),as_of='2026-09-30')]
    bindings={ref:dict(fields=fields,fact_sha256='a'*64)}
    record=dict(ref_id=ref,source_family=FAMILY,authority_basis=COMPARISON_CONTRACT,
        source_scope='exact_comparative_issuer_business_no_valuation',authority_state='RESOLVED',
        allowed_uses=['OVERALL_DIRECTION','CONTEXT'],prohibited_uses=[])
    auth=dict(authority_records=[record],authority_errors=[],status='PASS')
    obs=policy.observations(metadata,auth,bindings)
    item,=obs.values()
    assert item['metric']=='bank_net_revenue' and item['effect']=='DIRECTIONAL_POSITIVE'
    assert item['persistence_verified'] is False
    assert common.decision_mode(dict(status='PASS',mandatory_missing=[],component_binding=[
        dict(requirement='MANDATORY',eligible=True,selected_value_in_packet=True)]),auth,obs)=='EVIDENCE_BASED'
    # Neither a metric label alone nor a naked amount from another source grants authority.
    withheld=deepcopy(auth);withheld['authority_records'][0]['prohibited_uses']=['OVERALL_DIRECTION']
    assert policy.observations(metadata,withheld,bindings)=={}
    invalid=deepcopy(auth);invalid['authority_records'][0]['authority_basis']='unverified'
    assert policy.observations(metadata,invalid,bindings)=={}

    generic=deepcopy(fields)
    basis=dict(period_type='QTD', currency='USD', unit='currency', entity_scope='issuer', statement_basis='CFS')
    generic.update(comparison_type='YOY', current_period=dict(start='2026-07-01',end='2026-09-30',**basis),
                   prior_period=dict(start='2025-07-01',end='2025-09-30',**basis))
    fallback=[{**metadata[0],'statement':_compact(generic)}]
    assert policy.observations(fallback,invalid,{ref:{'fields':generic,'fact_sha256':'a'*64}})=={}
