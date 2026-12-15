"""Prepare one unregistered or registered subject from existing research sources."""

from datetime import datetime
from pathlib import Path
import re

from app.schemas.thesis import MonitoringItemCreate
from app.services import canonical_research_publication as canonical
from app.services.dated_research_model import (
    CompanySubjectNotInArchive, bound_reference_catalog, build_prompt, digest, encoded, load_bound_view,
    render_no_send, stock_chart_reference,
)
from app.services.market_session import KR_EXCHANGES, US_EXCHANGES
from app.services.monitoring_registration_preview import detached_registration_preview, preview_registration
from app.services.stock_chart_handoff import load_handoff_receipt
from app.services.stock_chart_saved_research import load_saved_research, lookup_research, read_pinned, saved_ticker_research
from app.services.vnext_execution_profile import SOL_HIGH_V1
from app.utils.tickers import normalize_ticker


_VENUES = {'kr': KR_EXCHANGES, 'us': US_EXCHANGES}
_SYMBOL = {'kr': r'[0-9]{6}', 'us': r'[A-Z][A-Z0-9.-]{0,11}'}
_VENUE_ALIASES = {
    'NYSEARCA': 'NYSE ARCA', 'ARCA': 'NYSE ARCA',
    'ND': 'NASDAQ', 'NY': 'NYSE', 'NA': 'AMEX',
}
_TECHNICAL_USE = dict(stock_scores_added=0, independent_overlapping_stock_flow_added=0,
                      stock_bands_as_thesis_sr=False)


def _cutoff(value):
    date = datetime.fromisoformat(value)
    if date.utcoffset() is None:
        raise ValueError('research_cutoff_requires_timezone')
    return date


def _venue(value):
    cleaned = ' '.join((value or '').upper().replace('_', ' ').split())
    return _VENUE_ALIASES.get(cleaned, cleaned)


def _check_identity(view, identity, ticker, market, exchange, security_id, issuer_id, cutoff):
    if view and (view['ticker'], view['market']) != (ticker, market):
        raise ValueError('research_subject_mismatch')
    identifiers = list(view.get('issuer_ids', ())) if view else []
    official_issuer = identity.get('corp_code') or identity.get('cik')
    if official_issuer and identifiers and official_issuer not in identifiers:
        raise ValueError('research_issuer_mismatch')
    if identity and (identity.get('ticker') != ticker or identity.get('country') != market.upper()):
        raise ValueError('research_security_identity_mismatch')
    # A pinned OpenDART company profile records the listing class for the exact stock code.
    # An issuer or canonical security identifier alone has no listing authority.
    official_exchange = _venue(identity.get('exchange'))
    venue_verified = bool(
        market == 'kr' and official_exchange in {'KOSPI', 'KOSDAQ'}
        and re.fullmatch(r'[0-9]{8}', identity.get('corp_code') or '')
        and identity.get('canonical_security_id') == f'{official_exchange}:{ticker}'
        and re.fullmatch(r'[a-f0-9]{64}', identity.get('dart_profile_raw_sha256') or '')
        and identity.get('dart_captured_at') and _cutoff(identity['dart_captured_at']) <= cutoff
    )
    if venue_verified and official_exchange != exchange:
        raise ValueError('research_security_identity_mismatch')
    prefix = 'DART:' if market == 'kr' else 'CIK:'
    marker = r'[0-9]{8}' if market == 'kr' else r'[0-9]{10}'
    bound_issuers = {value.removeprefix(prefix) for value in identifiers
                     if re.fullmatch(marker, value.removeprefix(prefix))}
    security_ids = {
        row['original_fields']['canonical_security_id']
        for row in (view or {}).get('financial_observations', ())
        if row['role'] != 'EXCLUDED' and row['original_fields'].get('canonical_security_id')
    }
    if identity.get('canonical_security_id'):
        security_ids.add(identity['canonical_security_id'])
    if (security_id and security_ids and security_id not in security_ids
            or issuer_id and (identifiers or official_issuer) and issuer_id not in [*identifiers, official_issuer]):
        raise ValueError('research_security_or_issuer_mismatch')
    state = 'AVAILABLE' if venue_verified else 'IDENTITY_PENDING'
    return dict(status=state, issuer_ids=identifiers, canonical_security_ids=sorted(security_ids),
                issuer_status='BOUND_TO_DATED_EVIDENCE' if len(bound_issuers) == 1 or venue_verified else 'IDENTITY_PENDING',
                venue_verified=venue_verified, venue_basis='DATED_OPENDART_LISTING_CLASS' if venue_verified else None,
                exchange=exchange)


