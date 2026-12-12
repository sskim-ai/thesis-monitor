"""Focused report-display boundaries; no financial/model/runtime side effects."""

from copy import deepcopy
from html.parser import HTMLParser
import unittest

try:
    from app.services.investor_report_html import render_report_html
except ModuleNotFoundError as exc:
    if exc.name != "app":
        raise
    from app.services.investor_report_html import render_report_html


class _Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.originals = []
        self._original = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "pre" and "original" in attrs.get("class", "").split():
            self._original = []

    def handle_data(self, data):
        if self._original is not None:
            self._original.append(data)

    def handle_endtag(self, tag):
        if tag == "pre" and self._original is not None:
            self.originals.append("".join(self._original))
            self._original = None


def _fixture():
    return {
        "version": "investor-report-v1", "market": "kr", "kind": "regular",
        "completed": "2026-12-11", "NO_SEND": True,
        "market_data": {
            "regime": "BROAD_RISK_OFF", "regime_label": "시장 전반 위험 회피",
            "indices": [{"label": "KOSPI", "value": 5064.32, "unit": "index", "change_pct": -5.36, "observed_date": "2026-12-11"}],
            "auxiliary": [{"label": "보조 지표", "value": None, "change_pct": 0}],
            "sectors": [{"universe": "KOSPI", "top": [{"label": "상대 강세", "change_pct": -.48}], "bottom": [{"label": "상대 약세", "change_pct": -6.64}]}],
            "flows": [{"universe": "KOSPI", "participant": "외국인", "value": -100000000, "unit": "KRW", "display_value": -1, "display_unit": "억원", "observed_date": "2026-12-11", "exchange_basis": "KRX_NXT_INTEGRATED"}],
            "breadth": [{"universe": "관측 범위", "up": 3, "flat": 1, "down": 6, "scope": "공급자 집계 대상"}],
            "fx": [{"label": "원/달러", "value": 1327.7, "unit": "KRW", "change_pct": None, "observed_date": "2026-12-11"}],
            "rates": [{"label": "미국 10년", "value": 4.93, "unit": "pct", "change_bp": 1, "observed_date": "2026-12-10"}],
            "night_futures": [{"label": "코스피200 2027년 3월물", "value": 789, "unit": "points", "change_pct": -.7671990944535279, "session_start_at": "2026-12-11T18:00:00+09:00", "session_end_at": "2026-12-12T06:00:00+09:00", "comparison_reason": "SAME_CONTRACT_PREVIOUS_NIGHT_CLOSE_VERIFIED"}],
            "interpretation": {"breadth_state": "부분 집계 · 거래소 전체 범위와 구분"},
        },
        "stocks": [{
            "ticker": "123456", "name": "표본 기업", "decision_basis_session": "2026-12-11",
            "axes": {"overall": "BUY", "valuation": "BURDENSOME", "new_buyer": "ATTRACTIVE", "entry": "WAIT", "holder": "REVIEW"},
            "action_text": "기업·가격 확인 대기 · 중간 장벽 역할 확인",
            "limitations": ["월봉 지표 부분 사용", "목표 도달 전 중간 장벽"],
            "prices": {"current": 101500, "current_text": "101,500원", "currency": "KRW", "support": {"low": 96675, "high": 101125, "label": "96,675원–101,125원"}, "invalidation": {"value": 88810}, "target": {"value": 101546}, "rr": .003586, "rr2_text": "미산출", "chart_available": True, "barriers": [{"low": 101600, "high": 102000, "timeframe": "weekly", "role": "ROLE_TRANSITION_UNCONFIRMED"}], "reference_date": "2026-12-11", "price_basis": "adjusted_close"},
            "valuation": [{"label": "PBR", "value": .38, "unit": "배", "display": "PBR 0.38배 · 공시 자본 음수 · 참조 전용", "reference_only": True, "note": "공급자 스냅샷 · 차트 기준가격과 별도"}, {"label": "fPER(FY1)", "value": None, "display": "FY1 주당이익 정보 미확보", "eligible": None}],
            "financial_pairs": [{"label": "기본 EPS", "metric": "basic_eps", "unit": "KRW/share", "basis": "CFS", "previous": {"value": 398, "period": {"start": "2025-07-01", "end": "2025-09-30"}}, "current": {"value": -209, "period": {"start": "2026-07-01", "end": "2026-09-30"}}, "note": "공시 주당 수치 · 분모 적격성 별도"}],
            "reasons": {"business": {"text": "수락된 사업 판단", "refs": ["fact:123"]}},
            "sections": [{"section": "가치평가", "label": "가정", "text": "수락된 가정·반대 근거", "source_ref": "fact:456"}],
        }],
        "original_messages": [{"message_id": "MARKET_KR", "text": "시장 원문\n부호 -5.36% · +0.00%"}, {"message_id": "123456", "text": "보존 원문 <tag> & \"주당\"\n기본 EPS\n"}],
    }


