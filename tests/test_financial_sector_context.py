"""Financial-sector context-only evidence, owner and period controls."""
from copy import deepcopy
from types import SimpleNamespace
import pytest

from app.services.dart_financial_sector import (
    VERSION, SEC_VERSION, GUIDANCE, statement_observations, has_financial_sector_context,
)
from app.services.dart_bank_kpi_tables import bank_kpis, LABEL_ROLE
from app.services.business_quality_guidance import filing_coverage_guidance
from app.services.canonical_monitoring_input import economic_context
from app.services.reported_earnings_context import with_earnings_reference_index
from app.services.business_valuation_basis import _group
from app.services.unified_snapshot_contract import digest
from tests.test_dart_economic_p0 import P, F, account
from tests.test_bg4_sec_duration_context import source, context

PLAN = dict(P, provider='opendart', market='kr')
TAGS = (
    'ifrs-full_InterestRevenueExpense',
    'ifrs-full_FeeAndCommissionIncomeExpense',
    'ifrs-full_ImpairmentLossImpairmentGainAndReversalOfImpairmentLossDeterminedInAccordanceWithIFRS9',
    'example_PreProvisionOperatingResult',
    'ifrs-full_ProfitLossFromOperatingActivities',
)
def accounts():
    rows = [account(tag,a,b,c=9999,d=8888) for tag,a,b in zip(TAGS,[100,30,15,50,35],[90,25,10,40,30])]
    rows[3]['account_nm'] = '신용손실충당금 반영전 영업이익'
    return rows

def statement(rows):
    return statement_observations(PLAN, F, rows, 'f'*64)

def test_finance_statement_pairs_preserve_exact_columns_and_authority():
    result = statement(accounts())
    assert len(result)==8
    for r in result:
        o=r['observation']
        assert o['metric'] in ('net_interest_income','net_fee_commission_income','credit_loss_impairment_expense','pre_provision_operating_income')
        assert o['selection_version']==VERSION
        assert o['period_start'][-5:]=='07-01' and o['period_end'][-5:]=='09-30'
        assert o['source_column'] in ('thstrm_amount','frmtrm_q_amount')
        assert o['direction_eligible'] is o['valuation_or_recurring_profit_eligible'] is False
        assert r['numeric_registry_entry']['value']==o['value']
        assert o['value'] not in (9999,8888)
    assert has_financial_sector_context(result)

@pytest.mark.parametrize('bad', [
    {'account_nm':'충당금 전 영업이익 추정'}, {'thstrm_amount':'51'}, {'frmtrm_q_amount':'39'},
    {'fs_div':'OFS'}, {'corp_code':'87654321'}, {'currency':'USD'}, {'sj_div':'CIS'}
])
def test_pre_provision_requires_exact_same_statement_and_two_column_reconciliation(bad):
    rows=accounts()
    rows[3].update(bad)
    assert len(statement(rows))==6
    assert not any(r['observation']['metric']=='pre_provision_operating_income' for r in statement(rows))


def test_nonfinancial_impairment_or_ambiguous_interest_is_not_bank_evidence():
    rows=accounts()
    assert statement(rows[2:])==[]
    assert statement(rows+[dict(rows[0],thstrm_amount='101')])==[]
    assert statement([rows[0]])==[]

def grid(values):
    return [[SimpleNamespace(text=str(v),line=i,tag='TD',context='',fact='') for v in row] for i,row in enumerate(values,1)]

def kpis(owner='Example Bank', qualifiers=('주) 은행업감독업무시행세칙 기준, ROA, ROE: 연환산 기준',), headers=('구분','2026년3분기','2025년3분기')):
    return bank_kpis(grid([['명목순이자마진(NIM)','1.74','1.75'],['자기자본순이익률(ROE)','11.25','12.49']]),
        headers, '영업 현황','business_section',owner,['수익성지표'], '(단위: %)', qualifiers,'2026-01-01','2026-09-30')

