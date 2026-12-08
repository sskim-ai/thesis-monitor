from hashlib import sha256
from decimal import Decimal
from datetime import date
import pytest

from app.services.dart_eps_evidence import eps_evidence
from app.services.dart_weighted_eps import weighted_trailing_eps
from app.services.detailed_stock_message_v2 import _official_value_line
from tests.test_dart_business_report import table, td, th
from tests.test_dart_eps_evidence import ORDINARY, raw_section


def sample(*, weight_prior=50, prior_income=400, fy_income=1800, income_fact='ProfitLossAttributableToOrdinaryEquityHoldersOfParentEntity',
           precision='INF', unit='원', label='가중평균유통보통주식수', share_class=ORDINARY):
    def cell(val, concept, ctx, digits):
        return td(str(val), f'ACODE="ifrs-full_{concept}" ACONTEXT="{ctx}{share_class}" ADECIMAL="{digits}"')
    prefix = ['CFY2026dTQA', 'PFY2025dTQA']
    rows = [
        [th('구분'), th('당분기누적'), th('전분기누적')],
        [td(f'보통주 귀속 당기순손익 (단위: {unit})'),
         *[cell(v, income_fact, c, '0') for v,c in zip([800, prior_income], prefix)]],
        [td(f'{label} (단위: 주)'),
         *[cell(v, 'WeightedAverageShares', c, precision) for v,c in zip([100, weight_prior], prefix)]],
        [td('보통주 기본주당순이익(단위: 원)'),
         *[cell(v, 'BasicEarningsLossPerShare', c, 'INF') for v,c in zip([8,8],prefix)]],
    ]
    xml = raw_section(table(rows),'3. 연결재무제표 주석')
    proof = dict(corp_code='12345678', ticker='EXAMPLE', report_code='11014', receipt_no='20261113000001',
                 filing_date='2026-11-13',xml_name='e.xml',zip_sha256='a'*64,xml_sha256=sha256(xml).hexdigest())
    bound=eps_evidence(xml,proof,dict(corp_code=proof['corp_code'],ticker=proof['ticker'],
                                      canonical_security_id='ordinary-ex'))['observations']
    annual=dict(period_start='2025-01-01',period_end='2025-12-31',value=fy_income,weighted_shares=100,
        reported_eps=18, subject_class='ORDINARY', line=1,weight_line=2,eps_line=3,
        current_and_prior_same_share_basis=True,denominator_basis='EXPLICIT_SHARES_USED_FOR_PERIOD_EPS')
    return xml,proof,bound,annual


def calculate(*args, cutoff='2026-12-01'):
    xml,proof,rows,annual=args
    return weighted_trailing_eps(xml,[annual],rows,source=proof,period_end='2026-09-30',cutoff=cutoff)


def test_trailing_ordinary_earnings_and_exact_share_days_when_share_weights_differ():
    result,cells=calculate(*sample())
    # The disclosed as-adjusted FY and current 9m use 100. The prior 9m used 50.
    # Treasury changes may alter weights. No basis from an unrelated current BPS is needed.
    days=(date(2026,10,1)-date(2026,1,1)).days
    share_days=365*100 + days*100 - days*50
    assert result['value']==float(Decimal(1800+800-400)*365/share_days)
    assert result['operands']['weighted_share_days']==share_days
    assert result['period_start']=='2025-10-01' and result['period_end']=='2026-09-30'
    assert len(cells)==6 and {c['unit'] for c in cells}=={'KRW','shares'}
    assert (sum(c['metric']=='weighted_average_shares' for c in cells),
            sum(c['metric']=='ordinary_attributable_profit' for c in cells))==(3,3)
    line=_official_value_line(dict(family='PER', **result,denominator=True,
        provider='opendart',quote=90,quote_label='종가',quote_session='2026-12-01',simple_multiple=2.0))
    assert '최근 12개월' in line and '연간' not in line


@pytest.mark.parametrize('invalid', [
    dict(precision='0'), dict(income_fact='ProfitLossAttributableToOwnersOfParent',
                            share_class=ORDINARY.split('_ifrs-full_ClassesOfShareCapitalAxis')[0]), dict(unit='천원'),
    dict(share_class=ORDINARY.replace('OrdinarySharesMember','PreferredSharesMember')),
    dict(label='기말 보통주식수'), dict(fy_income=1000), dict(prior_income=300),
])
def test_forbidden_period_operands_and_precision(invalid):
    assert calculate(*sample(**invalid)) is None


