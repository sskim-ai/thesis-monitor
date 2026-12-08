import pytest

from app.services.dart_business_report import parse_dart_business_report


def table(rows):
    return "<TABLE>" + "".join("<TR>" + "".join(row) + "</TR>" for row in rows) + "</TABLE>"


def td(text, attrs=""):
    return f"<TD {attrs}>{text}</TD>"


def th(text, attrs=""):
    return f"<TH {attrs}>{text}</TH>"


def report(content, after="", end="20260930"):
    return f'''<DOCUMENT><DOCUMENT-NAME ACODE="11013">분기보고서</DOCUMENT-NAME>
<COMPANY-NAME AREGCIK="12345678">시험기업</COMPANY-NAME><BODY><COVER>
<P>제 7 기</P><TU AUNIT="PERIODFROM" AUNITVALUE="20260101"></TU>
<TU AUNIT="PERIODTO" AUNITVALUE="{end}"></TU></COVER>
<SECTION-1><TITLE>II. 사업의 내용</TITLE><SECTION-2><TITLE>1. 사업의 개요</TITLE>
{content}</SECTION-2></SECTION-1>{after}</BODY></DOCUMENT>'''.encode()


def parse(body):
    return parse_dart_business_report(body, corp_code="12345678", report_code="11014")


def sales(unit="백만원", value="(1,230)", extra=""):
    return ("<P>사업부문별 누적 연결 매출 세부내역은 다음과 같습니다.</P>"
            + table([[td("(단위 : " + unit + ")")]]) + table([
                [th("구분", 'ROWSPAN="2"'), th("제7기 3분기", 'COLSPAN="2"'), th("제6기", 'ROWSPAN="2"')],
                [th("금액"), th("비중(%)")],
                [td("시험사업"), td(value), td("17.2"), td("9021")],
                [td("합계"), td("7081"), td("100"), td("50000")],
            ]) + extra)


def test_merged_headers_unit_sibling_negative_and_prior_annual():
    d = parse(report(sales()))
    assert [(r["metric"], r["value"], r["unit"], r["unit_scale"], r["scope"], r["subject"]) for r in d["numbers"]] == [
        ("business_revenue", -1230, "KRW", 10**6, "consolidated", "시험사업"),
        ("business_revenue_share", 17.2, "pct", 1, "consolidated", "시험사업"),
    ]
    assert all((r["period_role"], r["period_start"], r["period_end"]) ==
               ("report_to_date", "2026-01-01", "2026-09-30") for r in d["numbers"])


@pytest.mark.parametrize("amount", ["", "-", "미확정", "산출 중", "1,23", "12%"])
def test_missing_or_malformed_number_is_never_backfilled(amount):
    rows = parse(report(sales(value=amount)))["numbers"]
    assert [r["metric"] for r in rows] == ["business_revenue_share"]


def test_mixed_currency_and_unitless_amount_rejected():
    for unit in ("원, USD", "수량", ""):
        assert all(r["metric"] != "business_revenue" for r in parse(report(sales(unit)))["numbers"])


def test_unrelated_units_are_never_inherited_after_an_intervening_data_table():
    data = sales().replace(table([[td("(단위 : 백만원)")]]),
                           table([[td("(단위 : 백만원)")]]) + table([[td("다른 표"), td("완료")]]))
    assert not parse(report(data))["numbers"]


def test_fiscal_identity_period_and_no_dtd():
    run = report(sales())
    for body in (run.replace(b"12345678", b"00000000"), run.replace(b"20260930", b"20260630"),
                 b'<!DOCTYPE foo SYSTEM "file:///absent">' + run):
        with pytest.raises(ValueError):
            parse(body)


def test_irregular_text_and_malformed_table_do_not_hide_following_scoped_notes():
    bad = "<P>R&D 역량과 <성장요인>에 힘입어 사업부 매출이 성장했습니다.</P>"
    bad += "<TABLE><TR><TD>의미가 없는 깨진 행</TABLE>" + sales()
    notes = """<SECTION-1><TITLE>III. 재무에 관한 사항</TITLE>
    <SECTION-2><TITLE>3. 연결재무제표 주석</TITLE><TABLE-GROUP>
    <TITLE>부문별 보고 (연결)</TITLE><P>이번 분기 수익성은 일회성 수익의 영향으로 개선되었습니다.</P>
    </TABLE-GROUP></SECTION-2><SECTION-2><TITLE>5. 재무제표 주석</TITLE>
    <TABLE-GROUP><TITLE>영업부문정보</TITLE><P>회사는 생산설비 증설을 계획하고 있습니다.</P></TABLE-GROUP>
    </SECTION-2></SECTION-1>"""
    d = parse(report(bad, notes))
    assert {r["scope"] for r in d["texts"]} == {"business_section", "consolidated", "separate"}
    assert any(r["classification"] == "MANAGEMENT_OUTLOOK_OR_ESTIMATE" for r in d["texts"])
    assert d["numbers"] and d["numbers"][0]["scope"] == "consolidated"


