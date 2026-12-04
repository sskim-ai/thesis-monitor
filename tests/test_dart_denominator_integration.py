from copy import deepcopy

import pytest

from app.services.current_fresh_valuation import official_current_bindings
from app.services.filing_per_share import official_methods
from app.services.fresh_valuation_capability import _CLASS_AXIS, _dart_share_note, dart_ordinary_identity
from app.services.new_buyer_input_owner import _filing_eps_observations
from app.services.unified_snapshot_contract import digest
from tests.test_dart_business_report import report
from tests.test_official_current_multiple_binding import source_view


def identity(label):
    sec = dict(ticker='901234', corp_code='12345678', canonical_security_id='test-security',
               exchange='KRX', country='KR', issuer_type='krx', security_type=label, share_class='901234')
    plan = dict(market='kr', provider='opendart', issuer=sec['corp_code'], ticker=sec['ticker'],
                security=sec, identity_sha256=digest(sec))
    return plan, sec


@pytest.mark.parametrize('label, valid', [('Common Stock',True), ('common_stock',True), ('common-stock',True),
    ('Preferred Stock',False), ('ADS',False), ('ETF',False), ('Common Stock REIT',False)])
def test_ordinary_alias_in_exact_bound_krx_identity(label, valid):
    plan, sec = identity(label)
    proof = dart_ordinary_identity(plan, sec)
    assert proof['raw_type'] == label and proof['security_sha256'] == digest(sec)
    assert (proof['normalized_type'] == 'common_stock') == valid
    assert dart_ordinary_identity(dict(plan, identity_sha256='0'*64), sec)['normalized_type'] is None
    assert dart_ordinary_identity(dict(plan, issuer='00000000'), sec)['normalized_type'] is None


@pytest.mark.parametrize('exchange', ['KRX', 'KOSPI', 'KOSDAQ'])
def test_verified_ordinary_spelling_reaches_registered_ratio_and_conflict_blocks(tmp_path, exchange):
    plan, sec = identity('Common Stock')
    sec.update(canonical_company_id='ex',company_name='Fictional Co.', exchange=exchange)
    before = digest(sec)
    view = source_view(tmp_path,currency='KRW',security=sec)
    assert digest(sec) == before == view.security_sha256 and sec['security_type'] == 'Common Stock'
    ratio = official_current_bindings(view)['PER']
    assert ratio['registry']['registered'] and ratio['registry']['unit'] == 'x'
    proof = ratio['fact']['official_current_multiple']
    assert proof['denominator'] == 2 and proof['value'] == 10 and proof['price_session'] == '2026-02-09'
    assert set(proof['price_basis_receipts']) == {'adjusted_daily','adjusted_weekly','unadjusted_weekly_valuation'}
    assert set(proof['occurrence_ids']) == {r['occurrence_id'] for r in view.denominator_candidate_inventory if r['selected']}
    scope = view.denominator_scope_receipt['raw_source_projection']
    bound_plan = dict(plan, security=sec, identity_sha256=before)
    for kw in (dict(identity_conflict=True), dict(issuer_bridge={'status':'PASS'})):
        blocked = official_methods({'plan':bound_plan}, scope, sec, {}, **kw)
        assert all(not m['qualified'] for m in blocked.values())
        assert _filing_eps_observations(blocked['PER']) == []


@pytest.mark.parametrize('change', [
    {'exchange': 'KONEX'}, {'exchange': 'NASDAQ'}, {'country': 'US'},
    {'security_type': 'preferred_stock'}, {'share_class': 'preferred'},
    {'issuer_type': 'adr'}, {'adr_identifier': 'foreign-depositary'}, {'adr_ratio': 2},
])
def test_submarket_normalization_keeps_class_country_and_depositary_guards(change):
    _, sec = identity('common_stock')
    sec.update(exchange='KOSDAQ')
    sec.update(change)
    plan = dict(market='kr', provider='opendart', issuer=sec['corp_code'], ticker=sec['ticker'],
                security=deepcopy(sec), identity_sha256=digest(sec))
    assert dart_ordinary_identity(plan, sec)['normalized_type'] is None


def test_submarket_adaptation_does_not_rebind_a_changed_frozen_identity():
    plan, sec = identity('common_stock')
    plan['security'] = deepcopy(sec)
    sec['exchange'] = 'KOSDAQ'
    assert dart_ordinary_identity(plan, sec)['normalized_type'] is None


