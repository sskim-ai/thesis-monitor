"""Fictional method proposals and explicit gaps retain the existing owner."""
from copy import deepcopy
import socket
import sqlite3

import pytest

from app.services import integrated_investment_decision as integrated
from app.services import valuation_method_owner as methods
from app.services.model_subject_partition import ResponseValidationError
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import BOOK, FY1
from tests.test_integrated_investment_decision import business_fixture, business_proposal


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('method guidance tests forbid network and operating databases')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def prepare(tmp_path):
    session, _ = business_fixture(tmp_path)
    source_before = deepcopy(session.fresh_stocks)
    prepared = integrated.prepare_business_valuation(session, 'SYN_A')
    assert session.fresh_stocks == source_before
    assert prepared['schema'] == methods.review_schema(prepared['inputs'])
    session.integrated_valuation_inputs['SYN_A'] = prepared['inputs']
    return session, prepared


def test_supported_fictional_book_method_can_compile_when_other_family_is_missing(tmp_path):
    session, prepared = prepare(tmp_path)
    prompt = prepared['prompt']
    assert 'denominator availability' in prompt and 'No proposal quota applies' in prompt
    assert 'earnings normalization' in prompt and 'period/share-basis comparison' in prompt
    assert 'Do not invent peers' in prompt
    visible = prepared['model_context']
    assert visible['scope'] == 'BUSINESS_ASSUMPTIONS_WITHOUT_MARKET_PRICE'
    assert {row['method_id']: row['state'] for row in visible['methods']} == {
        FY1: 'UNAVAILABLE', BOOK: 'PROPOSAL_REVIEW_REQUIRED'}
    raw = business_proposal(prepared['inputs'])
    before = deepcopy(raw)
    result = integrated.validate_business_valuation(session, 'SYN_A', raw,
        core_output_sha256=digest('fictional-core'))
    candidate, = result['catalog']['candidates']
    assert candidate['method_id'] == BOOK
    assert candidate['assumptions']['kind'] == 'MODEL_ASSUMPTION'
    assert candidate['calculation']['prices'] == {'low': 3.2, 'base': 4.0, 'high': 4.8}
    assert candidate['price_target_authorized'] is False
    audit = {row['method_id']: row for row in result['method_review_audit']}
    assert audit[FY1]['state'] == 'SOURCE_UNAVAILABLE'
    assert audit[BOOK]['state'] == 'PROPOSAL_COMPILED'
    assert raw == before


def test_owned_denominator_can_still_have_a_specific_reasoned_nonproposal(tmp_path):
    session, prepared = prepare(tmp_path)
    denominator, = prepared['inputs']['denominators']
    reason = ('공시 보통주 장부가 분모는 있다. 사업 수익의 개선과 투자 회수의 불확실성이 '
              '함께 제시됐으나 재투자 후 지속 자기자본수익률을 뒷받침할 근거가 부족하다. '
              '회수 실적과 같은 기간의 자본 수익성을 확인하면 방법을 재검토한다.')
    refs = [denominator['ref_id'], *[row['ref_id'] for row in prepared['inputs']['evidence']]]
    raw = {BOOK: {'not_proposed': {'reason_code': 'INSUFFICIENT_EVIDENCE',
                                  'rationale': reason, 'evidence_refs': refs}}}
    result = integrated.validate_business_valuation(session, 'SYN_A', raw,
        core_output_sha256=digest('fictional-core'))
    assert not result['catalog']['candidates'] and not result['catalog']['excluded']
    assert result['raw_reviews'] == raw
    audit = {row['method_id']: row for row in result['method_review_audit']}
    assert audit[BOOK] == {'method_id': BOOK, 'state': 'INSUFFICIENT_EVIDENCE',
                           'rationale': reason, 'evidence_refs': refs}
    assert audit[FY1]['state'] == 'SOURCE_UNAVAILABLE'


def test_guidance_does_not_add_unavailable_review_branches_or_reason_codes(tmp_path):
    session, prepared = prepare(tmp_path)
    assert set(prepared['schema']['properties']) == {BOOK}
    raw = business_proposal(prepared['inputs'])
    raw[FY1] = {'not_proposed': {'reason_code': 'DENOMINATOR_MISSING',
                                'rationale': '자료가 없어 기다린다.', 'evidence_refs': []}}
    with pytest.raises(ResponseValidationError, match='integrated_business_valuation_output_shape'):
        integrated.validate_business_valuation(session, 'SYN_A', raw,
            core_output_sha256=digest('fictional-core'))
