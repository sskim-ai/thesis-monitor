"""Issuer-neutral selection of retained material financial context."""
import json

import pytest

from app.services.reported_filing_context import (
    _MAX_EXCERPT_BYTES,
    _MATERIAL_COVERAGE_TOPICS,
    extract_filing,
    select_observations,
)
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


_PLAN = {'ticker': 'ANY', 'issuer': '0000000001',
         'security': {'canonical_security_id': 'SEC'}}
_FILING = {'accessionNumber': '0000000001-26-000001', 'form': '10-Q',
           'filingDate': '2026-12-16', 'reportDate': '2026-11-22'}


def _replay(html):
    raw = ('<html><body>' + html + '</body></html>').encode()
    texts, fields = extract_filing(_PLAN, _FILING, 'annual.htm', raw)
    observed = select_observations(texts, fields)
    assert not fields
    assert sum(len(json.dumps(row, ensure_ascii=False, sort_keys=True).encode('utf-8'))
               for row in observed) <= _MAX_EXCERPT_BYTES
    for row in observed:
        assert row['kind'] == 'FILING_EXCERPT_CONTEXT_ONLY'
        assert row['ref_id'] == digest(row['observation'])
        assert row['observation']['raw_artifact_sha256'] == sha256_bytes(raw)
        assert row['observation']['ticker'] == 'ANY'
        assert row['observation']['numeric_authority'] == 'CONTEXT_ONLY_NOT_REGISTERED'
        assert 'numeric_registry_entry' not in row
    if observed:
        coverage = observed[0]['observation']['coverage']
        assert coverage['selected_count'] == len(observed)
        assert sorted(set().union(*(set(row['observation']['evidence_topics']) for row in observed))) == coverage['selected_topics']
        assert not set(coverage['selected_topics']) & set(coverage['omitted_topics'])
    return [row['observation'] for row in observed]


def _topic(observed, topic):
    return [row for row in observed if topic in row['evidence_topics']]


@pytest.mark.parametrize('topic,source', [
    ('material_dividend', 'The Board declared a special cash dividend of $12 per share which was paid on December 4.'),
    ('refund_or_rebate', 'During the current quarter we received $201 million in tariff refunds, recorded as a reduction to merchandise costs.'),
    ('discrete_tax', 'The effective tax rate was favorably impacted by $21 million in discrete tax benefits.'),
    ('nonoperating_income_outlook', 'We expect interest income to decline by $44 million during the remainder of this fiscal year.'),
    ('customer_renewal', 'Our membership renewal rate was 91.4% this quarter across all markets.'),
    ('working_capital_timing', 'The change in accounts payable was due primarily to timing of supplier payments.'),
    ('financing_maturity', 'Our revolving credit facility has borrowing capacity of $401 million, with no borrowings outstanding.'),
])
def test_precise_topic_retained_without_numeric_authority(topic, source):
    observed = _replay('<p>' + source + '</p>')
    assert any(row['excerpt'] == source for row in _topic(observed, topic))


def test_management_outlook_retains_actual_dividend_antecedent():
    declared = 'The Board declared a special cash dividend of $12 per share, which was paid on December 4.'
    outlook = 'Because this payment reduced cash, we expect interest income to decline by $44 million.'
    observed = _replay('<p>' + declared + ' ' + outlook + '</p>')
    assert any(row['excerpt'] == declared and row['classification'] == 'COMPANY_REPORTED_OBSERVATION'
               for row in _topic(observed, 'material_dividend'))
    assert any(row['excerpt'] == declared + ' ' + outlook and row['classification'] == 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'
               for row in _topic(observed, 'nonoperating_income_outlook'))


def test_discrete_tax_plan_is_not_management_outlook():
    tax = 'The effective tax rate was favorably impacted by discrete tax benefits of $32 related to our 401(k) plan and $10 related to compensation.'
    observed = _replay('<p>' + tax + '</p>')
    assert _topic(observed, 'discrete_tax')[0]['classification'] == 'COMPANY_REPORTED_OBSERVATION'
    future = 'We expect discrete tax benefits of $32 related to our 401(k) plan.'
    assert _topic(_replay('<p>' + future + '</p>'), 'discrete_tax')[0]['classification'] == 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'


def test_refund_amount_allocation_and_reinvestment_are_same_source_quote():
    receipt = 'During the quarter we received $44 million in tariff refunds, $40 million recorded as a reduction to merchandise costs and $4 million recorded as interest income.'
    reinvestment = 'A portion of these refunds was invested in reducing prices for members.'
    observed = _replay('<p>' + receipt + ' ' + reinvestment + '</p>')
    assert any(row['excerpt'] == receipt + ' ' + reinvestment for row in _topic(observed, 'refund_or_rebate'))
    separate = _replay('<p>' + receipt + '</p><p>' + reinvestment + '</p>')
    assert not any(row['excerpt'] == receipt + ' ' + reinvestment for row in separate)


