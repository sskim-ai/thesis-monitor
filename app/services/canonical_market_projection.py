"""Pure sealed-source projection into the existing Market consumer contract.

This kernel neither acquires sources nor authorizes dispatch. Historical proof
and current production callers bind different versioned envelopes.
"""
from copy import deepcopy
from datetime import date, datetime, time
from math import isclose, isfinite
import json
from zoneinfo import ZoneInfo

from app.jobs.probe_krx_night_futures import KRX_FUTURES_DAILY_URL
from app.services.ai_review_service import _market_packet_session, validate_market_packet_session_parity
from app.services.fact_consumer_scope_service import (
    MARKET_CONTEXT_CONSUMER_SCOPES, NIGHT_FUTURES_CONSUMER_SCOPES, with_fact_consumer_scopes,
)
from app.services.market_context_adapter_service import market_context_adapter, NormalizedMarketContext
from app.services.market_cross_section_service import MarketCrossSection
from app.services.market_intelligence_service import _SERIES, _observation_fact, _coverage, build_market_intelligence
from app.services.kis_night_rest import KIS_NIGHT_POLICY, KIS_NIGHT_SOURCE_URL, verified_kis_period_only
from app.services.market_numeric_claim_service import COMPLETED_NIGHT_MARKET_CONTRACT
from app.services.night_futures import (
    kis_timeframe_fact, night_futures_context_row, night_futures_timeframe_facts, summarize_night_futures,
)
from app.services.night_futures_product_scope import PRODUCT_METADATA, SERIES as NIGHT_SERIES, SERIES_CODES
from app.services.night_futures_session_mapping_service import (
    KST, map_latest_completed_krx_night_session, resolve_us_morning_night_reference_date,
)
from app.services.numeric_semantic_registry import build_numeric_registry
from app.services.unified_snapshot_contract import digest
from app.services.market_display_view import display_origin, build_display_view, publication_analysis_context, market_views
from scripts import m12ds_r4_r4_market as consumer

CONTRACT = 'sealed-market-consumer-projection-v1'
PUBLICATIONS = ('energy', 'korea_macro', 'kr_overnight_cross_assets', 'rates_credit_liquidity_risk',
                'central_bank_published_events')
ROLE = {'us': 'us_market_prices', 'kr': 'kr_local_indices_sectors_breadth'}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _night_availability_dates(telemetry, observations, *, expected, queried_dates):
    """Describe returned dates without admitting their prices or assuming UI dates."""
    def known_dates(values):
        result = []
        for value in values:
            if not isinstance(value, str):
                continue
            try:
                parsed = date.fromisoformat(value)
            except ValueError:
                continue
            if parsed.isoformat() == value and value in queried_dates and value <= expected:
                result.append(value)
        return result

    # This list includes parsed NIGHT rows even when no same-contract DAY pair
    # could be selected. Older receipts may only retain paired observations.
    returned = known_dates(telemetry.get('returned_night_session_dates') or [])
    source = 'parsed_night_rows'
    if not returned:
        returned = known_dates([
            (row.get('raw_payload') or {}).get('session_date', row.get('session_date'))
            for row in observations
        ])
        source = 'paired_night_observations'
    return dict(required_krx_reference_date=expected,
        latest_returned_krx_reference_date=max(returned, default=None),
        latest_date_source=source if returned else None,
        date_basis='KRX_API_REFERENCE_DATE')


def project_optional_night(night, *, seed, cutoff):
    """Bind optional availability to sealed provenance and native eligibility."""
    value = night['value']
    require(digest(value) == night['value_sha256'] == seed['run_acquisitions']['night'],
        'night_authority_mismatch')
    if value.get('optional_night_failure'):
        from app.services.optional_night_source import validate_failure
        from app.services.selected_source_plan import US_NIGHT_OPTIONAL
        require(seed.get('us_night_policy') == US_NIGHT_OPTIONAL
            and seed.get('contract') == 'selected-original-source-run-binding-v1'
            and seed.get('market') == 'us', 'optional_night_explicit_policy_required')
        receipt = validate_failure(value, night['original_receipts'], night['source_hashes'],
            run_id=seed['parent_run_id'], acquisition_id=night['original_acquisition_id'],
            observed_at=datetime.fromisoformat(night['observed_at']),
            start=datetime.fromisoformat(seed['started_at']), cutoff=cutoff)
        return [], receipt
    require(night.get('observed_at') and night.get('original_receipts'), 'PLAN_GAP:night_request_provenance')
    observed = datetime.fromisoformat(night['observed_at'])
    start = datetime.fromisoformat(seed['started_at'])
    require(observed.utcoffset() is not None and start <= observed <= cutoff,
        'night_sealed_observation_clock_mismatch')
    clock = resolve_us_morning_night_reference_date(observed)
    require(clock is not None, 'night_calendar_owner_unresolved')
    expected = clock.expected_reference_date.isoformat()
    final = clock.session_clock_finality == 'FINAL_BY_06_00_KST'
    telemetry = value['telemetry']
    require(telemetry.get('reference_date_contract') == clock.contract
        and telemetry.get('expected_reference_date') == expected
        and telemetry.get('expected_latest_session_date') == expected
        and telemetry.get('finality_valid') is final, 'night_temporal_finality_provenance_mismatch')
    dates, statuses = telemetry.get('queried_dates', []), telemetry.get('date_statuses', [])
    receipts = night['original_receipts']
    require(dates and expected in dates and len(set(dates)) == len(dates)
        and len(dates) == len(statuses) == len(receipts), 'PLAN_GAP:night_current_request_coverage')
    require(night.get('original_run_id') == seed['parent_run_id']
        and night.get('original_acquisition_id'), 'night_acquisition_identity_mismatch')
    for day, status, receipt in zip(dates, statuses, receipts, strict=True):
        request = receipt['request']
        require(request == dict(method='GET', route=KRX_FUTURES_DAILY_URL,
            params={'basDd': day.replace('-', '')}) and status['query_date'] == day,
            'night_request_date_identity_mismatch')
        require(receipt['run_id'] == night['original_run_id']
            and receipt['acquisition_id'] == night['original_acquisition_id']
            and receipt['provider'] == value['provider'] == 'krx_night_futures'
            and receipt['outcome'] == 'HTTP_RESPONSE'
            and receipt['http_status'] == status['http_status'] == 200
            and receipt['artifact_sha256'] == status['raw_payload_sha256']
                == night['source_hashes'].get(receipt['artifact']), 'night_request_receipt_mismatch')
        requested, received = (datetime.fromisoformat(receipt[k]) for k in ('requested_at', 'received_at'))
        require(all(t.utcoffset() is not None for t in (requested, received))
            and start <= requested <= received <= cutoff, 'night_request_time_mismatch')
    observations = value['observations']
    eligible, row_audit = [], []
    for index, row in enumerate(observations):
        normalized = {**row, **row['raw_payload']}
        require(normalized.get('series_code') in NIGHT_SERIES, 'night_unowned_product')
        # Evaluate separately so the native summary cannot collapse conflicting owners.
        summary = summarize_night_futures({'observations': [normalized]})
        current = (final and normalized.get('expected_reference_date') == expected
            and normalized.get('session_date') == expected and normalized.get('finality_valid') is True)
        if current:
            eligible.extend((index, item) for item in summary.items)
        row_audit.append(dict(index=index, source_sha256=digest(row),
            current_consumer_eligible=bool(current and summary.items)))
    require(len({item.series_code for _, item in eligible}) == len(eligible),
        'INVALID_CONTRADICTORY_OWNERSHIP:night_current_owners')
    state = ('AVAILABLE_FINAL' if eligible else 'UNAVAILABLE_NO_CURRENT_FINAL_ROW' if final
             else 'UNAVAILABLE_BEFORE_FINALITY')
    receipt = dict(state=state, optional=True, coverage_resolved=True,
        producer_observation_count=len(observations), current_consumer_eligible_count=len(eligible),
        observation_clock=json.loads(json.dumps(clock.to_dict(), default=str)),
        source_value_sha256=digest(value), request_provenance_sha256=digest(receipts),
        producer_rows=row_audit, value=None if not eligible else 'NATIVE_CONSUMER_OWNED',
        stale_promoted=False, provider_outage_inferred=False)
    if state == 'UNAVAILABLE_NO_CURRENT_FINAL_ROW':
        receipt['date_only_detail'] = _night_availability_dates(
            telemetry, observations, expected=expected, queried_dates=dates)
    return eligible, receipt


