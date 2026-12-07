"""Read-only worklist over existing KR PIT weekly audit records.

This consumes retained owner audits, not financial data or grants. A candidate
week is an upper bound, never a newly qualified observation. The accession is
one potential source document, even if PER/PBR and many weeks reference it.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
import re

MISSING = 'MISSING_FILED_VERSION_ORIGINAL'


def _date(value):
    try:
        if not isinstance(value, str):
            return None
        out = date.fromisoformat(value)
        return out if out.isoformat() == value else None
    except ValueError:
        return None


def _positive(value):
    try:
        n = Decimal(str(value))
        return n.is_finite() and n > 0
    except (InvalidOperation, ValueError):
        return False


def prioritize_missing_originals(audits):
    """Deduplicate across methods, metrics, weeks and issuer-level accessions.

    Input is the already-stored ``kr-pit-weekly-v1`` audit. Reject mixed
    assessment sessions or duplicate security audits. Never mutate inputs,
    treat a missing original as a proof of denominator suitability, or issue a
    collection plan. Existing live owner must check actual retained availability.
    """
    docs = {}
    all_slots = set()
    valid_slots = set()
    missing_slots = set()
    clean_slots = set()
    price_confirmed_slots = set()
    known_original_receipts = set()
    versions = set()
    seen_security = set()
    for audit in audits:
        if audit.get('contract') != 'kr-pit-weekly-v1':
            raise ValueError('expected retained KR PIT weekly audit')
        ident = audit['identity']
        issuer, sid, ticker = (ident[k] for k in ('corp_code','security_id','ticker'))
        if (not re.fullmatch(r'\d{8}', issuer) or not re.fullmatch(r'\d{6}', ticker)
                or not isinstance(sid,str) or not sid or ident.get('currency')!='KRW'
                or ident.get('share_class')!='ORDINARY'):
            raise ValueError('invalid retained audit identity')
        session = _date(audit.get('assessment_session'))
        if session is None or sid in seen_security:
            raise ValueError('duplicate security or missing assessment session')
        seen_security.add(sid);versions.add(session)
        if len(versions)!=1:
            raise ValueError('mixed assessment sessions')
        if not re.fullmatch(r'[a-f0-9]{64}',audit.get('archive_sha256','')):
            raise ValueError('invalid retained archive reference')
        for family, methods in audit['weeks'].items():
            if family not in ('PER','PBR'):
                raise ValueError('unsupported valuation family')
            for method, rows in methods.items():
                seen_week=set()
                for row in rows:
                    week=_date(row.get('week_end_session'))
                    observed_session=_date(row.get('session'))
                    if (week is None or week>session or week in seen_week or observed_session is None
                            or observed_session>week or observed_session.isocalendar()[:2]!=week.isocalendar()[:2]):
                        raise ValueError('invalid or duplicate weekly observation')
                    seen_week.add(week)
                    slot=(sid,family,week.isoformat());all_slots.add(slot)
                    receipt=row.get('filing_receipt_no'); reasons=set(row.get('reasons',[]))
                    valid=row.get('status')=='VALID'
                    if valid:
                        valid_slots.add(slot)
                    if isinstance(receipt,str) and re.fullmatch(r'\d{14}',receipt) and row.get('denominator_confirmed') is True:
                        known_original_receipts.add(receipt)
                    if MISSING not in reasons or valid:
                        continue
                    missing_slots.add(slot)
                    if not isinstance(receipt,str) or not re.fullmatch(r'\d{14}',receipt):
                        continue
                    effective=_date(row.get('effective_session'))
                    period_end=_date(row.get('filing_period_end'))
                    if not effective or not period_end or not period_end<=effective<=observed_session:
                        continue
                    # Date-only publication retains the existing owner effective
                    # session. Do not reconstruct or advance that session here.
                    price_ok=(row.get('price_confirmed') is True and _positive(row.get('price'))
                              and isinstance(row.get('price_ref'),str) and bool(row['price_ref']))
                    doc=docs.setdefault(receipt,dict(corp_code=issuer,filing_receipt_no=receipt,
                        tickers=set(),all_slots=set(),price_slots=set(),clean_slots=set(),
                        periods=set(),effective_sessions=set(),other_reasons=set()))
                    if doc['corp_code']!=issuer:
                        raise ValueError('same accession bound to different issuers')
                    doc['tickers'].add(ticker);doc['all_slots'].add(slot)
                    doc['periods'].add(period_end.isoformat());doc['effective_sessions'].add(effective.isoformat())
                    doc['other_reasons'].update(reasons-{MISSING})
                    if price_ok:
                        doc['price_slots'].add(slot);price_confirmed_slots.add(slot)
                        if reasons=={MISSING}:
                            doc['clean_slots'].add(slot);clean_slots.add(slot)
    result=[]
    # An alternative method already valid at the same metric/week is not an
    # increment in unique covered weeks for this diagnostic.
    for receipt,d in docs.items():
        slots=d['all_slots']-valid_slots; priced=d['price_slots']-valid_slots; clean=d['clean_slots']-valid_slots
        row=dict(filing_receipt_no=receipt,corp_code=d['corp_code'],tickers=sorted(d['tickers']),
                 periods=sorted(d['periods']),effective_sessions=sorted(d['effective_sessions']),
                 missing_metric_weeks=len(slots),price_confirmed_metric_weeks=len(priced),
                 original_only_recorded_blocker_metric_weeks=len(clean),
                 original_only_recorded_blocker_security_weeks=len({(s,w) for s,_,w in clean}),
                 original_only_by_metric={f:sum(k==f for _,k,_ in clean) for f in ('PER','PBR')},
                 other_recorded_reasons=sorted(d['other_reasons']),
                 denominator_already_confirmed_elsewhere=receipt in known_original_receipts,
                 next_step=('RECONCILE_RETAINED_RECORDS' if receipt in known_original_receipts else
                            'CHECK_RETAINED_ORIGINAL_THEN_EXISTING_SOURCE_PLAN'))
        result.append(row)
    result.sort(key=lambda r:(r['denominator_already_confirmed_elsewhere'],
        -r['original_only_recorded_blocker_security_weeks'],
        -r['original_only_recorded_blocker_metric_weeks'],
        -r['price_confirmed_metric_weeks'],r['filing_receipt_no']))
    return dict(assessment_session=next(iter(versions)).isoformat() if versions else None,
        securities=len(seen_security),target_metric_weeks=len(all_slots),valid_metric_weeks=len(valid_slots),
        missing_original_metric_weeks=len(missing_slots-valid_slots),
        price_confirmed_missing_original_metric_weeks=len(price_confirmed_slots-valid_slots),
        original_only_recorded_blocker_metric_weeks=len(clean_slots-valid_slots),
        distinct_candidate_documents=len(result),candidates=result,
        interpretation='UPPER_BOUND_ONLY_NOT_NEWLY_QUALIFIED_OR_COLLECTION_AUTHORIZED')