def test_ragged_grid_rejected_without_borrowing_an_adjacent_header():
    ambiguous = sales().replace('<TD >17.2</TD>', '')
    assert parse(report(ambiguous))["numbers"] == []


def test_same_table_comparative_period_and_context_basis_require_agreement():
    meta = table([[td("당분기"), td("(단위 : 천원)")]])
    def fact(context, value):
        return f'<TE ACONTEXT="{context}" ACODE="dart_OperatingIncomeLoss">{value}</TE>'
    def xblr(one, two):
        return table([
            [th(""), th("보고부문", 'COLSPAN="2"')],
            [th(""), th("제품사업", 'COLSPAN="2"')],
            [th(""), th("3개월"), th("누적")],
            [td("영업이익"), fact(one, "(25)"), fact(two, "80")]
        ])
    prefix = '<SECTION-1><TITLE>III. 재무에 관한 사항</TITLE><SECTION-2><TITLE>연결재무제표 주석</TITLE><TITLE>영업부문정보 (연결)</TITLE>'
    suffix = '</SECTION-2></SECTION-1>'
    q = "CFY2026dTQQ_ifrs-full_ConsolidatedMember_ifrs-full_SegmentsAxis_Entity"
    a = q.replace("dTQQ", "dTQA")
    d = parse(report("", prefix + meta + xblr(q, a) + suffix))
    assert {(r["value"], r["period_start"], r["period_role"]) for r in d["numbers"]} == {
        (-25, "2026-07-01", "single_quarter"), (80, "2026-01-01", "report_to_date")}
    for first, second in [(a, q), (q.replace("2026", "2025"), a.replace("Consolidated","Separate"))]:
        assert not parse(report("", prefix + meta + xblr(first, second) + suffix))["numbers"]


def test_subsidiary_title_and_actor_survive_same_paragraph_switch():
    p = ("<P>[장비부문]당사는 다양한 장비를 생산하고 있습니다."
         "[기타부문]가상물류는 식품과 원재료의 내륙 운송을 운영합니다."
         "당분기 매출과 영업이익은 물량 증가에 힘입어 크게 성장했습니다.</P>")
    result = parse(report(p))
    excerpt = next(r["excerpt"] for r in result["texts"] if "물량 증가" in r["excerpt"])
    assert "기타부문" in excerpt and "가상물류" in excerpt and "장비부문" not in excerpt


def test_compound_heading_keeps_the_company_when_a_peer_takes_over():
    first = "당분기말 현재 당사의 수주잔고 총액은 전분기보다 크게 증가하였습니다."
    second = "신규 설비 도입에 따른 생산능력의 확대를 완료하였습니다."
    data = ("<P><SPAN>[기반시설(건설부문)]</SPAN><SPAN>■ 가상건설</SPAN></P>"
            f"<P><SPAN>{first}</SPAN><SPAN>[기반시설(무역부문)]■ 가상무역</SPAN></P>"
            "<P>가. 주요 생산시설</P>" + table([[td("시설 현황")]]) + f"<P>{second}</P>")
    rows = {r["source_text"]: r["excerpt"] for r in parse(report(data))["texts"]}
    assert rows[first] == "[기반시설(건설부문)] ■ 가상건설 — " + first
    assert rows[second] == "[기반시설(무역부문)]■ 가상무역 — " + second