def project_completed_kr_night(night, *, seed, cutoff):
    """Consume the regular collector's receipt-bound native observations."""
    value = night['value']
    require(night.get('original_run_id') == seed['parent_run_id']
        and night.get('original_acquisition_id')
        and digest(value) == night['value_sha256'] == seed['run_acquisitions']['night'],
        'completed_night_authority_mismatch')
    observed = datetime.fromisoformat(night['observed_at'])
    started = datetime.fromisoformat(seed['started_at'])
    require(observed.utcoffset() is not None and started <= observed <= cutoff,
        'completed_night_source_clock_mismatch')
    require(value.get('kis_night_policy') in {None, KIS_NIGHT_POLICY}, 'completed_night_provider_policy_mismatch')
    session = map_latest_completed_krx_night_session(observed)
    start = datetime.combine(session.krx_regular_business_date, time(18), KST) if session else None
    end = datetime.combine(session.provider_night_bas_dd, time(6), KST) if session else None
    candidates = {}
    for index, source in enumerate(value['observations']):
        if source.get('series_code') in NIGHT_SERIES:
            candidates.setdefault(source['series_code'], []).append((index, source))

    rows, ownership = [], dict(contract=COMPLETED_NIGHT_MARKET_CONTRACT, optional=True,
        coverage_resolved=True, producer_observation_count=len(value['observations']),
        product_coverage=deepcopy(value.get('coverage') or {}),
        source_value_sha256=night['value_sha256'], projected_row_hashes={}, timeframe_refs={})
    kis_only = value.get('kis_night_policy') == KIS_NIGHT_POLICY
    if kis_only:
        ownership.update(kis_night_policy=KIS_NIGHT_POLICY, period_only_hashes={})
    for series in NIGHT_SERIES:
        if len(candidates.get(series, [])) != 1 or end is None:
            continue
        index, source = candidates[series][0]
        source = _bound_completed_night_row(source, value, night['source_hashes'], cutoff=cutoff)
        if source is None:
            continue
        items = summarize_night_futures({'observations': [source]}, enforce_gate=False).items
        if len(items) != 1:
            continue
        item = items[0]
        try:
            received = datetime.fromisoformat(item.as_of or item.observation_time_kst)
        except (TypeError, ValueError):
            continue
        if (received.utcoffset() is None or not end <= received <= cutoff
                or item.session_date != end.date()
                or item.regular_reference_date != start.date()):
            continue
        row = json.loads(json.dumps(night_futures_context_row(item), default=str))
        if row.get('provider') != 'kis':
            row.update(provider='krx_night_futures', source_label='KRX')
        if kis_only:
            row['kis_night_policy'] = KIS_NIGHT_POLICY
        row.update(observation_contract=COMPLETED_NIGHT_MARKET_CONTRACT,
            received_at=received.isoformat(),
            session_start_at=start.isoformat(), session_end_at=end.isoformat())
        frames = night_futures_timeframe_facts(item)
        rows.append((index, row, frames))
        ownership['projected_row_hashes'][row['fact_id']] = digest(row)
        ownership['timeframe_refs'][row['fact_id']] = [frame['fact_id'] for frame in frames]
    period_only = []
    if kis_only and end is not None:
        period_only = _project_kis_period_only(value, night['source_hashes'], cutoff=cutoff,
            start=start, end=end, daily_series={row['series_code'] for _, row, _ in rows})
        ownership['period_only_hashes'] = {fact['fact_id']: digest(fact['fields']) for _, _, fact in period_only}
    ownership['state'] = ('AVAILABLE_FINAL' if len(rows) == len(NIGHT_SERIES)
        else 'PARTIAL_FINAL' if rows else 'PERIOD_REFERENCE_ONLY' if period_only else 'UNAVAILABLE_NO_CURRENT_FINAL_ROW')
    ownership['current_consumer_eligible_count'] = len(rows)
    return rows, period_only, ownership