def test_parent_profit_requires_fy_corroboration_and_actual_current_ordinary_income():
    xml, proof, obs, annual=sample()
    annual.update(subject_class='PARENT',current_parent_income=800)
    assert calculate(xml,proof,obs,annual) is None
    # The annual producer issued this corroboration from the same fiscal
    # dividend table. No current book/closing share operand is an EPS input.
    annual['fiscal_dividend_corroboration'] = {'term':'제6기','other_class_lines':[12]}
    assert calculate(xml,proof,obs,annual) is None
    annual['fiscal_common_paid_in_capital'] = {'capital_line': 9, 'par_line': 17}
    assert calculate(xml,proof,obs,annual)[0]['qualified']
    assert calculate(xml,proof,obs,dict(annual,current_parent_income=850)) is None
    assert calculate(xml,proof,obs,dict(annual,current_and_prior_same_share_basis=False)) is None
    assert calculate(xml,proof,obs,annual,cutoff='2026-11-01') is None


def test_dates_and_fixed_applied_share_denominator_must_match_the_current_period():
    xml, proof, obs, annual=sample()
    for updates in (dict(period_end='2025-11-30'),dict(period_start='2025-04-01'),
                    dict(weighted_shares=90, reported_eps=20),dict(period_end='2024-12-31')):
        assert calculate(xml,proof,obs,dict(annual,**updates)) is None


@pytest.mark.parametrize('ticker,corp_code', [('781231','12345678'),('781232','76543210')])
def test_weighted_eps_uses_the_reported_non_december_fiscal_calendar(ticker, corp_code):
    xml, proof, _, annual = sample()
    xml = (xml.replace(b'20260101', b'20251001').replace(b'20260930', b'20260630')
           .replace(b'12345678', corp_code.encode()))
    proof = dict(proof,ticker=ticker,corp_code=corp_code,receipt_no='20260814000001',
                 filing_date='2026-08-14',xml_sha256=sha256(xml).hexdigest())
    parsed = eps_evidence(xml,proof,dict(ticker=ticker,corp_code=corp_code,
                                        canonical_security_id='ordinary-'+ticker))['observations']
    annual = dict(annual,period_start='2024-10-01',period_end='2025-09-30')
    result, cells = weighted_trailing_eps(xml,[annual],parsed,source=proof,
        period_end='2026-06-30',cutoff='2026-08-15')
    assert (result['period_start'],result['period_end']) == ('2025-07-01','2026-06-30')
    assert {cell['period_start'] for cell in cells} == {'2024-10-01','2025-10-01'}
    assert result['operands']['ordinary_profit_krw']==2200
    assert weighted_trailing_eps(xml,[dict(annual,period_start='2025-01-01',period_end='2025-12-31')],
        parsed,source=proof,period_end='2026-06-30',cutoff='2026-08-15') is None


def test_independent_fy_operand_requires_a_comparative_share_basis_and_cutoff():
    from hashlib import sha256

    xml, proof, rows, annual = sample()
    prior = dict(annual, source=dict(proof, receipt_no='20260331000001', filing_date='2026-03-31',
                  xml_sha256='a'*64, retrieved_at='2026-04-01T12:00:00+09:00'),
                  denominator_basis='ANNUAL_REPORTED_WEIGHTED_SHARES')

    def replay(document, observations, current, other=prior):
        return weighted_trailing_eps(document, [], observations, source=current,
            period_end='2026-09-30', cutoff='2026-12-01T09:00:00+09:00', separate_annual=other)

    assert not replay(xml,rows,proof)
    disclosure = ('<P>전기 연간 및 당분기 보통주 기본주당이익에 동일한 보통주 기준을 적용하였습니다.</P>'
                  '</SECTION-2>').encode()
    new_xml = xml.replace(b'</SECTION-2></SECTION-1></BODY>',disclosure+b'</SECTION-1></BODY>')
    new_proof = dict(proof, xml_sha256=sha256(new_xml).hexdigest())
    new_rows = eps_evidence(new_xml,new_proof,dict(corp_code=proof['corp_code'],ticker=proof['ticker'],
        canonical_security_id='ordinary-ex'))['observations']
    result, operands = replay(new_xml,new_rows,new_proof)
    assert result['qualified']
    assert [r['annual_evidence']['source']['receipt_no'] for r in operands if 'annual_evidence' in r] == ['20260331000001']*2
    for updates in (dict(filing_date='2026-12-02'), dict(corp_code='87654321')):
        assert not replay(new_xml,new_rows,new_proof,dict(prior,source=dict(prior['source'],**updates)))


