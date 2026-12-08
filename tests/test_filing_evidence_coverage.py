"""Source-only filing coverage: preserve causes/periods without number authority."""
import json

import pytest

from app.services.canonical_monitoring_input import filing_observations, pass_a_filing_context
from app.services.reported_filing_context import (
    _MAX_EXCERPT_BYTES, extract_filing, select_observations,
)
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


PLAN = dict(provider='sec_edgar', ticker='EXAMPLE', issuer='123', cutoff='2026-11-10',
            security=dict(canonical_company_id='issuer', canonical_security_id='security'))
FILING = dict(role='current', accessionNumber='0000000123-26-000001', filingDate='2026-11-04',
              reportDate='2026-09-30', form='10-Q', primaryDocument='q.htm')


def selected(html):
    return select_observations(*extract_filing(PLAN, FILING, 'q.htm', html.encode()))


def text(rows):
    return '\n'.join(row['observation']['excerpt'] for row in rows)


def view(rows):
    projection = {'fields': []}
    return dict(ticker='EXAMPLE', projection=projection, valuation_view={'security_id': 'security'},
        selected_financial_owner=dict(owner_type='direct_sec', issuer_identity='123',
            monitored_security='EXAMPLE', selected_projection_sha256=digest(projection)),
        packet={'stocks': [dict(ticker='EXAMPLE', reported_filing_context=rows, fact_catalog=[
            dict(fact_id='earnings_comparison:example', fact_type='earnings_comparison',
                 fields={'source_receipt': FILING['accessionNumber']})])]})


def test_source_gain_cause_and_company_adjustment_are_distinct_context_only():
    html = '''<p>Gain on digital assets was $413.8 million and $76.6 million for the three months
ended September 30, 2026 and 2025, respectively. The favorable variance was primarily driven
by a greater increase in the price of Bitcoin during the current quarter.</p>
<p>We define Adjusted EBITDA as further adjusted to exclude gain or loss on digital assets,
which removes the effect of mark-to-market fluctuations of assets held on our balance sheet.</p>
<p>Condensed Consolidated Statements of Operations</p>
<table><tr><th>Three Months Ended</th></tr><tr><th>September 30,</th></tr>
<tr><th>(in USD thousands)</th><th>2026</th><th>2025</th></tr>
<tr><td>(Gain) loss on digital assets</td><td>(413,789)</td><td>(76,595)</td></tr>
<tr><td>Operating income</td><td>318,207</td><td>72,655</td></tr></table>
<p>Adjusted EBITDA reconciliation:</p>
<table><tr><th>Three Months Ended September 30,</th></tr>
<tr><th>(in USD thousands)</th><th>2026</th><th>2025</th></tr>
<tr><td>Adjusted EBITDA</td><td>33,026</td><td>30,481</td></tr></table>'''
    rows = selected(html)
    tables = [row for row in rows if row['observation']['excerpt_format'] == 'TABLE_CONTEXT']
    assert len(tables) == 3
    assert all(row['kind'] == 'FILING_EXCERPT_CONTEXT_ONLY' for row in rows)
    assert all(row['observation']['numeric_authority'] == 'CONTEXT_ONLY_NOT_REGISTERED' for row in rows)
    assert all('numeric_registry_entry' not in row and 'value' not in row['observation'] for row in rows)
    assert all(row['observation']['raw_artifact_sha256'] == sha256_bytes(html.encode()) for row in rows)
    assert all(row['ref_id'] == digest(row['observation']) for row in rows)
    assert '413,789' in text(rows) and '318,207' in text(rows) and '33,026' in text(rows)
    assert '-95.582' not in text(rows) and '-95,582' not in text(rows)
    gain = next(row['observation'] for row in rows if row['observation']['excerpt'].startswith('Gain on digital'))
    assert 'The favorable variance' in gain['excerpt']
    assert tables[0]['observation']['table_headers'][1] == ['September 30,']