def test_reported_bank_rate_label_never_becomes_a_duration_or_instant_balance():
    rows=[r[2] for r in kpis()]
    assert len(rows)==4
    assert {r['period_role'] for r in rows}=={LABEL_ROLE}
    assert {r['subject'] for r in rows}=={'Example Bank'}
    assert all(r['period_start']==r['period_end'] and r['selection_version']==VERSION for r in rows)
    assert not kpis(owner='')
    assert not kpis(qualifiers=())
    assert len(kpis(qualifiers=('주) 은행업감독업무시행세칙 기준',)))==2
    assert not kpis(headers=('구분','당분기','전분기'))


def test_asset_quality_named_subsidiary_and_printed_ratio_reconciliation():
    def quality(ratio):
        return bank_kpis(grid([['총여신(A)','10000','10000'],['고정이하여신(B)','30','50'],
            ['고정이하여신비율(B/A)',ratio,'0.50']]), ['구분','2026년3분기말','2025년말'],
            '영업 현황','business_section','Named Bank',['자산건전성현황'], '(단위:억원, %)', (),
            '2026-01-01','2026-09-30')
    rows=quality('0.30')
    assert len(rows)==2
    assert all(r[2]['subject']=='Named Bank' and r[2]['period_role']=='point_in_time' for r in rows)
    assert [r[2]['value'] for r in quality('3.00')]==[0.50]


def test_bank_guidance_only_selected_marker_and_not_industrial_cash_conversion():
    rows=statement(accounts())
    marker=dict(observations=rows)
    assert GUIDANCE in filing_coverage_guidance(marker)
    assert GUIDANCE not in filing_coverage_guidance(dict(observations=[]))
    from decimal import Decimal
    values={k:(Decimal(i),k) for k,i in [('operating_cashflow',25),('net_income',30),('ppe_capex_cash_outflow',5)]}
    scope=('f','KRW','consolidated','quarter','2026-07-01','2026-09-30','current')
    normal=_group(values,{},scope,None,{})
    finance=_group(values,{},scope,None,{},financial=True)
    assert set(normal['ratios'])=={'ocf_to_total_net_income_pct','ppe_cash_payment_to_ocf_pct'}
    assert not finance


def add_sec(facts, *, mutate=None):
    anchor=facts['GrossProfit']['units']['USD']
    for metric,a,b in [('InterestIncomeExpenseNet',100,90),('NoninterestIncome',40,30),
        ('NoninterestExpense',55,50),('ProvisionForLoanLeaseAndOtherLosses',12,10),
        ('ProvisionForCreditLosses',15,11)]:
        facts[metric]={'units':{'USD':[dict(anchor[0],val=a),dict(anchor[1],val=b)]}}
    if mutate:
        mutate(facts)


def test_sec_finance_context_exact_tag_pairs_and_raw_signs():
    v, fields, _, _, _=source(mutate=add_sec)
    e=context(v)
    finance=[r for r in e['observations'] if r['observation'].get('selection_version')==SEC_VERSION]
    assert len(finance)==10
    assert {r['observation']['metric'] for r in finance}=={
        'net_interest_income','noninterest_income','noninterest_expense',
        'loan_lease_other_loss_provision','credit_loss_provision_reported'}
    assert has_financial_sector_context(finance)
    refs={r['ref_id'] for r in finance}
    assert refs <= {row['normalized_hash'] for row in fields if row.get('selection_version')==SEC_VERSION and row['source_use']=='ABSOLUTE_CONTEXT_ELIGIBLE'
            and not row['direction_eligible'] and row['valuation_denominator_eligible'] is False}
    assert refs <= {ref for key,vals in e['earnings_reference_index']['component_refs'].items()
                     if key.startswith('FINANCIAL_') for ref in vals}
    assert not any(r['observation']['metric']=='pre_provision_operating_income' for r in finance)