def _observed_sources(view, chart, record, freshness):
    financials = view['financial_observations'] if view else []
    ref_rows = [row for row in financials if row['role'] != 'EXCLUDED']
    business = view['business_mechanism']['source_context'] if view else []
    valuation = view['valuation'] if view else []
    technical = view['technical'] if view else {}
    structure = view['dated_price_structure'] if view else None
    return {
        'financials': {'status': freshness if ref_rows else 'MISSING_SOURCE', 'observations': ref_rows},
        'business': {'status': freshness if business else 'MISSING_SOURCE', 'context': business},
        'valuation': {'status': freshness if valuation else 'MISSING_SOURCE', 'observations': valuation,
                      'qualitative_policy': view.get('research_valuation_v2') if view else None},
        'ohlcv': {'status': freshness if technical.get('technical_context_quality', {}).get('provider_native') or structure
                  else 'MISSING_SOURCE', 'completed_bar_context': technical},
        'thesis_sr': {'status': freshness if structure else 'MISSING_SOURCE', 'structure': structure},
        'stock': {'status': 'AVAILABLE' if chart else 'MISSING_SOURCE', 'optional': True,
                  'reference': chart, 'original_receipt': record},
    }


def _execution_plan(market, sources, identity, accepted, prepared, mode):
    if market == 'kr':
        owners = {
            'business': [('OpenDART', 'company.json and material filing sections')],
            'financials': [('OpenDART', 'original reported periods through the existing statement owner')],
            'valuation': [('Kiwoom', 'ka10099 and ka10001 provider ratios'),
                          ('KIS', 'qualified FY1 when available')],
        }
    else:
        owners = {
            'business': [('SEC', 'submissions and material filing sections')],
            'financials': [('SEC', 'companyfacts and existing primary filing reconciliation')],
            'valuation': [('Finnhub', 'qualified provider ratios or forecasts')],
        }
    owners['ohlcv'] = [('ohlcv-analyst', 'completed D/W/M through the existing close owner')]
    requests = [
        dict(axis=axis, provider=provider, source_role=role, maximum_physical_http=None)
        for axis, routes in owners.items() if sources[axis]['status'] != 'AVAILABLE'
        for provider, role in routes
    ]
    if identity['status'] == 'IDENTITY_PENDING':
        requests.insert(0, dict(axis='identity', provider='OpenDART' if market == 'kr' else 'SEC',
                                source_role='OFFICIAL_LISTING_AND_ISSUER', maximum_physical_http=None))
    if accepted:
        first = ('REUSE_SEALED_RESULT' if mode == 'PREVIEW_ONLY'
                 else 'SEALED_RESULT_AVAILABLE_LIVE_EXECUTION_REQUIRES_APPROVAL')
    elif requests:
        first = 'EXACT_SINGLE_SUBJECT_PROVIDER_BUDGET_REQUIRED'
    else:
        first = 'EXPLICIT_EXISTING_MODEL_RUNNER_APPROVAL_REQUIRED'
    return dict(status='AVAILABLE' if accepted and mode == 'PREVIEW_ONLY' else 'APPROVAL_REQUIRED', first_gate=first,
                source_requests=[] if accepted else requests, actual_financial_http=0,
                stock_collection_required=False, thesis_sr_uses_completed_bars=True,
                thesis_sr_status=sources['thesis_sr']['status'],
                model_stages=[] if accepted else ['BLIND','ADJUDICATION'],
                model_profile=None if accepted else SOL_HIGH_V1.model_request(),
                model_input_ready=prepared, provider_budget_proven=False, actual_model_invocations=0)