def _bound_completed_night_row(source, value, hashes, *, cutoff):
    def krx_receipt(ref, sha):
        return bool(ref and sha and hashes.get(ref) == sha and any(
            receipt.get('ref') == ref and receipt.get('artifact_sha256') == sha
            for receipt in value.get('original_krx_receipts', ())))

    kis_only = value.get('kis_night_policy') == KIS_NIGHT_POLICY
    if source.get('provider') != 'kis':
        if kis_only:
            return None
        expected = (source.get('original_night_receipt'), source.get('night_source_payload_sha256'))
        day = (source.get('original_day_receipt'), source.get('reference_source_payload_sha256'))
        return source if krx_receipt(*expected) and krx_receipt(*day) else None
    if source.get('evidence_class') not in {'PROVIDER_RETAINED', 'SYNTHETIC'}:
        return None
    known = {item['receipt_path']: item for item in value.get('admissions', ())}
    periods = {key: period for key, period in (source.get('night_periods') or {}).items()
        if _kis_frame_admitted(period, known, hashes, slot=f"{source['product']}:{key}", cutoff=cutoff)}
    if 'D' not in periods:
        return None
    result = dict(source, night_periods=periods)
    if kis_only:
        result['reference_day_proof'] = None  # A CM chart has no qualified DAY close.
        if not _same_kis_comparison_artifact(source, periods['D']):
            result['reference_night_proof'] = None
    elif not krx_receipt(source.get('reference_source_record_id'), source.get('reference_source_payload_sha256')):
        result['reference_day_proof'] = None
    return result


def _same_kis_comparison_artifact(source, daily):
    proof = source.get('reference_night_proof') or {}
    return (source.get('reference_source_record_id') == daily['source_ref']
        and source.get('reference_source_payload_sha256') == daily['raw_payload_sha256']
        and proof.get('source_ref') == daily['source_ref']
        and proof.get('source_sha256') == daily['source_sha256'])


def _kis_frame_admitted(frame, admissions, hashes, *, slot, cutoff):
    receipt = admissions.get(frame.get('source_ref'), {})
    try:
        received = datetime.fromisoformat(receipt['received_at'])
        frame_received = datetime.fromisoformat(frame['received_at'])
        payload_hash = receipt['raw_sha256']
    except (KeyError, TypeError, ValueError):
        return False
    return (received.utcoffset() is not None and received <= cutoff
        and received == frame_received and bool(payload_hash)
        and payload_hash == frame.get('source_sha256') == hashes.get(receipt.get('body_path'))
        and receipt.get('slot') == slot)


def _project_kis_period_only(value, hashes, *, cutoff, start, end, daily_series):
    admissions = {item['receipt_path']: item for item in value.get('admissions', ())}
    frames = value.get('period_only') or {}
    result = []
    for product, series in SERIES_CODES.items():
        if series in daily_series:
            continue
        for key in ('W', 'M'):
            frame = frames.get(product, {}).get(key)
            if (not frame or frame.get('product') != product or frame.get('period') != key
                    or frame.get('session_start_at') != start.isoformat()
                    or frame.get('session_end_at') != end.isoformat()
                    or frame.get('evidence_class') not in {'PROVIDER_RETAINED', 'SYNTHETIC'}
                    or not _kis_frame_admitted(frame, admissions, hashes, slot=f'{product}:{key}', cutoff=cutoff)
                    or not verified_kis_period_only(frame)):
                continue
            fact = kis_timeframe_fact(frame, series_code=series, session_date=end.date().isoformat(),
                maturity=frame['contract_pin']['maturity'], source=KIS_NIGHT_SOURCE_URL)
            result.append((product, key, fact))
    return result


def contract_inventory():
    """Recovered from R4/R3/R2 consumers, native adapter, registry and renderer."""
    specs = [
        ('market', 'string', True, 'sealed packet', 'US/KR identity', 'all'),
        ('assessment_date', 'ISO_DATE', True, '_market_packet_session', 'proof date, not source date', 'all'),
        ('generated_at', 'aware datetime', True, 'market acquisition cutoff', 'sealed proof time, not wall clock', 'session parity'),
        ('market_context.session', 'object', True, '_market_packet_session', 'completed regular session and assessment state', 'numeric catalog/render'),
        ('market_context.adapter_context', 'NormalizedMarketContext', True, 'MarketContextAdapter.normalize', 'local market source aliases', 'R2/R3 schema'),
        ('market_context.fact_catalog', 'list[Fact]', True, 'market_intelligence_service/night_futures', 'typed facts; empty eligibility allowed, absent owners not allowed', 'R2/R3/typed numeric'),
        ('market_context.numeric_registry', 'list[NumericField]', True, 'build_numeric_registry', 'exact fact ID, field path, value, unit, semantic', 'numeric catalog/render'),
        ('market_context.coverage', 'object', True, '_coverage/cross-section owner', 'row eligibility plus explicit block availability', 'R3'),
        ('market_context.night_futures', 'list[NightFuturesItem]', False, 'summarize_night_futures', 'completed fixed-contract KIS or KRX observation', 'R4/R1/numeric render'),
        ('market_context.optional_denials', 'object', False, 'sealed optional_denials', 'unavailable is not zero', 'audit/adapter data_gaps'),
        ('market_context.publication_denials', 'list', False, 'sealed class-C owner', 'unmapped/denied publication occurrences, not current substitutes', 'audit'),
    ]
    inventory = dict(contract=CONTRACT, rows=[dict(path=p, type=t, mandatory=m, owner=o,
        semantic=s, consumed_by=c, source_time_requirement='source session <= assessment; query and publication dates distinct',
        numeric_registry_requirement='all numeric fact fields; adapter aliases trace to same canonical fields',
        source_ref_requirement='sealed packet/authority graph occurrence binding',
        coverage_requirement='explicit unavailable/denied; row eligibility remains current consumer owned',
        denial_representation='coverage.unavailable + reasons; never zero',
        renderer_dependency=c, unified_equivalent=True) for p,t,m,o,s,c in specs],
        prior_success_owner='scripts.m12ds_r4_r1_project_source.MARKET_FIELDS',
        policy_owner='scripts.m12ds_r4_r4_market', historical_values_reused=False,
        schema_semantics='DATA_INSUFFICIENT remains valid; direction requires eligible facts')
    schema=NormalizedMarketContext.model_json_schema()
    def walk(node,path):
        if '$ref' in node:
            node=schema['$defs'][node['$ref'].split('/')[-1]]
        if node.get('type')=='array':
            walk(node['items'],path+'[]')
        for name,child in node.get('properties',{}).items():
            template=deepcopy(inventory['rows'][4])
            template.update(path=path+'.'+name,type=child,mandatory=name in node.get('required',[]),
                owner='NormalizedMarketContext native JSON schema',semantic='Native adapter typed field; optional absence remains explicit')
            inventory['rows'].append(template)
            walk(child,path+'.'+name)
    walk(schema,'market_context.adapter_context')
    inventory['native_schema']=schema
    return inventory