@pytest.mark.parametrize('exchange', ['KOSPI', 'KOSDAQ'])
def test_submarket_identity_reaches_existing_common_book_owner_without_changing_operands(exchange):
    from app.services.fresh_valuation_capability import _dart_methods
    from tests.test_dart_common_bps import API, HEADER, SOURCE, balance, supply
    _, sec = identity('common_stock')
    sec.update(exchange=exchange, corp_code=SOURCE['corp_code'])
    plan = dict(market='kr', provider='opendart', issuer=sec['corp_code'], ticker=sec['ticker'],
                security=deepcopy(sec), identity_sha256=digest(sec), cutoff='2026-11-17T00:00:00+09:00')
    xml = (HEADER + balance() + supply() + '</BODY></DOCUMENT>').encode()
    proof = dict(SOURCE, ticker=sec['ticker'], zip_sha256='b'*64, retrieved_at=plan['cutoff'])
    projected = _dart_methods([deepcopy(API)], sec, dart_ordinary_identity(plan, sec), (xml, proof),
                             _dart_share_note(xml, proof), plan, {})
    assert projected['PBR']['qualified'] and projected['PBR']['value'] == 120/45
    assert projected['PBR']['operands']['common_equity_krw'] == 120
    assert sec == plan['security'] and digest(sec) == plan['identity_sha256']
    sec['share_class'] = 'preferred'
    plan.update(security=deepcopy(sec), identity_sha256=digest(sec))
    denied = _dart_methods([deepcopy(API)], sec, dart_ordinary_identity(plan, sec), (xml, proof),
                          _dart_share_note(xml, proof), plan, {})
    assert not denied['PBR']['qualified']


def test_q3_class_book_cannot_use_annual_or_half_year_instant():
    def row(period, value):
        return (f'<TR><TD>(단위: 주)</TD><TE ACODE="ifrs-full_NumberOfSharesOutstanding" '
                f'ACONTEXT="CFY2026e{period}{_CLASS_AXIS}">{value}</TE></TR>')
    raw = report(row('TQA', 11) + row('FY', 99) + row('HA', 55))
    proof = dict(corp_code='12345678',report_code='11014',receipt_no='r',xml_sha256='a'*64)
    book = _dart_share_note(raw, proof)['book']
    assert book['ifrs-full_NumberOfSharesOutstanding'] == {11}
    raw = report(row('TQA', 11) + row('TQQ', 12))
    assert _dart_share_note(raw, proof)['book']['ifrs-full_NumberOfSharesOutstanding'] == {11, 12}


def test_dart_model_context_keeps_one_proven_fy_reference_and_like_for_like_recent_periods():
    sample = dict(metric='basic_eps', role='current', period_type='QUARTER', subject_class='ORDINARY',
        currency='KRW', unit='KRW/shares', unit_scale=1, xml_unit_confirmed=True, profit_scope='TOTAL',
        statement_basis='CFS', publication_date='2026-11-09', accession='r', xml_sha256='a'*64,
        period_start='2026-07-01',period_end='2026-09-30',value=7,occurrence_id='q3')
    ytd = dict(sample,period_start='2026-01-01',period_type='INTERIM_CUMULATIVE',occurrence_id='ytd',value=24)
    prior = dict(sample,role='prior',period_start='2025-07-01',period_end='2025-09-30',value=4,occurrence_id='prior')
    annual = dict(sample,period_start='2025-01-01',period_end='2025-12-31',period_type='ANNUAL',role='prior',
        method='CURRENT_VINTAGE_SUMMARY_REFERENCE',historical_public_vintage=False,value=19,occurrence_id='fy')
    add = [dict(sample, value=9, profit_scope='CONTINUING'), dict(prior,unit_scale=1000,value=14)]
    proof = dict(observations=[*add,sample,prior,ytd], annual_references=[annual,dict(annual,subject_class='UNRESOLVED')])
    sent = _filing_eps_observations(proof)
    assert [(o['occurrence_id'], o['value']) for o in sent] == [('q3',7),('prior',4),('fy',19)]
    assert sent[-1]['current_vintage_annual_reference'] and sent[-1]['publication_date']=='2026-11-09'
    assert all('current_vintage_annual_reference' not in o for o in sent[:-1])
    mixed = deepcopy(proof)
    mixed['annual_references'].append(dict(annual,value=91))
    assert not any(o.get('current_vintage_annual_reference') for o in _filing_eps_observations(mixed))
    contradictory_note = dict(annual,value=20,method=None)
    observations = dict(proof,observations=[sample, contradictory_note],
                        annual_references=[annual,dict(annual,metric='eps_method_unresolved')])
    assert [r['occurrence_id'] for r in _filing_eps_observations(observations)] == ['q3']