def test_reads_annual_ordinary_weight_and_signed_income_without_dividend_disclosure():
    from app.services.dart_weighted_eps import annual_weighted_operands

    rows = [[th('구분'), th('당기')],
            [td('보통주 귀속 손익 (단위: 원)'), td('(1,800)', f'ACODE="ifrs-full_ProfitLossAttributableToOrdinaryEquityHoldersOfParentEntity" ACONTEXT="CFY2025dFY{ORDINARY}" ADECIMAL="INF"')],
            [td('가중평균 유통보통주식수 (단위: 주)'), td('100', f'ACODE="ifrs-full_WeightedAverageShares" ACONTEXT="CFY2025dFY{ORDINARY}" ADECIMAL="INF"')],
            [td('보통주 기본주당손실 (단위: 원)'), td('(18)', f'ACODE="ifrs-full_BasicEarningsLossPerShare" ACONTEXT="CFY2025dFY{ORDINARY}" ADECIMAL="INF"')]]
    xml = raw_section(table(rows), '3. 연결재무제표 주석').replace(b'11013', b'11011').replace(
        b'20260930', b'20251231').replace(b'20260101', b'20250101').replace('분기보고서'.encode(), '사업보고서'.encode())
    src = dict(corp_code='12345678',ticker='EXAMPLE',filing_date='2026-03-31',report_code='11011',
        receipt_no='20260331000001',xml_name='example.xml',zip_sha256='1'*64,xml_sha256=sha256(xml).hexdigest())
    parsed = eps_evidence(xml,src,dict(corp_code=src['corp_code'],ticker=src['ticker'],canonical_security_id='ordinary-ex'))
    selected = annual_weighted_operands(xml,parsed['observations'],src)
    assert (selected['value'],selected['weighted_shares'],selected['period_end']) == (-1800,100,'2025-12-31')


@pytest.mark.parametrize('member,headline,income,weight,eps,unit,precision,expected', [
    (ORDINARY, '보통주', '1,800','1,000,000','1,800','백만원','-6',1_800_000_000),
    (ORDINARY, '보통주', '1,800','1,000,000','1,800','백만원','0',None),
    (ORDINARY, '우선주', '1,800','1,000,000','1,800','백만원','-6',None),
    (ORDINARY, '보통주', '1,800','1,000,000','1,000','백만원','-6',None),
    (ORDINARY.split('_ifrs-full_ClassesOfShareCapitalAxis')[0] +
        '_ifrs-full_ClassesOfOrdinarySharesAxis_entity12345678_OrdinarySharesByTypeMember',
        '누적', '1,800','100','18','원','0',1800),
    (ORDINARY.split('_ifrs-full_ClassesOfShareCapitalAxis')[0] +
        '_ifrs-full_ClassesOfOrdinarySharesAxis_entity12345678_OrdinarySharesByTypeMember',
        '누적', '1,800','100','18','달러','0',None),
])
def test_annual_eps_note_requires_class_scaled_currency_and_published_ratio(member,headline,income,weight,eps,unit,precision,expected):
    from app.services.dart_weighted_eps import annual_weighted_operands

    def f(value, concept, accuracy):
        return td(value, f'ACODE="ifrs-full_{concept}" ACONTEXT="CFY2025dFY{member}" ADECIMAL="{accuracy}"')

    rows = [
        [th(''), th(''), th(headline)],
        [td('기본주당이익', 'ROWSPAN="2"'), td('지배기업소유주지분순이익 (①)'),
         f(income, 'ProfitLossAttributableToOwnersOfParent', precision)],
        [td('가중평균유통주식수 (②)'), f(weight, 'WeightedAverageShares', 'INF')],
        [td(''), td('기본주당순이익 (①÷②) (단위: 원)'), f(eps, 'BasicEarningsLossPerShare', 'INF')],
    ]
    data = '<TABLE-GROUP>' + table([[td('당기'), td(f'(단위: {unit})')]]) + table(rows) + '</TABLE-GROUP>'
    xml = raw_section(data,'3. 연결재무제표 주석').replace(b'11013', b'11011').replace(
        b'20260930', b'20251231').replace(b'20260101', b'20250101').replace('분기보고서'.encode(), '사업보고서'.encode())
    src = dict(corp_code='12345678',ticker='EXAMPLE',filing_date='2026-03-31',report_code='11011',
        receipt_no='20260331000001',xml_name='example.xml',zip_sha256='1'*64,xml_sha256=sha256(xml).hexdigest())
    evidence = eps_evidence(xml,src,dict(corp_code=src['corp_code'],ticker=src['ticker'],canonical_security_id='ordinary-ex'))
    selected = annual_weighted_operands(xml,evidence['observations'],src)
    if expected is None:
        assert selected is None
    else:
        assert selected['value'] == expected and selected['weighted_shares'] == int(weight.replace(',',''))
        assert selected['reported_income']['column'] == 3
