from datetime import date, timedelta

import pytest

from app.services.historical_valuation_service import freeze_kr_history, read_frozen_kr_history
from app.services.kr_valuation_archive import PRICE_BASIS, reconstruct_archive, valid_week_coverage
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest


IDENTITY = dict(ticker='111111',corp_code='12345678',security_id='ordinary-111111',
                currency='KRW',share_class='ORDINARY')
METHOD = 'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS'
BASE = dict(identity=IDENTITY, listed_from='2026-11-02', assessment_session='2026-11-27',
            dataset_frozen_at='2026-12-01T18:00:00+09:00')


def filing(accession, published, *, amount=10, precise=False, period='2026-09-30', **extra):
    row = dict(receipt_no=accession, period_end=period, public_available_at=published,
        publication_precision='TIME' if precise else 'DATE', retrieved_at='2026-12-01T17:30:00+09:00',
        zip_sha256='e'*64, xml_sha256='f'*64,
        denominators={'PER':dict(qualified=True,method=METHOD,value=amount, period_end=period, currency='KRW',
                                 evidence_refs=['earnings-shares'],share_basis='one',statement_basis='CFS',
                                 share_class='ORDINARY',unit='KRW/shares',unit_scale=1,
                                 total_profit_scope='TOTAL',eps_class='BASIC')})
    row.update(extra)
    return row


def price(day, amount=100, **extra):
    row = dict(session=day, security_id=IDENTITY['security_id'], currency='KRW', basis=PRICE_BASIS,
        share_basis='one',price=amount,captured_at='2026-12-01T17:00:00+09:00',source_sha256='a'*64)
    return dict(row, **extra)


def series(filings, prices, **extra):
    return reconstruct_archive(filings=filings, prices=prices, **dict(BASE,**extra))


def test_publication_day_precision_and_corrections_preserve_vintage():
    a,b='20261106000001','20261120000002'
    rows = [filing(a,'2026-11-06'),filing(b,'2026-11-20T16:20:00+09:00',precise=True,amount=20,
                                        correction=True,original_receipt_no=a)]
    out = series(rows,[price(d) for d in ('2026-11-06','2026-11-13','2026-11-20','2026-11-27')])
    weeks = out['weeks']['PER'][METHOD]
    assert [r['status'] for r in weeks]==['MISSING','VALID','VALID','VALID']
    assert [r['multiple'] for r in weeks[1:]]==[10,10,5]
    assert weeks[-1]['effective_session']=='2026-11-23' and weeks[1]['effective_session']=='2026-11-09'
    assert weeks[1]['retrieved_at']=='2026-12-01T17:30:00+09:00'
    assert weeks[1]['source_kind']=='RECONSTRUCTED_DART_PIT'

    rows[0]['retrieved_at']=None
    out = series(rows,[price(d) for d in ('2026-11-06','2026-11-13','2026-11-20','2026-11-27')])
    weeks = out['weeks']['PER'][METHOD]
    assert weeks[1]['reasons']==['MISSING_FILED_VERSION_ORIGINAL'] and weeks[3]['multiple']==5


def test_before_close_and_partial_week_and_px_conflict_scope():
    a='20261106000001'
    rows=[filing(a,'2026-11-06T11:20:00+09:00',precise=True)]
    prices=[price('2026-11-06'),price('2026-11-13'),price('2026-11-13',90),
            price('2026-11-20',share_basis='another'),price('2026-11-24')]
    out=series(rows,prices,assessment_session='2026-11-25')
    weeks=out['weeks']['PER'][METHOD]
    assert len(weeks)==3
    assert [r['status'] for r in weeks]==['VALID','CONFLICT','UNRESOLVED']
    assert weeks[0]['effective_session']=='2026-11-06'
    assert weeks[1]['reasons']==['CONFLICT_SAME_SESSION_PRICE']
    assert weeks[2]['reasons']==['UNRESOLVED_DENOMINATOR_PRICE_SHARE_BASIS']