def test_company_heading_crosses_sales_paragraphs_and_tables_within_its_section():
    first = "배송 경쟁력 강화를 위해 유통사와의 협력을 확대하고 있습니다."
    second = "당사의 신규수주는 주요 고객의 재계약으로 증가하였습니다."
    third = "연결 기업은 일회성 비용의 영향으로 영업이익이 감소하였습니다."
    sales_table = table([[td("판매처"), td("㈜가상고객")]])
    data = ("<P><SPAN>[ ㈜가상유통 ]</SPAN><SPAN>(1) 판매조직</SPAN></P><P>(2) 판매경로</P>"
            + sales_table + "<P>(3) 판매 방법 및 조건</P>" + sales_table
            + f"<P>(4) 판매전략</P><P>{first}</P>"
            + "<P>가상건설(주)</P>" + sales_table + f"<P>{second}</P>"
            + f"</SECTION-2><SECTION-2><TITLE>2. 시장 현황</TITLE><P>{third}</P>")
    rows = {r["source_text"]: r["excerpt"] for r in parse(report(data))["texts"]}
    assert rows[first] == "[ ㈜가상유통 ] — " + first
    assert rows[second] == "가상건설(주) — " + second
    assert rows[third] == third


def test_unresolved_division_replaces_the_previous_company_without_granting_consolidated_scope():
    quote = "당분기 중 진행한 공장 증설로 사업부의 생산능력이 확대되었습니다."
    data = ("<P>[산업부문] ■ 가상생산</P><P>(2) 설비투자</P>"
            "<P>[기타부문]</P>" + table([[td("투자 현황")]]) + f"<P>{quote}</P>")
    row, = parse(report(data))["texts"]
    assert (row["source_text"], row["excerpt"], row["scope"]) == (quote, "[기타부문] — " + quote, "business_section")


def test_first_person_claim_under_multiple_named_companies_is_optional():
    data = ("<P>[설비부문] 대상회사 : ㈜가상기계, ㈜가상조립</P>" + table([[td("생산 현황")]])
            + "<P>당사의 생산능력은 신규 설비 가동에 힘입어 확대되었습니다.</P>"
            + "<P>2. ㈜가상조립</P><P>1) 영업 개황</P>"
            + "<P>당사의 수주잔고는 주요 고객과의 재계약으로 증가하였습니다.</P>")
    row, = parse(report(data))["texts"]
    assert row["excerpt"].startswith("㈜가상조립 — 당사의 수주잔고")


def test_compound_contract_subtotals_cannot_be_used_as_a_whole_payment():
    def contract(amount):
        data = table([[td(k), td(v)] for k,v in [
            ("계약상대방","구매처"),("계약내용","제품도입 및 공급 계약"),
            ("총계약금액","320억원"),("지급금액",amount)]])
        return parse(report("<P>품목 : 라이선스 계약</P>" + data))
    negative = contract("[품목1] 계약금: 2억원 총 7억원 [품목2] 계약금: 2억원 총 7억원")
    assert [r["metric"] for r in negative["numbers"]] == ["contract_stated_total"]
    true_total = contract("계약금 5억원, 중도금 7억원, 총 12억원")
    assert {r["metric"]: r["value"] for r in true_total["numbers"]} == {
        "contract_stated_total": 320, "contract_payments_made": 12}


def test_long_contract_keeps_complete_terms_and_separate_cash_and_recognition():
    terms = ('계약금 및 허가 기준 달성 시 마일스톤의 합계: US$3,000,000 '
             '로열티는 별도이며 허가를 얻지 못하면 계약을 종료할 수 있음')
    content = '공급 계약의 일반적 지역과 유통 범위, 납품에 관한 부대사항을 정함. ' * 12
    data = table([[td(k), td(v)] for k, v in [
        ("계약상대방", "공급업체"), ("계약내용", content), ("총계약금액", "US$3,000,000, 로열티 별도"),
        ("수취금액", "계약금 3억원 수령, 총 3억원"), ("계약조건", terms),
        ("회계처리방법", "수행의무 충족 시에 인식"),
    ]])
    result = parse(report("<P>계약명: 독점 유통권</P>" + data))
    [contract] = [row for row in result["texts"] if row["classification"] == "CONTRACT_TERMS"]
    assert contract["contract_subject"] == "독점 유통권"
    assert contract["excerpt"].startswith("독점 유통권 — 계약상대방: 공급업체")
    assert f"계약조건: {terms}" in contract["excerpt"]
    assert "회계처리방법: 수행의무 충족 시에 인식" in contract["excerpt"]
    assert "계약내용:" not in contract["excerpt"]
    assert [(row["metric"], row["value"]) for row in result["numbers"]] == [("contract_payments_received", 3)]