def _authority(packet, seed, graph, expected):
    require(digest(graph) == expected, 'market_authority_graph_hash_mismatch')
    market = packet['market']
    require(market in ROLE and packet['authority_graph_sha256'] == expected, 'market_identity_mismatch')
    require(packet['run_seed_sha256'] == graph['run_seed_sha256'] == digest(seed), 'market_seed_mismatch')
    require(packet['market_sources'] == graph['markets'][market], 'market_authority_subset_mismatch')
    source = packet['market_sources']
    require(digest(source) == seed['attempt_hashes'][market] and source['attempt_id'] == seed['attempts'][market],
            'market_attempt_mismatch')
    require(source['run_id'] == seed['parent_run_id'], 'market_run_mismatch')
    component = source['component']
    require(component['source']['role'] == ROLE[market], 'market_source_role_mismatch')
    require(component['value_sha256'] == digest(component['value']), 'market_value_hash_mismatch')
    require(packet['publication_context'] == graph['publication_context'] and
            packet['optional_denials'] == graph['optional_denials'] and
            digest(packet['optional_denials']) == seed['optional_denial_set_sha256'], 'market_context_authority_mismatch')
    require(packet['class_c_versions'] == graph['class_c'] and digest(graph['class_c']) == seed['class_c_version_set_sha256'],
            'market_publication_versions_mismatch')
    start, cutoff = datetime.fromisoformat(seed['started_at']), datetime.fromisoformat(source['cutoff'])
    require(start.utcoffset() is not None and cutoff.utcoffset() is not None and start <= cutoff,
            'market_cutoff_invalid')
    require(start <= datetime.fromisoformat(component['original_source_time']) <= cutoff, 'market_query_time_invalid')
    night = packet.get('night_and_publication_context')
    graph_night = graph.get('night')
    new_night = any(((candidate or {}).get('value') or {}).get('kis_night_rest') is True
        for candidate in (night, graph_night))
    if market == 'kr' and new_night:
        require(isinstance(night, dict) and night == graph['night'] and night['value'].get('kis_night_rest') is True
            and night['value_sha256'] == digest(night['value']) == seed['run_acquisitions']['night'],
            'completed_night_authority_mismatch')
    if market == 'us':
        night = packet['night_and_publication_context']
        from app.services.selected_source_plan import US_NIGHT_EXCLUDED, excluded_night_receipt
        if seed.get('us_night_policy') == US_NIGHT_EXCLUDED:
            require(seed.get('contract') == 'selected-original-source-run-binding-v1'
                and seed.get('market') == 'us'
                and graph.get('contract') == 'selected-original-source-authority-graph-v1'
                and night is None and graph['night'] is None
                and seed['run_acquisitions']['night'] == digest(None)
                and seed.get('night_publication_receipt_sha256') == digest(None)
                and packet['optional_denials'].get('night_futures')
                    == excluded_night_receipt(seed['parent_run_id']),
                'night_precollection_exclusion_binding_mismatch')
        else:
            require(isinstance(night, dict) and night == graph['night']
                and night['value_sha256'] == digest(night['value']) == seed['run_acquisitions']['night'],
                'night_authority_mismatch')
    return component, cutoff


def _same_publication_comparison(fact, observation, observations):
    """Reuse the replay owner's actual prior row, not a daily-close assumption.

    An unavailable comparison only removes the comparison, never a valid level.
    This is a consumer projection of the existing same-response replay.
    """
    fields = fact['fields']
    for key in ('previous_level_pct', 'previous_value', 'change_value', 'change_bp',
                'change_pp', 'change_pct', 'return_pct', 'previous_observation_date',
                'change_input_response_sha256'):
        fields.pop(key, None)
    temporal = observation['raw_payload']['publication_context']
    raw = observation['raw_payload']
    prior_date = raw.get('previous_observation_date')
    response_hash = temporal['response_sha256']
    if not prior_date or raw.get('change_input_response_sha256') != response_hash:
        return
    def finite(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)
    try:
        day = date.fromisoformat(temporal['observation_date'])
        prior_day = date.fromisoformat(prior_date)
        if prior_day >= day or not observation.get('unit') or not observation.get('frequency'):
            return
        candidates = []
        for row in observations:
            pub = row.get('raw_payload', {}).get('publication_context', {})
            if (row.get('series_code') == observation.get('series_code')
                    and row.get('unit') == observation.get('unit')
                    and row.get('frequency') == observation.get('frequency')
                    and pub.get('response_sha256') == response_hash
                    and pub.get('provider') == temporal.get('provider')
                    and pub.get('series_code') == temporal.get('series_code')
                    and pub.get('query_as_of') == temporal.get('query_as_of')
                    and finite(row.get('value'))
                    and row.get('quality_status', 'fresh') in ('fresh', 'verified', 'stale', None)
                    and date.fromisoformat(pub['observation_date']) < day
                    and row.get('observed_at', '')[:10] == pub['observation_date']):
                candidates.append(row)
        if not candidates:
            return
        latest = max(row['raw_payload']['publication_context']['observation_date'] for row in candidates)
        matches = [row for row in candidates
                   if row['raw_payload']['publication_context']['observation_date'] == latest]
        if latest != prior_date or len(matches) != 1:
            return
        prior = matches[0]
        current, previous = observation.get('value'), prior.get('value')
        change = observation.get('change_value')
        if (not all(finite(v) for v in (current, previous, change, observation.get('previous_value')))
                or observation['previous_value'] != previous
                or not isclose(current - previous, change, rel_tol=1e-12, abs_tol=1e-9)):
            return
        kind = fact['fact_type']
        if kind in {'market_nominal_yield', 'market_real_yield',
                    'market_breakeven_inflation', 'market_credit_spread'}:
            fields.update(previous_level_pct=previous, change_bp=change * 100.0)
            if kind == 'market_real_yield':
                fields['change_pp'] = change
        elif kind in {'market_oil', 'market_volatility', 'market_dollar_index', 'market_fx'}:
            if kind == 'market_fx':
                prior_raw = prior.get('raw_payload', {})
                if any(raw.get(key) != prior_raw.get(key)
                       for key in ('fx_series_basis', 'fx_quote_unit')):
                    return
            pct = observation.get('change_pct')
            if (previous == 0 or not finite(pct)
                    or not isclose(round(change / abs(previous) * 100, 4), pct,
                                   rel_tol=1e-12, abs_tol=1e-9)):
                return
            fields['previous_value'] = previous
            fields['change_pct' if kind == 'market_fx' else 'return_pct'] = pct
            if kind in {'market_fx', 'market_volatility'}:
                fields['change_value'] = change
        else:
            return
        fields.update(previous_observation_date=prior_date,
                      change_input_response_sha256=response_hash)
    except (KeyError, TypeError, ValueError):
        return


