from copy import deepcopy
from hashlib import sha256

import pytest

from app.services.dart_eps_evidence import eps_evidence
from app.services.dart_ttm_eps import reported_quarter_ttm
from tests.test_dart_business_report import report, table, td, th


SECURITY = dict(ticker='123456', corp_code='12345678', exchange='KRX', security_type='common_stock',
                canonical_security_id='test-ordinary')
DATES = ['2025.10.01~2025.12.31', '2026.01.01~2026.03.31',
         '2026.04.01~2026.06.30', '2026.07.01~2026.09.30']


def note_artifact(values=('10', '20', '30', '40'), dates=DATES, rows=None, period_rows=False):
    headings = [th('구분'), *(th(d) for d in dates)]
    lines = [[td('보통주 기본주당순이익 (단위: 원)'), *(td(v) for v in values)]] if rows is None else rows
    if period_rows:
        note = table([[th('기간'), th('보통주 기본주당순이익 (단위: 원)')],
                      *[[td(d), td(v)] for d, v in zip(dates, values)]])
    else:
        note = table([headings, *lines])
    xml = report('', after='<SECTION-1><TITLE>III. 재무에 관한 사항</TITLE>'
                 '<SECTION-2><TITLE>3. 연결재무제표 주석</TITLE>' + note + '</SECTION-2></SECTION-1>')
    proof = dict(ticker='123456', corp_code='12345678', receipt_no='20261116000001', report_code='11014',
                 filing_date='2026-11-16', xml_sha256=sha256(xml).hexdigest(), zip_sha256='a'*64,
                 xml_name='20261116000001.xml', retrieved_at='2026-11-17T09:00:00+09:00')
    return xml, proof


def cells(**kwargs):
    xml, proof = note_artifact(**kwargs)
    return eps_evidence(xml, proof, SECURITY)['observations']


def method(rows):
    return reported_quarter_ttm(rows, security=SECURITY, period_end='2026-09-30', cutoff='2026-12-01')


@pytest.mark.parametrize(('vals','amount'), [
    (('10.10', '20.20', '30.30', '40.40'), 101), (('0','0','0','0'), 0),
    (('(10)', '2', '3', '4'), -1)])
def test_one_filing_four_quarter_table_is_a_direct_reported_sum(vals, amount):
    rows = cells(values=vals)
    result = method(rows)
    assert result['qualified'] and result['method'] == 'DART_FOUR_QUARTER_REPORTED_BASIC_EPS'
    assert result['value'] == amount and result['period_start'] == '2025-10-01'
    assert result['period_end'] == '2026-09-30' and result['publication_date'] == '2026-11-16'
    assert result['occurrence_ids'] == [r['occurrence_id'] for r in rows]
    assert not result['simple_multiple'] and not result['quote_basis_comparable']


def test_cumulative_eps_and_partial_weighted_shares_cannot_fill_missing_quarter():
    # Net ordinary attribution, a common split basis, and the missing period's
    # actual share-days are not supplied by a reported YTD EPS and a weight.
    rows = cells(dates=[*DATES[:3], '2026.01.01~2026.09.30'], rows=[
        [td('보통주 기본주당순이익 (단위: 원)'), td('10'), td('20'), td('30'), td('40')],
        [td('보통주 귀속 당기순이익 (단위: 원)'), td('1000'), td('2000'), td('3000'), td('12000')],
        [td('가중평균 보통주식수 (단위: 주)'), td('100'), td('100'), td('100'), td('300')],
    ])
    result = method(rows)
    assert not result['qualified']
    assert result['missing_quarter_periods']['basic_eps'] == [
        dict(period_start='2026-07-01', period_end='2026-09-30')]
    assert not method(cells(dates=[*DATES[:3], DATES[2]]))['qualified']


@pytest.mark.parametrize(('field','other'), [('statement_basis','OFS'),('profit_scope','CONTINUING'),
    ('subject_class','PREFERRED'),('metric','diluted_eps'),('unit','KRW'),('canonical_security_id','other'),
    ('accession','20261117000002'),('table_offset',-1),('row_index',0),
    ('source_literal','10.4'),('displayed_decimal_places',2),('publication_date','2026-12-01')])
def test_mixed_class_profit_method_vintage_or_precision_excludes_operand(field, other):
    rows = cells()
    rows[0][field] = other
    assert not method(rows)['qualified']


def test_conflicting_same_period_correction_and_future_publication():
    rows = cells()
    correction = dict(rows[0], publication_date='2026-11-18', accession='20261118000002', xml_sha256='c'*64,
                      value=9, source_literal='9', occurrence_id='valuation-occurrence:restated')
    assert not method([*rows, correction])['qualified']
    assert method([*rows, dict(correction, publication_date='2026-12-02')])['value'] == 100
    conflict = deepcopy(rows[0])
    conflict.update(value=11, source_literal='11')
    assert not method([*rows, conflict])['qualified']


def test_method_preference_and_basic_fallback_use_complete_reported_sets():
    rows = cells(rows=[[td('보통주 기본주당순이익(원)'), *(td('5') for _ in DATES)],
                       [td('보통주 희석주당순이익(원)'), *(td('4') for _ in DATES)]])
    assert method(rows)['method'] == 'DART_FOUR_QUARTER_REPORTED_DILUTED_EPS'
    assert method(rows)['value'] == 16
    assert method(rows[:-1])['method'] == 'DART_FOUR_QUARTER_REPORTED_BASIC_EPS'


def test_same_day_verified_capture_proves_current_availability_only_at_or_after_capture():
    rows = cells()
    findings = [dict(r, retrieved_at='2026-11-16T06:00:00+00:00') for r in rows]
    def at(observations, cutoff):
        return reported_quarter_ttm(observations, security=SECURITY, period_end='2026-09-30', cutoff=cutoff)
    assert at(findings, '2026-11-16T15:01:00+09:00')['qualified']
    assert not at(findings, '2026-11-16T14:59:00+09:00')['qualified']
    assert not at(rows, '2026-11-16T15:01:00+09:00')['qualified']

def test_periods_down_one_ordinary_eps_column_use_physical_table_coordinates():
    rows = cells(period_rows=True)
    result = method(rows)
    assert result['qualified'] and result['value'] == 100
    assert [r['row_index'] for r in rows] == [2,3,4,5]
    assert {r['column'] for r in rows} == {2}
    assert {r['series_axis'] for r in rows} == {'column'}


def test_duplicate_physical_column_or_explicit_pre_split_basis_is_not_a_series_operand():
    rows = cells()
    duplicate = dict(rows[0], column=8, occurrence_id='valuation-occurrence:another-column')
    assert not method([*rows, duplicate])['qualified']
    rows[0]['column_header'] = '액면분할 전 / 2025.10.01~2025.12.31'
    assert not method(rows)['qualified']

def test_production_selector_registers_all_four_raw_cells_without_a_price_or_a_model():
    from app.services.fresh_valuation_capability import _dart_methods
    from app.services.unified_snapshot_contract import digest
    candidates = []
    result = _dart_methods(candidates, SECURITY, {'normalized_type':'common_stock'}, note_artifact(),
                           {'end':'2026-09-30','book':{}}, {'cutoff':'2026-12-01T16:00:00+09:00'}, {})
    method = result['PER']
    assert method['qualified'] and method['value'] == 100
    assert set(method['occurrence_ids']) == {'valuation-occurrence:' + digest(r) for r in candidates}
    assert len(method['occurrence_ids']) == 4
