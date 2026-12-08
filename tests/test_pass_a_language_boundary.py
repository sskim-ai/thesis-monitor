"""Regression and adversarial cases for business nouns in the price-blind A pass."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.services.pass_a_language_validation import scan_pass_a_output


def scan(text):
    return scan_pass_a_output({"classifications": {"ANY": {"archetype_rationale": text}}})


@pytest.mark.parametrize("text", [
    "누적 영업현금 유입과 보유자 예치금 감소에 따른 재무현금 유출은 구분해야 한다.",
    "토큰 보유자의 상환권과 회사의 지급의무는 구분한다.",
    "계약 보유자에게 보험금 지급의무가 있다.",
    "Stablecoin holder deposits and reserve income are distinct cash-flow sources.",
    "Policyholders' claims and premiums explain the insurance liability.",
    "Shareholder equity increased while bondholder payments decreased.",
    "Technical capabilities and technical expertise support the product business.",
    "Technical barriers to entry and technical support services sustain the franchise.",
    "기술적 경쟁력과 기술적 진입 장벽이 사업 확장성을 뒷받침한다.",
    "기술적 역량과 기술적 차별화의 수익 기여는 추가 확인이 필요하다.",
    "Biotechnical product development requires substantial investment.",
])
def test_business_role_occurrences_are_not_trading_advice(text):
    assert scan(text)["status"] == "PASS"


@pytest.mark.parametrize("text, token", [
    ("현재가와 기술적 진입가를 함께 봅니다.", "현재가"),
    ("current price supports the archetype", "current price"),
    ("The CURRENT   PRICE justifies entry.", "current price"),
    ("The price target supports the classification.", "price target"),
    ("목표가 도달을 전제로 분류한다.", "목표가"),
    ("holders should sell the stock", "holder"),
    ("existing shareholders should add to their position", "holder"),
    ("기존 보유자는 매도해야 한다.", "보유자"),
    ("토큰 보유자는 주식을 추가 매수해야 한다.", "보유자"),
    ("technical entry is attractive", "technical"),
    ("technical support at the price level improved", "technical"),
    ("기술적 진입 가능성이 높다.", "기술적"),
    ("technical analysis supports the archetype", "technical analysis"),
    ("new buyers should wait", "new buyer"),
    ("진입 범위가 매력적이다.", "진입 범위"),
])
def test_price_timing_and_investor_instructions_still_fail(text, token):
    result = scan(text)
    assert result["status"] == "FAIL"
    assert token in {hit["token"] for hit in result["hits"]}


@pytest.mark.parametrize("text", [
    "보유자 예치금은 줄었다. 기존 보유자는 매도해야 한다.",
    "토큰 보유자의 상환권을 설명하지만 신규 매수도 추천한다.",
    "Holder deposits fell; holders should sell the stock.",
    "Technical expertise improves products, but technical entry is attractive.",
    "기술적 경쟁력은 좋고 기술적 진입가도 매력적이다.",
    "보유자 예치금이 줄었으므로 매도 권고한다.",
    "Holder deposits fell; recommend selling the stock.",
    "Technical expertise improved, so investors should buy shares.",
])
def test_business_exception_does_not_exempt_another_occurrence(text):
    result = scan(text)
    assert result["status"] == "FAIL"
    assert result["business_role_mentions"]


def test_retained_crcl_response_is_rechecked_without_rewriting_a_byte():
    raw = (Path(__file__).parent / "fixtures" / "crcl_20261208_pass_a_response.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "76280ccb18736e84b7a7111643d3935760e553453d7513ad4852c1958d6209c0"
    output = json.loads(raw)
    result = scan_pass_a_output(output)
    assert result["status"] == "PASS"
    assert result["hits"] == []
    assert result["business_role_mentions"] == [{
        "path": "$output.classifications.CRCL.archetype_rationale", "token": "보유자",
    }]
    assert set(output["classifications"]) == {"CORZ", "CPNG", "CRCL"}


def test_production_owner_uses_the_contextual_scan():
    from app.services.canonical_monitoring_helpers import pass_a_output_leak_scan

    output = {"classifications": {"ABC": {"archetype_rationale": "보유자 예치금을 영업수익으로 보지 않는다."}}}
    assert pass_a_output_leak_scan(output) == scan_pass_a_output(output)


def test_each_ticker_has_independent_diagnostics():
    output = {"classifications": {
        "ABC": {"archetype_rationale": "holder deposits are a liability"},
        "XYZ": {"archetype_rationale": "holders should sell"},
    }}
    result = scan_pass_a_output(output)
    assert result["hits"] == [{"path": "$output.classifications.XYZ.archetype_rationale", "token": "holder"}]
    assert result["business_role_mentions"] == [{"path": "$output.classifications.ABC.archetype_rationale", "token": "holder"}]