def test_long_reserve_cause_keeps_central_bank_abbreviation_and_offset():
    paragraph = ('Reserve income decreased by $53.6 million, or 7.5%, for the three months ended '
        'September 30, 2026, compared to the three months ended September 30, 2025, of which '
        'approximately $106.5 million of the decrease is attributable to a 61 basis point decline '
        'in the average yields reflecting interest rate actions undertaken by the U.S. Federal '
        'Reserve. This was partially offset by an increase of approximately $52.8 million '
        'attributable to an 8.0% increase in average daily units in circulation reflecting '
        'increased demand, as well as expanded strategic partnerships and integrations.')
    assert len(paragraph) > 520
    rows = selected('<p>Reserve income. ' + paragraph + '</p>')
    assert len(rows) == 1
    assert rows[0]['observation']['excerpt'] == paragraph
    assert 'primary_revenue' in rows[0]['observation']['evidence_topics']
    assert rows[0]['observation']['classification'] == 'MANAGEMENT_EXPLANATION'


def test_investee_table_keeps_its_named_scope_from_long_preceding_paragraph():
    scope = ("We use Adjusted EBITDA to assess the Mountain JV's financial performance because it "
             'allows us to compare the operating performance on a consistent basis across periods.')
    warning = 'This non-GAAP measure should not be considered as an alternative to the comparable GAAP measure. '
    html = '<p>' + scope + ' ' + warning * 6 + '''</p>
<table><tr><th>Three Months Ended September 30,</th><th>Nine Months Ended September 30,</th></tr>
<tr><th>(in USD thousands)</th><th>2026</th><th>2025</th><th>2026</th><th>2025</th></tr>
<tr><td>Adjusted EBITDA</td><td>11,284</td><td>13,941</td><td>36,408</td><td>41,279</td></tr></table>'''
    row = next(row['observation'] for row in selected(html)
               if row['observation']['excerpt_format'] == 'TABLE_CONTEXT')
    assert scope in row['table_preceding_context']
    assert "Mountain JV's financial performance" in row['excerpt']
    assert 'Nine Months Ended' in row['excerpt']
    assert row['numeric_authority'] == 'CONTEXT_ONLY_NOT_REGISTERED'


def test_incident_identity_recognition_and_current_payment_do_not_merge_periods():
    html = '''<p>In November 2025, the company became aware of a data incident involving
unauthorized access to customer accounts by a former employee (the “Incident”).</p>
<p>The fire resulted in an increase to our operating loss of $248 million for the three
months ended September 30, 2026, including inventory losses of $95 million and fixed asset
impairments and other related losses of $153 million.</p>
<p>During the second quarter of 2026, we recognized the $410 million administrative fines,
which was unpaid as of September 30, 2026.</p>
<p>The company paid the earlier administrative fine in six installments over two years
and made the first payment in October 2024 and the last payment in June 2026.</p>
<p>Separately, on October 8, 2026, the company received approval to pay the administrative
fines in six installments over a two-year period.</p>
<p>We experienced a lower year-over-year growth rate in active customers in each quarter
of 2026 primarily due to the impact of the Incident.</p>'''
    rows = selected(html)
    quotes = text(rows)
    assert all(value in quotes for value in ('November 2025', '$248', '$95', '$153',
                                            'second quarter of 2026', '$410', 'October 8, 2026'))
    approval = next(row['observation'] for row in rows if 'received approval' in row['observation']['excerpt'])
    assert 'cash_payment' in approval['evidence_topics']
    assert '2024' not in approval['excerpt'] and '$410' not in approval['excerpt']
    # Receipt of permission is reported; it is not evidence of a completed payment.
    assert approval['classification'] == 'COMPANY_REPORTED_OBSERVATION'


