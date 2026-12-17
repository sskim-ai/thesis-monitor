"""New preferences are decisions about admitted scenarios only."""
from copy import deepcopy

import pytest
from app.services import valuation_method_owner as owner
from app.services.detailed_stock_message_v2 import _method_scenario_row
from app.services.integrated_investment_decision import _valuation_observation_refs
from app.services.investor_display import METHOD_REVIEW_DISPLAY_REVISION
from app.services.investor_report import verify_report_bundle, write_report_bundle
from app.services.unified_snapshot_contract import digest
from tests.test_conditional_eps_factors import staged_case
from tests.test_multi_source_valuation_owner import selection_for


def test_link_only_visible_cited_business_aliases_never_rehydrate_hidden_source():
    sem = staged_case()
    obs = sem['economic_context']['observations']
    expected = {'source-business:' + digest(row):row['ref_id'] for row in obs}
    assert _valuation_observation_refs(sem) == expected
    copy = deepcopy(sem)
    copy['economic_context']['observations'] = [dict(obs[0], text='changed'),obs[1],obs[1]]
    assert not _valuation_observation_refs(copy)
    copy['economic_context']['observations'] = obs
    copy['valuation_method_catalog'] = dict(candidates=[],method_review_audit=[
        dict(state='INSUFFICIENT_EVIDENCE', evidence_refs=[next(iter(expected)),'unowned'])])
    assert _valuation_observation_refs(copy) == {next(iter(expected)):obs[0]['ref_id']}


@pytest.mark.parametrize('boundary', ['low','base','high'])
def test_explicit_boundary_is_not_a_buy_signal(boundary):
    sem = staged_case()
    choice = dict(selection_for(sem), boundary=boundary)
    value = owner.projection(sem, dict(method_scenario_review=choice))
    assert value['preferred_value'] == value['prices'][boundary]
    assert not value['action_authority'] and value['existing_entry_checks_retained']
    assert value['comparison']['entry_condition_met'] is None
    assert '경제적 선호 상한' in owner.presentation_lines(value, compact=True)[0]
    with pytest.raises(ValueError, match='selection_counterevidence'):
        owner.accept_selection(dict(choice, counterevidence_refs=[]), sem)


def test_range_is_allowed_without_preference_and_has_specific_detail_in_synthetic_html(tmp_path):
    sem = staged_case()
    reason = '현금 회수 지연이 남아 범위만 채택하고 매출채권 회전이 회복되면 선호 경계를 재검토한다.'
    choice = dict(selection_for(sem, state='VALUE_RANGE_ONLY'), rationale=reason)
    output = dict(method_scenario_review=choice)
    projection = owner.projection(sem,output)
    assert projection['preferred_value'] is None
    assert '선호가 미선택' in owner.presentation_lines(projection,compact=True)[0]
    row = _method_scenario_row(sem,output,display_revision=METHOD_REVIEW_DISPLAY_REVISION)
    assert '범위만 채택한 이유' in row.text and '경제적 선호 상한' not in row.text
    assert sum('calculation.conditional_eps' in k for k in row.numeric_registry_keys)==3
    messages = [dict(message_id=sem['ticker'], text=row.text,
        report_row=dict(status='COMPLETE', valuation_history_policy='CURRENT_MULTIPLES_ONLY_V1'),
        report_detail=dict(sections=[row.model_dump(mode='json')]))]
    folder=tmp_path/'fictional'
    receipt=write_report_bundle(folder,messages,report_context=dict(
        market='us',kind='research', generation='synthetic-eps', completed='2026-12-17'))
    assert verify_report_bundle(folder,receipt,messages) == receipt
    html = (folder / receipt['files']['html']['path']).read_text()
    assert reason in html and '조건부 EPS' in html and '현재가 비교 보류' in html
