"""Stored source reuse. A reporting pointer or estimate never supplies a fair price."""
from datetime import date

import pytest
from app.providers.base import RawEvent
from app.services.event_classifier import classify_event
from app.services.dart_business_report import parse_dart_business_report
from scripts import kis_output3_protocol_owner as p
from tests.test_kis_output3_protocol_owner import fixture, qualify, ev
from tests.test_dart_business_report import report
from tests.test_filing_evidence_coverage import selected, text


@pytest.mark.parametrize("idx", [0, 1])
def test_next_estimate_reuses_qualified_eps_row_with_non_december_fiscal_year(idx):
    f = fixture()
    code = f['codes'][idx]
    eps = qualify(f, code)['eps']
    col = p.following_eps(f['sources'][code], eps)
    assert col['column'] == 5 and col['row_index'] == eps['row_index']
    ctx = p.following_context(eps, col)
    assert ctx['value'] == '900' and ctx['period'] == '2025.09E'
    assert ctx['use'] == 'VALUATION_CONTEXT_ONLY' and eps['value'] == '600'
    assert p.following_eps(f['sources'][f['codes'][1-idx]], eps) is None
    with pytest.raises(p.SemanticGap):
        p.following_context(eps, dict(col, raw='100'))


@pytest.mark.parametrize("bad", ["", "NaN", "n/a", None])
def test_bad_next_cell_has_no_effect_on_fy1(bad):
    f = fixture()
    code = f['codes'][0]
    eps = qualify(f, code)['eps']
    body = f['sources'][code].payload()
    body['output3'][eps['row_index']]['data5'] = bad
    source = ev(body)
    owner = p.sealed({k: v for k, v in dict(eps, estimate_sha256=source.sha256).items() if k != 'receipt_sha256'})
    assert p.following_eps(source, owner) is None
    assert p.following_eps(source, {'state': 'UNAVAILABLE'}) is None


def capital(paragraph):
    extra = ('<SECTION-1><TITLE>III. 재무에 관한 사항</TITLE><SECTION-2><TITLE>6. 배당에 관한 사항</TITLE>'
             f'<P>{paragraph}</P></SECTION-2></SECTION-1>')
    result = parse_dart_business_report(report('', after=extra), corp_code='12345678',
                                        report_code='11014', revenue_periods=[])
    return [r for r in result['texts'] if r['scope'] == 'capital_allocation']


def test_pointer_is_not_execution_and_keeps_split_date():
    row, = capital('<SPAN>당사의 주주환원정책은 2</SPAN>\n<A REFNO="ref">024년 공시를</A> 참고하시기 바랍니다.')
    assert '2024년' in row['excerpt'] and row['classification'] == 'DISCLOSURE_LIMIT'


def test_plan_vs_retirement_and_unrelated_value_phrase():
    rows = capital('당사는 2026년 4월 자기주식을 전량 소각하였습니다. 당사는 향후 배당정책을 재검토할 계획입니다.')
    assert {r['classification'] for r in rows} == {'COMPANY_REPORTED_OBSERVATION','MANAGEMENT_OUTLOOK_OR_ESTIMATE'}
    assert not capital('당사는 합병을 통한 기업가치 제고를 목적으로 추진하고 있습니다.')


def test_us_filing_repurchase_evidence():
    assert 'repurchased' in text(selected('<p>We repurchased shares of our common stock under our existing authorization.</p>'))


@pytest.mark.parametrize("title,kind", [('기업가치 제고 계획','capital_allocation'),('자사주소각 결정','share_retirement')])
def test_stored_event_topics(title, kind):
    event = RawEvent(ticker='EX', company_name='Example', date=date(2026, 6, 8), source='Company IR',
                     provider='test', title=title, url='https://example.com', summary=title, keywords=[])
    assert classify_event(event) == kind