def test_coverage_is_budgeted_and_prioritizes_causes_not_six_slots():
    paragraphs = [f'<p>Revenue increased due to higher customer demand for product category {i}.</p>'
                  for i in range(250)]
    paragraphs += [
        '<p>Gain on digital assets was $413.8 million for the current quarter. '
        'The favorable variance was primarily driven by a change in the market.</p>',
        '<p>Reserve income decreased due to lower average yields for the quarter.</p>',
        '<p>In November 2025, the company became aware of unauthorized access to customer accounts.</p>',
        '<p>During the second quarter of 2026, we recognized administrative fines that remained unpaid.</p>',
        '<p>On October 8, 2026, the company received approval to pay the fines in six installments.</p>',
        '<p>We experienced a lower year-over-year growth rate in active customers due to the incident.</p>',
        '<p>Cash flows from operating activities decreased due to working capital needs.</p>',
        '<p>The company completed the expansion of manufacturing capacity during the current quarter.</p>',
    ]
    rows = selected(''.join(paragraphs))
    assert len(rows) > 6
    encoded = sum(len(json.dumps(row, ensure_ascii=False, sort_keys=True).encode()) for row in rows)
    assert encoded <= _MAX_EXCERPT_BYTES
    coverage = rows[0]['observation']['coverage']
    assert coverage['selected_count'] == len(rows)
    assert coverage['candidate_count'] > len(rows)
    assert coverage['omitted_topics'] == []
    assert 'company_adjusted_earnings' in coverage['unavailable_topics']
    assert all(value in text(rows) for value in ('digital assets was', 'lower average yields',
        'unauthorized access', 'recognized administrative fines', 'received approval',
        'lower year-over-year growth rate', 'Cash flows', 'manufacturing capacity'))


def test_exact_duplicate_does_not_consume_second_coverage_position():
    cause = '<p>Reserve income decreased due to lower average yields for the quarter.</p>'
    rows = selected(cause * 20)
    assert len(rows) == 1
    assert rows[0]['observation']['coverage']['candidate_count'] == 1


@pytest.mark.parametrize('wrapper', [
    '<div hidden>{}</div>', '<table style="display:none">{}</table>', '<ix:hidden>{}</ix:hidden>',
])
def test_hidden_narrative_or_table_does_not_supply_context(wrapper):
    inside = '''<p>Revenue increased due to higher customer demand during the current quarter.</p>
<table><tr><th>Three Months Ended September 30, 2026</th><th>2025</th></tr>
<tr><td>Adjusted EBITDA</td><td>33,026</td><td>30,481</td></tr></table>'''
    assert selected(wrapper.format(inside)) == []


@pytest.mark.parametrize('headers', ['', '<tr><th>Current</th><th>Prior</th></tr>'])
def test_unanchored_table_does_not_gain_a_report_period_from_metadata(headers):
    assert selected('<table>' + headers + '<tr><td>Adjusted EBITDA</td>'
                    '<td>33,026</td><td>30,481</td></tr></table>') == []


def test_new_metadata_reaches_existing_context_only_projection_and_tampering_rejects():
    rows = selected('<p>Reserve income decreased due to lower average yields for the quarter.</p>')
    filing = view(rows)
    projected = filing_observations(filing)
    assert projected[0]['observation']['selection_version'] == 'FILING_EVIDENCE_COVERAGE_V2'
    assert projected[0]['observation']['coverage']['selected_count'] == 1
    ref = 'canonical:earnings_comparison:example'
    final = dict(eligible_non_price_evidence=[dict(ref_id=ref)], source_use_projection={
        'source_permissions': [dict(ref_id=ref, allowed_uses=['PASS_A_ARCHETYPE'])]})
    assert pass_a_filing_context(filing, final) == projected
    rows[0]['observation']['excerpt'] += ' Unauthorized editorial change.'
    assert filing_observations(filing) == []


def test_legacy_source_row_still_projects_without_new_required_fields():
    rows = selected('<p>Revenue increased due to higher customer demand during the current quarter.</p>')
    native = rows[0]['observation']
    for key in ('selection_version', 'coverage', 'evidence_topics', 'numeric_authority', 'excerpt_format'):
        native.pop(key, None)
    rows[0]['ref_id'] = digest(native)
    assert filing_observations(view(rows))