class InvestorReportHTMLTests(unittest.TestCase):
    def test_originals_round_trip_and_input_unchanged(self):
        document = _fixture(); before = deepcopy(document)
        parser = _Document(); parser.feed(render_report_html(document))
        self.assertEqual(parser.originals, [m["text"] for m in document["original_messages"]])
        self.assertEqual(document, before)

    def test_model_text_is_not_executable_html(self):
        document = _fixture()
        attack = '</title><script>alert("x")</script><img src=x onerror=alert(1)>'
        document["stocks"][0]["name"] = attack
        document["stocks"][0]["ticker"] = '\"><svg onload=alert(1)>'
        document["stocks"][0]["reasons"]["business"]["text"] = attack
        document["original_messages"][1]["text"] = attack
        html = render_report_html(document)
        parser = _Document(); parser.feed(html)
        self.assertEqual(sum(tag == "script" for tag, _ in parser.tags), 1)
        self.assertFalse(any(tag == "img" for tag, _ in parser.tags))
        self.assertFalse(any(any(k.startswith('on') for k in attrs) for _, attrs in parser.tags))
        self.assertEqual(parser.originals[-1], attack)

    def test_self_contained_assets_and_valid_local_anchors(self):
        parser = _Document(); parser.feed(render_report_html(_fixture()))
        ids = [attrs["id"] for _, attrs in parser.tags if "id" in attrs]
        self.assertEqual(len(ids), len(set(ids)))
        for _, attrs in parser.tags:
            self.assertNotIn("src", attrs)
            if "href" in attrs:
                self.assertTrue(attrs["href"].startswith("#"))
                self.assertIn(attrs["href"][1:], ids)

    def test_five_axes_do_not_promote_attractive_to_entry(self):
        html = render_report_html(_fixture())
        for label in ("기업 방향", "현재 가치 부담", "경제적 신규 매력", "현재 진입 행동", "기업 기준 보유 판단"):
            self.assertIn(label, html)
        self.assertIn('pill neg">BURDENSOME', html)
        self.assertIn('pill pos">ATTRACTIVE', html)
        self.assertIn('pill neutral">진입 대기', html)
        self.assertIn("기업·가격 확인 대기", html)

    def test_zero_and_missing_changes_are_distinct(self):
        html = render_report_html(_fixture())
        self.assertIn("+0.00%", html)
        self.assertIn("비교 자료 미확보", html)
        self.assertIn("+1.00bp", html)
        self.assertNotIn("+1.00%", html)

    def test_all_negative_sector_ranking_uses_signed_common_axis(self):
        html = render_report_html(_fixture())
        self.assertIn("상대 강세 TOP3", html)
        self.assertIn("-0.48%", html)
        self.assertIn('class="fall" style="--w:50.00000%;--x:0.00000%"', html)
        self.assertIn('class="fall" style="--w:3.61446%;--x:46.38554%"', html)

    def test_flows_display_scale_and_futures_basis_remain_explicit(self):
        html = render_report_html(_fixture())
        self.assertIn("-1 억원", html)
        self.assertIn("KRX·NXT 통합", html)
        self.assertIn("동일 계약 직전 야간 종가 대비", html)
        self.assertIn("12/11 18:00–12/12 06:00 KST", html)

    def test_restricted_chart_never_draws_from_close_alone(self):
        document = _fixture()
        document["stocks"][0]["prices"]["chart_available"] = False
        html = render_report_html(document)
        self.assertNotIn('<svg class="report-price-map"', html)
        self.assertIn("101,500원", html)

    def test_tiny_rr_and_barrier_preserved(self):
        html = render_report_html(_fixture())
        self.assertIn("0.01배 미만", html)
        self.assertIn('class="map-barrier"', html)
        self.assertIn("역할 전환 미확정", html)
        zero = _fixture(); zero["stocks"][0]["prices"]["rr"] = 0
        self.assertIn("0.00배", render_report_html(zero))

    def test_financial_basis_period_and_negative_bar_retained(self):
        html = render_report_html(_fixture())
        self.assertIn("기본 EPS", html)
        self.assertNotIn("희석 EPS", html)
        self.assertIn("2025-07-01 ~ 2025-09-30", html)
        self.assertIn("2026-07-01 ~ 2026-09-30", html)
        self.assertIn("-209 원/주", html)
        self.assertIn('class="v2-fin-track signed"', html)
        self.assertIn("수락된 가정·반대 근거", html)

    def test_reference_only_qualification_stays_with_metric(self):
        html = render_report_html(_fixture())
        self.assertIn("참고값 · 가치평가 근거에서 제외", html)
        self.assertIn("공시 자본 음수 · 참조 전용", html)
        self.assertIn("공급자 스냅샷 · 차트 기준가격과 별도", html)

    def test_preopen_retained_decision_basis_and_originals(self):
        document = _fixture(); document["kind"] = "preopen"
        document["regular_original_messages"] = [{"message_id": "OLD", "text": "기존 정규 원문"}]
        html = render_report_html(document)
        self.assertIn("정규 판단 재사용 · 진입 행동", html)
        self.assertIn("판단 기준 2026-12-11", html)
        self.assertIn("재사용한 정규 판단 원문", html)
        parser = _Document(); parser.feed(html)
        self.assertEqual(parser.originals[-1], "기존 정규 원문")

    def test_document_version_required(self):
        with self.assertRaises(TypeError):
            render_report_html([])
        with self.assertRaises(ValueError):
            render_report_html({"version": "unknown"})

    def test_ratios_and_scaled_financial_numbers_have_bounded_precision(self):
        document = _fixture()
        document['stocks'][0]['valuation'][0]['value'] = .37506
        pair = document['stocks'][0]['financial_pairs'][0]
        pair['metric'] = 'revenue'; pair['label'] = '매출액'
        pair['current'].update(display_value=12345.6789012, display_unit='억원')
        html = render_report_html(document)
        self.assertIn('0.38 배', html)
        self.assertNotIn('0.37506', html)
        self.assertIn('12,345.68 억원', html)
        self.assertNotIn('12345.6789012', html)

    def test_financial_primary_is_distinct_metrics_latest_reported_period(self):
        document = _fixture()
        pairs = []
        template = document['stocks'][0]['financial_pairs'][0]
        for metric, label in [('revenue', '매출액'), ('operating_income', '영업이익'), ('basic_eps', '기본 EPS'), ('operating_cash_flow', '영업현금흐름')]:
            for start in ['2026-01-01', '2026-07-01']:
                pair = deepcopy(template); pair.update(metric=metric, label=label)
                pair['current']['period'] = {'start':start,'end':'2026-09-30'}
                pairs.append(pair)
        document['stocks'][0]['financial_pairs'] = pairs
        html = render_report_html(document)
        first, rest = html.split('<details class="report-fin-more">',1)
        self.assertEqual(first.count('class="v2-fin-tile"'),4)
        self.assertEqual(rest.count('class="v2-fin-tile"'),4)
        self.assertEqual(first.count('2026-07-01 ~ 2026-09-30'),4)
        self.assertIn('실적 비교 더보기 · 4개', html)

    def test_preopen_quote_uses_only_confirmed_assessment(self):
        document = _fixture(); document['kind']='preopen'
        stock = document['stocks'][0]
        stock['opening_assessment']={'confirmed':False,'state':'가격 미확인','action':'정규 판단 참조','value':999999,'base_is_current':True}
        stock['opening_observation']=None
        html=render_report_html(document)
        self.assertIn('장전 실제 가격 미확인',html)
        self.assertNotIn('999,999',html)
        observation={'confirmed':True,'value':100000,'currency':'KRW','close_change_pct':-.5,'synthetic_price':True,'observed_at':'2026-12-12T07:30:00+09:00'}
        stock['opening_observation']=observation
        stock['opening_assessment']={**observation,'state':'가격 관측','action':'정규 판단 참조'}
        html=render_report_html(document)
        self.assertIn('합성 장전 가격 · 시험',html)
        self.assertIn('100,000 원',html)
        self.assertIn('-0.50%',html)

    def test_review_now_and_participant_labels(self):
        document = _fixture()
        document['stocks'][0]['axes']['entry']='REVIEW_NOW'
        document['market_data']['flows'][0]['participant']='retail'
        html=render_report_html(document)
        self.assertIn('pill pos">신규 검토',html)
        self.assertIn('scope="col">개인',html)

    def test_opening_future_is_separate_from_completed_night(self):
        document=_fixture(); document['kind']='preopen'
        document['market_data']['opening_capture_status']='METADATA_NOT_INCLUDED'
        document['market_data']['opening_futures']=[{'label':'장전 고정계약 선물','value':123,'unit':'points','observation_timestamp':'2026-12-11T08:35:00-05:00','scope':'OPENING_SELECTED_OBSERVATION','change_pct':None}]
        html=render_report_html(document)
        self.assertIn('국내 야간선물',html)
        self.assertIn('장전 선물 관측',html)
        self.assertIn('동일 계약 비교 미확보',html)
        self.assertIn('장전 확인 관측',html)
        self.assertIn('장전 수치 구조화 자료 미포함 · 장전 원문 참조',html)

    def test_change_only_card_does_not_display_missing_level_as_headline(self):
        document=_fixture()
        document['market_data']['auxiliary']=[{'label':'대형주','universe':'KOSPI','value':None,'change_pct':-5.62}]
        html=render_report_html(document)
        card=html.split('KOSPI · 대형주</span>',1)[1].split('</div>',1)[0]
        self.assertIn('<b class="fall">-5.62%</b>',card)
        self.assertNotIn('미확보',card)

    def test_auxiliary_display_preserves_order_and_all_values_with_three_visible(self):
        document=_fixture()
        document['market_data']['auxiliary']=[{'label':f'관측{n}','value':None,'change_pct':n-7} for n in range(14)]
        html=render_report_html(document)
        before,after=html.split('<details class="report-aux-more">',1)
        self.assertIn('관측2</span>',before)
        self.assertNotIn('관측3</span>',before)
        self.assertIn('시장 보조지표 더보기 · 11개',html)
        for n in range(3,14):self.assertIn(f'관측{n}</span>',after)
        self.assertLess(after.index('관측3</span>'),after.index('관측13</span>'))

    def test_market_precision_confidence_and_unit_labels(self):
        document=_fixture();document['market_data']['confidence']='HIGH'
        document['market_data']['indices'][0].update(value=642.2508,unit='USD',provider='kiwoom_rest')
        document['stocks'][0]['financial_pairs'][0]['unit']='USD/shares'
        html=render_report_html(document)
        self.assertIn('642.25 USD',html)
        self.assertNotIn('642.2508',html)
        self.assertIn('확신도 높음',html)
        self.assertIn('키움 · 관측',html)
        self.assertIn('USD/주',html)


if __name__ == '__main__':
    unittest.main()
