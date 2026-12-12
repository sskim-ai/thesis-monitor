"""F06 display boundary: explicit scope, full reasons, truthful small RR."""
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services import detailed_stock_message_v2 as detail
from app.services.investor_display import FINAL_DISPLAY_REVISION, REFINED_DISPLAY_REVISION
from app.services.judgment_price_scope_display import PREFIX
from app.services.regular_summary_compact import _common_notices_v7, render_v7
from app.services.regular_summary_presentation import REGULAR_ACTION_SUMMARY_V7
from app.services.rr_display import precise_rr_display
from app.services.unified_snapshot_contract import digest
from tests.test_regular_summary_v4 import cohort, checked


@pytest.mark.parametrize('value,expected', [
    ('0', '0.00배'), ('0.003586', '0.01배 미만'), ('0.009', '0.01배 미만'),
    ('0.01', '0.01배'), ('1.994', '1.99배'), ('1.999', '2배 미만'),
    ('2', '2.00배'), ('2.01', '2.01배'), ('-0.003', '-0.01배 초과(음수)'),
])
def test_rr_boundaries_do_not_turn_positive_into_zero_or_subtwo_into_two(value, expected):
    assert precise_rr_display(Decimal(value)) == expected


def test_registered_rr_detail_and_sensitivity_opt_in_keep_numeric_provenance():
    ticker, session, ref = 'SYNTHETIC', '2026-12-11', 'chart:test:scenario'
    scenario = dict(reference_price=100, invalidation=90, current_target=100.03586,
        current_rr=.003586, band_rr=.009, band_target=100.03586, rr2_ceiling_inward=93.34,
        possible_current_barrier=100.03, chart_only=True, classification='poor_chase',
        possible_current_barrier_basis=dict(timeframe='daily', role_basis='ROLE_TRANSITION_UNCONFIRMED',
            zone_low=100.03, zone_high=100.035))
    fact = dict(fact_id=ref, fact_type='chart_support_zone', ticker=ticker, as_of_date=session,
                fields=dict(currency='USD', entry_scenario=scenario))
    keys = ['reference_price', 'invalidation', 'current_target', 'current_rr', 'band_rr',
        'band_target', 'rr2_ceiling_inward', 'possible_current_barrier',
        'possible_current_barrier_basis.zone_low', 'possible_current_barrier_basis.zone_high']
    registry = []
    for key in keys:
        value = scenario
        for part in key.split('.'):
            value = value[part]
        registry.append(dict(fact_id=ref, field_path='fields.entry_scenario.' + key,
            registered=True, prose_allowed=True, unit='x' if key in {'current_rr', 'band_rr'} else 'USD', value=value))
    source = dict(packet=dict(stocks=[dict(ticker=ticker, fact_catalog=[fact], numeric_registry=registry)]),
        source_graph={ref: dict(ticker=ticker, fact_sha256=digest(fact))})
    original = deepcopy(source)
    base, packet = SimpleNamespace(source_stock=source), SimpleNamespace(ticker=ticker, market='us')
    assessment = SimpleNamespace(scenario=dict(scenario, as_of=session, evidence_ref='canonical:' + ref), quality='SUPPORTED')
    old = detail._entry_scenario_row(packet, base, assessment, session, economic_review=True)
    new = detail._entry_scenario_row(packet, base, assessment, session, economic_review=True, precise_rr=True)
    assert '손익비 0.00배' in old.text and '손익비 0.01배 미만' in new.text
    assert '중간값 RR 0.01배 미만' in new.text
    assert '중간 관찰 장벽 기준 RR 민감도 0.01배 미만' in new.text
    assert new.numeric_registry_keys == old.numeric_registry_keys
    assert new.source_hashes == old.source_hashes
    assert source == original


def _summary_case(revision):
    details, market, args = cohort(count=3, version=REGULAR_ACTION_SUMMARY_V7)
    context = args['regular_context']
    context['market_view']['display_revision'] = revision
    common = (PREFIX + '공급자 배수(PER·PBR)는 제공값 기준으로 해석 · '
              '표시 완료종가와 제공 배수의 가격 기준 동등성 미확인 · 현재 진입은 별도 가격·손익비 판단')
    unique = common.replace('PER·PBR', 'fPER(FY1)').replace('표시 완료종가와', '완료종가 미확보·')
    for i, message in enumerate(details):
        message['text'] = common if i < 2 else unique
        message['content_sha256'] = digest(message['text'])
        ticker = message['message_id']
        stock = context['stocks'][ticker]
        stock['holder_reason'] = dict(text='보유 지속과 선제 축소의 장단점을 비교한다. ' * 10 + '비중 과다는 재검토 조건이다.',
                                    path='decision/holder_reason', refs=['holder-ref'])
        stock['material_risks'] = [dict(text='수요 둔화는 해당 기업의 마진을 압박한다.', refs=['risk-ref'])]
    details[-1]['summary_row']['economic_method']['method_review_audit'][0]['state'] = 'PROPOSAL_EXCLUDED'
    details[-1]['summary_row']['economic_method']['method_review_audit'][0]['reasons'] = ['ACTUAL_SPECIFIC_REASON']
    return details, market, args, common, unique


def test_summary_scopes_identical_notices_once_and_keeps_every_full_judgment():
    details, market, args, common, unique = _summary_case(FINAL_DISPLAY_REVISION)
    before = deepcopy((details, args))
    result = checked(details, market, args)
    text = result['text']
    assert text.index('신규·보유 인덱스') < text.index('시장 ·')
    assert text.count(common) == 1 and common + ' · 적용: S00, S01' in text
    assert text.count(unique) == 1 and unique + ' · 적용:' not in text
    assert 'ACTUAL_SPECIFIC_REASON' in text.split('S02 · $10.00')[-1]
    for stock in args['regular_context']['stocks'].values():
        assert stock['economic_reason']['text'] in text
        assert stock['holder_reason']['text'] in text
    assert text.count('수요 둔화는 해당 기업의 마진을 압박한다.') == 3
    assert text.count('선택 지지 무효화선 $8.00') == 3
    assert (details, args) == before
    prior_details, prior_market, prior_args, _, _ = _summary_case(REFINED_DISPLAY_REVISION)
    old = checked(prior_details, prior_market, prior_args)
    assert old['text'].count(common) == 2
    assert '공통 자료 안내' not in old['text']
    assert old['text'].index('시장 ·') < old['text'].index('신규·보유 인덱스')


def test_common_notices_do_not_move_model_reasons_or_conditional_value():
    details, _, args, _, _ = _summary_case(FINAL_DISPLAY_REVISION)
    rows = [m['summary_row'] for m in details]
    stocks = args['regular_context']['stocks']
    common, omitted = _common_notices_v7(rows, stocks, args['regular_context']['names'])
    text = '\n'.join(common)
    assert '보유 지속과 선제 축소' not in text and '수요 둔화' not in text
    assert all('경제 판단 ·' not in line and '조건부 가치 ·' not in line for line in common)
    assert 'S02' not in next(line for line in common if line.startswith('독립 방법 ·'))
