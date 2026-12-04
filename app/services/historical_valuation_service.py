import json
import math
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import mean, median

from sqlmodel import Session, select

from app.config import get_settings
from app.models.financial import FinancialSnapshot, HistoricalValuationObservation
from app.schemas.thesis import (
    HistoricalPricePoint,
    HistoricalValuationStatistics,
    ValuationRelativePosition,
    ValuationSnapshot,
)


_PERIOD_MONTH_DAY = {
    "Q1": (3, 31),
    "H1": (6, 30),
    "Q3": (9, 30),
    "FY": (12, 31),
}
VALUATION_HISTORY_ALGORITHM = "weekly_last_valid_close_unadjusted_v2"


def financial_period_end(row: FinancialSnapshot) -> date | None:
    if row.financial_period_end:
        return row.financial_period_end
    if row.fiscal_year and row.period_type in _PERIOD_MONTH_DAY:
        month, day = _PERIOD_MONTH_DAY[row.period_type]
        return date(row.fiscal_year, month, day)
    return row.financials_as_of


def filing_date(row: FinancialSnapshot) -> date | None:
    return row.filing_date or row.reported_date


def _eligible_rows(rows: list[FinancialSnapshot], observation_date: date) -> list[FinancialSnapshot]:
    latest_by_period: dict[tuple[int | None, str | None], FinancialSnapshot] = {}
    for row in rows:
        if row.snapshot_type != "full_statement":
            continue
        available = filing_date(row)
        if available is None or available > observation_date:
            continue
        if row.financial_statement_basis_warning or row.margin_quality_review:
            continue
        key = (row.fiscal_year, row.period_type)
        current = latest_by_period.get(key)
        if current is None or (filing_date(current) or date.min) < available:
            latest_by_period[key] = row
    return sorted(
        latest_by_period.values(),
        key=lambda row: (financial_period_end(row) or date.min, filing_date(row) or date.min),
    )


def point_in_time_denominators(
    rows: list[FinancialSnapshot], observation_date: date
) -> tuple[float | None, float | None, list[FinancialSnapshot], FinancialSnapshot | None]:
    eligible = _eligible_rows(rows, observation_date)
    quarters = [
        row
        for row in eligible
        if row.period_type in _PERIOD_MONTH_DAY
        and (row.diluted_eps is not None or row.common_net_income is not None or row.owners_parent_net_income is not None)
    ][-4:]
    ttm_eps: float | None = None
    if len(quarters) == 4:
        eps_values = [row.diluted_eps for row in quarters]
        if all(value is not None for value in eps_values):
            ttm_eps = sum(float(value) for value in eps_values if value is not None)
        else:
            incomes = [row.common_net_income or row.owners_parent_net_income for row in quarters]
            shares = next(
                (
                    row.diluted_shares or row.common_shares_outstanding
                    for row in reversed(quarters)
                    if row.diluted_shares or row.common_shares_outstanding
                ),
                None,
            )
            if all(value is not None for value in incomes) and shares and shares > 0:
                ttm_eps = sum(float(value) for value in incomes if value is not None) / float(shares)
    balance = next(
        (
            row
            for row in reversed(eligible)
            if (row.common_equity or row.owners_parent_equity)
            and row.common_shares_outstanding
            and row.common_shares_outstanding > 0
        ),
        None,
    )
    bvps: float | None = None
    if balance:
        equity = balance.common_equity or balance.owners_parent_equity
        if equity and equity > 0:
            bvps = float(equity) / float(balance.common_shares_outstanding)
    return ttm_eps, bvps, quarters, balance


def _weekly_prices(prices: list[HistoricalPricePoint]) -> list[HistoricalPricePoint]:
    by_week: dict[tuple[int, int], HistoricalPricePoint] = {}
    for point in sorted(prices, key=lambda item: item.date):
        iso = point.date.isocalendar()
        by_week[(iso.year, iso.week)] = point
    return sorted(by_week.values(), key=lambda item: item.date)


def _weekly_observations(
    observations: list[HistoricalValuationObservation],
) -> list[HistoricalValuationObservation]:
    by_week: dict[tuple[int, int], HistoricalValuationObservation] = {}
    for observation in sorted(observations, key=lambda item: item.observation_date):
        iso = observation.observation_date.isocalendar()
        by_week[(iso.year, iso.week)] = observation
    return sorted(by_week.values(), key=lambda item: item.observation_date)


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    index = (len(ordered) - 1) * percentile / 100
    lower = math.floor(index)
    upper = math.ceil(index)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def _statistics(
    metric: str,
    current: float | None,
    observations: list[HistoricalValuationObservation],
    *,
    raw_observation_count: int,
    minimum_observations: int,
    minimum_days: int,
) -> HistoricalValuationStatistics | None:
    values = [
        float(getattr(item, metric))
        for item in observations
        if getattr(item, metric) is not None
    ]
    if not values:
        return None
    dates = [item.observation_date for item in observations if getattr(item, metric) is not None]
    current_percentile = None
    if current is not None:
        current_percentile = round(sum(value <= current for value in values) / len(values) * 100, 1)
    lookback_years = ((max(dates) - min(dates)).days / 365.25) if len(dates) > 1 else 0.0
    history_days = (max(dates) - min(dates)).days if len(dates) > 1 else 0
    sufficient = len(values) >= minimum_observations and (
        history_days >= minimum_days or minimum_observations <= 1
    )
    history_quality = (
        "high"
        if len(values) >= 156 and lookback_years >= 3
        else "medium"
        if len(values) >= 52 and lookback_years >= 1
        else "low"
        if sufficient
        else "insufficient"
    )
    if not sufficient:
        current_percentile = None
    return HistoricalValuationStatistics(
        metric=metric,
        current_value=current,
        historical_median=round(median(values), 4),
        historical_mean=round(mean(values), 4),
        percentile_10=round(_percentile(values, 10), 4) if sufficient else None,
        percentile_25=round(_percentile(values, 25), 4) if sufficient else None,
        percentile_50=round(_percentile(values, 50), 4) if sufficient else None,
        percentile_75=round(_percentile(values, 75), 4) if sufficient else None,
        percentile_90=round(_percentile(values, 90), 4) if sufficient else None,
        current_percentile=current_percentile,
        observation_count=len(values),
        lookback_years=round(lookback_years, 1),
        history_start_date=min(dates).isoformat(),
        history_end_date=max(dates).isoformat(),
        target_lookback_years=5.0,
        history_coverage_ratio=round(min(1.0, lookback_years / 5.0), 3),
        raw_observation_count=raw_observation_count,
        deduplicated_observation_count=len(values),
        sampling_frequency=VALUATION_HISTORY_ALGORITHM,
        history_quality=history_quality,
    )


