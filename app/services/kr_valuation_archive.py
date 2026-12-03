"""Rebuild Korean weekly multiples from separately preserved public filing vintages."""
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
import json
import math
import re
from zoneinfo import ZoneInfo

from app.services.unified_snapshot_contract import digest


ARCHIVE_KIND = 'RECONSTRUCTED_DART_PIT'
REGULAR_KIND = 'OBSERVED_REGULAR_TERMINAL'
VERSION = 'kr-pit-weekly-v1'
PRICE_BASIS = 'KRX_REGULAR_CLOSE_UNADJUSTED'
_METRICS = {'PER': 'trailing_pe', 'PBR': 'price_to_book'}
_KST = ZoneInfo('Asia/Seoul')


def _instant(value):
    observed = datetime.fromisoformat(value)
    if observed.utcoffset() is None:
        raise ValueError('archive_timestamp_requires_offset')
    return observed


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value) is not None


def _amount(value):
    try:
        amount = Decimal(str(value))
        return amount if amount.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _latest(rows):
    """Use actual publication ordering, or an explicit correction link for equal vintage."""
    if not rows:
        return None
    day = max(row['public_day'] for row in rows)
    same_day = [row for row in rows if row['public_day'] == day]
    superseded = {
        row['filing'].get('original_receipt_no')
        for row in same_day if row['filing'].get('correction')
    }
    remaining = [row for row in same_day if row['filing']['receipt_no'] not in superseded]
    if len(remaining) > 1 and all(row['instant'] is not None for row in remaining):
        latest = max(row['instant'] for row in remaining)
        remaining = [row for row in remaining if row['instant'] == latest]
    return remaining[0] if len(remaining) == 1 else {'conflict': True}


def _public_filing(filing, frozen, calendar):
    precision = filing['publication_precision']
    published = filing['public_available_at']
    if precision == 'TIME':
        instant = _instant(published)
        day = instant.astimezone(_KST).date()
    elif precision == 'DATE':
        instant, day = None, date.fromisoformat(published)
    else:
        raise ValueError('archive_filing_public_time_precision_unbound')
    period = date.fromisoformat(filing['period_end'])
    if (not re.fullmatch(r'[0-9]{14}', filing['receipt_no']) or period > day
            or day > frozen.astimezone(_KST).date() or instant is not None and instant > frozen):
        raise ValueError('archive_filing_public_time_or_accession_unbound')
    session = calendar.date_to_session(day, direction='next')
    if (session.date() == day and (instant is None
            or instant >= calendar.session_close(session).to_pydatetime())):
        session = calendar.next_session(session)
    received = filing.get('retrieved_at')
    if received is not None:
        retrieved_at = _instant(received)
        if (retrieved_at > frozen or day > retrieved_at.astimezone(_KST).date()
                or (instant is not None and instant > retrieved_at)):
            raise ValueError('archive_filing_retrieval_time_unbound')
    holds_original = received is not None and _sha(filing.get('xml_sha256')) and _sha(filing.get('zip_sha256'))
    return dict(filing=filing, period=period, public_day=day, instant=instant,
                effective_session=session.date(), holds_original=holds_original)


def _price_for(rows, identity, frozen, close):
    observed = []
    reasons = set()
    for row in rows:
        price = _amount(row.get('price'))
        if (row.get('security_id') != identity['security_id'] or row.get('currency') != identity['currency']
                or row.get('basis') != PRICE_BASIS or not _sha(row.get('source_sha256')) or price is None or price <= 0):
            reasons.add('UNRESOLVED_PRICE_BASIS')
            continue
        stamp = _instant(row['captured_at'])
        if stamp < close or stamp > frozen:
            reasons.add('UNRESOLVED_PRICE_CAPTURE_TIME')
            continue
        observed.append((row, price))
    if not observed:
        return None, None, min(reasons) if reasons else 'MISSING_PRICE'
    if len({(amount, row.get('share_basis')) for row, amount in observed}) != 1:
        return None, None, 'CONFLICT_SAME_SESSION_PRICE'
    selected, amount = min(observed, key=lambda pair: digest(pair[0]))
    return selected, amount, None


