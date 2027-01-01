"""The fresh CORE cost reference is optional and has no evidence authority."""

from copy import deepcopy

import pytest

from app.services import integrated_investment_decision as decision
from tests.test_multi_source_valuation_owner import admitted_view, integrated_session


@pytest.mark.parametrize('scope,present', [
    ('DATED_FINANCIAL_CONDITIONS_NOT_SESSION_DIRECTION', True),
    ('SESSION_DIRECTION', False),
])
def test_capital_cost_context_does_not_change_existing_valuation_authority(scope, present):
    view, security, _ = admitted_view('finnhub')
    session = integrated_session(view, security)
    session.multi_source_valuation = True
    ticker = view.ticker
    before = decision.prepare_business_valuation(session, ticker)
    assert 'capital_cost_context' not in before['inputs']
    selected = session.projected[session.market]
    day = selected['packet']['assessment_date']
    selected['context'] = dict(market='US', assessment_date=day,
        session_context=dict(latest_completed_regular_session_date=day),
        macro_context={'market:nominal_yield:DGS10': dict(
            series_code='DGS10', provider='fred', scope=scope,
            publication_state='LATEST_PUBLISHED_VERIFIED', observation_date=day,
            values=dict(level_pct=dict(unit='pct', value=4.1)),
            current_price=999, required_return=999, direction='UP',
        )})
    original = deepcopy(session.projected)
    after = decision.prepare_business_valuation(session, ticker)
    assert session.projected == original
    assert after['schema'] == before['schema']
    if not present:
        assert after == before
        return
    value = after['model_context'].pop('capital_cost_context')
    assert value == {'scope': 'VALUATION_CONTEXT_ONLY', 'rows': [
        dict(series='DGS10', provider='fred', currency='USD', observation_date=day,
             publication_state='LATEST_PUBLISHED_VERIFIED', level_pct=4.1),
    ]}
    assert after['model_context'] == before['model_context']
    decision._verify(after['inputs'], 'capital_cost_context_receipt_drift')
    assert after['inputs']['receipt_sha256'] != before['inputs']['receipt_sha256']
    excluded = {'capital_cost_context','receipt_sha256'}
    assert {k:v for k,v in after['inputs'].items() if k not in excluded} == {
        k:v for k,v in before['inputs'].items() if k not in excluded}
