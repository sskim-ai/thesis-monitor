from hashlib import sha256

import pytest

from app.services.dart_eps_evidence import eps_evidence
from test_dart_business_report import report, table, td, th


ORDINARY = ('_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
            '_ifrs-full_ClassesOfShareCapitalAxis_ifrs-full_OrdinarySharesMember')


def cell(amount, period='CFY2026dTQQ', concept='BasicEarningsLossPerShare', dims=ORDINARY):
    return f'<TE ACODE="ifrs-full_{concept}" ACONTEXT="{period}{dims}">{amount}</TE>'


def raw_section(data, title):
    content = f'<SECTION-1><TITLE>III. 재무에 관한 사항</TITLE><SECTION-2><TITLE>{title}</TITLE>{data}</SECTION-2></SECTION-1>'
    return report('',after=content)


def extract(data, title='3. 연결재무제표 주석'):
    body = raw_section(data,title)
    h = sha256(body).hexdigest()
    proof = dict(corp_code='12345678', ticker='EXAMPLE', report_code='11014', receipt_no='20261113000001',
                 filing_date='2026-11-13', xml_name='20261113000001.xml', zip_sha256='1'*64, xml_sha256=h)
    return eps_evidence(body,proof,dict(ticker='EXAMPLE',corp_code='12345678',canonical_security_id='synthetic'))


def test_exact_quarter_cumulative_prior_and_ordinary_signs():
    head = [th('구분'),th('3개월'),th('누적'),th('3개월'),th('누적')]
    data=table([head,[td('보통주 기본주당순이익 (단위: 원)'), cell('(15.00)'),cell('80','CFY2026dTQA'),
                        cell('0','PFY2025dTQQ'),cell('30','PFY2025dTQA')]])
    rows=extract(data)['observations']
    assert [(r['period_start'],r['period_end'],r['value'],r['role']) for r in rows] == [
        ('2026-07-01','2026-09-30',-15,'current'),('2026-01-01','2026-09-30',80,'current'),
        ('2025-07-01','2025-09-30',0,'prior'),('2025-01-01','2025-09-30',30,'prior')]
    assert {r['unit'] for r in rows}=={'KRW/shares'}
    assert rows[0]['displayed_decimal_places']==2 and rows[0]['source_literal']=='(15.00)'


@pytest.mark.parametrize('quarter,cumulative',[('HYQ','HYA'),('HQ','HA')])
def test_half_year_context_distinguishes_quarter_ytd_and_last_year(quarter,cumulative):
    data=table([[th('구분'),th('3개월'),th('누적'),th('누적'),th('3개월')],
                [td('보통주 기본주당순이익 (단위: 원)'),cell('2','CFY2026d'+quarter),
                 cell('20','CFY2026d'+cumulative),cell('1','PFY2025d'+cumulative),
                 cell('999','CFY2026d'+cumulative)]])
    body=raw_section(data,'3. 연결재무제표 주석').replace(b'ACODE="11013"',b'ACODE="11012"').replace(
        b'20260930',b'20260630')
    proof=dict(corp_code='12345678',ticker='EXAMPLE',report_code='11012',receipt_no='20260814000001',
               filing_date='2026-08-14',xml_name='20260814000001.xml',zip_sha256='1'*64,
               xml_sha256=sha256(body).hexdigest())
    rows=eps_evidence(body,proof,dict(ticker='EXAMPLE',corp_code='12345678',canonical_security_id='synthetic'))['observations']
    assert [(r['period_start'],r['period_end'],r['value'],r['period_type']) for r in rows]==[
        ('2026-04-01','2026-06-30',2,'QUARTER'),
        ('2026-01-01','2026-06-30',20,'INTERIM_CUMULATIVE'),
        ('2025-01-01','2025-06-30',1,'INTERIM_CUMULATIVE')]
    assert all(r['subject_class']=='ORDINARY' and r['unit']=='KRW/shares' for r in rows)


def test_headers_and_row_exception_have_own_unit_scope():
    header = [th('구 분'),th('보통주 (단위: 원)'),th('보통주 (단위: 백만원)')]
    periods = [th(''),th('2026.07.01~2026.09.30'),th('2026.01.01~2026.09.30')]
    rows=extract(table([header,periods,[td('기본주당이익'),td('30'),td('90')],
                        [td('희석주당이익(원)'),td('25'),td('75')]]))['observations']
    assert [(r['metric'],r['value'],r['xml_unit_confirmed']) for r in rows] == [
        ('basic_eps',30,True),('basic_eps',90,False),('diluted_eps',25,True),('diluted_eps',75,True)]
    assert len({r['occurrence_id'] for r in rows})==4


def test_current_periods_in_tagged_and_dated_columns_must_agree():
    data=table([[th('구분'),th('2024.07.01~2024.09.30'),th('누적'),th('2025년 3개월')],
                [td('보통주 기본주당이익(원)'),cell('100'),cell('100'),cell('100')]])
    assert not extract(data)['observations']


@pytest.mark.parametrize('title,dimension,label',[
    ('4. 별도재무제표 주석', ORDINARY, '기본주당이익(원)'),
    ('3. 연결재무제표 주석', ORDINARY.replace('OrdinarySharesMember','PreferenceSharesMember'), '기본주당이익(원)'),
    ('3. 연결재무제표 주석', ORDINARY.replace('ConsolidatedMember','SeparateMember'), '기본주당이익(원)'),
    ('3. 연결재무제표 주석', ORDINARY, '희석주당이익(원)'),
    ('3. 연결재무제표 주석', ORDINARY, '계속영업기본주당이익(원)'),
])
def test_dimension_and_income_basis_conflicts_do_not_become_operands(title,dimension,label):
    data=table([[th('구분'),th('3개월')],[td(label),cell('100',dims=dimension)]])
    assert not extract(data,title)['observations']


