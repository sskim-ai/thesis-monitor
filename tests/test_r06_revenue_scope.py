"""Offline scope proof regression tests; no network, database or model calls."""
from copy import deepcopy
from datetime import date
import json

import pytest

from app.services.sec_financial_snapshot_service import _companyfacts_snapshots
from app.services.sec_business_field_quality_service import field_errors, reported_comparison_quality

BROAD = 'Revenues'
PART = 'RevenueFromContractWithCustomerExcludingAssessedTax'
FILING = dict(accessionNumber='0000001234-26-000001', filingDate='2026-04-30',
              form='10-Q', primaryDocument='report.htm', reportDate='2026-03-31', role='current')


def entry(value, **changes):
    return dict(val=value, fy=2026, fp='Q1', form='10-Q', filed='2026-04-30',
                start='2026-01-01', end='2026-03-31', accn=FILING['accessionNumber']) | changes


def payload(total=200, part=40, **changes):
    facts = {BROAD: {'units': {'USD': [entry(total)]}}, PART: {'units': {'USD': [entry(part)]}}}
    return {'cik': 1234, 'facts': {'us-gaap': facts}} | changes


def document(total=200, part=40, **changes):
    def cell(concept, value, ident, ctx='ctx'):
        return f'<ix:nonFraction name="us-gaap:{concept}" contextRef="{ctx}" unitRef="u" id="{ident}">{value}</ix:nonFraction>'
    def row(label, cell):
        return f'<tr><td>{label}</td><td>{cell}</td></tr>'
    statement = row('Net sales', cell(BROAD,total,'main')) + row('Net income', cell('ProfitLoss',10,'income'))
    note = row('Sales from contracts with customers (ASC 606)',cell(PART,part,'part')) + row('Total net sales',cell(BROAD,total,'total'))
    raw = f'''<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:us-gaap="http://fasb.org/us-gaap/2026" xmlns:iso4217="http://www.xbrl.org/2003/iso4217"><body>
    <ix:header><xbrli:context id="ctx"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">0000001234</xbrli:identifier></xbrli:entity><xbrli:period><xbrli:startDate>2026-01-01</xbrli:startDate><xbrli:endDate>2026-03-31</xbrli:endDate></xbrli:period></xbrli:context><xbrli:unit id="u"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit></ix:header>
    <div>Condensed Consolidated Statements of Income (Loss)</div><table>{statement}</table>
    <div>Revenue disaggregation</div><table>{note}</table></body></html>'''
    for old,new in changes.get('replacements', []):
        assert old in raw
        raw = raw.replace(old,new)
    return dict(filing=deepcopy(FILING) | changes.get('filing',{}), raw=raw.encode())


def snapshot(p=None, docs=None, ticker='GENERIC'):
    return _companyfacts_snapshots(payload() if p is None else p, ticker,
        primary_documents=[] if docs is None else docs)[0]


def proof(row):
    return next(r.get('revenue_scope_evidence') for r in json.loads(row.raw_financial_fields) if r['field']=='revenue')


def rejected(row):
    assert row.revenue is None
    assert 'sec_business_occurrence_conflict' in json.loads(row.financial_hard_errors)
    assert field_errors(row, 'revenue')


@pytest.mark.parametrize('total,part,ticker', [(200,40,'GENERIC'), (40,200,'ZZZ'),(200,40,'RENAMED')])
def test_documentary_scope_selects_statement_total_not_amount_order(total,part,ticker):
    row=snapshot(payload(total,part),[document(total,part)],ticker)
    assert row.revenue == total
    assert not field_errors(row,'revenue')
    p=proof(row)
    assert p['primary_total']['value'] == str(total)
    assert p['disaggregation_component']['value'] == str(part)
    assert p['disaggregation_total']['value'] == str(total)
    assert p['reason']=='DISTINCT_REPORTED_REVENUE_SCOPES'


@pytest.mark.parametrize('case', ['no_document','duplicate_document','wrong_accession','wrong_filed','wrong_form'])
def test_exact_captured_primary_required(case):
    docs={'no_document': [], 'duplicate_document':[document(),document()],
          'wrong_accession':[document(filing={'accessionNumber':'0000001234-26-000002'})],
          'wrong_filed':[document(filing={'filingDate':'2026-05-01'})],
          'wrong_form':[document(filing={'form':'8-K'})]}[case]
    rejected(snapshot(docs=docs))


