from copy import deepcopy
import pytest

from app.services import reported_earnings_context as earnings, valuation_method_owner as owner
from tests.test_conditional_eps_factors import staged_case
from tests.test_f04_reported_earnings_context import RAW
from app.services.integrated_business_core import _reference_valuation_copies
from app.services.unified_snapshot_contract import digest


@pytest.mark.parametrize('mutation', ['duplicate', 'changed', 'removed'])
def test_candidate_uses_only_exact_visible_original_evidence(mutation):
    sem = staged_case()
    obs = sem['economic_context']['observations']
    assert sem['valuation_method_catalog']['candidates']
    if mutation == 'duplicate':
        obs.extend(deepcopy(obs))
    elif mutation == 'changed':
        for row in obs:
            row['text'] = 'altered'
    else:
        obs.clear()
    with pytest.raises(ValueError, match='valuation_method_visible_catalog_changed'):
        owner.verify_semantic(sem)
    _, updated = owner._b2_catalog(sem['valuation_method_owner'], sem)
    assert not updated['candidates']


def test_dart_cash_refs_and_both_expense_spellings_never_sum_balances():
    metrics = ('selling_general_admin_expense', 'selling_general_administrative_expense',
               'inventory','operating_assets_liabilities_adjustment','operating_cashflow',
               'intangible_cash_acquisition','ppe_capex_cash_outflow')
    ec = dict(observations=[dict(kind='REPORTED_ABSOLUTE_CONTEXT_ONLY', ref_id=str(i),
             observation=dict(metric=m)) for i,m in enumerate(metrics)])
    before = deepcopy(ec)
    idx = earnings.with_earnings_reference_index(ec)
    assert before == ec
    s = idx[earnings.INDEX_KEY]['component_refs']
    assert s['OPERATING_EXPENSE_COMPONENTS'] == ['0','1']
    assert s['OPERATING_BALANCES']==['2'] and s['OPERATING_BALANCE_CHANGES']==['3']
    assert s['CASH_GENERATION']==['4'] and s['REINVESTMENT_OUTFLOWS']==['5','6']


def test_kr_operating_duplicates_require_the_same_valuation_reference():
    row=dict(ref_id='row',kind='REPORTED_OPERATING_CONTEXT_ONLY',
             observation=dict(selection_version=earnings.DART_VERSION,metric='other_gains',value=25))
    item=dict(ref_id='source-business:'+digest(row),observation=deepcopy(row),source_refs=['row'])
    mismatch=deepcopy(item)
    mismatch['observation']['observation']['value']=99
    ctx=dict(economic_context=dict(observations=[row]),valuation_assumptions=dict(evidence=[item,mismatch]))
    _reference_valuation_copies(ctx)
    assert 'observation' not in item and 'observation' in mismatch


@pytest.mark.parametrize('concept,metric', [
    ('dart_OtherGains','other_gains'),('dart_OtherLosses','other_losses'),
    ('ifrs-full_ShareOfProfitLossOfAssociatesAndJointVenturesAccountedForUsingEquityMethod',
     'equity_method_profit_loss')])
def test_exact_dart_components_keep_signed_pair_and_omit_unpaired(concept,metric):
    sample=next(iter(RAW.values()))
    row=deepcopy(next(r for r in sample['rows'] if r['account_id'].lower()=='ifrs-full_profitlossbeforetax'))
    row.update(account_id=concept,account_nm='테스트',thstrm_amount='-21',frmtrm_q_amount='5')
    def use(r):
        return earnings.dart_observations(sample['plan_excerpt'],sample['filing'],[r],sample['raw_sha256'])
    selected=use(row)
    assert [(v['observation']['metric'],v['observation']['value']) for v in selected]==[(metric,-21),(metric,5)]
    assert all(v['numeric_registry_entry']['registered'] and
               v['observation']['valuation_or_recurring_profit_eligible'] is False for v in selected)
    assert not use(dict(row,frmtrm_q_amount=''))
    assert not use(dict(row,account_id='Company_'+concept))
    assert not use(dict(row,fs_div='OFS'))