def test_nonadjacent_or_other_table_caption_unit_is_not_carried():
    data=(table([[td('(단위: 원)')]]) + '<P>다른 표에 대한 설명</P>' +
          table([[th('구분'),th('3개월')],[td('기본주당이익'),cell('100')]]))
    rows=extract(data)['observations']
    assert rows[0]['currency'] is None


def test_summary_roles_keep_dates_units_scope_and_public_vintage():
    content = table([[th('구분'),th('제7기 3분기'),th('제6기')],
                     [td('기간'),td('2026년 1월~9월'),td('2025년 1월~12월')],
                     [td('기본주당이익 :'),td(''),td('')],
                     [td('계속영업주당이익(원)'),td('40'),td('70')],
                     [td('중단영업주당손익(원)'),td('10'),td('(2)')]])
    got = extract('<P>가. 요약연결재무정보</P>'+content+'<P>나. 요약별도재무정보</P>'+content, '1. 요약재무정보')
    assert not got['observations']
    assert [(r['metric'],r['profit_scope'],r['value']) for r in got['annual_references']]==[
        ('basic_eps','CONTINUING',70),('basic_eps','DISCONTINUED',-2)]
    assert all(r['period_start']=='2025-01-01' and r['publication_date']=='2026-11-13'
               and not r['historical_public_vintage'] and not r['current_denominator_eligible']
               for r in got['annual_references'])


def test_family_of_four_independent_dated_eps_cells_is_reported_on_one_basis():
    dates=['2025.10.01~2025.12.31','2026.01.01~2026.03.31','2026.04.01~2026.06.30','2026.07.01~2026.09.30']
    data=table([[th('구분'),*(th(d) for d in dates)],[td('보통주기본주당이익(원)'),*(td(str(i)) for i in [3,4,3,0])]])
    rows=extract(data)['observations']
    assert len(rows)==4 and len({r['occurrence_id'] for r in rows})==4
    assert len({(r['table_offset'],r['row_index']) for r in rows})==1
    assert all(r['subject_class']=='ORDINARY' and r['profit_scope']=='TOTAL' and r['period_type']=='QUARTER' for r in rows)


@pytest.mark.parametrize('column_unit', ['', '(단위: USD)', '(단위: 천원)'])
def test_equal_eps_in_another_table_never_confers_a_note_unit(column_unit):
    primary=table([[th('구분'),th('3개월')],[td('기본주당이익(원)'),cell('100')]])
    note=table([[th('구분'),th('보통주 '+column_unit)],[td('기본주당이익'),cell('100')]])
    current, unresolved=extract(primary+note)['observations']
    assert current['xml_unit_confirmed']
    assert not unresolved['xml_unit_confirmed'] and unresolved['currency'] is None


def test_panel_header_currency_and_eps_row_conflict_blocks_the_unit():
    data=table([[th('구분'),th('보통주 (단위: USD)')],[td('기본주당이익(원)'),cell('100')]])
    row,=extract(data)['observations']
    assert not row['xml_unit_confirmed']


def test_single_header_currency_cannot_leak_from_unrelated_layout_table():
    note=table([[th('구분'),th('3개월')],[td('기본주당이익'),cell('100')]])
    adjacent=table([[td('(단위: 원)')]])
    assert extract(adjacent+note)['observations'][0]['unit'] is None
    assert extract('<TABLE-GROUP>'+adjacent+note+'</TABLE-GROUP>')['observations'][0]['unit']=='KRW/shares'


def test_vertical_dated_four_quarters_keep_each_original_coordinate():
    dates=['2025.10.01~2025.12.31','2026.01.01~2026.03.31','2026.04.01~2026.06.30','2026.07.01~2026.09.30']
    data=table([[th('기간'),th('보통주기본주당이익(원)')]]+[[td(d),td(str(i))] for i,d in enumerate(dates,1)])
    rows=extract(data)['observations']
    assert [(r['series_axis'],r['series_index'],r['row_index'],r['column']) for r in rows]==[
        ('column',2,n,2) for n in range(2,6)]
    assert all(r['profit_scope']=='TOTAL' and r['subject_class']=='ORDINARY' and r['xml_unit_confirmed'] for r in rows)


def test_cell_literal_with_explicit_currency_conflicting_with_eps_row_is_not_won():
    data=table([[th('구분'),th('2026.07.01~2026.09.30')],[td('보통주 기본주당이익 (단위: USD)'),td('43(원)')]])
    row,=extract(data)['observations']
    assert row['value']==43 and row['currency'] is None and not row['xml_unit_confirmed']


@pytest.mark.parametrize('fys_end,expected',[('2025.12.31','ANNUAL'),('2025.11.30','FISCAL_TERM_ONLY')])
def test_summary_term_needs_same_term_consolidated_year_start_and_whole_year_end(fys_end,expected):
    details=table([[td('제 6 기 3분기 2025.01.01 부터 2025.09.30 까지'),td('제 6 기말 '+fys_end+' 현재')]])
    summary=table([[th('구분'),th('제7기 3분기'),th('제6기')],[td('기본주당이익(원)'),td('10'),td('20')]])
    data=('<P>가. 요약연결재무정보</P>'+summary+'</SECTION-2><SECTION-2><TITLE>2. 연결재무제표</TITLE>'+details)
    row,=extract(data,'1. 요약재무정보')['annual_references']
    assert row['period_type']==expected
    assert ('term_period_corroboration' in row)==(expected=='ANNUAL')