_HISTORY_FIELDS = {'PER': 'trailing_pe', 'PBR': 'price_to_book'}


def kr_daily_observation(view):
    """Store each observed quote with only the denominator actually available to it."""
    from app.services.unified_snapshot_contract import digest

    official = {}
    inventory = {row['occurrence_id']:row for row in view.get('denominator_candidate_inventory', ())
                 if row.get('selected')}
    for metric, proof in (view.get('official_per_share') or {}).items():
        published = proof.get('publication_date')
        if (metric not in _HISTORY_FIELDS or not proof.get('qualified')
                or not proof.get('quote_basis_comparable') or not proof.get('simple_multiple')
                or not proof.get('evidence_refs') or not published
                or not proof.get('period_end') or proof['period_end'] > published
                or published >= view['price_session'] or proof.get('currency') != view['currency']):
            # With only a publication day, a same-day release could follow the close.
            continue
        official[metric] = {k: proof[k] for k in ('method', 'value', 'period_end', 'publication_date',
                                                  'simple_multiple', 'evidence_refs')}
        quote = proof.get('price_basis_evidence') or {}
        selected = [inventory.get(ref, {}) for ref in proof.get('occurrence_ids', ())]
        if selected and all(row.get('filing_accession') for row in selected):
            official[metric]['filing_accessions'] = sorted({row['filing_accession'] for row in selected})
        if quote.get('numerator') is not None:
            official[metric].update(price=quote['numerator'], price_ref=digest(quote))
    provider = {}
    for row in view['metrics']:
        native = row.get('native_snapshot')
        if (native and row['metric'] in _HISTORY_FIELDS and native['provider'] == 'kiwoom'
                and native['display_eligible'] and native['security_identity_receipt']['status'] == 'QUALIFIED_EXACT_SECURITY'):
            provider[row['metric']] = {k: native[k] for k in ('provider_field', 'value', 'metric_asof',
                                      'retrieval_timestamp', 'raw_sha256', 'source_receipt_sha256')}
    return dict(ticker=view['ticker'], security_id=view['security_id'], currency=view['currency'],
                session=view['price_session'], price=view['price'], price_ref=view['price_context_sha256'],
                official=official, provider=provider)


def _retain_optional(path, value):
    from app.services.research_artifact_budget import plain_path
    from app.services.unified_run_artifacts import durable_json
    from app.services.unified_snapshot_contract import digest
    try:
        durable_json(plain_path(path), value, exclusive=True)
    except FileExistsError:
        try:
            if json.loads(plain_path(path).read_bytes()) != value:
                return None
        except (ValueError, OSError):
            return None
    except (OSError, ValueError):
        # An optional history write may be skipped without consuming more space.
        return None
    return digest(value)


def retain_kr_observations(root, session, stocks):
    observations = {ticker: kr_daily_observation(stock['valuation_view']) for ticker, stock in stocks.items()
                    if stock['valuation_view']['price_session'] == session}
    return _retain_optional(root.parent / 'kr-multiple-observations.json', observations)


def _retained_kr_archive(run_root, source_root, *, ticker, session, cutoff, observations, expected):
    """Prefer the common store, then an intact frozen copy from an older Source.

    A present but invalid store/copy is a verification failure, not a reason to
    silently search past it. Loading a frozen copy reruns the existing PIT and
    current-security checks. Older Source files and their seals remain unchanged.
    """
    from app.services.kr_valuation_archive import load_archive
    from app.services.research_artifact_budget import plain_path

    common = run_root/'kr-pit-archive'/(ticker + '.json')
    selected = dict(kind='COMMON_STORE', session=None)
    if common.exists() or common.is_symlink():
        path = plain_path(common)
    else:
        path = None
        for candidate in sorted(run_root.glob('kr-????-??-??'), reverse=True):
            day = candidate.name[3:]
            if day > session or candidate/'source' == source_root:
                continue
            directory = candidate/'source'/'financial'/ticker
            original = directory/'kr-pit-archive-input.json'
            if not original.exists() and not original.is_symlink():
                continue
            # The input must be bound to the frozen per-stock audit, rather than
            # an arbitrary JSON file placed in an old session directory.
            if read_frozen_kr_history(directory, ticker=ticker, session=day) is None:
                raise ValueError('retained_archive_frozen_binding_invalid')
            path = plain_path(original)
            selected = dict(kind='FROZEN_SOURCE', session=day)
            break
        if path is None:
            return None, dict(kind='NOT_PRESENT', session=None)
    archive = load_archive(path, ticker=ticker, cutoff=cutoff, assessment_session=session,
        regular_observations=observations, expected_identity=expected,
        cadence_days=get_settings().financial_reporting_cadence_days)
    if archive is not None:
        selected['archive_sha256'] = archive[0]['sha256']
    return archive, selected