def _publication_facts(packet, assessed):
    facts, denials, refs = {}, [], {}
    context = packet['publication_context']
    if context.get('contract') == 'fresh-publication-replay-v1':
        require(context['run_id'] == packet['market_sources']['run_id'], 'fresh_publication_run_mismatch')
        require(context['value_sha256'] == digest(context['providers']), 'fresh_publication_value_mismatch')
        for provider, doc in sorted(context['providers'].items()):
            require(doc['value_sha256'] == digest(doc['value']), 'fresh_publication_provider_value_mismatch')
            for i, observation in enumerate(doc['value']['observations']):
                path = f'publication_context/providers/{provider}/value/observations/{i}'
                temporal = observation['raw_payload']['publication_context']
                require(temporal['response_sha256'] in doc['source_hashes'].values(), 'fresh_publication_raw_unbound')
                if observation['series_code'] not in _SERIES or not temporal['display_eligible']:
                    denials.append(dict(path=path, reason='not_consumed_or_publication_currentness_unproven',
                                        source_sha256=digest(observation)))
                    continue
                item = {**observation, 'provider': provider,
                    'previous_observation_date': observation['raw_payload'].get('previous_observation_date'),
                    'temporal': {**temporal, 'temporal_role': 'REFERENCE_LAGGING',
                        'today_signal_eligible': False, 'important_change_eligible': False,
                        'structured_state': 'SOURCE_UNAVAILABLE',
                        'reason': 'latest_published_financial_context_not_completed_session_direction'}}
                fact = _observation_fact(observation['series_code'], item, assessed)
                fact['as_of_date'] = temporal['observation_date']
                fact['source'] = provider
                fact.setdefault('fields', {})['publication_context'] = temporal
                _same_publication_comparison(fact, observation, doc['value']['observations'])
                if provider == 'ecos' and observation['series_code'] == 'USDKRW' and doc.get('retained_usd_close'):
                    _retained_usd_close_comparison(fact, doc['retained_usd_close'])
                ref = fact['fact_id']
                require(ref not in facts or facts[ref] == fact, 'ambiguous_publication_occurrence:' + ref)
                facts[ref] = fact
                refs.setdefault(ref, []).append(path)
        return list(facts.values()), denials, refs
    for role in PUBLICATIONS:
        name = 'class-c/' + role + '.json'
        doc = packet['publication_context'][name]
        require(doc['source_sha256'] == packet['class_c_versions'][name], 'publication_version_mismatch')
        projection = doc['projection']
        require(projection['contract'] == 'unified-class-c-owner-projection-v1', 'publication_owner_missing')
        if not projection['values']:
            require(projection.get('role') == role and projection.get('eligible') is False
                and projection.get('version') == digest(projection['records'])
                and projection.get('projection_sha256') == digest({k:v for k,v in projection.items()
                    if k != 'projection_sha256'}), 'publication_empty_denial_not_owner_bound')
            denials.append(dict(path=f'publication_context/{name}/projection',
                reason='no_eligible_consumed_persisted_value',source_sha256=doc['source_sha256'],
                owner_denials=deepcopy(projection['denials']),version=projection['version']))
            continue
        for i, value in enumerate(projection['values']):
            observation = value.get('observation')
            path = f'publication_context/{name}/projection/values/{i}'
            if not projection['eligible'] or not observation or observation['series_code'] not in _SERIES:
                denials.append(dict(path=path, reason='not_consumed_by_current_Market_fact_contract',
                                    source_sha256=digest(value)))
                continue
            require('temporal' in value, 'publication_temporal_owner_missing')
            item = {**observation, 'temporal': value['temporal']}
            fact = _observation_fact(observation['series_code'], item, assessed)
            fact['as_of_date'] = datetime.fromisoformat(observation['observed_at']).date().isoformat()
            fact['source'] = observation['provider']
            ref = fact['fact_id']
            require(ref not in facts or facts[ref] == fact, 'ambiguous_publication_occurrence:' + ref)
            facts[ref] = fact
            refs.setdefault(ref, []).append(path)
    return list(facts.values()), denials, refs


def _retained_usd_close_comparison(fact, comparison):
    """Carry an already source-bound comparison without promoting an FX signal."""
    fields = fact['fields']
    if comparison['current_response_sha256'] != fields['publication_context']['response_sha256']:
        return
    fields.update({key: comparison[key] for key in ('previous_value', 'change_value', 'change_pct',
                                                   'previous_observation_date')})
    fields.update(fx_quote_unit=comparison['quote_unit'], fx_series_basis=comparison['series_basis'],
                  change_input_response_sha256=comparison['current_response_sha256'],
                  comparison_response_sha256=comparison['previous_response_sha256'],
                  comparison_row_sha256=comparison['previous_row_sha256'],
                  comparison_retrieved_at=comparison['previous_retrieved_at'])


def numeric_alias_audit(context, source):
    """Native adapter refs are aliases, not new independent numeric authorities."""
    catalog = source['fact_catalog']
    registry = {(r['fact_id'], r['field_path']): r for r in source['numeric_registry']}
    rows, errors = [], []
    mapping = {
        'indices': {'close': 'close', 'return_pct': 'return_pct'},
        'sectors': {'return_pct': 'return_pct', 'listed_count': 'listed_count'},
        'size_context': {'return_pct': 'return_pct'},
        'market_flows': {'net_flow': 'net_buy_amount'},
        'breadth': {'advancers': 'advance_count', 'decliners': 'decline_count',
                    'unchanged': 'unchanged_count', 'eligible_count': 'eligible_count'},
    }
    for ref, payload in context['facts'].items():
        kind = payload.get('kind')
        if kind not in mapping or 'fields' in payload:
            continue
        if kind == 'indices':
            matches = [f for f in catalog if f['fact_type'] == 'market_cross_section_index'
                       and f['fields']['symbol'] == payload['symbol']]
        elif kind == 'breadth':
            matches = [f for f in catalog if f['fact_id'] == 'market:breadth:kr:counts']
        elif kind == 'market_flows':
            matches = [f for f in catalog if f['fact_type']=='market_flow' and f['fields'].get('source_ref')==ref]
        else:
            matches = [f for f in catalog if f['fact_type'] == 'market_cross_section_sector'
                       and f['fields'].get('source_ref') == ref]
        if len(matches) != 1:
            errors.append('alias_canonical_owner_missing:' + ref)
            continue
        fact = matches[0]
        extra_numbers = [k for k,v in payload.items() if isinstance(v, (int,float)) and not isinstance(v,bool)
                         and k not in mapping[kind] and not (kind == 'breadth' and k == 'breadth_ratio')]
        errors.extend('unowned_alias_numeric_field:' + ref + ':' + k for k in extra_numbers)
        for key, target in mapping[kind].items():
            if payload.get(key) is None:
                continue
            path = 'fields.' + target
            row = registry.get((fact['fact_id'], path), {})
            ok = row.get('registered') is True and row.get('value') == payload[key]
            rows.append(dict(alias_ref=ref, alias_path=key, canonical_ref=fact['fact_id'],
                canonical_path=path, value=payload[key], unit=row.get('unit'),
                semantic_type=row.get('semantic_type'), registered=ok))
            if not ok:
                errors.append('alias_numeric_binding_failed:' + ref + ':' + key)
        if kind == 'breadth' and payload.get('breadth_ratio') is not None:
            denominator = payload['advancers'] + payload['decliners']
            ok = denominator > 0 and payload['breadth_ratio'] == payload['advancers'] / denominator
            rows.append(dict(alias_ref=ref, alias_path='breadth_ratio', value=payload['breadth_ratio'],
                canonical_ref=fact['fact_id'], input_paths=['fields.advance_count', 'fields.decline_count'],
                formula='advance_count / (advance_count + decline_count)', unit='ratio', registered=ok))
            if not ok:
                errors.append('breadth_alias_derived_binding_failed')
    return dict(status='FAIL' if errors else 'PASS', rows=rows, errors=errors,
                owner='native MarketContextAdapter aliases + canonical numeric registry')


