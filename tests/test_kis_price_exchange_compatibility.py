"""Offline selected KIS market-label compatibility; all inputs synthetic."""
from copy import deepcopy

import pytest

from app.services.selected_kis_sources import build_plan, validate_plan
from scripts import kis_current_fy1_owner as owner
from scripts import kr8_kis_integration as integration
from scripts.kis_fy1_semantic_owner import SemanticGap
from tests.test_kis_current_fy1_owner import ASOF, CODE, price_inputs, owned_actions
from tests.test_kis_exact_action_guard import docs


@pytest.mark.parametrize('exchange', ['KRX', 'KOSPI', 'KOSDAQ'])
def test_selected_plan_price_receipt_and_action_plan_agree(exchange):
    inputs = price_inputs()
    reference = owner.price_receipt(**inputs)
    inputs['security'].update(exchange=exchange, corp_code='00123456')
    security_before = deepcopy(inputs['security'])
    plan = build_plan(generation='SYNTHETIC-SELECTED-KIS', as_of=ASOF,
                      securities={CODE: inputs['security']}, static_hashes={},
                      plan_derived_http=True)
    assert validate_plan(plan) == (CODE,)
    assert integration._subjects(plan) == (CODE,)
    close = owner.price_receipt(**inputs)
    owner.validate_price_receipt(close, **inputs)
    # Receipt remains canonical KRX; do not rewrite original security or schema.
    assert close == reference
    assert close['market'] == 'KRX'
    assert inputs['security'] == security_before
    assert plan['securities'][CODE]['exchange'] == exchange
    # Do not skip corporate-action verification just because the price qualifies.
    unavailable = owner.current_fper(inputs['eps'], close, None)
    assert unavailable['state'] == 'UNAVAILABLE_CORPORATE_ACTION_SOURCE_INCOMPLETE'
    assert unavailable['value'] is None
    action_plan = integration.action_plan(
        [dict(security_code=CODE, eps=inputs['eps'], price=close)], docs(),
        selected_subjects=plan['subjects'], continuation_max=plan['action_continuation_max'])
    assert len(action_plan['requests']) == len(integration.action.VARIANTS)
    assert all(row['params']['SHT_CD'] == CODE for row in action_plan['requests'])
    # Only a separate, synthetic action-clear receipt permits the arithmetic.
    actions = owned_actions(close)
    result = owner.current_fper(inputs['eps'], close, actions)
    assert result['state'] == 'QUALIFIED' and result['display_value'] == '3.33'
    owner.validate_current_fper(result, inputs['eps'], close, actions)


@pytest.mark.parametrize('exchange', ['NYSE', 'NASDAQ', 'KONEX', 'UNKNOWN', 'kospi', '', None, 0, ['KRX']])
def test_unknown_or_unapproved_exchange_remains_rejected(exchange):
    inputs = price_inputs()
    inputs['security']['exchange'] = exchange
    with pytest.raises(SemanticGap, match='PRICE_SECURITY_CURRENCY_GAP'):
        owner.price_receipt(**inputs)


@pytest.mark.parametrize('exchange', ['KOSPI', 'KOSDAQ'])
@pytest.mark.parametrize('field,value', [('ticker', '654321'), ('currency', 'USD'),
    ('standard_code', 'KR7654321007'), ('canonical_security_id', '')])
def test_alias_does_not_relax_security_identity(exchange, field, value):
    inputs = price_inputs()
    inputs['security'].update(exchange=exchange)
    inputs['security'][field] = value
    with pytest.raises(SemanticGap, match='PRICE_SECURITY_CURRENCY_GAP'):
        owner.price_receipt(**inputs)


@pytest.mark.parametrize('exchange', ['KOSPI', 'KOSDAQ'])
@pytest.mark.parametrize('key,value', [('FID_ORG_ADJ_PRC', '1'), ('FID_INPUT_ISCD', '654321'),
    ('FID_COND_MRKT_DIV_CODE', 'UN')])
def test_alias_does_not_relax_wire_price_basis(exchange, key, value):
    inputs = price_inputs()
    inputs['security'].update(exchange=exchange)
    inputs['receipt']['request']['params'][key] = value
    with pytest.raises(SemanticGap, match='SOURCE_RECEIPT_BINDING_GAP'):
        owner.price_receipt(**inputs)