def test_newer_filing_without_operands_does_not_carry_older_value():
    rows=[filing('20260815000001','2026-08-15',period='2026-06-30'),
          filing('20261120000002','2026-11-20',denominators={},retrieved_at=None)]
    out=series(rows,[price('2026-11-13'),price('2026-11-27')])
    weeks=out['weeks']['PER'][METHOD]
    assert weeks[1]['status']=='VALID'
    assert weeks[3]['reasons']==['MISSING_FILED_VERSION_ORIGINAL']


def test_later_version_of_dependency_blocks_older_interim_denominator_even_without_new_interim():
    a,b,c='20260320000001','20261105000001','20261120000002'
    old_annual=filing(a,'2026-03-20',period='2025-12-31')
    interim=filing(b,'2026-11-05')
    interim['denominators']['PER'].update(dependency_receipts=[a])
    correction=filing(c,'2026-11-20',period='2025-12-31',correction=True,
                      original_receipt_no=a,denominators={},retrieved_at=None)
    out=series([old_annual,interim,correction],[price('2026-11-13'),price('2026-11-27')])
    weeks=out['weeks']['PER'][METHOD]
    assert weeks[1]['status']=='VALID'
    assert weeks[3]['reasons']==['UNRESOLVED_DEPENDENT_FILING_SUPERSEDED']


def test_nonpositive_denominator_is_observed_and_separate_from_missing():
    out=series([filing('20261105000001','2026-11-05',amount=-10)],
               [price('2026-11-06'),price('2026-11-13'),price('2026-11-20')])
    coverage=out['methods']['PER'][METHOD]['coverage']
    assert (coverage['nonpositive_weeks'],coverage['target_weeks'],coverage['valid_weeks'])==(4,4,0)
    assert coverage['observed_weeks']==3 and coverage['reasons']['MISSING_PRICE']==1
    assert valid_week_coverage({'valid_weeks':209,'target_weeks':261})
    assert not valid_week_coverage({'valid_weeks':208,'target_weeks':261})


def test_archive_frozen_link_admitted_in_existing_regular_source_and_corruption_is_detected(tmp_path):
    root = tmp_path / 'kr-2026-12-02' / 'source'
    archive_dir = tmp_path / 'kr-pit-archive'
    listing = [filing('20261105000001','2026-11-05')]
    payload = dict(BASE,filings=listing,prices=[price('2026-11-27')])
    stored = dict(payload=payload,sha256=digest(payload))
    durable_json(archive_dir/'111111.json',stored,exclusive=True)
    freeze_kr_history(root,'2026-12-02',['111111'],cutoff='2026-12-02T16:30:00+09:00')
    path = root / 'financial' / '111111'
    frozen=read_frozen_kr_history(path,ticker='111111',session='2026-12-02')
    assert frozen['series'][0]['archive']['archive_sha256']==stored['sha256']
    assert frozen['series'][0]['archive_methods']['PER'][METHOD]['coverage']['valid_weeks']==1
    assert (path/'kr-pit-archive-input.json').exists()
    (path/'kr-pit-weekly-audit.json').write_text('{}')
    assert read_frozen_kr_history(path,ticker='111111',session='2026-12-02') is None

    before = tmp_path / 'kr-2026-11-30' / 'source'
    freeze_kr_history(before,'2026-11-30',['111111'],cutoff='2026-11-30T16:30:00+09:00')
    assert not (before/'financial'/'111111'/'kr-pit-archive-input.json').exists()


@pytest.mark.parametrize(
    ('expected', 'outcome'),
    [
        (('ordinary-111111', '12345678'), 'FROZEN'),
        (('different-share-class', '12345678'), 'SECURITY_MISMATCH'),
        (('ordinary-111111', '87654321'), 'SECURITY_MISMATCH'),
    ],
)
def test_archive_is_bound_to_current_frozen_security(tmp_path, expected, outcome):
    root = tmp_path/'kr-2026-12-02'/'source'
    payload = dict(BASE, filings=[filing('20261105000001','2026-11-05')],
                   prices=[price('2026-11-27')])
    durable_json(tmp_path/'kr-pit-archive'/'111111.json',
                 dict(payload=payload,sha256=digest(payload)),exclusive=True)
    freeze_kr_history(root, '2026-12-02', ['111111'], cutoff='2026-12-02T16:30:00+09:00',
                      expected_securities={'111111': expected})
    ticker = root/'financial'/'111111'
    state = read_frozen_kr_history(ticker, ticker='111111', session='2026-12-02')
    assert state['archive_admission'] == outcome
    assert (ticker/'kr-pit-archive-input.json').exists() == (outcome == 'FROZEN')
    assert bool(state['series']) == (outcome == 'FROZEN')