def _prepare_saved_canonical(*, entry, source, ticker, market, exchange, cutoff, purpose, mode,
                             security_id, issuer_id, reference, stock):
    scope = source["request_scope"]
    if (scope["ticker"], scope["market"], scope["exchange"], scope["run_id"]) != (ticker, market, exchange, reference):
        raise ValueError("research_subject_mismatch")
    published_at = _cutoff(scope["analysis_as_of"])
    if published_at > cutoff:
        raise ValueError("saved_generation_after_requested_cutoff")
    _, result, saved_stock = load_saved_research(entry, ticker)
    if stock is not None and saved_stock != stock:
        raise ValueError("stock_receipt_does_not_bind_to_saved_generation")
    identity = canonical.registration_identity(source, result)
    issuer = identity.get("corp_code") or identity.get("cik")
    canonical_issuer = ("DART:" if market == "kr" else "CIK:") + issuer
    if ((security_id and security_id != identity["canonical_security_id"])
            or (issuer_id and issuer_id not in {issuer, canonical_issuer})):
        raise ValueError("research_security_or_issuer_mismatch")
    saved = canonical.public_readback(entry, source, result, saved_stock)
    preview = mode == 'PREVIEW_ONLY'
    freshness = 'AVAILABLE' if published_at == cutoff else 'SOURCE_STALE'
    identity_state = dict(status='AVAILABLE', issuer_ids=[issuer], canonical_security_ids=[identity['canonical_security_id']],
                          issuer_status='BOUND_TO_DATED_EVIDENCE', venue_verified=True,
                          venue_basis='CANONICAL_EXACT_RESEARCH_ADMISSION', exchange=exchange)
    sources = _observed_sources(None, saved['stock'], saved_stock, freshness)
    for axis in ('financials', 'business', 'valuation', 'ohlcv', 'thesis_sr'):
        sources[axis]['status'] = 'SEE_SEALED_CANONICAL_RESULT'
    plan = _execution_plan(market, sources, identity_state, True, False, mode)
    return dict(status='RESEARCH_RESULT_READY' if preview else 'APPROVAL_REQUIRED', ticker=ticker,
                market=market, exchange=exchange, analysis_as_of=cutoff.isoformat(),
                company_evidence_as_of=saved['captured_through'], purpose=purpose, mode=mode,
                source_status=freshness, source_blocker=None, identity=identity_state, sources=sources,
                model_input=None, saved_research=saved, no_send_message=None, execution_plan=plan,
                technical_use=dict(_TECHNICAL_USE), current_price_qualified=False, official_completed_close=None,
                target_price=None, monitoring_registration='NOT_EXECUTED', NO_SEND=True)


