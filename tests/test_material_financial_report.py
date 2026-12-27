"""Reported material numbers are display-only and new-render-only."""
from copy import deepcopy

import pytest

from app.services.investor_report import verify_report_bundle, write_report_bundle
from app.services.investor_report_brief import _material_financial_block, render_telegram_brief
from app.services.investor_report_data import build_report_document
from app.services.investor_report_html import render_report_html
from app.services.investor_report_integration import attach_stock_report_context
from app.services.investor_report_material import project_material_financials
from tests.test_investor_report_data import _stock


SCOPE = 'REPORTED_CONTEXT_NOT_NEW_VALUATION_OR_DECISION'


def _sec(metric, concept, value, *, current=True, instant=False, start=None, end=None, ref=None):
    start = start or ('2026-08-31' if current else '2025-09-01')
    end = end or ('2026-11-22' if current else '2025-11-23')
    return dict(ref_id=ref or metric+('current' if current else 'prior'),
        kind='REPORTED_ABSOLUTE_CONTEXT_ONLY', as_of=end,
        observation=dict(metric=metric, semantic='us-gaap:'+concept, source_provider='sec_edgar',
            currency='USD', unit='USD', source_document_id='actual-form-identity', filing_date='2026-12-16',
            statement_basis='sec_companyfacts_entity_wide', formal_state='FORMAL', value=value,
            period_kind='instant' if instant else 'duration', period_start=end if instant else start,
            period_end=end, period_role='point_in_time' if instant else 'reported_quarter_duration',
            current_prior_role='current' if current else 'comparative'))


def _duration_proof(current, prior):
    c, p = (r['observation'] for r in (current, prior))
    return dict(kind='REPORTED_DURATION_COMPARISON_CONTEXT_ONLY', metric=c['metric'], unit=c['unit'],
        basis='SAME_FILING_SAME_REPORTED_PERIOD', source_refs=[current['ref_id'], prior['ref_id']],
        current_value=c['value'], prior_value=p['value'],
        current={k:c[k] for k in ('period_start','period_end','period_role')},
        prior={k:p[k] for k in ('period_start','period_end','period_role')})


def _core():
    c1 = _sec('cash_dividends_declared','DividendsCash',13_967_000_000)
    p1 = _sec('cash_dividends_declared','DividendsCash',577_000_000,current=False)
    c2 = _sec('cash_dividends_paid','PaymentsOfDividends',653_000_000)
    p2 = _sec('cash_dividends_paid','PaymentsOfDividends',577_000_000,current=False)
    c3 = _sec('dividends_payable_current','DividendsPayableCurrent',13_314_000_000,instant=True)
    p3 = _sec('dividends_payable_current','DividendsPayableCurrent',0,instant=True,current=False,end='2026-08-30')
    p3['observation']['reported_balance_comparison']=dict(scope='SAME_FILING_EARLIER_BALANCE_CONTEXT_ONLY',
        current_ref=c3['ref_id'], direction_eligible=False, valuation_denominator_eligible=False,
        comparison={'current_as_of':'2026-11-22','earlier_as_of':'2026-08-30'})
    return dict(ticker='A',economic_context=dict(observations=[c1,p1,c2,p2,c3,p3],
                                            relationships=[_duration_proof(c1,p1),_duration_proof(c2,p2)]))


def _project(core):
    return {r['metric']:r for r in project_material_financials(core,'A')}


def test_exact_literal_material_rows_periods_and_scope():
    core=_core(); before=deepcopy(core); rows=_project(core)
    assert rows['cash_dividends_declared']['current']['value']==13_967_000_000
    assert rows['cash_dividends_paid']['current']['value']==653_000_000
    balance=rows['dividends_payable_current']
    assert balance['current']['value']==13_314_000_000 and balance['previous']['value']==0
    assert balance['comparison_kind']=='EARLIER_REPORTED_BALANCE'
    assert balance['current']['label']=='2026-11-22' and balance['previous']['label']=='2026-08-30'
    assert all(r['scope']==SCOPE and 'change_pct' not in r and len(r['source_refs'])==2 for r in rows.values())
    assert core==before
    assert project_material_financials(core,'OTHER')==[]


@pytest.mark.parametrize('defect', ('metric_semantic','not_formal','currency','filing_date','period_role',
                                     'scope','unit','no_reference','wrong_date','duplicate_current','excerpt','bool'))