def _filing_denominator(current, metric, method, heads, by_receipt):
    if not current:
        return None, 'MISSING_PUBLIC_FILING'
    if current.get('conflict'):
        return None, 'CONFLICT_FILING_VERSION'
    filing = current['filing']
    if not current['holds_original']:
        return None, 'MISSING_FILED_VERSION_ORIGINAL'
    single = filing.get('denominators', {}).get(metric)
    leaves = ([] if single is None else [single]) + filing.get('denominator_variants', {}).get(metric, [])
    variants, reasons = {}, set()
    for row in leaves:
        if not row.get('qualified'):
            reason = row.get('reasons', [])
            reasons.update(r for r in reason if isinstance(r, str))
            continue
        if row.get('method') != method:
            reasons.add('UNRESOLVED_DIFFERENT_METHOD')
            continue
        if (row.get('period_end') != filing['period_end'] or row.get('currency') != 'KRW'
                or row.get('statement_basis') != 'CFS' or row.get('share_class') != 'ORDINARY'
                or row.get('unit') != 'KRW/shares' or row.get('unit_scale') != 1 or not row.get('evidence_refs')
                or (metric == 'PER' and (row.get('total_profit_scope') != 'TOTAL'
                    or row.get('eps_class') not in ('BASIC','DILUTED')
                    or ('DILUTED' in method) != (row['eps_class'] == 'DILUTED')))):
            reasons.add('UNRESOLVED_DENOMINATOR_BASIS')
            continue
        if any(
            version in by_receipt and heads.get(by_receipt[version]['period']) == by_receipt[version]
            for version in row.get('invalidated_by_receipts', ())
        ):
            reasons.add('UNRESOLVED_DEPENDENT_FILING_SUPERSEDED')
            continue
        for accession in row.get('dependency_receipts', ()):
            source = by_receipt.get(accession)
            if not source or not source['holds_original']:
                reasons.add('MISSING_DEPENDENT_FILING_ORIGINAL')
                break
            if heads.get(source['period']) != source:
                reasons.add('UNRESOLVED_DEPENDENT_FILING_SUPERSEDED')
                break
        else:
            variants[digest(row)] = row
    values = {(r.get('value'), r.get('share_basis'), r.get('period_start')) for r in variants.values()}
    if len(values) > 1:
        return None, 'CONFLICT_DENOMINATOR'
    if variants:
        return variants[min(variants)], None
    return None, min(reasons, key=lambda reason: (not reason.startswith('MISSING'), reason)) if reasons else 'MISSING_DENOMINATOR'


def _regular_values(rows, identity, method, metric, completed, current, heads, by_receipt):
    """Recover previously checked same-method values with the actual historical terminal receipt."""
    candidates = defaultdict(dict)
    for row in rows:
        if row.get('security_id') != identity['security_id'] or row.get('currency') != 'KRW':
            continue
        proof = row.get('official', {}).get(metric) or {}
        day = date.fromisoformat(row['session'])
        if proof.get('method') != method or day not in completed:
            continue
        # Earlier regular captures do not establish absence of a later public filing.
        accessions = proof.get('filing_accessions', ())
        if not accessions:
            # Older regular receipts retained XML hashes, even without accession metadata.
            sources = proof.get('evidence_refs', ())
            accessions = tuple(key for key,value in by_receipt.items()
                               if value['holds_original'] and value['filing']['xml_sha256'] in sources)
        if current and (current.get('conflict') or proof.get('period_end') != current['filing']['period_end']
                or proof.get('publication_date', '') < current['public_day'].isoformat()
                or current['filing']['receipt_no'] not in accessions
                or any(accession in by_receipt and heads.get(by_receipt[accession]['period']) != by_receipt[accession]
                       for accession in accessions)):
            continue
        value = _amount(proof.get('value'))
        price = _amount(proof.get('price', row.get('price')))
        multiple = _amount(proof.get('simple_multiple'))
        ref = proof.get('price_ref', row.get('price_ref'))
        if (value is None or value <= 0 or price is None or price <= 0 or multiple is None or not _sha(ref)
                or not math.isclose(float(price / value), float(multiple), abs_tol=0.000051)):
            continue
        published = date.fromisoformat(proof['publication_date'])
        period = date.fromisoformat(proof['period_end'])
        if not period <= published < day:
            continue
        cell = dict(source_kind=REGULAR_KIND, session=day.isoformat(), price=float(price),
                    denominator=float(value), multiple=float(price/value), filing_period_end=period.isoformat(),
                    denominator_age_days=(day - period).days, price_ref=ref,
                    version_ref=digest(dict(period=period.isoformat(), published=published.isoformat(),
                                            refs=proof.get('evidence_refs', []), accessions=accessions)))
        candidates[day][price, value, period] = cell
    return candidates


def valid_week_coverage(coverage):
    target, valid = coverage.get('target_weeks'), coverage.get('valid_weeks')
    return (type(target) is int and type(valid) is int and 0 < target
            and 0 <= valid <= target and valid*5 >= target*4)


