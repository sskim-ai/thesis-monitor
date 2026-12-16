from datetime import date
from copy import deepcopy
import pytest

from app.services.sec_current_financial_candidates import candidate_plan, DISCOVERY
from app.services.sec_foreign_comparison_service import occurrence_errors, current_projection
from app.services.sec_fpi_financial_purpose import classify_document
from app.services.fpi_filing_document_graph import _quarter_link, _administrative_link

BASE = dict(issuer='0000000123', cutoff='2026-12-15T18:10:00-05:00', begin='2025-06-01',
            limits={'linked_exhibits': 2}, financial_owner_policy='EXACT_FISCAL_ANNUAL_AND_CURRENT_FPI_V1')
PLAN = dict(BASE, interim_discovery=DISCOVERY, interim_cadence_days=160)
FILING = dict(form='6-K', filingDate='2026-11-19', reportDate='2026-11-19',
              primaryDocument='notice.htm', accessionNumber='0000000123-26-000001')

def test_fixed_budget_and_legacy():
    rows = [dict(FILING, reportDate='2026-06-30', filingDate='2026-08-10')]
    rows.extend(dict(FILING,accessionNumber=f'0000000123-26-00000{i}', filingDate=f'2026-11-{i:02d}',
                     reportDate=f'2026-11-{i:02d}') for i in range(2,6))
    assert len(candidate_plan(rows, BASE)['candidates']) == 1
    assert candidate_plan(rows[1:], PLAN)==candidate_plan(rows[1:], BASE)
    assert candidate_plan(rows, dict(PLAN,cutoff='2026-12-08T08:10:00+09:00'))['contract']!=DISCOVERY
    assert candidate_plan(rows, dict(PLAN,cutoff='2026-12-09T08:10:00+09:00'))['contract']==DISCOVERY
    assert candidate_plan(rows, dict(PLAN,interim_cadence_days=190))['contract']!=DISCOVERY
    new = candidate_plan(rows, PLAN)
    assert [r['filingDate'] for r in new['candidates']] == ['2026-11-05','2026-11-04','2026-11-03']
    assert new['outside_bound'][0]['purpose']=='NOT_INSPECTED_PURPOSE_UNKNOWN'
    assert candidate_plan(rows[::-1], PLAN)['candidates']==new['candidates']
    rows[0]['reportDate']='2026-09-30'
    assert candidate_plan(rows, PLAN)==candidate_plan(rows, BASE)
    with pytest.raises(ValueError):
        candidate_plan(rows + rows[:1],PLAN)

def parse(html):
    return classify_document(html.encode(),url='https://www.sec.gov/Archives/edgar/data/123/000000012326000001/note.htm',
        filing=FILING,plan=PLAN)

def table():
    return """<p>Unaudited Consolidated Statements of Operations</p><table>
        <tr><th></th><th colspan="6">Three Months Ended September 30,</th></tr>
        <tr><td></td><td colspan="4">2026</td><td colspan="2">2025</td></tr>
        <tr><td></td><td colspan="2">CNY’000</td><td colspan="2">USD’000</td><td colspan="2">RMB’000</td></tr>
        <tr><td>Revenue</td></tr>
        <tr><td>Other revenue</td><td>20</td><td></td><td>3</td><td></td><td>5</td></tr>
        <tr><td>Subscription revenue</td><td>70</td><td></td><td>10</td><td></td><td>45</td></tr>
        <tr><td></td><td>90</td><td></td><td>13</td><td></td><td>50</td></tr>
        <tr><td>Operating loss</td><td>(15</td><td>)</td><td>(2)</td><td></td><td>(18)</td></tr></table>"""

def test_same_column_and_forwarding():
    doc=parse(table())
    assert len(doc['valid_occurrence_ids'])==4
    result=current_projection(doc['occurrences'])
    assert (result['currency'],result['revenue'],result['operating_income'])==('CNY',90000,-15000)
    assert _quarter_link('Financial results for the quarter ended September 30, 2026', FILING, doc)
    assert not _quarter_link('Financial results for the quarter ended June 30, 2026', FILING, doc)
    assert not _quarter_link('Financial results', FILING, doc)
    bad=deepcopy(doc['occurrences'][0])
    bad['source_cell']['subtotal']['components'][0]['value_text']='200'
    assert occurrence_errors(bad,date.max)

@pytest.mark.parametrize('old,new,blocked',[
    ('>90<','>93<','revenue'),('>70<','>76<','revenue'),('>90<','><','revenue'),
    ('(15','15','operating_income'),('>)<','><','operating_income'),
    ('RMB’000','KRW’000','revenue'),('Three Months','Nine Months','revenue'),
    ('Consolidated','Separate','operating_income')])
def test_no_unproven_fields(old,new,blocked):
    doc=parse(table().replace(old,new))
    assert all(o['field']!=blocked for o in doc['occurrences'])

def test_ambiguous_attachments_stay_in_budget():
    rows=[dict(normalized_label='99.1'),dict(normalized_label='Announcement – Date of Board Meeting')]
    assert _administrative_link(rows)
    assert not _administrative_link(rows+[dict(normalized_label='Quarterly results')])