def test_invalid_or_ambiguous_current_is_omitted(defect):
    core=_core(); obs=core['economic_context']['observations']; c=obs[0]; o=c['observation']
    if defect=='metric_semantic': o['semantic']='us-gaap:PaymentsOfDividends'
    if defect=='not_formal': o['formal_state']='PROVISIONAL'
    if defect=='currency': o['currency']='KRW'
    if defect=='filing_date': o['filing_date']='2026-11-21'
    if defect=='period_role': o['period_role']=None
    if defect=='scope': o['statement_basis']='child_only'
    if defect=='unit': o['unit']='USD/share'
    if defect=='no_reference': c['ref_id']=''
    if defect=='wrong_date': c['as_of']='2026-12-27'
    if defect=='duplicate_current': obs.append(deepcopy(c))
    if defect=='excerpt': c['kind']='FILING_EXCERPT_CONTEXT_ONLY'
    if defect=='bool': o['value']=True
    assert 'cash_dividends_declared' not in _project(core)


@pytest.mark.parametrize('defect', ('wrong_accession','wrong_ref','conflicting_proof','wrong_value','missing_proof'))
def test_comparative_not_guessed_when_lineage_missing(defect):
    core=_core(); econ=core['economic_context']; p=econ['observations'][1]['observation']; proof=econ['relationships'][0]
    if defect=='wrong_accession': p['source_document_id']='other-filing'
    if defect=='wrong_ref': proof['source_refs'].reverse()
    if defect=='conflicting_proof': econ['relationships'].append(deepcopy(proof))
    if defect=='wrong_value': proof['prior_value']=None
    if defect=='missing_proof': econ['relationships'].clear()
    row=_project(core)['cash_dividends_declared']
    assert row['previous'] is None and len(row['source_refs'])==1
    assert row['current']['value']==13_967_000_000


def test_prior_balance_not_selected_by_proximity_and_multiple_duration_windows_stay_separate():
    core=_core(); econ=core['economic_context']; p=econ['observations'][5]['observation']; p['reported_balance_comparison']['comparison']['earlier_as_of']='2026-08-31'
    assert _project(core)['dividends_payable_current']['previous'] is None
    ytd=_sec('cash_dividends_paid','PaymentsOfDividends',1_000_000_000,start='2026-01-01',ref='ytd')
    ytd['observation']['period_role']='year_to_date_cumulative'
    econ['observations'].append(ytd)
    rows=[r for r in project_material_financials(core,'A') if r['metric']=='cash_dividends_paid']
    assert {r['current']['value'] for r in rows}=={653_000_000,1_000_000_000}


def _dart(metric, value, *, current=True):
    year='2026' if current else '2025'
    return dict(ref_id=metric+year, kind='REPORTED_OPERATING_CONTEXT_ONLY', as_of=year+'-09-30',
        observation=dict(metric=metric, value=value, source_document_id='same-filing', filing_date='2026-11-16',
            currency='KRW', unit='KRW', statement_basis='consolidated', semantic='reported-account-id',
            period_start=year+'-07-01', period_end=year+'-09-30', period_role='single_quarter',
            selection_version='DART_FINANCIAL_SECTOR_CONTEXT_V1', current_prior_role='current' if current else 'prior',
            source_column='thstrm_amount' if current else 'frmtrm_q_amount'))


def _ratio(subject, value):
    return dict(ref_id='cet1:'+subject,kind='DART_BUSINESS_METRIC_CONTEXT_ONLY',as_of='2026-09-30',
        observation=dict(metric='regulatory_common_equity_tier1_ratio',value=value,subject=subject,
            classification='REPORTED_TABLE_VALUE',unit='pct',source_document_id='same-filing',
            filing_date='2026-11-16',current_prior_role='current',statement_basis='business_section',
            period_start='2026-09-30',period_end='2026-09-30',period_role='point_in_time',notes=['잠정 기준 공시']))


def test_bank_consolidated_fields_and_named_subjects_do_not_mix():
    current, prior = _dart('net_interest_income',3_507_089_000_000), _dart('net_interest_income',3_336_182_000_000,current=False)
    ref1, ref2 = _ratio('group',13.72),_ratio('bank',15.48)
    core=dict(ticker='A',economic_context=dict(observations=[current,prior,ref1,ref2]))
    rows=project_material_financials(core,'A')
    assert rows[0]['current']['value']==3_507_089_000_000 and rows[0]['previous']['value']==3_336_182_000_000
    assert {(r['subject'],r['current']['value']) for r in rows[1:]}=={('group',13.72),('bank',15.48)}
    prior['observation']['statement_basis']='separate'
    assert project_material_financials(core,'A')[0]['previous'] is None
    current['observation']['statement_basis']='separate'
    assert all(r['metric']!='net_interest_income' for r in project_material_financials(core,'A'))


