import pytest

from app.services.numeric_semantic_registry import build_numeric_registry
from test_dart_business_report import parse, report, table, td


def regulator_table(owner="시험금융", amount="140", denominator="1000", ratio="14.00",
                    header="2026년 3분기", label="보통주자본비율(c/f)", note=True):
    scope = f"<P>[지배회사에 관한 사항]</P><P>[{owner}]</P>" if owner else ""
    footnotes = "<P>주1) Basel III 기준</P><P>주2) 당분기는 잠정기준</P>" if note else ""
    return (scope + "<P>BIS기준 자기자본비율</P><P>(단위: 십억원, %, %p)</P>"
        + table([[td("구분"), td(header), td("2025년")],
                 [td("보통주자본(c)"), td(amount), td("300")],
                 [td("위험가중자산(f)"), td(denominator), td("1000")],
                 [td(label), td(ratio), td("30.00")]]) + footnotes)


def test_reported_capital_ratio_requires_explicit_owner_and_keeps_provisional_status():
    first = regulator_table()
    second = regulator_table(owner="시험은행", amount="160", ratio="16.00").replace("지배회사", "주요 종속회사")
    rows = parse(report(first + second))["numbers"]
    assert [(r["metric"], r["subject"], r["value"]) for r in rows] == [
        ("regulatory_common_equity_tier1_ratio", "시험금융", 14),
        ("regulatory_common_equity_tier1_ratio", "시험은행", 16),
    ]
    for row in rows:
        assert row["notes"] == ["바젤 자본적정성 기준", "잠정 기준 공시"]
        assert row["period_role"] == "point_in_time"
        assert row["period_start"] == row["period_end"] == "2026-09-30"
        assert row["scope"] == "business_section"
    registered, = build_numeric_registry([{"fact_type": "dart_business_metric", "fact_id": "ratio",
        "as_of_date": "2026-09-30", "fields": {rows[0]["metric"]: rows[0]["value"], "unit": "pct"}}])
    assert registered["registered"] and registered["canonical_display_value"] == "14%"


@pytest.mark.parametrize("variant", [
    {"owner": ""}, {"note": False}, {"ratio": "14.01"}, {"denominator": "0"},
    {"label": "보통주자본비율(c/b)"}, {"header": "2025년 3분기"},
    {"header": "2026년 3분기 전망"},
])
def test_unreconciled_capital_ratio_table_is_unregistered(variant):
    assert parse(report(regulator_table(**variant)))["numbers"] == []


def facility_table(owner="시험생산", days="101", used="89", ratio="88.1%", note=True,
                   actual_header="누계실제가동일수"):
    scope = f"<P>&lt;주요 종속회사 (주){owner}&gt;</P>" if owner else ""
    footnote = "<P>* 평균가동률은 누계 실제가동일수 / 누계 가동가능일수입니다.</P>" if note else ""
    return (scope + "<P>시간 기준 단위인 시간은 앞 표에서만 사용합니다.</P><P>가동률</P><P>(단위: 일, %)</P>"
        + table([[td("사업장"), td("누계가동가능일수"), td(actual_header), td("가동률(%)")],
                 [td("시험공장"), td(days), td(used), td(ratio)]]) + footnote)


def test_reported_day_ratio_uses_same_facility_operand_units_and_cumulative_period():
    row, = parse(report(facility_table()))["numbers"]
    assert (row["metric"], row["unit"], row["value"]) == ("utilization_rate", "pct", 88.1)
    assert row["subject"] == "(주)시험생산 / 시험공장"
    assert (row["period_role"], row["period_start"], row["period_end"]) == (
        "report_to_date", "2026-01-01", "2026-09-30")
    assert "누계실제가동일수 89 / 누계가동가능일수 101" in row["source_text"]


@pytest.mark.parametrize("variant", [
    {"owner": ""}, {"note": False}, {"ratio": "88.2%"}, {"days": "366", "used": "223", "ratio": "60.9%"},
    {"actual_header": "예상가동일수"}, {"ratio": "88.1"},
])
def test_unsupported_day_ratio_stays_unregistered(variant):
    assert parse(report(facility_table(**variant)))["numbers"] == []