def registered_projection(facts):
    """Keep the canonical registry's permissions; retain denied input in receipt."""
    projected = deepcopy(facts)
    by_id = {f['fact_id']:f for f in projected}
    denied = []
    for row in build_numeric_registry(projected):
        if row.get('registered') is True:
            continue
        # Night references and D/W/M scalars have their own existing typed
        # catalog/eligibility/arithmetic binder, checked after context creation.
        if by_id[row['fact_id']]['fact_type'] in {'night_futures','night_futures_timeframe'}:
            continue
        path = row['field_path']
        # Only optional observation scalars may be withheld here. Mandatory
        # identity and nested derivation owners must be closed, not stripped.
        require((by_id[row['fact_id']]['fact_type'],path)==
                ('market_breakeven_inflation','fields.previous_level_pct'), 'unregistered_required_market_field')
        field = path.split('.')[1]
        denied.append(dict(fact_id=row['fact_id'],field_path=path,value=by_id[row['fact_id']]['fields'].pop(field),
            reason='existing_numeric_registry_unregistered',source_preserved=True,model_visible=False))
    return projected, denied


def _project_market_context(packet, seed, graph, *, expected_authority_sha256, execution_metadata):
    """Return a separate consumer packet and receipt; source objects stay intact."""
    original = digest(packet)
    component, cutoff = _authority(packet, seed, graph, expected_authority_sha256)
    market = packet['market']
    assessed = cutoff.astimezone(ZoneInfo('Asia/Seoul')).date()
    session = _market_packet_session(market, assessed, cutoff)
    require(session['latest_completed_regular_session_date'] == component['session'], 'market_completed_session_mismatch')
    facts, publication_denials, refs = _publication_facts(packet, assessed)
    published = {f['fields']['series_code']:dict(quality_status=f['fields'].get('quality')) for f in facts}
    cross = None
    if market == 'kr':
        value = deepcopy(component['value'])
        field_origins = {key: 'market_sources/component/value/' + key
                         for key in ('indices', 'sectors', 'breadth', 'breadth_by_scope')}
        retained = packet['market_sources'].get('retained_completed_context')
        retained_fields = []
        if retained is not None:
            from app.services.retained_kr_completed_market import CONTRACT as retained_contract

            require(retained.get('contract') == retained_contract
                and retained.get('generation_id') == packet['market_sources']['run_id']
                and retained.get('target_session') == component['session']
                and datetime.fromisoformat(retained['research_cutoff']) == datetime.fromisoformat(seed['started_at'])
                and retained.get('new_financial_http') == retained.get('new_model_calls') == 0,
                'kr_retained_completed_market_scope_mismatch')
            require(retained['status'] in {'AVAILABLE_SAME_COMPLETED_SESSION', 'OPTIONAL_UNAVAILABLE'},
                'kr_retained_completed_market_status_invalid')
            if retained['status'] == 'AVAILABLE_SAME_COMPLETED_SESSION':
                require(retained.get('current_price_replaced') is False
                    and digest(retained['value']) == retained['value_sha256']
                    and datetime.fromisoformat(retained['original_source_time'])
                        <= datetime.fromisoformat(retained['original_received_at'])
                        <= datetime.fromisoformat(retained['original_completed_at'])
                        <= datetime.fromisoformat(retained['research_cutoff']),
                    'kr_retained_completed_market_time_or_value_mismatch')
                for key in ('sectors', 'breadth', 'breadth_by_scope'):
                    if not value.get(key) and retained['value'].get(key):
                        value[key] = deepcopy(retained['value'][key])
                        field_origins[key] = 'market_sources/retained_completed_context/value/' + key
                        retained_fields.append(key)
        flow=packet['market_sources'].get('aggregate_flows',{})
        flow_origin = 'market_sources/aggregate_flows/value/market_flows/'
        flow_observed = component['original_source_time']
        if (flow.get('status') != 'AVAILABLE_AGGREGATE_ONLY' and retained is not None
                and retained['status'] == 'AVAILABLE_SAME_COMPLETED_SESSION'
                and retained.get('aggregate_flows', {}).get('status') == 'AVAILABLE_AGGREGATE_ONLY'):
            flow = retained['aggregate_flows']
            flow_origin = 'market_sources/retained_completed_context/aggregate_flows/value/market_flows/'
            flow_observed = retained['original_source_time']
            retained_fields.append('aggregate_flows')
        if flow.get('status')=='AVAILABLE_AGGREGATE_ONLY':
            from app.services.unified_aggregate_owners import validate_aggregate_flow_rows
            from app.services.market_cross_section_service import MarketFlowFact
            view=flow['value']
            require(flow['owner_contract']==view['contract']=='kiwoom-aggregate-flows-reference-v1'
                and digest(view)==flow['value_sha256'] and view['session']==component['session']
                and flow['original_source_time']==flow_observed
                and view['scope']=='AGGREGATE_ONLY_SOURCE_REFERENCE'
                and view['concentration']==[] and view['concentration_eligible'] is False
                and view['full_market_parent'] is False and view['economic_use'] is False,
                'kr_aggregate_flow_scope_drift')
            validate_aggregate_flow_rows([MarketFlowFact.model_validate(r) for r in view['market_flows']],session=component['session'])
            value['market_flows']=view['market_flows']
        completed_history_only = (
            {r.get('symbol') for r in value.get('indices', [])} == {'KOSPI', 'KOSDAQ'}
            and len(value['indices']) == 2 and not value.get('sectors') and value.get('breadth') is None
            and all(r.get('source_ref') == f"kiwoom:ka20009:{r['symbol']}:{component['session']}"
                    for r in value['indices']))
        require(completed_history_only or (value.get('indices') and value.get('sectors') and value.get('breadth')),
                'kr_mandatory_market_source_missing')
        cross = MarketCrossSection.model_validate(dict(**value, market='KR', session_date=component['session'],
            as_of=component['original_source_time'], source_payload_sha256=component['source']['artifact_sha256'],
            quality=dict(provider=component['provider'], provider_role=component['source']['role'],
                coverage='partial', freshness='fresh', universe_version=component['eligibility']['contract'],
                eligible_count=value['breadth']['eligible_count'] if value.get('breadth') else 0)))
        native = build_market_intelligence(None, date.fromisoformat(component['session']), [], [], market=market, cross_section=cross)
        facts += native['fact_catalog']
        coverage = native['coverage']
        for f in native['fact_catalog']:
            kind = f['fact_type']
            if kind=='market_cross_section_index':
                indices=[i for i,r in enumerate(value['indices']) if r['symbol']==f['fields']['symbol']]
                require(len(indices)==1,'kr_index_occurrence_ambiguous')
                refs[f['fact_id']]=[field_origins['indices']+'/'+str(indices[0])]
            elif kind=='market_cross_section_sector':
                indices=[i for i,r in enumerate(value['sectors']) if r.get('source_ref')==f['fields'].get('source_ref')]
                require(len(indices)==1,'kr_sector_occurrence_ambiguous')
                refs[f['fact_id']]=[field_origins['sectors']+'/'+str(indices[0])]
            elif kind=='market_flow':
                indices=[i for i,r in enumerate(value['market_flows']) if r['source_ref']==f['fields']['source_ref']]
                require(len(indices)==1,'kr_aggregate_flow_occurrence_ambiguous')
                refs[f['fact_id']]=[flow_origin+str(indices[0])]
                if flow.get('status')=='AVAILABLE_AGGREGATE_ONLY':
                    f['fields'].update(renderer_only=True,today_signal_eligible=False)
            elif kind in {'market_breadth_counts', 'market_breadth_returns'} and f['fields'].get('market_scope'):
                indices = [i for i, row in enumerate(value['breadth_by_scope'])
                           if row['scope'] == f['fields']['market_scope']]
                require(len(indices) == 1, 'kr_scoped_breadth_occurrence_ambiguous')
                refs[f['fact_id']] = [field_origins['breadth_by_scope']+f'/{indices[0]}/breadth']
            else:
                refs[f['fact_id']]=[field_origins['breadth']]
            if retained_fields and any('/retained_completed_context/' in path for path in refs[f['fact_id']]):
                f['fields']['retained_completed_session_reference'] = True
                f['fields']['original_observed_at'] = retained['original_source_time']
    else:
        observations = component['value']['observations']
        require(observations, 'us_mandatory_market_source_missing')
        coverage = _coverage({o['series_code']: o for o in observations}, market)[0]
        for i, row in enumerate(observations):
            if row['series_code'] not in _SERIES:
                publication_denials.append(dict(path=f'market_sources/component/value/observations/{i}',
                    reason='not_in_current_market_series_contract', source_sha256=digest(row)))
                continue
            require(datetime.fromisoformat(row['observed_at']).date().isoformat() == component['session'],
                    'market_observation_session_mismatch')
            item = {**row, 'provider': component['provider']}
            fact = _observation_fact(row['series_code'], item, assessed)
            fact['as_of_date'] = component['session']
            fact['source'] = component['provider']
            if row.get('change_pct') is None:
                fact['fields'].update(today_signal_eligible=False, structured_state='CURRENT_LEVEL_ONLY')
            facts.append(fact)
            refs[fact['fact_id']] = [f'market_sources/component/value/observations/{i}']
        for category in ('indices', 'sectors', 'style_size'):
            block = coverage[category]
            returned = set(block['available_series'])
            eligible = {o['series_code'] for o in observations if o['series_code'] in returned
                        and o.get('change_pct') is not None}
            block.update(level_observation_series=sorted(returned), available_series=sorted(eligible),
                status='available' if eligible == returned and eligible else 'partial' if eligible else 'unavailable',
                missing_directional_series=sorted(returned-eligible),
                reason='completed_session_return_required_by_existing_Market_consumer')
        coverage['local_market_indices'] = deepcopy(coverage['indices'])
    publication_coverage = _coverage(published, market, domestic_kr_rates=(market == 'kr'
        and packet['publication_context'].get('contract') == 'fresh-publication-replay-v1'))[0]
    for key in ('commodities','credit','fx','liquidity','rates','risk_signals'):
        coverage[key] = publication_coverage[key]
        coverage[key]['availability_basis'] = 'sealed_published_observation; per-row temporal eligibility remains separate'
    require(len({f['fact_id'] for f in facts}) == len(facts), 'duplicate_source_market_fact')
    night_rows, night_cautions = [], []
    night_ownership = None
    night = packet.get('night_and_publication_context')
    if night and night['value'].get('kis_night_rest') is True:
        completed_night, period_only, night_ownership = project_completed_kr_night(night, seed=seed, cutoff=cutoff)
        coverage['night_futures'] = dict(status='available' if night_ownership['state'] == 'AVAILABLE_FINAL'
            else 'partial' if completed_night or period_only else 'unavailable',
            state=night_ownership['state'], optional=True, coverage_resolved=True)
        for index, row, frames in completed_night:
            night_rows.append(row)
            facts.append(dict(fact_id=row['fact_id'], fact_type='night_futures', as_of_date=row['session_date'],
                fields=row, source=row['provider']))
            facts.extend(frames)
            for ref in [row['fact_id'], *[frame['fact_id'] for frame in frames]]:
                refs[ref] = [f'night_and_publication_context/value/observations/{index}']
        for product, key, fact in period_only:
            facts.append(fact)
            refs[fact['fact_id']] = [f'night_and_publication_context/value/period_only/{product}/{key}']
        present = {row['series_code'] for row in night_rows}
        night_cautions = [f"{meta.name} 최신 완료 야간선물 미확보"
            for product, meta in PRODUCT_METADATA.items() if SERIES_CODES[product] not in present]
    elif market == 'us':
        from app.services.selected_source_plan import US_NIGHT_EXCLUDED
        if seed.get('us_night_policy') == US_NIGHT_EXCLUDED:
            eligible = []
            night_ownership = deepcopy(packet['optional_denials']['night_futures'])
        else:
            eligible, night_ownership = project_optional_night(packet['night_and_publication_context'],
                seed=seed, cutoff=cutoff)
        coverage['night_futures'] = dict(status='available' if eligible else 'unavailable',
            state=night_ownership['state'], optional=True, coverage_resolved=True)
        for producer_index, item in eligible:
            row = json.loads(json.dumps(night_futures_context_row(item), default=str))
            night_rows.append(row)
            facts.append(dict(fact_id=row['fact_id'], fact_type='night_futures', as_of_date=row['session_date'], fields=row))
            facts.extend(night_futures_timeframe_facts(item))
            for ref in [row['fact_id'], *[f['fact_id'] for f in night_futures_timeframe_facts(item)]]:
                refs[ref] = ['night_and_publication_context/value/observations/' + str(producer_index)]
        if not eligible:
            from app.services.optional_night_source import FAILURE_NOTICES
            night_cautions = [consumer.NIGHT_EXCLUSION_NOTICE if night_ownership['state'] == US_NIGHT_EXCLUDED
                else FAILURE_NOTICES.get(night_ownership['state'],
                    '한국 야간선물은 현재 최종 행을 확인하지 못해 수치와 방향 신호에서 제외했습니다.')]
    facts = [with_fact_consumer_scopes(f, NIGHT_FUTURES_CONSUMER_SCOPES
        if f['fact_type'].startswith('night_futures') else MARKET_CONTEXT_CONSUMER_SCOPES) for f in facts]
    facts, numeric_denials = registered_projection(facts)
    registry = build_numeric_registry(facts)
    adapter = market_context_adapter(market).normalize(assessment_date=assessed, as_of=cutoff, cutoff=cutoff,
        fact_catalog=facts, coverage=coverage, cross_section=cross,
        provider_publication_state='PROVIDER_COMPLETE').model_dump(mode='json')
    source = dict(session=session, adapter_context=adapter, fact_catalog=facts, numeric_registry=registry,
        coverage=coverage, night_futures=night_rows, night_futures_cautions=night_cautions,
        optional_denials=deepcopy(packet['optional_denials']), publication_denials=publication_denials)
    if market=='kr' and flow.get('status')=='AVAILABLE_AGGREGATE_ONLY':
        source['aggregate_flow_reference']=deepcopy(flow)
        # The original aggregate-only owner denies economic use. Keep amounts
        # for dated context/rendering, outside the directional citation set.
        adapter['market_flows']=[]
        coverage['market_flows']=dict(status='unavailable',reference_rows=6,
            reason='AGGREGATE_REFERENCE_ONLY_NOT_DIRECTIONAL_AUTHORITY')
    if night_ownership is not None:
        source['night_futures_ownership'] = night_ownership
        if not night_rows and not night_ownership.get('period_only_hashes'):
            source['optional_denials']['night_futures'] = deepcopy(night_ownership)
    if market == 'kr' and retained is not None:
        reference = {key: deepcopy(retained[key]) for key in (
            'contract', 'status', 'reason', 'target_session', 'research_cutoff',
            'original_source_time', 'original_received_at', 'original_source_seal_sha256',
            'original_aggregate_receipt_sha256', 'new_financial_http', 'new_model_calls') if key in retained}
        reference['used_fields'] = retained_fields
        reference['current_indices_retained'] = False
        source['retained_completed_market_reference'] = reference
    projected = dict(market=market, assessment_date=assessed.isoformat(), generated_at=cutoff.isoformat(),
        **execution_metadata, market_context=source)
    parity = validate_market_packet_session_parity(projected)
    require(parity['status'] == 'PASS', 'market_projected_session_invalid')
    context = consumer.market_context(projected)
    if market == 'kr' and retained is not None:
        context['retained_completed_market_reference'] = deepcopy(reference)
    boundary = consumer.numeric_boundary(context, source)
    aliases = numeric_alias_audit(context, source)
    require(context['parity_status'] == boundary['status'] == 'PASS', 'market_consumer_parity_failed')
    require(aliases['status'] == 'PASS', 'market_numeric_alias_failed')
    require(digest(packet) == original, 'market_source_mutated')
    origin = display_origin(packet, seed, source, context, aliases, expected_authority_sha256, refs)
    if packet['publication_context'].get('contract') == 'fresh-publication-replay-v1':
        display = build_display_view(source, market=market, assessment_date=assessed.isoformat(), origin=origin)
        context['macro_context'] = publication_analysis_context(source, display)
    schema = consumer.market_schema(context)
    views = market_views(source, context, schema, market=market, assessment_date=assessed.isoformat(), origin=origin)
    return dict(packet=projected, context=context, schema=schema, views=views,
        receipt=dict(contract=CONTRACT, source_packet_sha256=original, context_sha256=digest(context),
            fact_catalog_sha256=digest(facts), numeric_registry_sha256=digest(registry),
            coverage_sha256=digest(coverage), source_refs=refs, session=parity,
            source_authority_sha256=expected_authority_sha256, numeric_boundary=boundary,
            numeric_alias_binding=aliases, provider_refresh=0, source_mutation=False, policy_mutation=False,
            numeric_field_denials=numeric_denials,
            night_futures_ownership=night_ownership,
            **execution_metadata, optional_denials=deepcopy(packet['optional_denials'])))


def project_sealed_market_context(packet, seed, graph, *, expected_authority_sha256):
    return _project_market_context(packet, seed, graph,
        expected_authority_sha256=expected_authority_sha256,
        execution_metadata=dict(proof_mode=seed['proof_mode']))


def project_production_market_context(packet, binding, graph, *, expected_authority_sha256):
    from app.services.production_source_binding import ProductionSourceRunBinding
    current = ProductionSourceRunBinding.model_validate(binding)
    return _project_market_context(packet, current.model_dump(mode='json'), graph,
        expected_authority_sha256=expected_authority_sha256,
        execution_metadata=dict(runtime_envelope_contract=current.contract,
                                execution_purpose=current.execution_purpose))