@pytest.mark.parametrize('old,new', [
    ('Condensed Consolidated Statements of Income (Loss)','Selected financial highlights'),
    ('Net sales</td>','Regional net sales</td>'),
    ('Total net sales</td>','Regional net sales</td>'),
    ('Sales from contracts with customers (ASC 606)','Other sales'),
    ('id="total">200','id="total">201'),
    ('id="part">40','id="part">41'),
    ('id="main">200','id="main">201'),
    ('0000001234</xbrli:identifier>','0000001235</xbrli:identifier>'),
    ('2026-01-01','2026-01-02'),
    ('iso4217:USD','iso4217:EUR'),
    ('</xbrli:entity>','<xbrli:segment><member>segment</member></xbrli:segment></xbrli:entity>'),
    ('id="total"','id="part"'),
    ('id="part"','id="part" style="display:none"'),
    ('http://fasb.org/us-gaap/2026','http://example.org/custom'),
    ('name="us-gaap:ProfitLoss"','name="us-gaap:Other"'),
])
def test_unsupported_or_mismatched_document_keeps_conflict(old,new):
    rejected(snapshot(docs=[document(replacements=[(old,new)])]))


@pytest.mark.parametrize('concept', [BROAD,PART])
def test_same_scope_conflict_cannot_be_removed(concept):
    p=payload()
    peers=p['facts']['us-gaap'][concept]['units']['USD']
    peers.append(dict(peers[0], val=peers[0]['val']+1))
    rejected(snapshot(p,[document()]))


@pytest.mark.parametrize('concept', [BROAD,PART])
def test_single_concept_and_equal_aliases_unchanged(concept):
    p=payload(200,200)
    base=snapshot(p)
    candidate=snapshot(p,[document(200,200)])
    assert base.model_dump(exclude={"created_at"})==candidate.model_dump(exclude={"created_at"})
    del p['facts']['us-gaap'][concept]
    assert snapshot(p).model_dump(exclude={"created_at"})==snapshot(p,[document()]).model_dump(exclude={"created_at"})


@pytest.mark.parametrize('change', ['missing_scope','wrong_value','wrong_period','missing_receipt_hash','wrong_reason','row_value'])
def test_scope_lineage_tamper_is_not_eligible(change):
    row=snapshot(docs=[document()]); assert not field_errors(row,'revenue')
    raw=json.loads(row.raw_financial_fields)
    scope=next(r for r in raw if r['field']=='revenue')
    receipt=next(r['field_quality'] for r in raw if r['field']=='sec_business_quality' and r['field_quality']['field']=='revenue')
    if change=='missing_scope': del scope['revenue_scope_evidence']
    elif change=='wrong_value': scope['revenue_scope_evidence']['primary_total']['value']='999'
    elif change=='wrong_period': scope['revenue_scope_evidence']['period_end']='2026-03-30'
    elif change=='missing_receipt_hash': del receipt['revenue_scope_evidence_sha256']
    elif change=='wrong_reason': scope['revenue_scope_evidence']['reason']='GUESSED'
    else: row.revenue=999
    row.raw_financial_fields=json.dumps(raw)
    assert field_errors(row,'revenue')


def test_comparison_uses_same_scope_and_exact_receipts():
    p=payload()
    for concept, val in [(BROAD,180),(PART,30)]:
        p['facts']['us-gaap'][concept]['units']['USD'].append(entry(val,start='2025-01-01',end='2025-03-31'))
    before=document(180,30,replacements=[('2026-01-01','2025-01-01'),('2026-03-31','2025-03-31'),('"ctx"','"ctxprior"'),('"u"','"uprior"'),('id="main"','id="mainprior"'),('id="income"','id="incomeprior"'),('id="part"','id="partprior"'),('id="total"','id="totalprior"')])['raw']
    combined=document()['raw'].replace(b'</body></html>',before.split(b'<body>',1)[1])
    docs=[dict(filing=FILING,raw=combined)]
    prior,current=sorted(_companyfacts_snapshots(p,'GENERIC',primary_documents=docs),key=lambda r:r.financial_period_end)
    assert not field_errors(prior,'revenue') and not field_errors(current,'revenue')
    report=reported_comparison_quality(formal=current,comparison=prior,ticker='GENERIC',cutoff=date(2026,5,1))
    assert report['status']=='PASS'
    fact=report['comparative_observations'][0]
    assert fact['metric']=='revenue' and fact['delta']==20
    # Same filing and same source payload, but contract-only prior is not the same concept.
    p['facts']['us-gaap'][BROAD]['units']['USD'].pop()
    prior,current=sorted(_companyfacts_snapshots(p,'GENERIC',primary_documents=docs),key=lambda r:r.financial_period_end)
    assert prior.revenue==30 and current.revenue==200
    assert reported_comparison_quality(formal=current,comparison=prior,ticker='GENERIC',cutoff=date(2026,5,1))['status']=='FAIL'