def test_contract_does_not_shorten_unclear_or_incomplete_terms_cell():
    terms = "로열티 조항과 실현 시점, 종료 및 위약금의 일반 조건이 포함됨. " * 12
    data = table([[td(k), td(v)] for k, v in [
        ("계약상대방", "구매처"), ("계약내용", "제품 공급"),
        ("총계약금액", "320억원"), ("계약조건", terms),
    ]])
    result = parse(report("<P>계약명: 조립품 공급</P>" + data))
    assert not result["texts"]
    assert [row["metric"] for row in result["numbers"]] == ["contract_stated_total"]


def test_immediately_preceding_business_unit_names_entity_in_order_row():
    owner = "■ 서비스부문 : ㈜가상정보통신"
    data = table([[th("품목"), th("수주잔고 금액")], [td("공급계약"), td("8")]])
    result = parse(report(f"<P>{owner}</P>" + table([[td("(기준일 : 2026.09.30) (단위 : 억원)")]]) + data))
    assert result["numbers"][0]["subject"] == owner + " / 공급계약"


def test_projected_sales_table_is_not_reported_as_realized():
    data = sales().replace("사업부문별 누적 연결 매출", "사업부문별 예상 누적 연결 매출")
    assert not parse(report(data))["numbers"]


def test_realized_product_and_market_drivers_keep_scope_and_leave_numbers_as_excerpts():
    sales = "당분기 판매단가는 보급형 제품 구성 확대로 하락했다."
    demand = "이번 분기는 소매 수요 부진에 따른 할인으로 가격 하락세가 이어졌습니다."
    volume = "고가 제품 판매 비중 확대로 평균 판매단가는 상승했으나 출하량은 감소하였습니다."
    prior = "2022년에는 수요 성장에 따라 가구 출하량과 시장 가격이 상승하였습니다."
    data = ("<P>[유통부문] ■ ㈜가상가구</P><P>" + sales + " " + demand + " " + volume + "</P>"
            + "<P>" + prior + "</P>")
    result = parse(report(data))
    texts = result["texts"]
    assert {r["source_text"] for r in texts} == {sales, demand, volume}
    assert all(r["classification"] == "MANAGEMENT_EXPLANATION" and
               r["excerpt"] == "[유통부문] ■ ㈜가상가구 — " + r["source_text"] for r in texts)
    assert not result["numbers"]


