"""Production-path integration: run on the existing Mac Python environment."""
from app.services.canonical_monitoring_input import filing_observations, economic_context
from app.services.dart_operating_quality import VERSION, same_period_pairs
from app.services.reported_filing_context import dart_document_observations
from app.services.detailed_stock_message_v2 import _cited_filing_rows
from app.services.unified_snapshot_contract import digest
from test_dart_economic_p0 import P, F, account, customer, sales, cf_rows

PLAN = {**P, 'provider': 'opendart', 'market': 'kr'}
PROVENANCE = dict(corp_code=F['corp_code'], ticker=F['ticker'], receipt_no=F['receipt_no'],
    report_code=F['report_code'], filing_date=F['receipt_date'], xml_name='example.xml',
    xml_sha256='a'*64, zip_sha256='b'*64, retrieved_at='2026-11-29T06:00:00Z')


def view(records, flow=None):
    projection = {'fields': []}
    stock = dict(ticker=P['ticker'], fact_catalog=[], reported_filing_context=records)
    if flow:
        stock['reported_cash_flow_context'] = flow
    return dict(ticker=P['ticker'], market='kr', projection=projection,
        valuation_view={'security_id': P['security']['canonical_security_id']},
        selected_financial_owner=dict(owner_type='direct_opendart', issuer_identity=P['issuer'],
            monitored_security=P['ticker'], selected_projection_sha256=digest(projection)),
        packet={'stocks': [stock]})


def test_same_period_accounts_and_registry_bind_to_existing_owner():
    rows = [account('ifrs-full_GrossProfit',230,150),account('dart_TotalSellingGeneralAdministrativeExpenses',100,80)]
    records = same_period_pairs(PLAN,F,rows,'c'*64)
    assert len(records) == 4
    assert all(r['numeric_registry_entry']['registered'] for r in records)
    projected = filing_observations(view(records))
    assert len(projected)==4
    assert all(r['observation']['selection_version']==VERSION for r in projected)
    assert all(r['observation']['currency']=='KRW' for r in projected)
    assert all(r['observation']['period_start'].endswith('-07-01') for r in projected)


def test_table_proofs_reach_b2_and_neutral_display_without_citation():
    parsed = dict(period_start='2026-01-01',period_end='2026-09-30',texts=[],numbers=[r[2] for r in customer()+sales()])
    records = dart_document_observations(PLAN,F,parsed,PROVENANCE)
    assert len(records)==8
    src=view(records)
    obs=filing_observations(src)
    assert len(obs)==len(records)
    assert all(r['observation']['selection_version']==VERSION for r in obs)
    assert all(r['observation']['period_reconciliation'] for r in obs)
    rows=_cited_filing_rows(dict(economic_context={'observations':obs}),dict(valuation_context={'business_evidence_refs':[]}),src)
    assert len(rows)==len(records)
    assert all('공시 확인 자료' in r.text and r.numeric_registry_keys for r in rows)
    # A source-restricted row is never restored merely to improve presentation.
    rows=_cited_filing_rows(dict(economic_context={'observations':obs[:-1]}),dict(valuation_context={'business_evidence_refs':[]}),src)
    assert len(rows)==len(records)-1


def test_cash_extra_rows_project_and_never_become_valuation_denominators():
    raw,_=cf_rows()
    src=view([],raw)
    ctx=economic_context(src,dict(decision_evidence=[],source_use_projection={'source_permissions':[]}),{})
    assert len(ctx['observations'])==len(raw['observations'])
    assert all(r['observation']['valuation_or_recurring_profit_eligible'] is False for r in ctx['observations'])
    bridge=next(r for r in ctx['relationships'] if r['kind']=='DART_CASH_RESOURCE_BRIDGE_CONTEXT_ONLY')
    assert bridge['after_selected_acquisitions']['current']==210000