def prepare_research_request(*, ticker, market, exchange, analysis_as_of, purpose='ON_DEMAND_RESEARCH',
                             mode='PREVIEW_ONLY', issuer_id=None, security_id=None, catalog=None,
                             research_reference=None, company_archive=None, stock_receipt=None,
                             stock_receipt_dir=None, stock_reference_only=False):
    """Prepare the existing BLIND inputs or read the exact saved generation, without I/O to providers."""
    market, exchange = market.lower(), _venue(exchange)
    # Ticker aliases are scoped to their market. A US symbol must not resolve into a KR alias.
    ticker = normalize_ticker(ticker) if market == 'kr' else ticker.strip().upper()
    if (purpose != 'ON_DEMAND_RESEARCH' or mode not in ('PREVIEW_ONLY','EXECUTE_RESEARCH')
            or market not in _VENUES or exchange not in {_venue(v) for v in _VENUES[market]}
            or not re.fullmatch(_SYMBOL[market],ticker)):
        raise ValueError('invalid_research_request')
    cutoff = _cutoff(analysis_as_of)
    if (stock_receipt is None) != (stock_receipt_dir is None):
        raise ValueError('stock_receipt_and_directory_required_together')
    record = load_handoff_receipt(stock_receipt, artifact_dir=stock_receipt_dir) if stock_receipt else None
    chart = stock_chart_reference(record,ticker=ticker,market=market,analysis_as_of=analysis_as_of) if record else None
    stock_venues = {'', exchange, 'KRX'} if market == 'kr' else {'', exchange}
    if chart and _venue(chart['instrument'].get('exchange')) not in stock_venues:
        raise ValueError('stock_exchange_mismatch')
    catalog = catalog or {}
    entry = lookup_research(catalog,ticker,research_reference) if research_reference is not None else None
    identity_pin = catalog.get('registration_preview',{}).get(ticker)
    identity = {}
    if identity_pin:
        snapshot = read_pinned(identity_pin)
        if (snapshot['ticker'] != ticker or snapshot['scope'] != 'ISOLATED_REGISTRATION_SNAPSHOT'):
            raise ValueError('research_identity_snapshot_scope_mismatch')
        if _cutoff(snapshot['as_of']) <= cutoff:
            identity = snapshot.get('official_research_identity') or {}

    view = binding = saved = model_input = None
    blocked = None
    if entry:
        sealed = read_pinned(entry['input'])
        if sealed.get('contract') == canonical.CONTRACT:
            return _prepare_saved_canonical(entry=entry, source=sealed, ticker=ticker, market=market,
                                            exchange=exchange, cutoff=cutoff, purpose=purpose, mode=mode,
                                            security_id=security_id, issuer_id=issuer_id,
                                            reference=research_reference, stock=record)
        view = sealed['research_view']
        if _cutoff(sealed['output_schema']['properties']['as_of']['const']) > cutoff:
            raise ValueError('saved_generation_after_requested_cutoff')
        saved = saved_ticker_research(catalog,ticker=ticker,research_reference=research_reference)
        if saved['status'] != 'RESEARCH_RESULT_READY':
            blocked, saved = saved['missing'][0], None
        else:
            pinned_stock = read_pinned(entry['stock']) if entry['stock'] is not None else None
            if record is not None and record != pinned_stock:
                raise ValueError('stock_receipt_does_not_bind_to_saved_generation')
            record = pinned_stock
            chart = saved['stock']
    elif research_reference is not None:
        blocked = 'SAVED_RESEARCH_REFERENCE_NOT_FOUND'
    elif company_archive:
        try:
            view,binding = load_bound_view(Path(company_archive['path']),expected_zip_sha256=company_archive['sha256'],ticker=ticker)
        except CompanySubjectNotInArchive:
            blocked = 'COMPANY_SUBJECT_NOT_IN_ARCHIVE'
    identity_state = _check_identity(view, identity, ticker, market, exchange, security_id, issuer_id, cutoff)
    stock_security_id = chart['identity']['thesis_security_id'] if chart else None
    if (stock_security_id and identity_state['canonical_security_ids']
            and stock_security_id not in identity_state['canonical_security_ids']):
        raise ValueError('stock_security_identity_mismatch')
    source_cutoff = _cutoff(view['as_of']) if view else None
    if source_cutoff is not None and source_cutoff > cutoff:
        raise ValueError('company_evidence_after_research_cutoff')
    # Source freshness reflects the declared research cutoff, including the bound generation cutoff for saved results.
    generation_cutoff = _cutoff(saved['analysis_as_of']) if saved else source_cutoff
    freshness = 'MISSING_SOURCE' if generation_cutoff is None else 'AVAILABLE' if generation_cutoff == cutoff else 'SOURCE_STALE'
    dated_ready = bool(binding and view['ECONOMIC_REASONING_INPUT_READY'])
    if dated_ready:
        args = dict(stock_chart_receipt=record, analysis_as_of=analysis_as_of) if record else {}
        # The MCP preparation tool only reports the approval gate, even in EXECUTE_RESEARCH mode.
        if record and stock_reference_only:
            bound_reference_catalog(view, binding, **args)
        else:
            prompt, schema, _ = build_prompt(view, binding, stage='BLIND', **args)
            model_input = dict(prompt=prompt.decode(),prompt_sha256=digest(prompt),output_schema=schema)
    sources = _observed_sources(view,chart,record,freshness)
    plan = _execution_plan(market, sources, identity_state, saved is not None, model_input is not None, mode)
    if mode == 'EXECUTE_RESEARCH':
        status = 'APPROVAL_REQUIRED'
    elif saved:
        status = 'RESEARCH_RESULT_READY'
    elif view and freshness == 'SOURCE_STALE':
        status = 'SOURCE_STALE'
    elif dated_ready:
        status = 'MODEL_NOT_RUN'
    elif view:
        status = 'MISSING_SOURCE'
    else:
        status = 'IDENTITY_PENDING' if identity_state['status']=='IDENTITY_PENDING' and not blocked else 'MISSING_SOURCE'
    message = None
    if saved:
        holder = saved.get('holder_research')
        message = render_no_send(saved['original_model'], personal_context=holder) if holder else render_no_send(saved['original_model'])
    return dict(status=status, ticker=ticker, market=market, exchange=exchange, analysis_as_of=cutoff.isoformat(),
                company_evidence_as_of=(view.get('company_evidence_as_of') or view['as_of']) if view else None,
                purpose=purpose, mode=mode, source_status=freshness, source_blocker=blocked,
                identity=identity_state, sources=sources, model_input=model_input,
                saved_research=saved, no_send_message=message,
                execution_plan=plan, technical_use=dict(_TECHNICAL_USE), current_price_qualified=False,
                official_completed_close=None, target_price=None, monitoring_registration='NOT_EXECUTED', NO_SEND=True)