def freeze_kr_history(root, session, subjects, *, cutoff=None, expected_securities=None,
                      retained_root=None):
    """Freeze compact older sessions in the current Source seal; replay reads only that seal."""
    from app.services.research_artifact_budget import plain_path
    from app.services.unified_snapshot_contract import digest
    from app.services.preopen_base import ACCEPTED
    root = plain_path(root)
    if retained_root is not None and not Path(retained_root).is_absolute():
        raise ValueError('retained_valuation_root_must_be_absolute')
    run_root = plain_path(retained_root if retained_root is not None else root.parent.parent)
    window_end = date.fromisoformat(session)
    window_start = window_end.replace(year=window_end.year - 5,
        day=min(window_end.day, monthrange(window_end.year - 5, window_end.month)[1])).isoformat()
    groups = {t: [] for t in subjects}
    unreadable = 0
    for path in sorted(run_root.glob('kr-????-??-??/kr-multiple-observations.json')):
        day = path.parent.name[3:]
        if not window_start <= day < session:
            continue
        try:
            terminal = json.loads(plain_path(path.parent / 'terminal.json').read_bytes())
            if (not isinstance(terminal, dict) or terminal.get('status') not in ACCEPTED
                    or not isinstance(terminal.get('child_binding'), dict)
                    or terminal['child_binding'].get('assessment_date') != day):
                continue
            records = json.loads(plain_path(path).read_bytes())
            if not isinstance(records, dict) or digest(records) != terminal.get('kr_multiple_observations_sha256'):
                raise ValueError('invalid_history_observations')
            for ticker in records.keys() & groups.keys():
                row = records[ticker]
                if (isinstance(row, dict) and row.get('ticker') == ticker and row.get('session') == day
                        and isinstance(row.get('security_id'), str) and row.get('currency') == 'KRW'
                        and all(isinstance(row.get(k), dict) and all(isinstance(v, dict) for v in row[k].values())
                                for k in ('official', 'provider'))):
                    groups[ticker].append(row)
        except (OSError, ValueError):
            unreadable += 1
    for ticker, observations in groups.items():
        # Store only grouped statistics and the provenance digest in this run's
        # input. Earlier daily source rows stay in their original directories.
        summaries = []
        for security, currency in sorted({(r['security_id'], r['currency']) for r in observations
                                         if r.get('security_id') and r.get('currency')}):
            records = [r for r in observations if (r['security_id'], r['currency']) == (security, currency)]
            provider = {}
            methods = {}
            for metric in _HISTORY_FIELDS:
                snapshots = [s for r in records if isinstance(s := (r.get('provider') or {}).get(metric), dict)]
                provider[metric] = dict(dated_periods=len({s['metric_asof'] for s in snapshots if isinstance(s.get('metric_asof'), str)}),
                    undated_distinct_raw=len({s.get('raw_sha256') for s in snapshots
                                              if not s.get('metric_asof') and isinstance(s.get('raw_sha256'), str)}))
                methods[metric] = {}
                for name in sorted({o['method'] for r in records
                                    if (o := (r.get('official') or {}).get(metric)) and isinstance(o.get('method'), str)}):
                    methods[metric][name] = _own_weekly_history(records,
                        view=dict(ticker=ticker, security_id=security, currency=currency, price_session=session),
                        metric=metric, proof=dict(method=name))
            summaries.append(dict(security_id=security, currency=currency, methods=methods, provider=provider))
        directory = root / 'financial' / ticker
        archive_state = 'NOT_PRESENT'
        selection = dict(kind='NOT_PRESENT', session=None)
        try:
            expected = expected_securities[ticker] if expected_securities is not None else None
            archive, selection = _retained_kr_archive(run_root, root, ticker=ticker,
                session=session, cutoff=cutoff, observations=observations, expected=expected)
            if archive is None and selection['kind'] != 'NOT_PRESENT':
                archive_state = 'UNAVAILABLE'
        except (OSError, ValueError, KeyError, TypeError) as error:
            archive = None
            archive_state = ('SECURITY_MISMATCH' if str(error) == 'archive_identity_not_bound_to_current_source'
                             else 'NOT_ADMITTED')
            selection = dict(kind='REJECTED', session=None, reason=(
                'RETAINED_ARCHIVE_READ_FAILED' if isinstance(error, OSError) else
                'RETAINED_ARCHIVE_CURRENT_SECURITY_MISMATCH' if archive_state == 'SECURITY_MISMATCH'
                else 'RETAINED_ARCHIVE_PROOF_OR_CUTOFF_INVALID'))
        if archive:
            original, audit = archive
            source_identity = (audit['identity']['security_id'], audit['identity']['currency'])
            series = next((r for r in summaries if (r['security_id'], r['currency']) == source_identity), None)
            if series is None:
                series = dict(security_id=source_identity[0], currency=source_identity[1],
                    provider={m:dict(dated_periods=0, undated_distinct_raw=0) for m in _HISTORY_FIELDS},
                    methods={m:{} for m in _HISTORY_FIELDS})
                summaries.append(series)
            original_pin = _retain_optional(directory / 'kr-pit-archive-input.json', original)
            audit_pin = _retain_optional(directory / 'kr-pit-weekly-audit.json', audit)
            if original_pin and audit_pin:
                series['archive'] = dict(archive_sha256=audit['archive_sha256'],
                    input_payload_sha256=original_pin, audit_sha256=audit_pin)
                series['archive_methods'] = audit['methods']
            archive_state = 'FROZEN' if original_pin and audit_pin else 'NOT_RETAINED'
        payload = dict(ticker=ticker, session=session, market='kr', series=summaries,
                       unreadable_sessions=unreadable, archive_admission=archive_state,
                       archive_source_selection=selection)
        _retain_optional(directory / 'prior-multiple-history.json', dict(payload, sha256=digest(payload)))


