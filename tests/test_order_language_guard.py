"""Corporate vocabulary must survive while actual execution language still fails."""
from copy import deepcopy

import pytest

from app.services.accepted_calibration_message_service import (
    AcceptedCalibrationRenderError,
    calibration_render,
    digest,
)
from app.services.order_language_guard import ORDER_LANGUAGE
from tests.test_accepted_decision_v2_runtime import _packet
from tests.test_m12ds_r4_r1_production_calibration import plan_for


@pytest.mark.parametrize("text", [
    "연결 단일분기 매출·영업이익 증가와 영업이익률 상승을 하나의 주문 실행·수익성 개선으로 평가한다.",
    "시장가 주식매각 계약만으로 실제 희석을 단정할 수 없다.",
    "시장가 주식매각(ATM) 계약의 공시와 실제 발행은 구분한다.",
    "회사의 고객 주문 실행 능력과 납기 준수는 영업 성과의 관찰 대상이다.",
    "수주 이행과 주문 실행의 개선이 수익성을 뒷받침한다.",
    "시장가치 평가와 지정가격 계약이 기업 실적에 미치는 영향을 살핀다.",
    "The at-the-market share-sale agreement does not prove actual dilution.",
    "Commercial order execution improved alongside operating profitability.",
    "시장가 주식매각 계약을 통한 조달 가능성은 있지만 투자자에게 거래를 지시하지 않는다.",
])
def test_corporate_activity_and_disclosure_are_not_trade_instructions(text):
    assert ORDER_LANGUAGE.search(text) is None


@pytest.mark.parametrize("text", [
    "시장가로 매수하세요.",
    "지정가 매도",
    "시장가 매수",
    "시장가 로 매수",
    "지정가  로  매도",
    "시장가로 사십시오.",
    "시장가로 주식을 매수하세요.",
    "시장가로 10주 사세요.",
    "시장가로 10주를 사세요.",
    "지정가로 3주를 파세요.",
    "지금 시장가 주문으로 전량 매수하고 기대한다.",
    "매수 주문이 적절합니다.",
    "매도 주문을 제출한다.",
    "주문 실행하세요.",
    "주문을 실행하라.",
    "주문을 지금 실행해 주세요.",
    "주문을 실행하십시오.",
    "주문 실행하겠습니다.",
    "주문 실행하시기 바랍니다.",
    "주문 실행할 것.",
    "지금 주문 실행",
    "주문 실행",
    "증권사 계좌에서 주문 실행을 시작한다.",
    "전량 매도",
    "포지션 크기를 늘린다.",
    "매수하십시오.",
    "청산해 주세요.",
    "BUY NOW",
    "sell now",
    "Place a market order.",
    "Execute your limit order.",
    "Submit a sell order.",
    "BUY AT MARKET",
    "Sell with a limit order.",
    "Increase position size.",
    "시장가 주식매각 계약만으로 실제 희석을 단정할 수 없다. 시장가로 매수하세요.",
    "주문 실행·수익성 개선이 있었다. 투자자도 주문 실행하세요.",
])
def test_explicit_trading_language_remains_rejected(text):
    assert ORDER_LANGUAGE.search(text) is not None


def _with_reason(field, text):
    packet = _packet()
    plan = plan_for(packet)
    decision = deepcopy(plan.decision)
    decision[field] = text
    receipt = dict(plan.acceptance, decision_sha256=digest(decision))
    return packet, plan.model_copy(update={
        "decision": decision,
        "acceptance": receipt,
        "acceptance_sha256": digest(receipt),
    })


@pytest.mark.parametrize("field,text", [
    ("overall_reason", "주문 실행·수익성 개선을 확인했다."),
    ("holder_reason", "시장가 주식매각 계약만으로 실제 희석을 단정할 수 없다."),
    ("new_buyer_reason", "시장가 주식매각 계약과 실제 발행을 구분하며 확인을 기다린다."),
])
def test_accepted_renderer_preserves_descriptive_text(field, text):
    packet, plan = _with_reason(field, text)
    rendered = calibration_render(packet, plan)
    assert rendered.validation.valid
    assert text in rendered.text


def test_rejection_diagnostics_name_field_and_rule_without_model_text():
    packet, plan = _with_reason("holder_reason", "개인 문맥은 비공개다. 시장가로 매수하세요.")
    with pytest.raises(AcceptedCalibrationRenderError) as failure:
        calibration_render(packet, plan)
    assert failure.value.code == "ACCEPTED_CALIBRATION_RENDER_INVALID"
    assert failure.value.diagnostics == {"fields": [{"field": "holder_reason", "rule": "TRADE_INSTRUCTION"}]}
    assert "개인 문맥" not in repr(failure.value.diagnostics)
    assert "매수하세요" not in str(failure.value)


def test_all_stage_owners_share_the_same_guard():
    from app.services.accepted_decision_v2_service import _ORDER_LANGUAGE as accepted
    from app.services.cross_market_decision_engine_service import _ORDER_LANGUAGE as core
    from app.services.preconfirmation_decision_v2_service import _ORDER_LANGUAGE as preconfirmation

    assert accepted is core is preconfirmation is ORDER_LANGUAGE