def test_five_year_archive_requires_209_of_261_despite_identical_span_and_recent_weeks():
    prelim=series([],[],listed_from=None)
    days=[row['session'] for row in prelim['weeks']['PER']['UNRESOLVED']]
    assert len(days)==261
    filings=[]
    for i, session in enumerate(days[::12],1):
        pub=date.fromisoformat(session)-timedelta(days=8)
        accession=f"{pub.strftime('%Y%m%d')}{i:06d}"
        filed=filing(accession,pub.isoformat(),period=(pub-timedelta(days=40)).isoformat())
        filings.append(filed)
    for count, expected in [(209,'QUALIFIED'),(208,'INSUFFICIENT')]:
        discarded=set(range(40,40+261-count))
        selected=[price(d) for i,d in enumerate(days) if i not in discarded]
        result=series(filings,selected,listed_from=None)['methods']['PER'][METHOD]
        assert result['status']==expected
        assert result['coverage']['valid_weeks']==count and result['coverage']['target_weeks']==261
        assert result['statistics']['history_quality']=='high'
        assert result['coverage']['target_first_session']==days[0]
        assert result['coverage']['max_missing_weeks']==261-count



def test_partial_discovery_does_not_prove_no_new_filing_and_complete_ranges_are_merged():
    listing = [filing('20261105000001','2026-11-05')]
    prices = [price('2026-11-13')]
    left=dict(from_date='2026-11-01',to_date='2026-11-10',complete=True)
    right=dict(from_date='2026-11-11',to_date='2026-12-01',complete=False)
    bad = series(listing,prices,discovery_windows=[left,right])['weeks']['PER'][METHOD][1]
    assert bad['status']=='UNRESOLVED' and bad['reasons']==['UNRESOLVED_INCOMPLETE_DISCOVERY']
    good = series(listing,prices,discovery_windows=[left,dict(right,complete=True)])['weeks']['PER'][METHOD][1]
    assert good['status']=='VALID'


def test_terminal_dedup_and_same_session_value_conflicts_preserve_newer_filing():
    first='20261105000001'
    fixed='20261120000002'
    listing = [filing(first,'2026-11-05'),filing(fixed,'2026-11-20',amount=20,correction=True,
                                               original_receipt_no=first)]
    days = [price('2026-11-13'),price('2026-11-27')]
    def terminal(session, publication, accession, value, close):
        return dict(ticker=IDENTITY['ticker'],security_id=IDENTITY['security_id'],currency='KRW',session=session,
                    price=close,price_ref='b'*64,
                    official={'PER':dict(method=METHOD,period_end='2026-09-30',publication_date=publication,
                                        value=value,simple_multiple=close/value,filing_accessions=[accession])})
    original=terminal('2026-11-13','2026-11-05',first,10,100)
    stale=terminal('2026-11-27','2026-11-05',first,10,110)
    chosen=series(listing,days,regular_observations=[original,stale])['methods']['PER'][METHOD]
    assert chosen['coverage']['valid_weeks']==2 and chosen['conflicting_days']==0
    conflict=terminal('2026-11-27','2026-11-20',fixed,20,110)
    rejected=series(listing,days,regular_observations=[original,conflict])
    assert rejected['methods']['PER'][METHOD]['coverage']['valid_weeks']==1
    assert rejected['weeks']['PER'][METHOD][-1]['reasons']==['CONFLICT_SAME_SESSION_REGULAR_AND_ARCHIVE']