def prepare_monitoring_application(payload: MonitoringItemCreate, *, registration_requested=False,
                                   catalog=None, records=None, cutoff=None):
    """Use existing preview gates before the official Writer can be requested separately."""
    triggers = [*payload.strengthen_signals,*payload.weaken_signals,*payload.invalidation_signals]
    price_triggers = {'confirmation_price', 'support_zone_low', 'warning_price', 'invalidation_price'}
    if payload.price_rules and price_triggers & payload.price_rules.model_dump(exclude_none=True).keys():
        triggers.append('STRUCTURED_PRICE_RULES')
    args = dict(ticker=payload.ticker,exchange=payload.exchange,registration_requested=registration_requested,
                monitoring_thesis=payload.core_thesis,triggers=triggers)
    if records is None:
        preview = preview_registration(catalog,args)
    else:
        preview = detached_registration_preview(args,records=records,cutoff=cutoff)
    eligible = preview['status'] == 'ELIGIBLE_FOR_REQUEST'
    writer_payload = payload.model_dump(mode='json') if eligible else None
    if writer_payload is not None:
        ticker = preview['ticker']
        if records is not None:
            company = records['company'].model_dump()
            identity = records['security'].model_dump()
        else:
            snapshot = read_pinned(catalog['registration_preview'][ticker])
            identity = snapshot.get('security') or snapshot['official_research_identity']
            company = snapshot.get('company') or identity
        writer_payload.update(ticker=ticker, company_name=company['company_name'], exchange=identity['exchange'])
    return dict(preview=preview, writer_status='APPROVAL_REQUIRED' if eligible else 'NOT_ADMITTED',
                writer_payload=writer_payload, monitoring_registration='NOT_EXECUTED', NO_SEND=True)