@pytest.mark.parametrize('previous_role', ('prior', 'historical'))
def test_bank_label_only_period_does_not_turn_into_balance_or_quarter_duration(previous_role):
    current=_ratio('bank',11.25); prior=_ratio('bank',12.49)
    for r,year in ((current,'2026'),(prior,'2025')):
        o=r['observation'];r['ref_id']='roe:'+year;r['as_of']=year+'-09-30'
        o.update(metric='bank_return_on_equity', period_role='reported_period_label_only',
            period_start=r['as_of'],period_end=r['as_of'],column_header=year+'년 3분기',
            current_prior_role='current' if year=='2026' else previous_role,
            selection_version='DART_FINANCIAL_SECTOR_CONTEXT_V1', notes=['공시상 연환산 기준'])
    core=dict(ticker='A',economic_context=dict(observations=[current,prior]))
    row,=project_material_financials(core,'A')
    assert row['subject']=='bank' and row['current']['label']=='2026년 3분기'
    assert row['previous']['label']=='2025년 3분기' and row['comparison_kind']=='EARLIER_REPORTED_LABEL'
    assert row['current']['period']['role']=='reported_period_label_only'
    assert row['notes']==['공시상 연환산 기준']
    current['observation'].pop('column_header')
    assert project_material_financials(core,'A')==[]


def test_sec_bank_context_is_explicit_and_provisions_are_separate():
    c1=_sec('net_interest_income','InterestIncomeExpenseNet',1)
    c2=_sec('loan_lease_other_loss_provision','ProvisionForLoanLeaseAndOtherLosses',2)
    c3=_sec('credit_loss_provision_reported','ProvisionForCreditLosses',3)
    core=dict(ticker='A',economic_context=dict(observations=[c1,c2,c3]))
    assert project_material_financials(core,'A')==[]
    for r in core['economic_context']['observations']:
        r['observation']['selection_version']='SEC_FINANCIAL_SECTOR_CONTEXT_V1'
    rows=project_material_financials(core,'A')
    assert {r['metric']:r['current']['value'] for r in rows}=={
        'net_interest_income':1,'loan_lease_other_loss_provision':2,'credit_loss_provision_reported':3}


@pytest.mark.parametrize('kind',('research','regular','preopen'))
def test_new_material_display_binds_to_fresh_render_and_old_messages_never_enrich(kind,tmp_path):
    messages=[_stock(chart='us')]; msg=messages[0];msg['report_row']=msg.pop('summary_row');msg['report_detail']={}
    core=_core(); context=dict(kind=kind,market='us',completed='2026-12-24',financial_contexts={'A':{'core_input':core}})
    old=deepcopy(msg); old['report_financial_pairs']=[];old['report_valuation']=[];before=deepcopy(old)
    attach_stock_report_context([old],context)
    assert old==before and 'material_financials' not in build_report_document([old],report_context=context)['stocks'][0]
    attach_stock_report_context(messages,context)
    assert msg['report_material_financials']==project_material_financials(core,'A')
    accepted=deepcopy(messages)
    if kind=='preopen':
        context['regular_messages']=accepted;context['opening_session']='2026-12-28'
        messages=[{'message_id':'A','text':'장전 원문','NO_SEND':True}]
    receipt=write_report_bundle(tmp_path,messages,report_context=context)
    assert verify_report_bundle(tmp_path,receipt,messages)==receipt
    document=build_report_document(messages,report_context=context)
    assert document['stocks'][0]['material_financials']==accepted[0]['report_material_financials']
    html=render_report_html(document);brief=render_telegram_brief(document)
    for value in ('13,967.00','653.00','13,314.00'):
        assert value in html
        assert (value in brief)==(kind!='preopen')
    assert '이전 공시 시점' in html and '합산·차감하지 않음' in html
    assert msg==accepted[0] and msg['text']=='원래 수락본 <raw> 0.003586'


def test_brief_is_bounded_and_never_uses_mixed_period_group():
    rows=list(_project(_core()).values())
    stocks=[dict(ticker='A'+str(i),status='COMPLETE',material_financials=rows) for i in range(100)]
    block=_material_financial_block(stocks)
    assert len(block.encode('utf-16-le'))//2<=480 and '종목 · 상세 HTML 참조' in block
    broken=deepcopy(stocks[:1]); broken[0]['material_financials'][1]['source_document_id']='different'
    assert _material_financial_block(broken)==''