def read_frozen_kr_history(directory, *, ticker, session):
    from app.services.research_artifact_budget import plain_path
    from app.services.unified_snapshot_contract import digest
    try:
        saved = json.loads(plain_path(directory / 'prior-multiple-history.json').read_bytes())
        pin = saved.pop('sha256')
        if (pin != digest(saved) or (saved['market'], saved['session'], saved['ticker']) != ('kr', session, ticker)
                or not isinstance(saved['series'], list) or not isinstance(saved['unreadable_sessions'], int)):
            return None
        for series in saved['series']:
            if not isinstance(series['security_id'], str) or series['currency'] != 'KRW':
                return None
            history_groups = [series['methods']]
            if archive := series.get('archive'):
                original = json.loads(plain_path(directory / 'kr-pit-archive-input.json').read_bytes())
                audit = json.loads(plain_path(directory / 'kr-pit-weekly-audit.json').read_bytes())
                if (archive['input_payload_sha256'] != digest(original) or archive['audit_sha256'] != digest(audit)
                        or archive['archive_sha256'] != audit['archive_sha256']
                        or audit['archive_sha256'] != original['sha256']
                        or original['sha256'] != digest(original['payload'])
                        or audit['identity'] != original['payload']['identity']
                        or (audit['identity']['ticker'], audit['identity']['security_id'],
                            audit['assessment_session']) != (ticker, series['security_id'], session)
                        or audit['methods'] != series['archive_methods']):
                    return None
                history_groups.append(series['archive_methods'])
            for metric in _HISTORY_FIELDS:
                counts = series['provider'][metric]
                if not all(type(counts[key]) is int and counts[key] >= 0 for key in ('dated_periods', 'undated_distinct_raw')):
                    return None
                for group in history_groups:
                    for method, summary in group[metric].items():
                        if (method != summary['method'] or summary['status'] not in ('MISSING','INSUFFICIENT','QUALIFIED')
                                or not isinstance(summary['reasons'], list) or len(summary['observation_sha256']) != 64):
                            return None
                        if summary['statistics'] is not None:
                            HistoricalValuationStatistics.model_validate(summary['statistics'])
        return saved
    except (KeyError, OSError, AttributeError, TypeError, ValueError):
        return None


def _own_weekly_history(observations, *, view, metric, proof):
    from scripts.m12co_entry_range_contract import _history_check, MIN_HISTORY_OBSERVATIONS
    from app.services.unified_snapshot_contract import digest
    field = _HISTORY_FIELDS[metric]
    by_day = defaultdict(dict)
    for item in observations:
        if (item.get('ticker'), item.get('security_id'), item.get('currency')) != (
                view['ticker'], view['security_id'], view['currency']):
            continue
        row = (item.get('official') or {}).get(metric) or {}
        if not row or row.get('method') != proof.get('method') or not row.get('evidence_refs'):
            continue
        try:
            day = date.fromisoformat(item['session'])
            period = date.fromisoformat(row['period_end'])
            published = date.fromisoformat(row['publication_date'])
            price = row.get('price', item['price'])
            price_ref = row.get('price_ref', item['price_ref'])
            value = float(price) / float(row['value'])
            if (not period <= published < day or item['session'] > view['price_session']
                    or not math.isfinite(value) or value <= 0
                    or not math.isclose(value, float(row['simple_multiple']), abs_tol=0.000051)):
                continue
        except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
            continue
        if not isinstance(price_ref, str) or len(price_ref) != 64:
            continue
        point_source = dict(security_id=item['security_id'], currency=item['currency'], session=item['session'],
                            price=price, price_ref=price_ref, metric=metric, denominator=row)
        by_day[day][(value, row['period_end'])] = dict(metric=value, source=digest(point_source))
    points = [HistoricalValuationObservation(ticker=view['ticker'], observation_date=day,
                  **{field: next(iter(variants.values()))['metric']})
              for day, variants in by_day.items() if len(variants) == 1]
    weeks = _weekly_observations(points)
    stats = _statistics(field, proof.get('simple_multiple'), weeks, raw_observation_count=len(points),
                        minimum_observations=MIN_HISTORY_OBSERVATIONS, minimum_days=365)
    stats = stats.model_dump(mode='json') if stats else None
    key = 'historical_pe_statistics' if metric == 'PER' else 'historical_pb_statistics'
    _, reasons = _history_check(row={'statement': {key: stats}}, statistics_key=key, metric=field,
                                 assessment_date=view['price_session'])
    return dict(method=proof.get('method'), status='INSUFFICIENT' if reasons and stats else
                'MISSING' if reasons else 'QUALIFIED', reasons=reasons, statistics=stats,
                conflicting_days=sum(len(v) > 1 for v in by_day.values()),
                observation_sha256=digest([(day.isoformat(), sorted(v['source'] for v in group.values()))
                                           for day, group in sorted(by_day.items())]))


def attach_retained_history(view, retained_history):
    if (view.ticker, view.price_session.isoformat(), view.currency) != (
            retained_history['ticker'], retained_history['session'], 'KRW'):
        raise ValueError('retained_kr_history_current_view_mismatch')
    data = view.model_dump(mode='json')
    today = kr_daily_observation(data)
    series = next((s for s in retained_history['series'] if (s['security_id'], s['currency']) ==
                   (view.security_id, view.currency)), {})
    stats, provider_counts = {}, {}
    archive = series.get('archive_methods', {})
    for metric in _HISTORY_FIELDS:
        proof = (data.get('official_per_share') or {}).get(metric) or {}
        existing = series.get('methods', {}).get(metric, {}).get(proof.get('method'))
        reconstruction = archive.get(metric, {}).get(proof.get('method'))
        stats[metric] = reconstruction or existing or _own_weekly_history([], view=data, metric=metric, proof=proof)
        counts = series.get('provider', {}).get(metric, dict(dated_periods=0, undated_distinct_raw=0))
        provider_counts[metric] = dict(prior=counts, current=today['provider'].get(metric))
    header = ('QUALIFIED_METHOD_SPECIFIC_WEEKLY_PIT' if any(row['status'] == 'QUALIFIED' for row in stats.values())
              else 'UNAVAILABLE_NO_CURRENT_COMPATIBLE_OWNER')
    history = dict(sampling=VALUATION_HISTORY_ALGORITHM, methods=stats, provider_snapshot=provider_counts,
        unreadable_sessions=retained_history['unreadable_sessions'])
    if 'archive_source_selection' in retained_history:
        history['archive_source_selection'] = retained_history['archive_source_selection']
        history['archive_admission'] = retained_history['archive_admission']
    if archive:
        history['archive_methods'] = {
            metric: [kr_archive_history_sample(row) for row in methods.values()]
            for metric, methods in archive.items()
        }
    return view.model_copy(update={'historical_distribution': header, 'retained_multiple_history': history})


