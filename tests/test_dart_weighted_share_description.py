"""The typed EPS note's explicit basic-weight description is a share-count witness."""
from hashlib import sha256

import pytest

from app.services.dart_eps_evidence import eps_evidence
from app.services.dart_weighted_eps import _interim_operands, weighted_trailing_eps
from tests.test_dart_weighted_eps import sample


LABEL = '기본주당이익 계산에 사용되는 가중평균 보통주식수'


def _parsed(label=LABEL, **kwargs):
    xml, proof, _, annual = sample(**kwargs)
    original = f"{kwargs.get('label', '가중평균유통보통주식수')} (단위: 주)".encode()
    xml = xml.replace(original, label.encode())
    proof = dict(proof, xml_sha256=sha256(xml).hexdigest())
    parsed = eps_evidence(xml, proof, dict(ticker=proof['ticker'], corp_code=proof['corp_code'],
                                         canonical_security_id='ordinary-ex'))['observations']
    pairs = [_interim_operands(xml.decode(), row) for row in parsed]
    return xml, proof, parsed, annual, [p for p in pairs if p]


@pytest.mark.parametrize('label', [LABEL, '기본주당이익 ' + LABEL])
def test_exact_basic_eps_weight_description_preserves_its_share_count(label):
    _, _, _, _, pairs = _parsed(label)
    assert [(p['income']['value'],p['shares']['value']) for p in pairs] == [(800,100),(400,50)]


@pytest.mark.parametrize('label', [
    '가중평균보통주식수', '기말보통주식수', '희석주당이익 계산에 사용되는 가중평균 보통주식수',
    LABEL+' (단위: 천주)', LABEL+' 예정', LABEL+' 미조정',
])
def test_generic_or_scaled_or_different_weight_description_remains_unresolved(label):
    assert not _parsed(label)[-1]


@pytest.mark.parametrize('kwargs', [dict(precision='0'),
    dict(income_fact='ProfitLossAttributableToOwnersOfParent'), dict(prior_income=300)])
def test_description_does_not_waive_exact_precision_ordinary_numerator_or_reported_ratio(kwargs):
    pairs = _parsed(**kwargs)[-1]
    if 'prior_income' in kwargs:
        assert len(pairs) == 1 and pairs[0]['period_end']=='2026-09-30'
    else:
        assert not pairs


def test_weight_description_does_not_establish_a_cross_filing_ttm_share_basis():
    xml,proof,rows,annual,pairs = _parsed()
    assert pairs
    prior = dict(annual, source=dict(proof,receipt_no='20260331000001',filing_date='2026-03-31',
        xml_sha256='c'*64,retrieved_at='2026-04-01T12:00:00+09:00'),
        denominator_basis='ANNUAL_REPORTED_WEIGHTED_SHARES')
    assert weighted_trailing_eps(xml,[],rows,source=proof,period_end='2026-09-30',
        cutoff='2026-12-01T09:00:00+09:00',separate_annual=prior) is None