@pytest.mark.parametrize('fault',['missing_noninterest','duplicate_interest','wrong_period','dimensions','foreign_currency'])
def test_sec_financial_tags_fail_closed_in_nonqualified_periods(fault):
    def mutate(facts):
        x=facts['InterestIncomeExpenseNet']['units']['USD']
        if fault=='missing_noninterest': facts.pop('NoninterestIncome')
        elif fault=='duplicate_interest': x.append(dict(x[0],val=999))
        elif fault=='wrong_period': x[0]['start']='2026-01-01'
        elif fault=='dimensions': x[0]['dimensions']={'segment':'Bank A'}
        else: facts['InterestIncomeExpenseNet']['units']['EUR']=facts['InterestIncomeExpenseNet']['units'].pop('USD')
    v,_,_,_,_=source(mutate=lambda facts:add_sec(facts,mutate=mutate))
    assert not has_financial_sector_context(context(v)['observations'])


def test_actual_common_core_builder_delivers_finance_guidance_and_preserves_wire_refs(monkeypatch):
    from app.services.integrated_business_core import build_request_parts
    from app.services.model_input_projection import project_context, _reference_ids
    from tests.test_integrated_business_core import session_fixture
    from tests.test_step2_dart_operating_context import view
    rows=statement(accounts())
    v=view(rows)
    v['ticker']=PLAN['ticker']
    v['packet']['stocks'][0]['ticker']=PLAN['ticker']
    v['selected_financial_owner'].update(issuer_identity=PLAN['issuer'],monitored_security=PLAN['ticker'])
    v['valuation_view']['security_id']=PLAN['security']['canonical_security_id']
    e=economic_context(v,dict(decision_evidence=[],source_use_projection={'source_permissions':[]}),{})
    assert {r['ref_id'] for r in e['observations']}=={r['ref_id'] for r in rows}
    session,_,_=session_fixture(monkeypatch)
    session.prepared['FICTIONAL']['core_input']['economic_context']=e
    contexts,schema,prompt=build_request_parts(session,dict(market='kr',batch=1,subjects=['FICTIONAL']))
    wire,_=project_context('BUSINESS_CORE',contexts)
    assert GUIDANCE in prompt
    assert {r['ref_id'] for r in rows} <= _reference_ids(wire)
    assert 'valuation_method_reviews' not in schema['properties']


def test_cashflow_source_rows_preserved_only_industrial_residual_removed():
    from tests.test_dart_economic_p0 import cf_rows
    from tests.test_dart_economic_p0_integration import view
    raw,_=cf_rows()
    args=dict(decision_evidence=[],source_use_projection={'source_permissions':[]})
    before=economic_context(view([],raw),args,{})
    candidate=economic_context(view(statement(accounts()),raw),args,{})
    refs={r['ref_id'] for r in before['observations']}
    assert [r for r in candidate['observations'] if r['ref_id'] in refs]==before['observations']
    removed={'OPERATING_CASH_FLOW_MINUS_PPE_CASH_ACQUISITION','DART_CASH_RESOURCE_BRIDGE_CONTEXT_ONLY'}
    assert removed <= {r['kind'] for r in before['relationships']}
    assert not removed & {r['kind'] for r in candidate['relationships']}
    assert candidate['relationships']==[r for r in before['relationships'] if r['kind'] not in removed]
    assert 'not distributable cash' in candidate['filing_scope']


def test_mixed_batch_cash_proxy_guidance_is_explicitly_nonfinancial():
    from app.services.business_quality_guidance import operating_bridge_guidance
    empty={'economic_context':{'observations':[]}}
    plain=operating_bridge_guidance({'industrial':empty})
    bank={'economic_context':{'observations':statement(accounts())}}
    scoped=operating_bridge_guidance({'industrial':empty,'financial':bank})
    assert 'operating cash less specified purchases is a proxy' in plain
    assert 'for non-financial businesses, operating cash less specified purchases is a proxy' in scoped
    assert 'industrial residual is not an economic or distribution proxy' in scoped
    assert 'for non-financial businesses' not in plain