def kr_archive_history_sample(history):
    """Project the verified archive summary without copying the weekly observations."""
    if history.get('source_kind') != 'RECONSTRUCTED_DART_PIT' or not history.get('archive_sha256'):
        return None
    coverage = history.get('coverage') or {}
    statistics = history.get('statistics') or {}
    fields = (
        'target_weeks', 'confirmed_price_weeks', 'confirmed_denominator_weeks',
        'observed_weeks', 'valid_weeks', 'valid_ratio', 'observed_ratio',
        'target_first_session', 'target_last_session',
        'first_valid_session', 'last_valid_session', 'distinct_periods', 'distinct_versions',
        'max_missing_weeks', 'max_ineligible_weeks', 'max_weeks_per_version',
        'max_denominator_age_days', 'nonpositive_weeks', 'source_kind_counts',
    )
    return dict(source_kind=history['source_kind'], method=history['method'],
                archive_sha256=history['archive_sha256'], status=history['status'],
                reasons=history.get('reasons', []), exclusion_counts=coverage.get('reasons', {}),
                span_coverage_ratio=statistics.get('history_coverage_ratio'),
                **({'dataset_frozen_at': history['dataset_frozen_at']} if 'dataset_frozen_at' in history else {}),
                **{key: coverage[key] for key in fields if key in coverage})


def _history_filing_price(view, proof, chart):
    from app.services.filing_per_share import KIS_FILING_CLOSE_BASIS
    from app.services.unified_snapshot_contract import digest
    from decimal import Decimal

    evidence = proof['price_basis_evidence']
    if 'numerator' not in evidence:
        return chart
    if (view.currency != 'KRW' or evidence.get('method') != KIS_FILING_CLOSE_BASIS
            or evidence.get('price_basis') != 'regular_close'
            or evidence.get('quote_session') != chart['as_of']):
        return None
    # This is the producer's actual KIS/raw-week and chart O/H/L share-unit
    # check. Distinct same-session close definitions are still distinct prices.
    roles = evidence.get('role_receipts') or {}
    hashes = evidence.get('source_sha256') or ()
    required = {'adjusted_daily', 'adjusted_weekly', 'unadjusted_weekly_valuation', 'kis_regular_daily'}
    if (not required <= roles.keys()
            or any(not isinstance(roles[role], str) or len(roles[role]) != 64 for role in required)
            or len(hashes) < len(required) or not set(hashes) <= set(view.security_basis_receipt.provenance_refs)):
        return None
    amount = Decimal(str(evidence['numerator']))
    if not amount.is_finite() or amount <= 0:
        return None
    return dict(value=float(amount), currency=view.currency, as_of=chart['as_of'], basis='regular_close',
                ref_id='official-price:' + digest(evidence), source_kind='KIS_UNADJUSTED_REGULAR_CLOSE')


def _band_relation(price, band):
    return 'BELOW' if price < band['low'] else 'ABOVE' if price > band['high'] else 'INSIDE'


def append_official_history_candidates(historical, valuation_view, context):
    """Use the existing per-method arithmetic and basis gates only on qualified completed-close observations."""
    from app.services.kr_valuation_archive import valid_week_coverage
    from app.services.unavailable_price_valuation import parse_view
    from app.services.unified_snapshot_contract import digest
    from scripts.m12co_entry_range_contract import _candidate, MethodFamily, _pe_candidates, _pb_candidates
    from decimal import Decimal
    from scripts.m12cp_valuation_policy_contract import TIER_TO_BAND
    if not valuation_view:
        return historical
    view = parse_view(valuation_view)
    retained = view.retained_multiple_history
    if view.security_basis_receipt is None or view.security_basis_receipt.status != 'METHOD_SPECIFIC_PRICE_BASIS_QUALIFIED':
        return historical
    chart = context.get('current_price') or {}
    if (not retained or view.ticker != context['ticker'] or view.currency != chart.get('currency')
            or view.price is None or chart.get('value') != view.price
            or view.price_session.isoformat() != chart.get('as_of') or view.price_basis != chart.get('basis')):
        return historical
    reviewed = context['r2_valuation']
    if reviewed.get('historical_context_only') is not True or reviewed.get('compensating_discount'):
        return historical
    option = reviewed['option']
    existing = {r['candidate_id'] for r in (historical or {}).get('candidates', [])}
    candidates = []
    for metric, build in [('PER', _pe_candidates), ('PBR', _pb_candidates)]:
        proof = (view.official_per_share or {}).get(metric) or {}
        history = retained['methods'].get(metric) or {}
        if (not proof.get('qualified') or not proof.get('quote_basis_comparable') or not proof.get('evidence_refs')
                or history.get('method') != proof.get('method') or history.get('status') != 'QUALIFIED'
                or proof.get('currency') != view.currency or not proof.get('simple_multiple')):
            continue
        sample = kr_archive_history_sample(history)
        if history.get('source_kind') == 'RECONSTRUCTED_DART_PIT' and (
                sample is None or not valid_week_coverage(sample)
                or (history.get('statistics') or {}).get('deduplicated_observation_count') != sample['valid_weeks']):
            continue
        quote = _history_filing_price(view, proof, chart)
        if quote is None or not isinstance(proof.get('value'), (int, float)) or proof['value'] <= 0:
            continue
        if quote['value'] / proof['value'] != proof['simple_multiple']:
            continue
        if metric == 'PER':
            data = dict(trailing_earnings=dict(ttm_eps=proof['value'], trailing_pe=proof['simple_multiple']),
                multiple_relation=dict(basis_comparable=True, interpretation_eligibility='eligible',
                    trailing_basis_status='directly_comparable', trailing_share_basis='current_security',
                    security_basis='verified_non_depositary', currency_basis=view.currency,
                    price_currency=view.currency, trailing_value=proof['simple_multiple']),
                historical_pe=dict(historical_pe_statistics=history['statistics']))
        else:
            data = dict(book_value=dict(bvps=proof['value']), book_quality=dict(bvps=proof['value'],
                status='passed', price_to_book_basis_status='directly_comparable', book_share_basis='current_security',
                book_currency=view.currency, price_currency=view.currency),
                historical_pb=dict(historical_pb_statistics=history['statistics']))
        rows = {'canonical:valuation:' + name: {'statement': body} for name, body in data.items()}
        generated, _, _ = build(ticker=view.ticker, rows=rows, owned_refs=set(rows),
                                assessment_date=view.price_session.isoformat(), current_price=quote)
        for row in generated:
            if row['candidate_id'] in existing:
                continue
            # Canonical names above are the existing builder's input keys. Project
            # their concrete filing, price and weekly observations into the request.
            history_ref = 'official-weekly-history:' + history['observation_sha256']
            denominator_ref = 'official-per-share:' + digest(proof)
            used = row['formula_inputs']
            basis_refs = [view.price_context_sha256, *proof['evidence_refs'],
                          *proof['price_basis_evidence']['source_sha256']]
            if quote is not chart:
                basis_refs.append(digest(proof['price_basis_evidence']))
            if sample:
                basis_refs.append(sample['archive_sha256'])
            bound = _candidate(ticker=view.ticker, method_family=MethodFamily(row['method_family']),
                band_name=row['quantile_band'], denominator_name=used['denominator_name'],
                denominator=Decimal(str(proof['value'])), denominator_ref=denominator_ref, history_ref=history_ref,
                low_multiple=Decimal(str(used['multiple_low'])), high_multiple=Decimal(str(used['multiple_high'])),
                basis_refs=basis_refs,
                currency=view.currency, assumptions=row['assumptions'], current_price=quote,
                generally_meaningful_archetypes=row['generally_meaningful_archetypes'],
                conditionally_meaningful_archetypes=row['conditionally_meaningful_archetypes'])
            if bound['candidate_id'] in existing:
                continue
            existing.add(bound['candidate_id'])
            if quote is not chart or sample:
                details = ('value', 'currency', 'as_of', 'basis')
                bound['official_price_context'] = dict(
                    {k: quote[k] for k in details},
                    source_kind=quote.get('source_kind', 'BOUND_COMPLETED_CLOSE'),
                    relation_to_band=_band_relation(quote['value'], bound))
                bound['chart_price_context'] = dict(
                    {k: chart[k] for k in details}, relation_to_band=_band_relation(chart['value'], bound))
                bound['current_denominator_period'] = {k: proof.get(k)
                    for k in ('method', 'period_start', 'period_end', 'publication_date')}
            if sample:
                bound['history_sample'] = sample
            candidates.append({**{k: bound[k] for k in ('candidate_id', 'method_family', 'quantile_band', 'low',
                'high', 'currency', 'formula_inputs', 'assumptions', 'evidence_refs')},
                **{k: bound[k] for k in ('official_price_context', 'chart_price_context',
                                         'current_denominator_period', 'history_sample') if k in bound},
                'origin': 'OFFICIAL_PIT_WEEKLY', 'history_source_sha256': history['observation_sha256'],
                'relation_to_price': _band_relation(quote['value'], bound),
                'a_selected_tier': TIER_TO_BAND.get(option['valuation_regime_tier']) == row['quantile_band'],
                'quote_basis_comparable': True, 'candidate_sha256': digest(bound)})
    if candidates:
        historical = historical or dict(scope='HISTORICAL_REFERENCE_NOT_FAIR_VALUE',
            ticker=view.ticker, currency=view.currency, current_price=chart, candidates=[], method_conflict=False,
            a_archetype=option['archetype'], a_regime_tier=option['valuation_regime_tier'])
        historical['candidates'].extend(candidates)
    return historical


