import pytest

from test_dart_business_report import table, td, th
from test_dart_eps_evidence import extract


def annual_summary(*, title='가. 요약연결재무정보', note=None, unit='원', period='2025.01.01~2025.12.31',
                   value='(2,000)', metric='보통주 기본주당순손실', eps='(20)', before_note=''):
    if note is None:
        note = '보통주 기본주당순손실(제7기 3분기, 제6기)은 유통보통주식수 100주를 적용하여 산정하였습니다.'
    rows = [
        [th('구분'), th('제7기 3분기'), th('제6기')],
        [td('기간'), td('2026.01.01~2026.09.30'), td(period)],
        [td('보통주에 귀속되는 당기순손실'), td('800'), td(value)],
        [td(metric), td('8'), td(eps)],
    ]
    body = ('<P>' + title + '</P>' + table([[td(f'(단위: {unit})')]]) + table(rows)
            + before_note + table([[td(note)]]))
    return extract(body, '1. 요약재무정보')['annual_operands']


def test_explicit_annual_dated_ordinary_profit_and_share_basis():
    row, = annual_summary()
    assert (row['value'], row['weighted_shares'], row['reported_eps']) == (-2000, 100, -20)
    assert row['period_start'] == '2025-01-01'
    assert row['period_end'] == '2025-12-31'
    assert row['subject_class'] == 'ORDINARY'
    assert row['weight_line'] >= row['line']
    assert row['current_parent_income'] == 800
    assert row['current_and_prior_same_share_basis'] is True
    [other] = annual_summary(note='제6기 및 제7기 3분기의 보통주 기본주당순손실은 가중평균유통보통주식수 100주를 사용하여 계산했습니다.')
    assert other['weighted_shares'] == 100


@pytest.mark.parametrize('changed', [
    dict(note='기본주당순손실(제6기 3분기)은 유통보통주식수 100주를 적용하여 산정하였습니다.'),
    dict(note='기말 유통보통주식수는 100주입니다. 제6기 기본주당순손실은 공시하였습니다.'),
    dict(note='제6기 기본주당순손실은 우선주 전환을 가정한 유통보통주식수 100주를 적용하여 산정하였습니다.'),
    dict(note='제6기 기본주당순손실은 유통보통주식수 100주를 적용하여 산정할 예정입니다.'),
    dict(unit='백만원'), dict(period='2025.04.01~2025.12.31'), dict(title='나. 요약별도재무정보'),
    dict(before_note='<P>다른 사업부의 주식에 관한 주석</P>'),
    dict(note='보통주 기본주당순손실(제6기)은 유통보통주식수 100주를 적용하여 산정하였습니다.'),
    dict(note='보통주 기본주당순손실(제7기 3분기, 제6기)은 유통보통주식수 90주와 유통보통주식수 100주를 적용하여 산정하였습니다.'),
    dict(eps='(17)'), dict(metric='보통주 계속영업기본주당순손실'),
])
def test_rejects_unlinked_scope_period_scale_or_rounded_quotient(changed):
    assert annual_summary(**changed) == []


def test_parent_income_requires_same_fiscal_term_common_cash_and_noncommon_claims():
    from app.services.dart_eps_evidence import _parent_eps_corroboration

    row = dict(period_end='2025-12-31', fiscal_term='제6기', weighted_shares=1000000,
               value=17000000, reported_eps=17)
    def corroborate(values, other=''):
        section = ('<SECTION-1><TITLE>III. 재무에 관한 사항</TITLE><SECTION-2><TITLE>6. 배당에 관한 사항</TITLE>'
                   + table(values) + '</SECTION-2>' + other + '</SECTION-1>')
        return _parent_eps_corroboration(section, row, lambda n: 1)
    def cells(*values):
        return [td(value) for value in values]
    data = [cells('계정', '주식종류', '제6기'), cells('(연결)당기순이익(백만원)', '', '17'),
            cells('(연결)주당순이익(원)', '', '17'), cells('현금배당금총액(백만원)', '', '3'),
            cells('주식배당금총액(백만원)', '', '-'), cells('주당현금배당금(원)', '보통주', '3'),
            cells('주당현금배당금(원)', '우선주', '-'), cells('주당주식배당(주)', '보통주', '0'),
            cells('주당주식배당(주)', '우선주', '-')]
    assert corroborate(data)['total_cash_krw'] == 3000000
    assert not corroborate(data[:-1])
    assert not corroborate(data[:-1]+[cells('주당주식배당(주)', '우선주', '1')])
    assert not corroborate([cells('제6기'), cells('현금배당금총액(백만원)'), cells('주당현금배당금(원)')])
    hybrid = ('<SECTION-2><TITLE>2. 연결재무제표</TITLE><TABLE><TR><TD>신종자본증권</TD>'
              '<TE ACODE="dart_HybridBonds" ACONTEXT="PFY2025eFY_ifrs-full_ConsolidatedMember">50</TE>'
              '</TR></TABLE></SECTION-2>')
    assert not corroborate(data, hybrid)
