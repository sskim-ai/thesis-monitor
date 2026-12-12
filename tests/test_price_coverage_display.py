"""Retained mixed-price coverage; no admission, collection or recalculation."""
from copy import deepcopy
import json
from pathlib import Path

from app.services.price_coverage_display import chart_reference_projection, coverage_lines
from app.services.regular_summary_compact import _coverage_lines


FIXTURE = json.loads((Path(__file__).parent / 'fixtures/us_20261212_price_coverage.json').read_text())


def current_rows():
    result = []
    for original in FIXTURE['rows']:
        row = deepcopy(original)
        row['chart_reference'] = chart_reference_projection(row.pop('source_stock'))
        result.append(row)
    return result


def test_actual_mixed_us_prices_do_not_imply_chart_or_valuation_eligibility():
    rows = current_rows()
    before = deepcopy(rows)
    text = '\n'.join(_coverage_lines(rows, purpose_specific=True))
    assert '표시용 완료종가 12/13 · 표시가격 미확보 1/13' in text
    assert '표시가격 구성 · 조정종가 10 · 정규장 종가 2 · 표시종가 없음 1' in text
    assert '차트 기준 원본 확인 10/13 · 차트 원본 사용 제한 3/13' in text
    assert '차트 기준 상태 미확인' not in text
    assert 'EPS 적격 1/13 · 가격 비교 가능 0 · 가격 비교 제한 1' in text
    assert 'BPS 적격 2/13 · 가격 비교 가능 0 · 가격 비교 제한 2' in text
    assert rows == before
    # All separate raw quotes reject technical injection, including MU's raw
    # 764.33 vs accepted adjusted display 763.72. This field is not chart owner.
    assert all(r['separate_raw_technical_injection'] is False for r in rows)


def test_chart_owner_is_copied_without_borrowing_price_basis_or_raw_permissions():
    rows = current_rows()
    positive = deepcopy(next(r for r in rows if r['chart_reference']['state'].startswith('TARGET_ROW_INTEGRITY_PASS')))
    positive['preopen']['price_basis'] = 'regular_close'
    assert '차트 기준 원본 확인 1/1 · 차트 원본 사용 제한 0/1' in '\n'.join(coverage_lines([positive]))
    for row in rows:
        if row['preopen']['price_basis'] == 'regular_close':
            assert row['chart_reference']['state'] == 'DENIED_TARGET_ROW_INTEGRITY'
    source = deepcopy(FIXTURE['rows'][0]['source_stock'])
    original = deepcopy(source)
    projected = chart_reference_projection(source)
    projected['state'] = 'CHANGED_ONLY_IN_TEST_COPY'
    assert source == original


def test_older_absent_owner_stays_unknown_and_legacy_output_stays_unchanged():
    rows = current_rows()
    for row in rows:
        row.pop('chart_reference')
    text = '\n'.join(_coverage_lines(rows, purpose_specific=True))
    assert '차트 원본 사용 제한 0/13' in text
    assert '차트 기준 상태 미확인 13/13' in text
    assert _coverage_lines(rows)[0] == '완료가격 확인 12/13 · 가격 사용 제한 1/13'
    assert chart_reference_projection({'packet': {'stocks': [{}]}}) is None
    assert chart_reference_projection({'packet': {'stocks': []}}) is None


def test_unknown_and_unavailable_owner_are_not_integrity_denials():
    rows = current_rows()[:2]
    rows[0]['chart_reference']['state'] = 'TARGET_ROW_UNAVAILABLE'
    rows[1]['chart_reference']['state'] = 'FUTURE_UNRECOGNIZED_STATE'
    text = '\n'.join(coverage_lines(rows))
    assert '차트 원본 사용 제한 0/2' in text
    assert '기준봉 미확보 1/2 · 차트 기준 상태 미확인 1/2' in text