def _position_from_percentile(value: float, settings: object) -> ValuationRelativePosition:
    if value <= settings.valuation_history_discounted_percentile:
        return ValuationRelativePosition.discounted
    if value <= settings.valuation_history_somewhat_discounted_percentile:
        return ValuationRelativePosition.somewhat_discounted
    if value < settings.valuation_history_somewhat_premium_percentile:
        return ValuationRelativePosition.neutral
    if value < settings.valuation_history_premium_percentile:
        return ValuationRelativePosition.somewhat_premium
    return ValuationRelativePosition.premium


class HistoricalValuationService:
    def __init__(self) -> None:
        self.settings = get_settings()

    def update_cache(
        self,
        session: Session,
        ticker: str,
        prices: list[HistoricalPricePoint],
        rows: list[FinancialSnapshot],
    ) -> list[HistoricalValuationObservation]:
        cached = list(
            session.exec(
                select(HistoricalValuationObservation)
                .where(HistoricalValuationObservation.ticker == ticker)
                .order_by(HistoricalValuationObservation.observation_date)
            ).all()
        )
        if not prices or not rows:
            return [
                item
                for item in cached
                if item.sampling_frequency == VALUATION_HISTORY_ALGORITHM
            ]
        if any(
            item.sampling_frequency != VALUATION_HISTORY_ALGORITHM
            for item in cached
        ):
            for item in cached:
                session.delete(item)
            session.flush()
            cached = []
        existing = {
            item.observation_date: item
            for item in cached
        }
        latest_filing = max((filing_date(row) for row in rows if filing_date(row)), default=None)
        rebuild_from = max(existing) if existing else date.min
        if latest_filing and existing:
            latest_cached_filing = max(
                (item.filing_date for item in existing.values() if item.filing_date),
                default=None,
            )
            if latest_cached_filing is None or latest_filing > latest_cached_filing:
                rebuild_from = latest_filing
        sampled = _weekly_prices(prices)
        now = datetime.now(timezone.utc)
        for point in sampled:
            if point.date in existing and point.date < rebuild_from:
                continue
            ttm_eps, bvps, quarters, balance = point_in_time_denominators(rows, point.date)
            pe = point.close / ttm_eps if ttm_eps and ttm_eps > 0 else None
            pb = point.close / bvps if bvps and bvps > 0 else None
            warnings: list[str] = []
            if len(quarters) == 4 and ttm_eps:
                incomes = [
                    row.common_net_income or row.owners_parent_net_income
                    for row in quarters
                ]
                shares = next(
                    (
                        row.diluted_shares or row.common_shares_outstanding
                        for row in reversed(quarters)
                        if row.diluted_shares or row.common_shares_outstanding
                    ),
                    None,
                )
                if all(value is not None for value in incomes) and shares and shares > 0:
                    income_eps = sum(float(value) for value in incomes if value is not None) / float(shares)
                    discrepancy = abs(ttm_eps - income_eps) / max(abs(ttm_eps), abs(income_eps)) * 100
                    if discrepancy > self.settings.valuation_history_cross_check_threshold_pct:
                        pe = None
                        warnings.append("historical_pe_cross_check_failed")
            if (
                balance
                and balance.common_equity
                and balance.owners_parent_equity
                and balance.common_shares_outstanding
            ):
                common_bvps = float(balance.common_equity) / float(balance.common_shares_outstanding)
                owners_bvps = float(balance.owners_parent_equity) / float(balance.common_shares_outstanding)
                discrepancy = abs(common_bvps - owners_bvps) / max(abs(common_bvps), abs(owners_bvps)) * 100
                if discrepancy > self.settings.valuation_history_cross_check_threshold_pct:
                    pb = None
                    warnings.append("historical_pb_cross_check_failed")
            if pe is not None and (pe <= 0 or pe > self.settings.valuation_history_max_pe):
                pe = None
            if pb is not None and (pb <= 0 or pb > self.settings.valuation_history_max_pb):
                pb = None
            filing_used = max(
                [row for row in [*quarters, balance] if row is not None],
                key=lambda row: filing_date(row) or date.min,
                default=None,
            )
            source_filings = [
                (filing_date(row) or date.min).isoformat() for row in quarters
            ]
            observation = existing.get(point.date) or HistoricalValuationObservation(
                ticker=ticker, observation_date=point.date, price=point.close
            )
            observation.price = point.close
            observation.financial_filing_id = filing_used.id if filing_used else None
            observation.filing_date = filing_date(filing_used) if filing_used else None
            observation.financial_period_end = financial_period_end(filing_used) if filing_used else None
            observation.ttm_period_start = financial_period_end(quarters[0]) if quarters else None
            observation.ttm_period_end = financial_period_end(quarters[-1]) if quarters else None
            observation.ttm_source_filings = json.dumps(source_filings)
            observation.ttm_eps = ttm_eps
            observation.bvps = bvps
            observation.trailing_pe = pe
            observation.price_to_book = pb
            observation.quality = "fresh" if pe is not None or pb is not None else "unavailable"
            observation.warnings = json.dumps(warnings)
            iso = point.date.isocalendar()
            observation.sampling_frequency = VALUATION_HISTORY_ALGORITHM
            observation.iso_year = iso.year
            observation.iso_week = iso.week
            observation.updated_at = now
            session.add(observation)
        session.flush()
        return list(
            session.exec(
                select(HistoricalValuationObservation)
                .where(HistoricalValuationObservation.ticker == ticker)
                .order_by(HistoricalValuationObservation.observation_date)
            ).all()
        )

    def apply(
        self,
        snapshot: ValuationSnapshot,
        observations: list[HistoricalValuationObservation],
        framework: dict[str, object],
        ticker: str,
        *,
        basis_verified: bool = True,
    ) -> None:
        observations = [
            item
            for item in observations
            if item.sampling_frequency == VALUATION_HISTORY_ALGORITHM
        ]
        if not basis_verified or not observations:
            snapshot.historical_pe_statistics = None
            snapshot.historical_pb_statistics = None
            snapshot.historical_comparability = "price_share_basis_unverified"
            snapshot.valuation_relative_position = ValuationRelativePosition.unknown
            snapshot.valuation_relative_position_confidence = "low"
            snapshot.valuation_relative_position_reason = (
                "과거 배수 비교의 가격·주식수 기준을 확인하지 못해 역사적 백분위를 보류했습니다."
            )
            if "price_share_basis_unverified" not in snapshot.valuation_relative_position_reason_codes:
                snapshot.valuation_relative_position_reason_codes.append(
                    "price_share_basis_unverified"
                )
            return
        raw_count = len(observations)
        observations = _weekly_observations(observations)
        snapshot.historical_pe_statistics = _statistics(
            "trailing_pe",
            snapshot.trailing_pe,
            observations,
            raw_observation_count=raw_count,
            minimum_observations=self.settings.valuation_history_min_observations,
            minimum_days=self.settings.valuation_history_min_days,
        )
        snapshot.historical_pb_statistics = _statistics(
            "price_to_book",
            snapshot.price_to_book,
            observations,
            raw_observation_count=raw_count,
            minimum_observations=self.settings.valuation_history_min_observations,
            minimum_days=self.settings.valuation_history_min_days,
        )
        qualities = [
            stats.history_quality
            for stats in (snapshot.historical_pe_statistics, snapshot.historical_pb_statistics)
            if stats is not None
        ]
        snapshot.historical_distribution_confidence = (
            0.9 if "high" in qualities else 0.7 if "medium" in qualities else 0.4 if "low" in qualities else 0.1
        )
        latest = observations[-1]
        current_date = None
        if snapshot.price_as_of:
            try:
                current_date = date.fromisoformat(snapshot.price_as_of[:10])
            except ValueError:
                current_date = None
        close_enough = (
            current_date is not None
            and abs((current_date - latest.observation_date).days) <= 14
        )
        mismatch = False
        if (
            close_enough
            and snapshot.price_to_book is not None
            and latest.price_to_book is not None
            and snapshot.pbr_denominator_period_end
            and latest.financial_period_end
            and snapshot.pbr_denominator_period_end
            == latest.financial_period_end.isoformat()
        ):
            denominator = max(
                abs(float(snapshot.price_to_book)), abs(float(latest.price_to_book))
            )
            mismatch = denominator > 0 and (
                abs(float(snapshot.price_to_book) - float(latest.price_to_book))
                / denominator
                * 100
                > self.settings.valuation_history_cross_check_threshold_pct
            )
        if (
            not mismatch
            and close_enough
            and not snapshot.ttm_contains_preliminary
            and snapshot.trailing_pe is not None
            and latest.trailing_pe is not None
            and snapshot.ttm_period_end
            and latest.ttm_period_end
            and snapshot.ttm_period_end == latest.ttm_period_end.isoformat()
        ):
            denominator = max(
                abs(float(snapshot.trailing_pe)), abs(float(latest.trailing_pe))
            )
            mismatch = denominator > 0 and (
                abs(float(snapshot.trailing_pe) - float(latest.trailing_pe))
                / denominator
                * 100
                > self.settings.valuation_history_cross_check_threshold_pct
            )
        if mismatch:
            snapshot.historical_pe_statistics = None
            snapshot.historical_pb_statistics = None
            snapshot.historical_comparability = "price_share_basis_mismatch"
            snapshot.valuation_relative_position = ValuationRelativePosition.unknown
            snapshot.valuation_relative_position_confidence = "low"
            snapshot.valuation_relative_position_reason = (
                "과거 배수 비교의 가격·주식수 기준을 확인하지 못해 역사적 백분위를 보류했습니다."
            )
            if "price_share_basis_mismatch" not in snapshot.valuation_relative_position_reason_codes:
                snapshot.valuation_relative_position_reason_codes.append(
                    "price_share_basis_mismatch"
                )
            return
        method = str(framework.get("primary_method", "")).lower()
        framework_text = json.dumps(framework, ensure_ascii=False).lower()
        max_lookback = max(
            snapshot.historical_pe_statistics.lookback_years if snapshot.historical_pe_statistics else 0,
            snapshot.historical_pb_statistics.lookback_years if snapshot.historical_pb_statistics else 0,
        )
        if max_lookback and max_lookback < self.settings.valuation_history_minimum_years:
            snapshot.historical_comparability = "low"
        if any(
            marker in framework_text
            for marker in ("spin-off", "spinoff", "사업 믹스 변화", "대규모 인수", "회계기준 변화")
        ):
            snapshot.historical_comparability = "low"
        special_unknown = ticker in {"RXRX", "WRD", "TSLA"} or any(
            term in method for term in ("risk-adjusted npv", "unit economics", "scenario-based")
        )
        if special_unknown:
            snapshot.valuation_relative_position = ValuationRelativePosition.unknown
            snapshot.valuation_relative_position_reason = (
                "주 평가 방식에 필요한 시나리오·단위경제성 자료가 없어 PER/PBR만으로 위치를 확정하지 않습니다."
            )
            snapshot.valuation_relative_position_confidence = "low"
            return
        pe = snapshot.historical_pe_statistics
        pb = snapshot.historical_pb_statistics
        min_count = self.settings.valuation_history_min_observations
        pe_pct = pe.current_percentile if pe and pe.observation_count >= min_count else None
        pb_pct = pb.current_percentile if pb and pb.observation_count >= min_count else None
        if pe_pct is not None and pb_pct is not None:
            snapshot.valuation_primary_signal = f"PER 역사적 백분위 {pe_pct:.0f}"
            snapshot.valuation_secondary_signals = [f"PBR 역사적 백분위 {pb_pct:.0f}"]
            if abs(pe_pct - pb_pct) >= 40:
                snapshot.valuation_signal_conflict = True
                snapshot.valuation_relative_position_reason_codes.append("conflicting_multiples")
                snapshot.valuation_signal_summary = (
                    f"PER는 역사적 {pe_pct:.0f} 백분위, PBR은 {pb_pct:.0f} 백분위로 신호가 엇갈립니다."
                )
        is_cycle = ticker in {"000660", "MU"} or "cycle" in method
        is_insurance = ticker == "003690" or any(term in method for term in ("p/b", "pbr", "roe"))
        is_sotp = any(term in method for term in ("sotp", "sum-of-the-parts"))
        selected: list[float] = []
        basis: list[str] = []
        if is_insurance or is_cycle or is_sotp:
            if pb_pct is not None:
                selected.append(pb_pct)
                basis.append(f"PBR 역사적 백분위 {pb_pct:.0f}")
            if not is_cycle and not is_insurance and pe_pct is not None:
                selected.append(pe_pct)
                basis.append(f"PER 역사적 백분위 {pe_pct:.0f}")
        else:
            if pe_pct is not None:
                selected.append(pe_pct)
                basis.append(f"PER 역사적 백분위 {pe_pct:.0f}")
            if pb_pct is not None:
                selected.append(pb_pct)
                basis.append(f"PBR 역사적 백분위 {pb_pct:.0f}")
        if not selected:
            snapshot.valuation_relative_position = ValuationRelativePosition.unknown
            snapshot.valuation_relative_position_reason = (
                "point-in-time 역사적 배수 관측치가 충분하지 않습니다."
            )
            snapshot.valuation_relative_position_confidence = "low"
            snapshot.valuation_relative_position_reason_codes.append("insufficient_history")
            return
        combined = median(selected)
        if snapshot.valuation_signal_conflict and not (is_cycle or is_insurance or is_sotp):
            combined = 50.0
        snapshot.valuation_relative_position = _position_from_percentile(combined, self.settings)
        snapshot.valuation_relative_basis = " · ".join(basis)
        snapshot.valuation_relative_position_confidence = (
            "high" if min((pe.observation_count if pe_pct is not None and pe else 9999), (pb.observation_count if pb_pct is not None and pb else 9999)) >= 156 else "medium"
        )
        if snapshot.historical_comparability == "low":
            snapshot.valuation_relative_position_confidence = "low"
            snapshot.valuation_relative_position_reason = (
                "현재 시스템에 확보된 point-in-time 재무 이력이 충분하지 않거나 사업구조 변화가 있어 장기 역사적 비교 신뢰도가 낮습니다."
            )
            if is_cycle:
                snapshot.valuation_relative_position_reason += (
                    " 사이클 기업의 낮은 trailing PER는 저평가 신호로 자동 해석하지 않습니다."
                )
            snapshot.valuation_relative_position_reason_codes.append("low_comparability")
            return
        if is_cycle:
            snapshot.valuation_relative_position_reason = (
                "사이클 기업은 낮은 trailing PER를 할인 근거로 쓰지 않고 PBR과 정상화 이익을 우선했습니다."
            )
        elif is_sotp:
            snapshot.valuation_relative_position_reason = (
                "SOTP가 주 평가 방식이므로 역사적 PER/PBR은 참고 수준으로만 반영했습니다."
            )
            snapshot.valuation_relative_position_confidence = "low"
        else:
            snapshot.valuation_relative_position_reason = snapshot.valuation_signal_summary or (
                "현재 배수를 그 시점에 공개된 재무정보로 재구성한 역사적 분포와 비교했습니다."
            )
