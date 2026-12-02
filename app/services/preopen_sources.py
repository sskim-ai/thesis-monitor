"""Bounded, read-only incremental observations for the pre-open briefing."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from math import isfinite
from pathlib import Path
import re
from xml.etree import ElementTree

import httpx

from app.config import get_settings
from app.macro.providers.ecos import EcosProvider
from app.macro.providers.fred import FredProvider
from app.macro.providers.market import completed_market_read_params, normalize_market_observation
from app.models.security import SecurityMaster
from app.providers.filings import OpenDARTProvider, SecEdgarProvider, _dart_keywords
from app.providers.news import GoogleNewsRSSProvider, NaverNewsProvider, clean_text, normalize_title
from app.services.collection_service import _raw_event_to_model
from app.services.event_identity import attribute_claim_actor, event_fingerprint
from app.services.event_relevance_service import EventRelevanceService, extract_structured_flags
from app.services.market_session import NEW_YORK, SEOUL, is_exchange_session_date, preceding_exchange_session_date
from app.services.night_futures import NIGHT_COMPARISON_SEMANTIC
from app.services.night_futures_product_scope import SERIES as KR_NIGHT_SERIES, SERIES_CODES
from app.services.night_futures_session_mapping_service import (
    US_MORNING_NIGHT_REFERENCE_DATE_CONTRACT, map_latest_completed_krx_night_session,
)
from app.services.news_query_service import NewsQueryService
from app.services.preopen_applicability import confirmed_material_event
from app.services.preopen_source_capture import OpeningSourceCapture
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_source_policy import UnifiedSourcePolicy


US_ETFS = ('SPY', 'QQQ', 'IWM', 'RSP', 'SOXX')
ETF_SOURCE_POLICY = UnifiedSourcePolicy(frozenset({'ohlcv_analyst', 'kiwoom', 'kiwoom_rest'}))
US_MACRO = ('DGS3', 'DGS5', 'DGS10', 'DGS30', 'DCOILWTICO', 'VIXCLS', 'DTWEXBGS', 'BAMLH0A0HYM2')
KR_INDICES = ('KOSPI', 'KOSDAQ')
KR_RATES = ('BOK_BASE_RATE', 'KR_GOVT_3Y', 'KR_GOVT_5Y', 'KR_CORP_3Y_AA_MINUS')
DART_MATERIAL = {'earnings', 'capital_raise', 'convertible_bond', 'warrant', 'supply_contract',
                 'facility_investment', 'material_management_matter'}
SEC_REPORTS = {'10-Q', '10-K', '20-F'}
SEC_MATERIAL_ITEMS = {'1.01', '1.02', '2.01', '2.02', '2.03', '2.04', '2.05', '2.06',
                      '3.01', '3.02', '4.02', '5.02'}
SEC_REVIEW_FORMS = SEC_REPORTS | {'8-K', '6-K', 'F-1', 'S-1'}
OBSERVATION_LEVELS = ('close', 'value', 'level', 'level_pct', 'price_usd_per_barrel')
COMPLETED_NIGHT_SCOPES = {'COMPLETED_KR_NIGHT', 'COMPLETED_KRX_NIGHT'}
READ_SECONDS = 8.0
_NO_NEWS_HISTORY = datetime.min.replace(tzinfo=timezone.utc)


def _instant(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.utcoffset() is not None else None
    except ValueError:
        return None


def _publication_time(value):
    try:
        parsed = parsedate_to_datetime(value)
        return parsed if parsed.utcoffset() is not None else None
    except (AttributeError, IndexError, TypeError, ValueError):
        return None


def _day(value):
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _iso(value):
    return value.isoformat() if value is not None else None


def _event_row(provider, event_id, title, url, published_day, published_at, *,
               official, material=False, revision=False, filing_metadata=None):
    return dict(provider=provider, id=event_id, title=title, url=url, official=official,
        material=material, revision=revision, published_date=published_day.isoformat(),
        published_at=_iso(published_at), timestamp_uncertain=published_at is None,
        evidence_scope='FILING_METADATA' if official else 'HEADLINE',
        document_checked=False, **(filing_metadata or {}))


def _window(row, provider, *, at, base_cutoff, zone):
    watermark = ((row.get('preopen') or {}).get('event_watermarks') or {}).get(provider, {})
    checked_at = _instant(watermark.get('requested_at'))
    received = _instant(watermark.get('received_at'))
    query_cutoff = _instant(watermark.get('source_query_cutoff'))
    lower = None
    if watermark.get('status') == 'CHECKED' and checked_at and received and checked_at <= received <= at:
        lower = min(checked_at, query_cutoff) if query_cutoff else checked_at
    today = at.astimezone(zone).date()
    anchor = lower or base_cutoff
    anchor_day = anchor.astimezone(zone).date() if anchor else today - timedelta(days=2)
    wanted = max(3, (today - anchor_day).days + 1)
    return lower, today - timedelta(days=min(wanted, 31)), wanted > 31, set(watermark.get('ids') or ())


def _news_progress(record, prior, *, at):
    skipped, checked, attempted = prior
    requested, received = (_instant(record.get(name)) for name in ('queried_at', 'received_at'))
    if record.get('reason') == 'RATE_LIMITED' or (record.get('status') == 'TIMEOUT' and requested is None):
        skipped += 1
    elif requested and requested <= at:
        skipped, attempted = 0, max(attempted, requested)
        if (received and requested <= received <= at
                and record.get('status') in {'NO_SIGNIFICANT_CHANGE', 'HEADLINE_REVIEW'}):
            checked = max(checked, received)
    return skipped, checked, attempted


def _prior_news_progress(provider, targets, history, *, at):
    """Carry forward scheduling from frozen, same-security coverage."""
    prior = {ticker: (0, _NO_NEWS_HISTORY, _NO_NEWS_HISTORY) for ticker in targets}
    for coverage in reversed(history):
        for record in coverage:
            ticker = record.get('ticker')
            target = targets.get(ticker)
            if (target is None or record.get('provider') != provider
                    or record.get('security_id') != target.canonical_security_id):
                continue
            saved = record.get('news_schedule')
            if not isinstance(saved, dict):
                prior[ticker] = _news_progress(record, prior[ticker], at=at)
                continue
            skipped = saved.get('deferred_openings')
            checked, attempted = (_instant(saved.get(key)) for key in ('last_checked_at', 'last_attempted_at'))
            if (type(skipped) is int and skipped >= 0
                    and all(stamp is None or stamp < at for stamp in (checked, attempted))):
                prior[ticker] = skipped, checked or _NO_NEWS_HISTORY, attempted or _NO_NEWS_HISTORY
            else:
                prior[ticker] = _news_progress(record, prior[ticker], at=at)
    return prior


def _news_order(rows, provider, progress, events, *, at):
    """Schedule independently of the baseline evidence watermark."""
    def priority(row):
        ticker = row['ticker']
        skipped, checked, attempted = progress.get(ticker, (0, _NO_NEWS_HISTORY, _NO_NEWS_HISTORY))
        watermark = ((row.get('preopen') or {}).get('event_watermarks') or {}).get(provider, {})
        requested, received = (_instant(watermark.get(name)) for name in ('requested_at', 'received_at'))
        checked_regular = _NO_NEWS_HISTORY
        if watermark.get('status') == 'CHECKED' and requested and received and requested <= received <= at:
            checked_regular = received
        filing_review = any(event.get('official') and event.get('material') and event.get('incremental') == 'CONFIRMED'
                            for event in events.get(ticker, ()))
        return checked, -skipped, checked_regular, attempted, not filing_review, ticker

    return sorted(rows, key=priority)


def _incremental(candidates, *, lower, base_cutoff, previous, checked, zone):
    # Without a provider watermark, the base cutoff can exclude old headlines
    # from the preview. It cannot establish completed provider coverage.
    boundary = lower or base_cutoff
    if boundary is None:
        return []
    boundary_date = boundary.astimezone(zone).date()
    result, seen, titles = [], set(previous), set()
    for candidate in candidates:
        at = _instant(candidate['published_at'])
        day = date.fromisoformat(candidate['published_date'])
        if candidate['id'] in seen or (at and at > checked):
            continue
        outside_window = at <= boundary if at else day < boundary_date
        if outside_window:
            continue
        title = normalize_title(candidate['title'])
        if not candidate['official'] and title in titles:
            continue
        seen.add(candidate['id'])
        if not candidate['official']:
            titles.add(title)
        confirmed = lower is not None and (at is not None or day > lower.astimezone(zone).date())
        result.append(dict(candidate, incremental='CONFIRMED' if confirmed else 'UNCONFIRMED'))
    return result


async def _news(client, provider, security, universe, *, first, today, settings):
    aliases = NewsQueryService().aliases(security)
    if provider == 'naver_news':
        adapter = NaverNewsProvider(as_of=today, settings=settings)
        response = await client.get(adapter.endpoint,
            params=adapter.request_params(security.ticker, search_aliases=aliases),
            headers={'X-Naver-Client-Id': settings.naver_client_id,
                     'X-Naver-Client-Secret': settings.naver_client_secret})
        response.raise_for_status()
        payload = response.json()
        items = payload['items']
        total = int(payload['total'])
        publications = [(clean_text(item.get('title')), item.get('originallink') or item.get('link'),
                         _publication_time(item.get('pubDate'))) for item in items]
        raw_events = adapter.parse_response(response, ticker=security.ticker)
        capped = total > len(items)
    else:
        adapter = GoogleNewsRSSProvider(as_of=today)
        url = adapter.request_url(security.ticker, (today - first).days, search_aliases=aliases)
        response = await client.get(url)
        response.raise_for_status()
        document = ElementTree.fromstring(response.text)
        if document.find('channel') is None:
            raise ValueError('news_rss_channel_missing')
        items = document.findall('.//item')
        publications = [(clean_text(item.findtext('title')), item.findtext('link'),
                         _publication_time(item.findtext('pubDate'))) for item in items]
        capped = len(items) > adapter.max_items
        raw_events = adapter.parse_response(response, ticker=security.ticker, source_url=url)

    topic = EventRelevanceService()
    by_title_url = {}
    for title, url, at in publications:
        by_title_url.setdefault((title, url), set()).add(at)
    candidates = []
    for raw in raw_events:
        times = by_title_url.get((raw.title, raw.url), set())
        try:
            url = httpx.URL(raw.url)
        except httpx.InvalidURL:
            continue
        if (len(times) != 1 or None in times or url.scheme not in {'http', 'https'}
                or not url.host or url.userinfo):
            continue
        if not topic.validate_against(raw, security, universe).accepted:
            continue
        raw.identity_validated = True
        raw.claim_actor, raw.claim_actor_type = attribute_claim_actor(raw)
        extract_structured_flags(raw)
        event = _raw_event_to_model(raw)
        if event.event_type == 'non_thesis_noise' or not event.requires_review:
            continue
        candidates.append(_event_row(provider, event_fingerprint(event), raw.title, raw.url,
                          raw.date, next(iter(times)), official=False))
    return candidates, publications, capped


async def _dart(client, security, *, first, today, settings):
    response = await OpenDARTProvider().fetch_release_page(client, corp_code=security.corp_code,
        begin=first, end=today, settings=settings)
    payload = response.json()
    if payload['status'] == '013':
        return [], False
    candidates, gap = [], int(payload['total_page']) > 1
    for row in payload['list']:
        receipt = row.get('rcept_no')
        filed = _day(row.get('rcept_dt'))
        title = clean_text(row.get('report_nm'))
        if (row.get('corp_code') != security.corp_code or filed is None
                or not first <= filed <= today
                or not re.fullmatch(r'[0-9]{14}', str(receipt)) or not title):
            gap = True
            continue
        revision = '정정' in title
        important = bool(set(_dart_keywords(title)) & DART_MATERIAL)
        if not important and not revision:
            continue
        candidates.append(_event_row('opendart', receipt, title,
            f'https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt}', filed, None,
            official=True, material=important, revision=revision,
            filing_metadata=dict(issuer_corp_code=security.corp_code,
                materiality_basis='FILING_TITLE_CATEGORY' if important else None)))
    return candidates, gap


async def _sec(client, security, *, first, today, settings):
    cik = security.cik.zfill(10)
    response = await client.get(SecEdgarProvider.endpoint_template.format(cik=cik),
        headers={'User-Agent': settings.sec_user_agent, 'Accept': 'application/json'})
    response.raise_for_status()
    return _sec_filings(response.json(), cik, first=first, today=today)


async def _sec_primary(client, url, *, settings, body_limit):
    headers = {'User-Agent': settings.sec_user_agent, 'Accept': 'text/html', 'Accept-Encoding': 'identity'}
    async with client.stream('GET', url, headers=headers,
                             extensions={'opening_body_limit': body_limit}) as response:
        response.raise_for_status()


async def _krx_night_partition(client, day, settings):
    from app.jobs.probe_krx_night_futures import KRX_FUTURES_DAILY_URL, USER_AGENT

    async with client.stream('GET', KRX_FUTURES_DAILY_URL,
            params={'basDd': day.strftime('%Y%m%d')},
            headers={'AUTH_KEY': settings.krx_open_api_key, 'User-Agent': USER_AGENT,
                     'Accept-Encoding': 'identity'},
            extensions={'opening_body_limit': 2 * 1024 * 1024}) as response:
        response.raise_for_status()


def _sec_filings(payload, cik, *, first, today):
    if str(payload.get('cik', '')).zfill(10) != cik:
        raise ValueError('sec_submission_issuer_mismatch')
    filings = payload['filings']
    recent = filings['recent']
    keys = ('form', 'accessionNumber', 'primaryDocument', 'filingDate')
    columns = [recent[key] for key in keys]
    if not all(isinstance(column, list) for column in columns) or len({len(c) for c in columns}) != 1:
        raise ValueError('sec_submission_parallel_arrays')
    count = len(columns[0])
    times, items, periods = (recent.get(key, []) for key in ('acceptanceDateTime', 'items', 'reportDate'))
    gap = any((end := _day(old.get('filingTo'))) is None or end >= first for old in filings.get('files', ()))
    candidates, unsupported = [], []
    for index, (form, receipt, document, filed) in enumerate(zip(*columns, strict=True)):
        category = str(form).removesuffix('/A')
        at = _instant(times[index]) if index < len(times) else None
        published = at.astimezone(NEW_YORK).date() if at else _day(filed)
        if published is None:
            gap = True
            continue
        if not first <= published <= today:
            continue
        if (not re.fullmatch(r'[0-9]{10}-[0-9]{2}-[0-9]{6}', str(receipt))
                or not re.fullmatch(r'[A-Za-z0-9_.-]+', str(document)) or document in {'.','..'}):
            gap = True
            continue
        if category not in SEC_REVIEW_FORMS:
            name = str(form) if re.fullmatch(r'[A-Z0-9][A-Z0-9 -]{0,17}(?:/A)?', str(form)) else 'UNKNOWN'
            unsupported.append(_event_row('sec_edgar', receipt, name, None, published, at, official=True))
            continue
        values = items[index].split(',') if index < len(items) and isinstance(items[index], str) else ()
        section = {part for value in values if re.fullmatch(r'[0-9]+\.[0-9]{2}', part := value.strip())}
        material = category in SEC_REPORTS or (category == '8-K' and bool(section & SEC_MATERIAL_ITEMS))
        url = f'https://www.sec.gov/Archives/edgar/data/{int(cik)}/{receipt.replace("-", "")}/{document}'
        period = _day(periods[index]) if isinstance(periods, list) and index < len(periods) else None
        candidates.append(_event_row('sec_edgar', receipt, str(form), url, published, at,
            official=True, material=material, revision=str(form).endswith('/A'),
            filing_metadata=dict(issuer_cik=cik, filing_form=str(form), filing_items=sorted(section),
                filing_primary_document=document, filing_report_end=_iso(period), filing_date=_iso(_day(filed)),
                materiality_basis=('FILING_FORM' if category in SEC_REPORTS else 'FILING_ITEM') if material else None)))
    return candidates, gap or (bool(times) and len(times) != count), unsupported


def saved_market_rows(display, source):
    """Save original registry-bound display numbers while the accepted plan is in scope."""
    allowed = set((*US_ETFS, *US_MACRO, 'USDKRW') if display.market == 'us' else (*KR_INDICES, *KR_RATES, 'USDKRW'))
    catalog = {fact['fact_id']: fact for fact in source['fact_catalog']}
    grouped = {}
    for item in display.items:
        if item.status != 'AVAILABLE':
            continue
        for binding in item.bindings:
            fact = catalog[binding.fact_id]
            fields = fact['fields']
            series = fields.get('series_code') or fields.get('symbol') or fields.get('sector_code')
            if series not in allowed and _saved_night_basis(fact) is None:
                continue
            values = grouped.setdefault(fact['fact_id'], {})
            values[binding.field_path.removeprefix('fields.')] = (binding.value, binding.unit)
    results = []
    for fact_id, values in grouped.items():
        fact = catalog[fact_id]
        fields = fact['fields']
        level, unit = next((values[key] for key in OBSERVATION_LEVELS if key in values), (None, None))
        pct = values.get('return_pct', values.get('change_pct', (None, None)))[0]
        bp = values.get('change_bp', (None, None))[0]
        night = _saved_night_basis(fact)
        if night and fields.get('provider') == 'kis':
            from app.services.kis_night_rest import verified_kis_day_comparison
            if not verified_kis_day_comparison(fields):
                pct = None
        if level is None and pct is None and bp is None:
            continue
        publication_sha256 = (fields.get('publication_context') or {}).get('response_sha256')
        results.append(dict(series=fields.get('series_code') or fields.get('symbol') or fields.get('sector_code'),
            provider=fields.get('provider') or ('krx_night_futures' if night else '기존 시장 분석'),
            observed_date=night['night_end_date'] if night else fact['as_of_date'],
            value=level, unit=unit, change_pct=pct, change_bp=bp,
            previous_observed_date=fields.get('previous_observation_date'),
            source_ref=fact_id, source_url=None, **(night or {}),
            **({'comparison_reference_price': values.get('reference_price', (None, None))[0] if pct is not None else None}
                if night else {}),
            **({'source_sha256': publication_sha256} if publication_sha256 else {})))
    return results


def _saved_night_basis(fact):
    fields = fact['fields']
    if fact.get('fact_type') != 'night_futures' or fields.get('series_code') not in KR_NIGHT_SERIES:
        return None
    if fields.get('provider') in {'kis', 'kis_night_rest'}:
        return _kis_night_basis(fields)
    finished = _day(fields.get('night_trade_date'))
    regular = _day(fields.get('regular_reference_date'))
    observed = _instant(fields.get('observation_time_kst'))
    if (fields.get('exchange') != 'XKRX' or fields.get('session_type') != 'NIGHT'
            or fields.get('reference_session') != 'DAY' or not fields.get('contract_code')
            or fields.get('reference_date_contract') != US_MORNING_NIGHT_REFERENCE_DATE_CONTRACT
            or fields.get('comparison_semantic') != NIGHT_COMPARISON_SEMANTIC
            or fields.get('finality_valid') is not True or fields.get('reference_date_match') is not True
            or not finished or not regular or regular >= finished or not observed
            or _day(fields.get('provider_raw_bas_dd')) != finished):
        return None
    mapped = map_latest_completed_krx_night_session(observed)
    if (mapped is None or mapped.provider_night_bas_dd != finished
            or mapped.krx_regular_business_date != regular):
        return None
    return dict(observation_scope='COMPLETED_KRX_NIGHT', night_end_date=finished.isoformat(),
                regular_reference_date=regular.isoformat(), contract_code=fields['contract_code'],
                contract_maturity=fields.get('contract_maturity'), contract_isin=fields.get('contract_isin'),
                provider_raw_bas_dd=finished.isoformat(),
                session_start_at=datetime.combine(regular, time(18), SEOUL).isoformat(),
                session_end_at=datetime.combine(finished, time(6), SEOUL).isoformat(),
                observation_timestamp=observed.isoformat())


def _kis_night_basis(fields):
    from app.services.kis_night_rest import verified_kis_observation

    if not verified_kis_observation(fields):
        return None
    finished, regular = (_day(fields.get(name)) for name in ('night_trade_date', 'regular_reference_date'))
    start, end, received = (_instant(fields.get(name)) for name in (
        'session_start_at', 'session_end_at', 'retrieved_at'))
    raw_day = fields.get('provider_raw_bas_dd')
    if not (fields.get('observation_basis_contract') and fields.get('finality_valid') is True
            and fields.get('reference_date_match') is True
            and fields.get('exchange') == 'XKRX' and fields.get('session_type') == 'NIGHT'
            and fields.get('contract_code') and finished and regular and start and end and received
            and raw_day == regular.isoformat() and finished == regular + timedelta(days=1)
            and start == datetime.combine(regular, time(18), SEOUL)
            and end == datetime.combine(finished, time(6), SEOUL) and received >= end
            and (mapped := map_latest_completed_krx_night_session(received)) is not None
            and mapped.provider_night_bas_dd == finished and mapped.krx_regular_business_date == regular):
        return None
    periods = fields.get('night_periods') or {}
    raw_day_original = periods['D']['rows'][0]['raw']['stck_bsop_date']
    return dict(observation_scope='COMPLETED_KR_NIGHT', night_end_date=finished.isoformat(),
                regular_reference_date=regular.isoformat(), contract_code=fields['contract_code'],
                contract_maturity=fields.get('contract_maturity'), contract_isin=fields.get('contract_isin'),
                provider_raw_bas_dd=raw_day, provider_raw_date=raw_day_original,
                session_start_at=start.isoformat(), session_end_at=end.isoformat(),
                observation_timestamp=received.isoformat(), comparison_reason=fields.get('comparison_reason'),
                period_statuses={key: periods[key].get('status') for key in ('W', 'M')
                                 if isinstance(periods.get(key), dict)},
                evidence_class=fields.get('evidence_class'))


def _collected_kis_market_row(fields):
    from app.services.kis_night_rest import verified_kis_day_comparison

    basis = _kis_night_basis(fields)
    value = fields.get('value')
    if not basis or type(value) not in {int, float} or not isfinite(value) or value <= 0:
        return None
    verified_day = verified_kis_day_comparison(fields)
    return dict(series=fields['series_code'], provider=fields['provider'], observed_date=basis['night_end_date'],
                value=value, unit=fields.get('unit', 'index_points'),
                change_pct=fields['change_pct'] if verified_day else None,
                comparison_reference_price=fields['reference_price'] if verified_day else None,
                comparison_source_ref=fields.get('reference_source_record_id') if verified_day else None,
                comparison_source_sha256=fields.get('reference_source_payload_sha256') if verified_day else None,
                source_ref=fields.get('night_source_record_id'), source_url=fields.get('source_url'),
                source_sha256=fields.get('night_source_payload_sha256'),
                recorded_at=basis['observation_timestamp'], **basis)


def _collected_krx_market_row(fields):
    basis = _saved_night_basis(dict(fields=fields, fact_type='night_futures'))
    if not basis:
        return None
    return dict(series=fields['series_code'], provider='krx_night_futures', observed_date=basis['night_end_date'],
                value=fields['value'], unit=fields['unit'], change_pct=fields['change_pct'],
                comparison_reference_price=fields['reference_price'], source_ref=fields['original_night_receipt'],
                source_sha256=fields['night_source_payload_sha256'], source_url=fields.get('source_url'),
                observation_origin='OPENING_HTTP', evidence_class=fields['evidence_class'], **basis)


def _current_saved_night(saved, mapping, cutoff):
    observed_at = _instant(saved.get('observation_timestamp'))
    return (saved.get('observation_scope') in COMPLETED_NIGHT_SCOPES
            and saved.get('night_end_date') == mapping.provider_night_bas_dd.isoformat()
            and saved.get('regular_reference_date') == mapping.krx_regular_business_date.isoformat()
            and observed_at is not None and observed_at <= cutoff)


def _krx_night_capture(receipts, directory, day):
    attempts = receipts['http_capture']['attempts']
    if len(attempts) != 1:
        return None
    attempt = attempts[0]
    if attempt.get('body_status') != 'RETAINED' or attempt.get('receipt_status') != 'RETAINED':
        return None
    from app.services.research_artifact_budget import plain_path

    body_hash, receipt_hash = attempt['raw_sha256'], attempt['receipt_sha256']
    try:
        body = plain_path(directory / f'body-{body_hash}.bin').read_bytes()
        receipt = json.loads(plain_path(directory / f'receipt-{receipt_hash}.json').read_bytes())
    except (OSError, ValueError):
        return None
    from app.services.unified_snapshot_contract import digest

    if (body_hash != sha256_bytes(body) or receipt_hash != digest(receipt)
            or receipt.get('raw_sha256') != body_hash or receipt.get('provider') != 'krx_night_futures'
            or receipt.get('provider_raw_date') != day.isoformat()):
        return None
    return body, dict(
        requested_at=attempt['requested_at'], received_at=attempt['received_at'], http_status=attempt['http_status'],
        requested_date=day.isoformat(), artifact_sha256=body_hash, provider='krx_night_futures',
        source_contract='opening-source-capture', ref=attempt['receipt_path'], original_opening_receipt=receipt)


def _market_row(observation, provider, *, source_ref, prior=None, source_url=None):
    temporal = observation.raw_payload.get('publication_context') or {}
    level, unit = observation.value, observation.unit
    pct, bp = observation.change_pct, None
    prior_date = observation.raw_payload.get('previous_observation_date')
    if prior is not None:
        prior_date = prior.observed_at.date().isoformat()
        if observation.series_code.startswith('DGS') or observation.series_code == 'BAMLH0A0HYM2':
            bp = (level - prior.value) * 100
        elif prior.value > 0:
            pct = (level / prior.value - 1) * 100
    return dict(series=observation.series_code, provider=provider,
        observed_date=temporal.get('observation_date') or observation.observed_at.date().isoformat(),
        value=level, unit=unit, change_pct=pct, change_bp=bp, previous_observed_date=prior_date,
        source_url=source_url, source_ref=source_ref)


async def _etf(client, series, expected, settings):
    headers = {'X-API-Key': settings.ohlcv_api_key or settings.action_api_key}
    response = await client.get(f'{settings.ohlcv_base_url.rstrip("/")}/ohlcv',
        params=completed_market_read_params(series), headers={k: v for k,v in headers.items() if v})
    response.raise_for_status()
    payload = response.json()
    if (payload.get('resolved_symbol', {}).get('code') != series
            or payload.get('meta', {}).get('adjusted') is not True
            or payload.get('meta', {}).get('provider') not in {'ohlcv_analyst', 'kiwoom'}):
        raise ValueError('preopen_market_symbol_or_basis')
    ETF_SOURCE_POLICY.check_lineage(payload)
    observation = normalize_market_observation(payload, symbol=series, source_url='', completed_only=True)
    if observation is None or observation.observed_at.date() != expected:
        raise ValueError('preopen_market_completed_session_mismatch')
    return _market_row(observation, 'ohlcv_analyst', source_ref=sha256_bytes(response.content))


async def _macro(provider, series, zone, clock):
    result = await provider.collect(clock().astimezone(zone))
    available = sorted((row for row in result.observations if row.series_code == series),
                       key=lambda row: row.observed_at)
    if not available:
        raise ValueError('published_market_observation_missing')
    latest = available[-1]
    publication = latest.raw_payload.get('publication_context') or {}
    ref = publication.get('response_sha256')
    if (not publication.get('latest_available_at_query_time') or not publication.get('display_eligible')
            or not ref or not isfinite(latest.value) or (series == 'USDKRW' and latest.value <= 0)):
        raise ValueError('published_market_observation_ineligible')
    return _market_row(latest, provider.name, source_ref=ref,
        prior=available[-2] if len(available) > 1 else None, source_url=latest.source_url)


def _stored_market(run_roots, market, session, as_of):
    root = run_roots.get(market)
    if not root or session is None:
        return {}
    from app.services.preopen_base import read_preopen_base
    base = read_preopen_base(root, market, session, allow_reference=False)
    if not base.is_current or any(at is not None and at > as_of for at in (base.cutoff, base.completed_at)):
        return {}
    market_message = base.messages[0]
    return {row['series']: dict(row, recorded_at=_iso(base.completed_at), observation_origin='SAVED_REGULAR')
            for row in market_message.get('preopen_market', ())
            if isinstance(row, dict) and isinstance(row.get('series'), str)
            and (observed := _day(row.get('observed_date'))) is not None
            and (observed <= session or row.get('observation_scope') in COMPLETED_NIGHT_SCOPES)}


async def collect_preopen_sources(market, *, opening_session, rows, cutoff, run_roots,
                                  settings=None, base_cutoff=None, enable_network=False,
                                  clock=lambda: datetime.now(timezone.utc), transport=None,
                                  capture_directory=None, prior_news_coverage=()):
    """Collect a small supplement; each network attempt is optional and deadline-bounded."""
    started = clock()
    if market not in {'kr', 'us'} or any(at.utcoffset() is None for at in
                                       (started, cutoff, *([base_cutoff] if base_cutoff else []))):
        raise ValueError('preopen_source_market_or_time')
    if enable_network and settings is None:
        settings = get_settings()
    rows = tuple(rows)
    zone = SEOUL if market == 'kr' else NEW_YORK
    today = started.astimezone(zone).date()
    result = dict(market=[], events={}, coverage=[], requests={})
    capture = (OpeningSourceCapture(capture_directory, clock=clock, settings=settings)
               if enable_network and capture_directory is not None else None)
    hooks = capture.hooks if capture else None
    if capture:
        result['source_receipts'] = capture.receipts
    loop = asyncio.get_running_loop()
    end = loop.time() + (cutoff - started).total_seconds()
    throttled = set()

    def cover(topic, provider, status, **details):
        details.setdefault('http_capture', dict(status='NO_REQUEST', attempts=[]))
        result['coverage'].append(dict(topic=topic, provider=provider, status=status, **details))

    def remaining():
        return min(end - loop.time(), (cutoff - clock()).total_seconds())

    async def read(provider, topic, collect, *, success_outcome='PARSED', **details):
        if provider in throttled:
            cover(topic, provider, 'NOT_QUERIED', reason='RATE_LIMITED', **details)
            return None
        if provider == 'sec_edgar' and result['requests'].get(provider):
            if remaining() <= 0.25:
                cover(topic, provider, 'TIMEOUT', **details)
                return None
            await asyncio.sleep(0.25)
        if (seconds := remaining()) <= 0:
            cover(topic, provider, 'TIMEOUT', **details)
            return None
        checked = clock()
        result['requests'][provider] = result['requests'].get(provider, 0) + 1
        if capture:
            capture.start(dict(provider=provider, topic=topic, **details))

        def finished(outcome):
            if not capture:
                return dict(http_capture=dict(status='NOT_CONFIGURED', attempts=[]))
            refs, summary = capture.finish(outcome)
            return dict(http_capture=summary, **({'http_receipts': refs} if refs else {}))

        try:
            async with asyncio.timeout(min(READ_SECONDS, seconds)):
                value = await collect()
            if remaining() < 0:
                raise TimeoutError
        except (TimeoutError, httpx.TimeoutException):
            cover(topic, provider, 'TIMEOUT', queried_at=checked.isoformat(), **details, **finished('TIMEOUT'))
            return None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 429:
                throttled.add(provider)
            cover(topic, provider, 'UNAVAILABLE', reason=f'HTTP_{status}',
                  queried_at=checked.isoformat(), received_at=clock().isoformat(),
                  **details, **finished(f'HTTP_{status}'))
            return None
        except (httpx.RequestError, ImportError, ValueError, TypeError, AttributeError, IndexError, KeyError,
                ArithmeticError, ElementTree.ParseError):
            cover(topic, provider, 'UNAVAILABLE', reason='SOURCE_OR_PAYLOAD_UNAVAILABLE',
                  queried_at=checked.isoformat(), **details, **finished('SOURCE_OR_PAYLOAD_UNAVAILABLE'))
            return None
        return value, checked, clock(), finished(success_outcome)

    async def attach_one_sec_primary(client, submissions):
        from app.services.preopen_retained_filing import (
            OPENING_SEC_BODY_LIMIT, RetainedSecFiling, attach_retained_sec_filing, retained_primary_candidates,
        )

        directory = Path(capture_directory)
        candidates = []
        for row, identity, receipts in submissions:
            pins = receipts.get('http_receipts', ())
            if len(pins) != 1:
                continue
            pin = pins[0]['receipt_sha256']
            events = retained_primary_candidates(directory, pin, [row], base_cutoff=base_cutoff, cutoff=cutoff)
            candidates.extend((_instant(event['published_at']), row['ticker'], event['id'], event, pin, identity)
                              for event in events)
        if not candidates:
            cover('filing_document', 'sec_edgar', 'NOT_QUERIED', reason='PRIMARY_SELECTION_UNAVAILABLE')
            return
        _, _, accession, event, metadata_pin, identity = max(candidates, key=lambda candidate: candidate[:3])
        details = dict(accession=accession, **identity)
        observed = await read('sec_edgar', 'filing_document',
            partial(_sec_primary, client, event['url'], settings=settings, body_limit=OPENING_SEC_BODY_LIMIT),
            success_outcome='RESPONSE_CAPTURED', **details)
        if observed is None:
            return
        _, checked, received, receipts = observed
        capture_details = dict(queried_at=checked.isoformat(), received_at=received.isoformat(), **details, **receipts)
        attempts = receipts['http_capture']['attempts']
        if len(attempts) != 1 or attempts[0]['body_status'] != 'RETAINED' or attempts[0]['receipt_status'] != 'RETAINED':
            reason = 'PRIMARY_CAPTURE_UNAVAILABLE'
            if len(attempts) == 1:
                attempt = attempts[0]
                reason = attempt['body_status'] if attempt['body_status'] != 'RETAINED' else attempt['receipt_status']
            cover('filing_document', 'sec_edgar', 'UNAVAILABLE', reason=reason, **capture_details)
            return
        reference = RetainedSecFiling(directory, metadata_pin, attempts[0]['receipt_sha256'])
        attach_retained_sec_filing(result, rows, reference, base_cutoff=base_cutoff, cutoff=cutoff, **capture_details)

    async def opening_krx_night(client, days):
        partitions = {}
        for day in days:
            found = await read('krx_night_futures', 'night_futures',
                partial(_krx_night_partition, client, day, settings), provider_raw_date=day.isoformat())
            if not found:
                break
            _, checked, received, receipts = found
            body = _krx_night_capture(receipts, capture.directory, day)
            cover('night_futures', 'krx_night_futures', 'CAPTURED' if body else 'UNAVAILABLE',
                provider_raw_date=day.isoformat(), queried_at=checked.isoformat(),
                received_at=received.isoformat(), **receipts)
            if not body:
                break
            payload, receipt = body
            partitions[day] = payload, dict(receipt,
                evidence_class='PROVIDER_RETAINED' if transport is None else 'SYNTHETIC')
        return partitions

    async def opening_night(stack, client, saved_rows):
        from app.services.kis_night_collection import (
            KisNightTokenStore, collect_kis_night, copy_kis_night_admissions,
            execute_kis_night_request, kis_night_cache_path, original_contracts_for_admission,
            original_contracts_for_plan, prepare_kis_night,
        )
        from app.services.kis_night_rest import build_kis_observation
        from app.services.regular_kis_night import (
            krx_same_contract_day_references, merge_night_observations, project_krx_fallback,
            read_retained_krx_night_partition, retain_krx_night_partition,
        )
        from app.services.unified_run_artifacts import durable_bytes, durable_json

        token_store = KisNightTokenStore()
        network = market == 'kr' and enable_network and capture is not None
        cache = kis_night_cache_path(run_roots, settings)
        evidence = 'PROVIDER_RETAINED' if transport is None else 'SYNTHETIC'
        plan_inputs = dict(as_of=started, cache_directory=cache, settings=settings,
                           token_store=token_store, evidence=evidence,
                           network_allowed=network and cache is not None)
        plan = prepare_kis_night(**plan_inputs)
        exact_days = (plan.session.krx_regular_business_date,
                      plan.session.night_session_business_date) if plan.session else ()
        krx_partitions = {}
        for day in exact_days if cache else ():
            try:
                raw, receipt = read_retained_krx_night_partition(cache, day, started, plan.session)
                if receipt.get('evidence_class', evidence) != evidence:
                    continue
                if capture:
                    place = capture.directory / 'kis-night-rest'
                    durable_bytes(place / f'krx-{day}.body', raw, exclusive=True)
                    durable_json(place / f'krx-{day}.json', receipt, exclusive=True)
                krx_partitions[day] = raw, receipt
            except (OSError, ValueError, TypeError, KeyError):
                continue
        day_references = (krx_same_contract_day_references(krx_partitions, plan.session,
            original_contracts_for_plan(plan, cache), evidence, started) if krx_partitions else {})
        if day_references:
            plan = prepare_kis_night(**plan_inputs, day_references=day_references)
        krx_slots = [day for day in exact_days if day not in krx_partitions] if (
            network and settings.krx_open_api_key
            and any(product + ':D' not in plan.cache_keys for product in SERIES_CODES)) else []
        if network and plan.slots:
            # Credentials and authentication bodies stay outside the general HTTP capture.
            # The night collector retains quotes and emits a separate physical ledger.
            kis_client = await stack.enter_async_context(httpx.AsyncClient(
                timeout=READ_SECONDS, follow_redirects=False, transport=transport))

            async def send(request):
                if (seconds := remaining()) <= 0:
                    return None
                async with asyncio.timeout(min(READ_SECONDS, seconds)):
                    return await execute_kis_night_request(kis_client, request, clock)
        else:
            send = None
        observed = await collect_kis_night(plan, execute=send, cache_directory=cache, settings=settings,
            clock=clock, cutoff=cutoff if send else started, token_store=token_store,
            day_references=day_references)
        proof = {key: observed[key] for key in (
            'plan', 'admitted_at', 'attempts', 'coverage', 'physical_http', 'maximum_physical_http')}
        result['night_futures'] = proof
        proof['krx_conditional_slots'] = [day.isoformat() for day in krx_slots]
        proof['combined_maximum_physical_http'] = len(plan.slots) + len(krx_slots)
        if krx_partitions:
            proof['krx_reused_originals'] = [receipt for _, receipt in krx_partitions.values()]
        if observed['physical_http']:
            result['requests']['kis_night_rest'] = observed['physical_http']
        candidate_rows = {}
        if capture and (observed['originals'] or observed['admissions'] or observed['attempts']):
            try:
                proof['custody'] = dict(root='source/kis-night-rest',
                    **copy_kis_night_admissions(observed, cache, capture.directory / 'kis-night-rest'))
            except (OSError, ValueError):
                proof['custody'] = {'status': 'OPENING_COPY_UNAVAILABLE'}
                cover('night_futures', 'kis_night_rest', 'UNAVAILABLE', reason='OPENING_COPY_UNAVAILABLE')
        if not proof.get('custody', {}).get('status'):
            modes = {admission['slot']: admission['mode'] for admission in observed['admissions']}
            for product, item in observed['observations'].items():
                row = _collected_kis_market_row(item)
                if row:
                    origin = 'OPENING_HTTP' if modes.get(product + ':D') == 'NEW_ORIGINAL' else 'REUSED_ORIGINAL'
                    candidate_rows[row['series']] = dict(row, observation_origin=origin)

        saved_valid = {}
        mapping = map_latest_completed_krx_night_session(started)
        if mapping is not None:
            for rows_by_series in saved_rows:
                for series, saved in rows_by_series.items():
                    if series in KR_NIGHT_SERIES and _current_saved_night(saved, mapping, started):
                        saved_valid.setdefault(series, saved)
        krx_candidates = {series: row for series, row in saved_valid.items()
                          if row['provider'] == 'krx_night_futures'}
        raw_candidates = project_krx_fallback(krx_partitions, plan.session, started)
        missing = (set(KR_NIGHT_SERIES) - candidate_rows.keys() - saved_valid.keys()
                   - {SERIES_CODES[p] for p in raw_candidates})
        fallback_days = krx_slots if missing else []
        proof['krx_fallback_maximum_http'] = len(fallback_days)
        proof['krx_fallback_dates'] = [day.isoformat() for day in fallback_days]
        new_partitions = {}
        if fallback_days:
            new_partitions = await opening_krx_night(client, fallback_days)
            krx_partitions.update(new_partitions)
            raw_candidates = project_krx_fallback(krx_partitions, plan.session, cutoff)
            if raw_candidates and cache:
                proof['krx_cache_reuse'] = {}
                for day, (body, receipt) in new_partitions.items():
                    try:
                        retain_krx_night_partition(cache, day, body, receipt, session=plan.session, cutoff=cutoff)
                        saved = read_retained_krx_night_partition(cache, day, cutoff, plan.session)
                    except (OSError, ValueError):
                        outcome = 'ORIGINAL_PREVIEW_ONLY'
                    else:
                        outcome = 'REUSABLE_ORIGINAL' if saved == (body, receipt) else 'ORIGINAL_PREVIEW_ONLY'
                    proof['krx_cache_reuse'][day.isoformat()] = outcome
        if candidate_rows and krx_partitions:
            try:
                contracts = original_contracts_for_admission(observed, cache, session=plan.session,
                                                             cutoff=cutoff if send else started)
                proven_day = krx_same_contract_day_references(
                    krx_partitions, plan.session, contracts, evidence, cutoff if send else started)
                for product, reference in proven_day.items():
                    if (series := SERIES_CODES[product]) in candidate_rows:
                        fields = build_kis_observation(contracts[product], plan.session,
                            observed['observations'][product]['night_periods'], day_reference=reference)
                        if updated := _collected_kis_market_row(fields):
                            candidate_rows[series].update(updated)
            except (OSError, ValueError):
                cover('night_futures', 'krx_night_futures', 'PARTIAL', reason='DAY_CUSTODY_UNAVAILABLE')
        for item in raw_candidates.values():
            receipt = krx_partitions[plan.session.night_session_business_date][1]
            row = _collected_krx_market_row(dict(item, evidence_class=evidence,
                original_night_receipt=receipt['ref']))
            if row:
                if plan.session.night_session_business_date not in new_partitions:
                    row['observation_origin'] = 'REUSED_ORIGINAL'
                krx_candidates[row['series']] = row
                saved_valid.setdefault(row['series'], row)

        def comparable(group):
            return {p: dict(group[s], session_date=group[s]['night_end_date'],
                            night_source_payload_sha256=group[s].get('source_sha256'))
                    for p, s in SERIES_CODES.items() if s in group}

        _, conflicts = merge_night_observations(comparable(candidate_rows), comparable(krx_candidates))
        conflicted = {SERIES_CODES[record['product']] for record in conflicts}
        for record in conflicts:
            series = SERIES_CODES[record['product']]
            cover('night_futures', 'kis_night_rest', 'PARTIAL', reason='SAME_CONTRACT_SOURCE_CONFLICT',
                series=series, conflict=record, kis_source_ref=candidate_rows[series]['source_ref'],
                krx_source_ref=krx_candidates[series]['source_ref'])
        for series in (series for series in KR_NIGHT_SERIES if series not in conflicted):
            chosen = candidate_rows.get(series) or saved_valid.get(series)
            if chosen:
                result['market'].append(chosen)
                cover('night_futures', chosen['provider'], 'OBSERVED' if
                    chosen.get('observation_origin') == 'OPENING_HTTP' else 'SAVED', series=series)
            else:
                cover('night_futures', 'kis_night_rest', 'UNAVAILABLE',
                    reason='ELIGIBLE_COMPLETED_NIGHT_UNAVAILABLE', series=series)

    expected = preceding_exchange_session_date('XNYS', opening_session) if market == 'kr' else (
        opening_session if is_exchange_session_date('XKRX', opening_session) and today == opening_session else None
    )
    stored = _stored_market(run_roots, 'us' if market == 'kr' else 'kr', expected, started)
    kr_stored = {}
    if market == 'kr':
        kr_previous = preceding_exchange_session_date('XKRX', opening_session)
        kr_stored = _stored_market(run_roots, 'kr', kr_previous, started)
        if 'USDKRW' not in stored and 'USDKRW' in kr_stored:
            stored['USDKRW'] = kr_stored['USDKRW']
        for series in KR_RATES:
            if series in kr_stored:
                stored[series] = kr_stored[series]
    targets = {}
    for row in rows:
        metadata = row.get('preopen') or {}
        security = metadata.get('security')
        if isinstance(security, dict) and security.get('ticker') == row.get('ticker') and all(
            security.get(field) for field in ('canonical_company_id', 'canonical_security_id', 'company_name')
        ):
            try:
                targets[row['ticker']] = SecurityMaster.model_validate(security)
            except ValueError:
                pass
    async with AsyncExitStack() as stack:
        client = None
        if enable_network:
            try:
                client = await stack.enter_async_context(httpx.AsyncClient(
                    timeout=READ_SECONDS, follow_redirects=False, transport=transport, event_hooks=hooks))
            except (ImportError, OSError, ValueError):
                enable_network = False
                cover('market', 'preopen', 'UNAVAILABLE', reason='NETWORK_CLIENT_UNAVAILABLE')
        night_done = False
        if getattr(settings, 'kis_kr_night_rest_enabled', False):
            try:
                await opening_night(stack, client, (stored, kr_stored))
                night_done = True
            except (ImportError, OSError, ValueError):
                cover('night_futures', 'kis_night_rest', 'UNAVAILABLE', reason='NIGHT_SOURCE_OR_CUSTODY_UNAVAILABLE')
        series_set = (*US_ETFS, *US_MACRO, 'USDKRW', *KR_RATES) if market == 'kr' else (*KR_INDICES, *KR_RATES)
        for series in series_set:
            saved = stored.get(series)
            if series in KR_RATES and saved:
                result['market'].append(saved)
                cover('market', saved['provider'], 'SAVED', series=series)
                continue
            min_expected = kr_previous if series == 'USDKRW' else expected
            if saved and (_day(saved['observed_date']) == min_expected or
                          (not enable_network and series not in (*US_ETFS, *KR_INDICES))):
                result['market'].append(saved)
                cover('market', saved['provider'], 'SAVED', series=series)
                continue
            provider = ('ohlcv_analyst' if series in US_ETFS else
                        'fred' if series in US_MACRO else 'ecos' if series == 'USDKRW' else 'kr_close')
            collect = None
            if market == 'kr' and enable_network and expected:
                if provider == 'ohlcv_analyst' and settings.ohlcv_base_url:
                    collect = partial(_etf, client, series, expected, settings)
                elif provider == 'fred' and settings.fred_api_key:
                    adapter = FredProvider(transport=transport, series=(series,), clock=clock,
                                           settings=settings, event_hooks=hooks)
                    collect = partial(_macro, adapter, series, NEW_YORK, clock)
                elif provider == 'ecos' and settings.ecos_api_key:
                    adapter = EcosProvider(transport=transport, clock=clock, settings=settings, event_hooks=hooks)
                    collect = partial(_macro, adapter, series, SEOUL, clock)
            if collect:
                observed = await read(provider, 'market', collect, series=series)
                if observed:
                    value, checked, received, receipts = observed
                    result['market'].append(dict(value, recorded_at=received.isoformat(),
                        observation_origin='OPENING_HTTP'))
                    cover('market', provider, 'OBSERVED', series=series,
                          queried_at=checked.isoformat(), received_at=received.isoformat(), **receipts)
                    continue
            else:
                cover('market', provider, 'UNAVAILABLE' if enable_network else 'DISABLED', series=series,
                      reason='SAVED_ONLY' if market == 'us' else 'NO_CONFIGURED_READ')
            if saved and series not in (*US_ETFS, *KR_INDICES):
                result['market'].append(saved)

        pairs = (('filings', 'opendart'), ('news', 'naver_news')) if market == 'kr' else (
            ('filings', 'sec_edgar'), ('news', 'google_news_rss'))
        for topic, provider in pairs:
            document_submissions = []
            ordered = rows
            if topic == 'news' and enable_network:
                progress = _prior_news_progress(provider, targets, prior_news_coverage, at=started)
                ordered = _news_order(rows, provider, progress, result['events'], at=started)
            first_record = len(result['coverage'])
            for row in ordered:
                ticker = row['ticker']
                target = targets.get(ticker)
                if not enable_network or not target:
                    cover(topic, provider, 'DISABLED' if not enable_network else 'UNAVAILABLE',
                          ticker=ticker, reason='NETWORK_DISABLED' if not enable_network else 'IDENTITY_UNAVAILABLE')
                    continue
                identity = dict(ticker=ticker, security_id=target.canonical_security_id)
                supported = {
                    'naver_news': settings.naver_client_id and settings.naver_client_secret,
                    'google_news_rss': True,
                    'opendart': settings.opendart_api_key and re.fullmatch(r'[0-9]{8}', target.corp_code or ''),
                    'sec_edgar': settings.sec_user_agent and re.fullmatch(r'[0-9]{1,10}', target.cik or ''),
                }
                if not supported[provider]:
                    cover(topic, provider, 'UNAVAILABLE', reason='IDENTITY_OR_SETTINGS_UNAVAILABLE', **identity)
                    continue
                lower, first, clipped, previous = _window(row, provider, at=started, base_cutoff=base_cutoff, zone=zone)
                if topic == 'news':
                    collect = partial(_news, client, provider, target, targets.values(),
                                      first=first, today=today, settings=settings)
                else:
                    fetch_filing = _dart if market == 'kr' else _sec
                    collect = partial(fetch_filing, client, target, first=first, today=today, settings=settings)
                observed = await read(provider, topic, collect, **identity)
                if observed is None:
                    continue
                value, checked, received, receipts = observed
                gaps = []
                unsupported_forms = set()
                checked_through = min(received, cutoff)
                if topic == 'news':
                    candidates, publications, capped = value
                    times = [at for _, url, at in publications if at and url]
                    naver_covered = provider == 'naver_news' and lower and times and min(times) <= lower
                    if len(times) != len(publications):
                        gaps.append('NEWS_TIMESTAMP_OR_LINK_MISSING')
                    if capped and not naver_covered:
                        gaps.append('NEWS_RESULTS_CAPPED')
                else:
                    candidates, incomplete_page, *outside_scope = value
                    if incomplete_page:
                        gaps.append('FILING_PAGE_OR_METADATA_INCOMPLETE')
                    if outside_scope:
                        unsupported = _incremental(outside_scope[0], lower=lower, base_cutoff=base_cutoff,
                                                   previous=previous, checked=checked_through, zone=zone)
                        if not (lower or base_cutoff):
                            unsupported = [event for event in outside_scope[0]
                                           if (at := _instant(event['published_at'])) is None or at <= checked_through]
                        unsupported_forms = {event['title'] for event in unsupported}
                        if unsupported_forms:
                            gaps.append('FILING_FORM_OUTSIDE_SCOPE')
                if any((at := _instant(event['published_at'])) is not None and at > checked_through
                       for event in candidates):
                    gaps.append('EVENT_AFTER_QUERY_CUTOFF')
                events = _incremental(candidates, lower=lower, base_cutoff=base_cutoff,
                                      previous=previous, checked=checked_through, zone=zone)
                if events:
                    result['events'].setdefault(ticker, []).extend(events)
                if (provider == 'sec_edgar' and capture and base_cutoff is not None
                        and any(event.get('filing_form') == '8-K' and event['material'] for event in events)):
                    document_submissions.append((row, identity, receipts))
                material = any(confirmed_material_event(event, checked_through) for event in events)
                filing_review = any(event.get('evidence_scope') == 'FILING_METADATA' for event in events)
                if clipped:
                    gaps.append('LOOKBACK_CLIPPED')
                if lower is None:
                    gaps.append('PRIOR_WATERMARK_UNAVAILABLE')
                if any(event['incremental'] != 'CONFIRMED' for event in events):
                    gaps.append('EVENT_NEWNESS_UNCONFIRMED')
                status = ('PARTIAL' if gaps else 'CONFIRMED_CHANGE' if material
                          else 'FILING_REVIEW' if filing_review else 'HEADLINE_REVIEW' if events
                          else 'NO_SIGNIFICANT_CHANGE')
                prior = ((row.get('preopen') or {}).get('event_watermarks') or {}).get(provider, {}) if lower else {}
                cover(topic, provider, status, queried_at=checked.isoformat(),
                      received_at=received.isoformat(), prior_query_at=_iso(lower),
                      prior_source_query_cutoff=prior.get('source_query_cutoff'),
                      prior_receipt_sha256=prior.get('source_receipt_sha256'),
                      queried_from=first.isoformat(), event_count=len(events), material_change=material,
                      filing_metadata_review=filing_review, coverage_gaps=gaps, **identity, **receipts,
                      **({'unsupported_filing_forms': sorted(unsupported_forms)} if unsupported_forms else {}))
            if document_submissions:
                await attach_one_sec_primary(client, document_submissions)
            if topic == 'news' and enable_network:
                schedule_at = clock()
                for record in result['coverage'][first_record:]:
                    ticker = record['ticker']
                    if ticker not in progress:
                        continue
                    skipped, checked, attempted = _news_progress(record, progress[ticker], at=schedule_at)
                    record['news_schedule'] = dict(deferred_openings=skipped,
                        last_checked_at=_iso(checked) if checked != _NO_NEWS_HISTORY else None,
                        last_attempted_at=_iso(attempted) if attempted != _NO_NEWS_HISTORY else None)
    cover('quotes', 'premarket', 'UNAVAILABLE', reason='ELIGIBLE_SOURCE_UNVERIFIED')
    mapping = map_latest_completed_krx_night_session(started)
    for series in () if night_done else KR_NIGHT_SERIES:
        saved = stored.get(series) or {}
        if mapping and _current_saved_night(saved, mapping, started):
            result['market'].append(saved)
            cover('market', saved['provider'], 'SAVED', series=series)
    cover('market', 'futures', 'UNAVAILABLE', reason='ELIGIBLE_LIVE_SOURCE_UNVERIFIED')
    return result