def completed_calendar_weeks(calendar, start, assessment):
    """Keep entire completed trading weeks, including shortened holiday weeks."""
    if start > assessment:
        return []
    weekend = assessment + timedelta(days=(6 - assessment.weekday()))
    weeks = defaultdict(list)
    for session in calendar.sessions_in_range(start, weekend):
        weeks[session.isocalendar()[:2]].append(session.date())
    return [group for group in weeks.values() if group[-1] <= assessment]


def _summarize(metric, method, ticker, rows, assessment, archive_sha256):
    from app.models.financial import HistoricalValuationObservation
    from app.services.historical_valuation_service import _statistics
    from scripts.m12co_entry_range_contract import _history_check, MIN_HISTORY_OBSERVATIONS

    field = _METRICS[metric]
    valid = [row for row in rows if row['status'] == 'VALID']
    obs = [HistoricalValuationObservation(ticker=ticker, observation_date=date.fromisoformat(row['session']),
           **{field: row['multiple']}) for row in valid]
    stats = _statistics(field, None, obs, raw_observation_count=len(obs),
                        minimum_observations=MIN_HISTORY_OBSERVATIONS, minimum_days=365)
    stats = stats.model_dump(mode='json') if stats else None
    family_key = 'historical_pe_statistics' if metric == 'PER' else 'historical_pb_statistics'
    _, reasons = _history_check(row={'statement': {family_key: stats}},
                                statistics_key=family_key, metric=field, assessment_date=assessment.isoformat())
    gaps = Counter()
    longest = current = longest_ineligible = current_ineligible = 0
    version_runs = Counter()
    for row in rows:
        current = current + 1 if row['status'] in ('MISSING','UNRESOLVED','CONFLICT') else 0
        longest = max(longest, current)
        current_ineligible = current_ineligible + 1 if row['status'] != 'VALID' else 0
        longest_ineligible = max(longest_ineligible, current_ineligible)
        if row['status'] == 'VALID':
            version_runs[row['version_ref']] += 1
        for reason in row.get('reasons', ()):
            gaps[reason] += 1
    total = len(rows)
    observed = sum(row.get('observed',False) for row in rows)
    coverage = dict(target_weeks=total, confirmed_price_weeks=sum(row.get('price_confirmed',False) for row in rows),
        confirmed_denominator_weeks=sum(row.get('denominator_confirmed',False) for row in rows),
        observed_weeks=observed, valid_weeks=len(valid), observed_ratio=observed/total if total else 0,
        valid_ratio=len(valid)/total if total else 0,
        target_first_session=rows[0]['week_end_session'] if rows else None,
        target_last_session=rows[-1]['week_end_session'] if rows else None,
        first_valid_session=valid[0]['session'] if valid else None,
        last_valid_session=valid[-1]['session'] if valid else None,
        distinct_periods=len({row['filing_period_end'] for row in valid}),
        distinct_versions=len({row['version_ref'] for row in valid}),
        max_missing_weeks=longest, max_ineligible_weeks=longest_ineligible,
        max_weeks_per_version=max(version_runs.values(),default=0),
        max_denominator_age_days=max((row['denominator_age_days'] for row in valid),default=None),
        nonpositive_weeks=gaps['INAPPLICABLE_NONPOSITIVE_DENOMINATOR'],
        reasons=dict(gaps), source_kind_counts=dict(Counter(row['source_kind'] for row in valid)))
    if not valid_week_coverage(coverage):
        reasons.append('KR_PIT_VALID_WEEK_COVERAGE_INSUFFICIENT')
    return dict(source_kind=ARCHIVE_KIND, archive_sha256=archive_sha256, method=method, statistics=stats,
        status=('QUALIFIED' if not reasons else 'INSUFFICIENT' if stats else 'MISSING'),
        reasons=sorted(set(reasons)), coverage=coverage, conflicting_days=sum(
            row['status']=='CONFLICT' for row in rows), observation_sha256=digest(rows))


def _complete_discovery_spans(windows):
    ranges = sorted((date.fromisoformat(w['from_date']), date.fromisoformat(w['to_date']))
                    for w in windows if w['complete'] is True)
    merged = []
    for first, last in ranges:
        if first > last:
            raise ValueError('archive_discovery_span_invalid')
        if merged and first <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
        else:
            merged.append((first,last))
    return merged