@pytest.mark.parametrize(("text", "kind"), [
    ("이에 따라 보험회사는 위험의 규모 대비 자사가 부담할 수 있는 책임한도액을 정하고 그 한도액을 초과하는 부분은 재보험을 통하여 다른 보험회사에 보상책임을 전가함으로써 경영의 안정성을 확보하고 있습니다.", "MANAGEMENT_EXPLANATION"),
    ("또한 차량 및 전력시스템의 전장화 확대에 따라 다양한 시스템 환경에 대응할 수 있는 기술력과 품질 안정성이 요구됩니다.", "MANAGEMENT_EXPLANATION"),
    ("가맹점이 신규 고객 유치와 단골 관리를 수행할 수 있도록 지원하며 연동 비중이 확대되고 있습니다.", "COMPANY_REPORTED_OBSERVATION"),
    ("반면 당사는 고객이 화면 조작에 이용할 수 있는 경쟁력 있는 서비스를 제공합니다.", "MANAGEMENT_EXPLANATION"),
    ("당사는 신뢰할 수 있는 전문성을 바탕으로 경쟁력 있는 서비스를 제공하고 있습니다.", "MANAGEMENT_EXPLANATION"),
    ("제품 단가 변동으로 매출이 악화될 수 있는 위험이 있습니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
    ("생산시설 증설이 늦어지면 공급에 차질이 발생할 수 있는 위험이 있습니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
    ("주요 사업의 매출을 지탱해 온 시장 수요가 둔화될 수 있습니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
    ("거래처에 대한 공급 확대에 힘입어 신사업 매출이 성장할 수 있습니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
    ("당사의 제품은 주력 시장 수요가 악화될 경우 매출이 감소할 수 있습니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
    ("안정적인 수요처와 맺은 계약은 수익성 개선에 기여할 것으로 예상됩니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
])
def test_present_capability_and_conditional_outlook_have_different_evidence_roles(text, kind):
    row, = parse(report(f"<P>{text}</P>"))["texts"]
    assert row["classification"] == kind and row["excerpt"] == text


@pytest.mark.parametrize("text", [
    "원재료 가격 상승으로 수익성이 나빠질 수 있습니다.",
    "경쟁사 증설로 원가 경쟁력이 떨어질 수 있습니다.",
    "원재료 가격 상승은 수익성이 악화될 수 있는 요인입니다.",
    "주요 고객의 주문 감소는 매출 성장을 제약할 수 있습니다.",
    "제품 수요가 감소하면 매출에 큰 영향을 줄 수 있습니다.",
    "주력 제품의 수익성이 높아질 수 있습니다.",
    "당분기 매출은 증가했으나 수요가 감소하면 수익성이 나빠질 수 있습니다.",
    "당사는 신뢰할 수 있는 서비스를 제공하고 있으나 수익성이 악화될 수 있습니다.",
    "고객이 매출 관리를 수행할 수 있도록 지원하며 수익성은 개선될 수 있습니다.",
    "매출이 증가하면 활용할 수 있는 서비스를 제공합니다.",
    "시장 경쟁력이 높아지면 고객이 사용할 수 있는 서비스를 제공합니다.",
    "당사는 내년부터 매출 관리에 이용할 수 있는 서비스를 제공합니다.",
    "당사는 다음 분기부터 매출 관리에 이용할 수 있는 서비스를 제공합니다.",
])
def test_possible_business_outcomes_remain_issuer_outlook(text):
    row, = parse(report(f"<P>{text}</P>"))["texts"]
    assert (row["classification"], row["source_text"]) == ("MANAGEMENT_OUTLOOK_OR_ESTIMATE", text)


def test_realized_margin_causes_and_specific_risk_compete_with_generic_risk():
    gain = "이번 분기는 계약 확대에 따른 서비스 매출 증가로 전분기대비 흑자 전환하였습니다."
    loss = "이번 분기는 운임 상승과 재료비 증가 영향으로 전년동기대비 적자 전환하였습니다."
    constraint = "최근 투자 지출의 증가로 장기 현금흐름에 대한 불확실성이 확대되었습니다."
    generic = "당사는 여러 자금 조달 수단을 이용하는 과정에서 이자율 위험에 노출되어 있습니다."
    other = ["연결회사는 하나의 단일 영업부문으로 구성되어 있습니다.",
             "생산 가능한 근로시간을 기준으로 설비의 가동률을 산정합니다.",
             "당기 중 연구 인력의 보강으로 생산능력이 크게 확대되었습니다.",
             "기업 고객과의 신규 계약으로 당분기말 수주잔고가 크게 증가하였습니다.",
             "계획한 임상 시험의 환자 모집을 이번 분기에 완료하였습니다.",
             "신규 제품 도입을 통해 시장점유율을 확대하고 있습니다."]
    for sentences in ([generic, gain, loss, constraint, *other], [*other, constraint, loss, gain, generic]):
        rows = parse(report("".join(f"<P>{s}</P>" for s in sentences)))["texts"]
        roles = {r["source_text"]: r["classification"] for r in rows}
        assert len(rows) == 8 and generic not in roles
        assert roles[gain] == roles[loss] == "MANAGEMENT_EXPLANATION"
        assert constraint in roles


@pytest.mark.parametrize(("text", "expected"), [
    ("수출 물량 감소에 따른 비용 증가로 수익성이 전분기대비 하락할 것으로 기대됩니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
    ("원재료 가격이 급등하면 신규 계약의 수익성이 하락합니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
    ("조달 비용이 크게 늘어날 경우 공사 수익성이 악화됩니다.", "MANAGEMENT_OUTLOOK_OR_ESTIMATE"),
    ("이번 분기 설비 가동 중단에 따른 판매량 감소로 매출이 하락하였습니다.", "MANAGEMENT_EXPLANATION"),
    ("지난 분기와 비교하면 현재 회사는 보유한 매출 관리 서비스를 제공합니다.", "COMPANY_REPORTED_OBSERVATION"),
])
def test_operating_effect_keeps_the_reported_or_conditional_role(text, expected):
    row, = parse(report(f"<P>[서비스부문] ■ 가상회사</P><P>{text}</P>"))["texts"]
    assert row["classification"] == expected
    assert row["excerpt"] == f"[서비스부문] ■ 가상회사 — {text}"