def test_customer_fee_and_renewal_source_context():
    membership = 'Membership fee revenue increased 8%, driven by new members.'
    renewal = 'At the end of the quarter our renewal rates were 91.4% across all markets.'
    observed = _replay('<p>' + membership + ' ' + renewal + '</p>')
    assert any(row['excerpt'] == membership + ' ' + renewal for row in _topic(observed, 'customer_renewal'))
    assert not _topic(_replay('<p>' + renewal + '</p>'), 'customer_renewal')


def test_hidden_disclaimer_and_market_price_filters_not_bypassed():
    hidden = 'Our special cash dividend of $12 per share was paid in December.'
    disclaimer = 'Forward-looking statements: we expect interest income to decline by $44 million.'
    price = 'We expect interest income to decline by $44 million because of the stock price.'
    observed = _replay('<div style="display:none">' + hidden + '</div><p>' + disclaimer + '</p><p>' + price + '</p>')
    assert not any(set(row['evidence_topics']) & set(_MATERIAL_COVERAGE_TOPICS) for row in observed)


def test_unqualified_incidental_terms_not_treated_as_material():
    source = '<p>Special cash dividends may be approved in accordance with policy.</p><p>We have tariff refunds.</p><p>We measure interest income in accordance with policy.</p><p>Our renewal rates were discussed in the previous meeting.</p>'
    assert not any(set(row['evidence_topics']) & set(_MATERIAL_COVERAGE_TOPICS) for row in _replay(source))


def _debt_table():
    return ('<table><tr><th>Note</th><th>November 22, 2026</th><th>August 30, 2026</th></tr>'
            + ''.join('<tr><td>3.000% Senior Notes due ' + month + ' 2027</td><td>100</td><td>200</td></tr>'
                      for month in ('May', 'June', 'July', 'August')) + '</table>')


def test_liability_table_scope_header_and_bound():
    heading = 'The carrying value of the Company’s long-term debt consisted of the following:'
    observed = _replay('<p>' + heading + '</p><p>In millions</p>' + _debt_table())
    table = [row for row in _topic(observed, 'financing_maturity') if row['excerpt_format'] == 'TABLE_CONTEXT']
    assert len(table) == 2
    assert all(row['table_preceding_context'] == [heading, 'In millions'] for row in table)
    assert all(row['table_headers'][0] == ['Note', 'November 22, 2026', 'August 30, 2026'] for row in table)
    assert all(row['table_row'][1:] == ['100', '200'] for row in table)
    assert table[0]['classification'] == 'COMPANY_REPORTED_OBSERVATION'
    # A stale debt heading must not relabel an unrelated holdings table.
    observed = _replay('<p>' + heading + '</p><p>Our investment holdings were as follows:</p>' + _debt_table())
    assert not [row for row in _topic(observed, 'financing_maturity') if row['excerpt_format'] == 'TABLE_CONTEXT']


def test_existing_topics_unmodified_when_no_material_candidates():
    source = 'Sales increased because of customer demand and increased shipments throughout the third quarter.'
    observed = _replay('<p>' + source + '</p>')
    assert observed[0]['excerpt'] == source
    assert observed[0]['evidence_topics'] == ['operations']
    assert not set(_MATERIAL_COVERAGE_TOPICS) & set(observed[0]['coverage']['unavailable_topics'])


def test_material_and_legacy_evidence_share_existing_byte_bound():
    # More than fits the original 24KiB envelope; retain the operating and
    # specific material families, not a long sequence of repayment rows.
    observed = _replay(
        '<p>Sales increased because of improved customer demand and higher shipments.</p>'
        '<p>The Board declared a special cash dividend of $12 per share which was paid on December 4.</p>'
        '<p>The carrying value of the Company’s long-term debt consisted of the following:</p>' + _debt_table()
        + ''.join('<p>Sales increased because of improved customer demand through channel ' + str(i)
                  + ' and ' + ('shipment volumes ' * 70) + '.</p>' for i in range(90)))
    assert 'operations' in observed[0]['coverage']['selected_topics']
    assert _topic(observed, 'material_dividend')
    assert len([row for row in _topic(observed, 'financing_maturity') if row['excerpt_format'] == 'TABLE_CONTEXT']) <= 2