def reconstruct_archive(*, identity, listed_from, assessment_session, dataset_frozen_at,
                        filings, prices, discovery_windows=None, regular_observations=(), cadence_days=160):
    """Compute auditable PIT rows, weekly coverage, and existing valuation statistics."""
    from app.services.price_structure_wave_fibonacci_v3_service import _calendar_for_range

    if (not all(identity.get(k) for k in ('ticker','corp_code','security_id'))
            or identity.get('currency') != 'KRW' or identity.get('share_class') != 'ORDINARY'
            or type(cadence_days) is not int or cadence_days <= 0):
        raise ValueError('invalid_archive_identity_or_cadence')
    frozen = _instant(dataset_frozen_at)
    assessment = date.fromisoformat(assessment_session)
    floor = assessment.replace(year=assessment.year - 5,
        day=min(assessment.day,monthrange(assessment.year - 5,assessment.month)[1]))
    start = max(floor,date.fromisoformat(listed_from)) if listed_from else floor
    weekend = assessment + timedelta(days=(6-assessment.weekday()))
    calendar_start = min([start,weekend] + [date.fromisoformat(f['period_end']) for f in filings])
    calendar_end = max(weekend, frozen.astimezone(_KST).date())
    _, cal = _calendar_for_range('KR',start=calendar_start,end=calendar_end)
    complete = completed_calendar_weeks(cal, start, assessment)

    versions = {}
    for filing in filings:
        if any(k in filing and filing[k] != identity[k] for k in ('ticker','corp_code','security_id')):
            raise ValueError('archive_filing_security_mismatch')
        version = _public_filing(filing,frozen,cal)
        number = filing['receipt_no']
        if number in versions and versions[number] != version:
            raise ValueError('conflicting_archive_bytes_for_accession')
        versions[number] = version
    prices_by_day = defaultdict(list)
    for row in prices:
        prices_by_day[date.fromisoformat(row['session'])].append(row)
    dataset = dict(identity=identity, listed_from=listed_from, assessment_session=assessment_session,
                   dataset_frozen_at=dataset_frozen_at, filings=filings, prices=prices)
    if discovery_windows is not None:
        dataset['discovery_windows'] = discovery_windows
    discovery_spans = _complete_discovery_spans(discovery_windows or ())
    pin = digest(dataset)
    week_inputs = []
    for days in complete:
        day = days[-1]
        active = defaultdict(list)
        for version in versions.values():
            if version['effective_session'] <= day:
                active[version['period']].append(version)
        heads = {period: _latest(rows) for period, rows in active.items()}
        filing = heads[max(heads)] if heads else None
        close = cal.session_close(cal.date_to_session(day)).to_pydatetime()
        week_inputs.append((days, heads, filing, _price_for(prices_by_day[day],identity,frozen,close)))
    regular_by_week = defaultdict(list)
    for row in regular_observations:
        regular_by_week[date.fromisoformat(row['session']).isocalendar()[:2]].append(row)
    methods = {}
    weeks_by_method = {}
    for metric in _METRICS:
        names = {row['method'] for filing in filings for row in
                 [filing.get('denominators',{}).get(metric) or {},
                  *filing.get('denominator_variants',{}).get(metric,[])] if row.get('method')}
        names.update(row['official'][metric]['method'] for row in regular_observations
                     if row.get('security_id') == identity['security_id'] and row.get('official',{}).get(metric))
        # Keep the gap audit even when no filing yielded an eligible method.
        names = names or {None}
        summaries, audits = {}, {}
        for method in sorted(names):
            result = []
            for days, heads, filing, price_input in week_inputs:
                day = days[-1]
                row, amount, price_reason = price_input
                denominator, den_reason = _filing_denominator(filing,metric,method,heads,versions)
                den = _amount(denominator.get('value')) if denominator else None
                reasons = [r for r in (den_reason,price_reason) if r]
                if filing and not filing.get('conflict'):
                    age = (day-filing['period']).days
                    if age > cadence_days:
                        reasons.append('UNRESOLVED_STALE_FINANCIAL_PERIOD')
                    if discovery_windows is not None and not any(
                            first <= filing['public_day'] <= day <= last for first,last in discovery_spans):
                        reasons.append('UNRESOLVED_INCOMPLETE_DISCOVERY')
                else:
                    age = None
                if denominator and den is None:
                    reasons.append('UNRESOLVED_DENOMINATOR_VALUE')
                if den is not None and den <= 0:
                    reasons.append('INAPPLICABLE_NONPOSITIVE_DENOMINATOR')
                if row and denominator and (not row.get('share_basis') or row['share_basis'] != denominator.get('share_basis')):
                    reasons.append('UNRESOLVED_DENOMINATOR_PRICE_SHARE_BASIS')
                current = dict(source_kind=ARCHIVE_KIND, week_end_session=day.isoformat(),
                    session=day.isoformat(), price_confirmed=row is not None, denominator_confirmed=den is not None,
                    observed=row is not None and den is not None, reasons=reasons)
                if row:
                    current.update(price=float(amount),price_ref=row['source_sha256'])
                if filing and not filing.get('conflict'):
                    flat = filing['filing']
                    current.update(filing_period_end=flat['period_end'], filing_receipt_no=flat['receipt_no'],
                        public_available_at=flat['public_available_at'], publication_precision=flat['publication_precision'],
                        retrieved_at=flat.get('retrieved_at'), effective_session=filing['effective_session'].isoformat(),
                        denominator_age_days=age)
                if denominator:
                    current.update(version_ref=digest(denominator),denominator=float(den) if den is not None else None)
                if not reasons:
                    current.update(multiple=float(amount/den),status='VALID')
                elif any(r.startswith('CONFLICT') for r in reasons):
                    current['status'] = 'CONFLICT'
                elif den is not None and den <= 0:
                    current['status'] = 'INAPPLICABLE'
                else:
                    current['status'] = 'MISSING' if all(r.startswith('MISSING') for r in reasons) else 'UNRESOLVED'
                # A regular sample competes only once per completed calendar week.
                # Never erase a raw-price or known filing conflict by preferring a terminal.
                if (current['status'] not in ('INAPPLICABLE','CONFLICT') and not any(
                        r in reasons for r in ('UNRESOLVED_STALE_FINANCIAL_PERIOD',
                            'UNRESOLVED_PRICE_BASIS','UNRESOLVED_PRICE_CAPTURE_TIME',
                            'UNRESOLVED_DENOMINATOR_PRICE_SHARE_BASIS','UNRESOLVED_DEPENDENT_FILING_SUPERSEDED',
                            'MISSING_DEPENDENT_FILING_ORIGINAL'))):
                    regular = _regular_values(regular_by_week[day.isocalendar()[:2]],identity,method,
                                              metric,set(days),filing,heads,versions)
                    if regular:
                        latest = max(regular)
                        facts = regular[latest]
                        matches_archive = current['status']=='VALID' and latest==day
                        if matches_archive:
                            facts.setdefault((amount,den,filing['period']),current)
                        if len(facts) > 1 and (matches_archive or current['status'] != 'VALID'):
                            current.update(status='CONFLICT',reasons=['CONFLICT_SAME_SESSION_REGULAR_AND_ARCHIVE'])
                        elif current['status'] != 'VALID' and (
                                not row or (latest == day and next(iter(facts))[0] == amount)):
                            sample = next(iter(facts.values()))
                            if sample['denominator_age_days'] <= cadence_days:
                                current = dict(sample,status='VALID',week_end_session=day.isoformat(),
                                    observed=True,price_confirmed=True,denominator_confirmed=True,reasons=[])
                result.append(current)
            key = method or 'UNRESOLVED'
            audits[key] = result
            summary = _summarize(metric,method,identity['ticker'],result,assessment,pin)
            summaries[key] = dict(summary, method=key, dataset_frozen_at=dataset_frozen_at)
        methods[metric], weeks_by_method[metric] = summaries, audits
    return dict(contract=VERSION, source_kind=ARCHIVE_KIND, archive_sha256=pin, identity=identity,
        assessment_session=assessment_session, dataset_frozen_at=dataset_frozen_at, listed_from=listed_from,
        completed_week_count=len(complete), methods=methods, weeks=weeks_by_method,
        discovery_coverage=('CHECKED_COMPLETE_SPANS' if discovery_windows is not None else 'UNSPECIFIED'))


def load_archive(path, *, ticker, cutoff, assessment_session, regular_observations=(), cadence_days=160,
                 expected_identity=None):
    """Load a frozen archive sealed before the live run's source cutoff."""
    from app.services.research_artifact_budget import plain_path

    path = Path(path)
    if not path.is_file() or not cutoff:
        return None
    data = json.loads(plain_path(path).read_bytes())
    payload = data['payload']
    identity = payload['identity']
    if (digest(payload) != data['sha256'] or identity['ticker'] != ticker
            or _instant(payload['dataset_frozen_at']) >= _instant(cutoff)
            or payload['assessment_session'] > assessment_session):
        raise ValueError('archive_payload_not_bound_to_current_source_cutoff')
    if expected_identity is not None and (
            identity['security_id'], identity['corp_code']) != expected_identity:
        raise ValueError('archive_identity_not_bound_to_current_source')
    result = reconstruct_archive(**dict(payload,assessment_session=assessment_session),
        regular_observations=regular_observations,cadence_days=cadence_days)
    result['archive_sha256'] = data['sha256']
    for methods in result['methods'].values():
        for summary in methods.values():
            summary['archive_sha256'] = data['sha256']
    return data, result
