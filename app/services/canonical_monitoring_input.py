"""Canonical current-source input transformations, independent of controllers."""
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal

from app.services.direction_timing_ownership_service import verified_owned_packet_view
from app.services.provider_native_technical import INDICATORS
from scripts import r2b_r2_contract as c
from app.services import canonical_monitoring_owner as owner
from app.services.entry_candidate_basis import restrict_entry_candidates
from scripts.m12co_entry_range_contract import build_subject_candidate_coverage
from scripts.m12cr_r1_typed_quality_contract import project_business_evidence_quality, project_security_valuation_basis
from scripts.m12dj_source_authority_preflight import preflight_current_pass_a_subject
from scripts.m12ds_r2_ranges import eligible_range_inputs, valuation_policy
from scripts.m12cq_two_pass_contract import build_pass_b_subject_context, validate_pass_b_transformation


NATIVE_TECHNICAL_PROMPT = '''Use native_technical_context for trend, momentum, volume and the choice of an
available tactical watch zone. The supplied provider fields and formula meanings
are authoritative inputs; do not replace them with Wilder RSI, BB20/2, a different
EMA seed or a locally recalculated indicator. Use the supplied timeframe and bar
date. Null or unavailable fields are missing evidence, never zero. A short history
does not by itself invalidate the other available indicators. Interpret their
agreement and disagreement in context, without inventing universal thresholds.
Technical evidence informs entry context only; it cannot create business direction,
fundamental cheapness, fair value or a new price range.'''

C60_NATIVE_GUIDANCE = '''Read the available MA alignment and direction, price distance/convergence,
Bollinger position/width and Envelope, RSI and MACD line versus histogram, volume with price,
and return/drawdown by their actual bar units. Use meaningful evidence across families and
completed D/W/M horizons; do not count correlated indicators as independent votes. Compare
native values at the same supplied bar dates; lag5 means five bars, not five calendar days.
In recent_comparison, dates/close/volume are [current, previous, lag5]. The previous, lag5 and
close_relations arrays follow the shared comparison_fields order. Relation strings follow
relation_dates in chronological order: A=above, B=below,
E=equal, ?=missing. They are observed closes only, not intraday touches or proof of an older
historical crossing. Do not infer continuous movement between sparse observations. The existing
native field evidence ref identifies the source artifact and field, including its supplied
comparison; do not pretend a historical value occurred on the latest date. No indicator
recalculation. BB expansion/upper-band progress can support a trend; a lower-band breach and
recovery may be useful. Negative MACD or incomplete alignment alone is not an entry veto.
Distinguish constructive early recovery from deterioration and an unsupported bounce; weigh
price/RR/structure, not perfect indicator agreement. Missing long history is not bearishness.
Use only supplied eligible candidate prices and their own risk/reward; do not skip closer
resistance, transfer risk from another candidate, or turn a chart level into fair value.'''



def native_technical_context(view, context):
    """Copy the Source's native values that survived the existing B projection.

    This is a model-input projection, not another indicator or admission engine.
    Unavailable periods/fields retain their names and reasons with null values.
    """
    packet = view.get('evidence_packet') or {}
    native = packet.get('technical_context_quality', {}).get('provider_native')
    if native is None:
        return None
    emitted = {row['ref_id']: row for row in context['decision_evidence']}
    eligible = {row['ref_id'] for row in context['source_use_projection']['source_permissions']
                if 'ENTRY' in row['allowed_uses']}
    original = [row for row in packet['evidence']
                if row['ref_id'].startswith('native:') and row['category'] == 'technical_feature']
    result = {key: deepcopy(native.get(key)) for key in
              ('provider', 'provider_code', 'market', 'adjusted', 'cutoff',
               'indicator_schema', 'formula_semantics', 'source_hash')}
    result['periods'] = {}
    if native.get('comparison_version') == 1:
        result['comparison_version'] = 1
        result['comparison_fields'] = list(INDICATORS)
    monitoring = native.get('allowed_use') == 'MONITORING_TECHNICAL'
    for timeframe in ('daily', 'weekly', 'monthly'):
        period = native['periods'].get(timeframe, {})
        frame_quality = packet['technical_context_quality'].get(
            {'daily': 'D', 'weekly': 'W', 'monthly': 'M'}[timeframe], {})
        as_of = period.get('completed_as_of')
        available = (monitoring and period.get('status') == 'AVAILABLE'
                     and frame_quality.get('usable_for_current_reasoning') is True)
        values, quality, refs = {}, {}, {}
        reasons = list(period.get('reasons') or []) + list(frame_quality.get('reasons') or [])
        if not monitoring:
            reasons.append('NATIVE_SCOPE_NOT_MONITORING')
        for field in INDICATORS:
            source_value = period.get('indicators', {}).get(field)
            source_quality = period.get('indicator_quality', {}).get(field, 'UNAVAILABLE_PROVIDER_NULL_OR_MISSING')
            matches = [row for row in original
                       if row['source_ref'].endswith('.native.' + timeframe + '.' + field)]
            row = matches[0] if len(matches) == 1 else None
            ref = row['ref_id'] if row else None
            usable = (available and source_quality == 'PROVIDER_NATIVE' and source_value is not None
                      and ref in emitted and ref in eligible)
            if usable:
                visible = emitted[ref]
                if (row['as_of'] != as_of or visible['as_of'] != as_of
                        or Decimal(str(row['value'])) != Decimal(str(source_value))
                        or visible['value'] != row['value']):
                    raise ValueError('native_model_source_value_mismatch')
                values[field] = deepcopy(source_value)
                quality[field] = source_quality
                refs[field] = ref
            else:
                values[field] = None
                quality[field] = (source_quality if source_quality != 'PROVIDER_NATIVE'
                                  else 'UNAVAILABLE_FOR_MONITORING')
        if not refs and period.get('status') == 'AVAILABLE':
            reasons.append('NO_ELIGIBLE_NATIVE_INDICATOR_EVIDENCE')
        result['periods'][timeframe] = dict(
            as_of=as_of, status='AVAILABLE' if refs else
            'INVALID' if period.get('status') == 'INVALID' else 'UNAVAILABLE',
            calculation_row_count=period.get('returned_count', 0),
            completed_row_count=period.get('completed_count', 0),
            source_hash=period.get('source_hash'), indicators=values,
            indicator_quality=quality, evidence_refs=refs,
            reasons=list(dict.fromkeys(reasons)))
        comparison = period.get('recent_comparison')
        if refs and result.get('comparison_version') == 1 and comparison is not None:
            # Same source hash/field ref already survived ENTRY projection.
            # Never expose denied or unavailable fields from the artifact's history.
            compact = deepcopy(comparison)
            prior, relations = compact.pop('prior_indicators'), compact.pop('close_relations')
            # Shared column order avoids repeating every field name for D/W/M.
            compact['previous'] = [prior.get(f, [None, None])[0] if f in refs else None
                                   for f in INDICATORS]
            compact['lag5'] = [prior.get(f, [None, None])[1] if f in refs else None
                               for f in INDICATORS]
            compact['close_relations'] = [relations.get(f) if f in refs else None for f in INDICATORS]
            result['periods'][timeframe]['recent_comparison'] = compact
        path = period.get('recent_path')
        if refs and available and path is not None:
            from app.services.provider_native_technical import RECENT_PATH_FIELDS
            dates = path['dates']
            if (not 0 < len(dates) <= 20 or dates != sorted(set(dates))
                    or dates[-1] != as_of
                    or any(len(path[key]) != len(dates) for key in ('close','volume'))
                    or any(len(vals) != len(dates) for vals in path['indicators'].values())):
                raise ValueError('native_recent_path_alignment')
            result['periods'][timeframe]['recent_path'] = dict(
                dates=deepcopy(dates), close=deepcopy(path['close']), volume=deepcopy(path['volume']),
                indicators={f:deepcopy(path['indicators'][f]) for f in RECENT_PATH_FIELDS
                            if f in refs and f in path['indicators']})
    return result

def subject_inputs(view, authority, receipt, *, generation, atomic=()):
    owned = verified_owned_packet_view(view)
    source_generation = authority["authority"]["source_generation_id"]
    cat, metadata, chain = c.bound_chain(view, authority, atomic=list(atomic), generation=generation,
                                       source_generation=source_generation, view_receipt=receipt)
    ownership = {"ticker": view["ticker"], "core_ref_ids": sorted(owned.core_refs),
                 "timing_ref_ids": sorted(owned.timing_refs)}
    sub = build_subject_candidate_coverage(market=view["market"], packet=view["evidence_packet"], ownership=ownership)
    sub.update(decision_evidence=metadata,
        business_evidence_quality_state=project_business_evidence_quality(view["evidence_packet"]),
        security_valuation_basis_state=project_security_valuation_basis(view["evidence_packet"]),
        directional_disclosure_quality_refs=sorted(set(cat["material_disclosure_failure_refs"] + cat["positive_quality_refs"])))
    return cat, sub, chain

def a_input(view, cat, sub, chain, authority, *, business_assessment=None,
            include_reported_per_share=False):
    gate = preflight_current_pass_a_subject(ticker=view["ticker"], source_generation_id=chain["source_generation_id"],
        execution_generation_id=chain["execution_generation_id"], catalog=cat, source_packet=sub,
        authority=chain["authority"], projection=chain["projection"], binding=chain["binding"], expectation=chain["expectation"],
        prohibited_pass_a_source_refs=authority["pass_a_visibility_exclusions"])

    final = gate['model_context']
    if final:
        from app.services.unified_snapshot_contract import digest
        exclusions = {}
        compatible = pass_a_filing_context(view, final, exclusions=exclusions,
                                           prohibited_refs=set(authority['pass_a_visibility_exclusions']),
                                           assessment=business_assessment,
                                           include_reported_per_share=include_reported_per_share)
        if compatible:
            final['filing_context_only'] = compatible
        if business_assessment:
            scoped = pass_a_business_assessment(final, business_assessment, exclusions=exclusions)
            if any(scoped.values()) or compatible:
                final['business_assessment'] = scoped
            gate['receipt']['business_context_coverage'] = _pass_a_assessment_coverage(
                business_assessment, scoped, exclusions)
        if exclusions:
            gate['receipt']['business_context_exclusions'] = exclusions
        if compatible or 'business_assessment' in final:
            gate['receipt']['final_model_view_sha256'] = digest(final)
    return gate


def pass_a_business_assessment(final, assessment, *, exclusions=None):
    from scripts.m12cq_two_pass_contract import pass_a_leakage_scan
    eligible = {r['ref_id'] for r in final['eligible_non_price_evidence']}
    eligible &= {r['ref_id'] for r in final['source_use_projection']['source_permissions']
                 if 'PASS_A_ARCHETYPE' in set(r['allowed_uses']) - set(r.get('prohibited_uses', ()))}
    visible = eligible | {r['ref_id'] for r in final.get('filing_context_only', ())}
    scoped = c.policy.visible_business_assessment(assessment, visible)
    result = {key: [r for r in rows if pass_a_leakage_scan([r])['status'] == 'PASS']
              for key, rows in scoped.items()}
    if exclusions is not None:
        for key, rows in result.items():
            for row in assessment[key]:
                if row not in rows:
                    missing = set(row['evidence_refs']) - visible
                    exclusions[row.get('facet') or row['observation_id']] = (
                        {ref: exclusions.get(ref, 'A_SOURCE_REF_NOT_VISIBLE') for ref in sorted(missing)}
                        if missing else 'A_PRICE_OR_TECHNICAL_CONTENT')
    return result


def _pass_a_assessment_coverage(assessment, scoped, exclusions):
    result = {}
    for kind, expected in assessment.items():
        rows = []
        for row in expected:
            key = row.get('facet') or row['observation_id']
            visible = row in scoped[kind]
            entry = dict(key=key, source_refs=list(row['evidence_refs']),
                         status='TRANSFERRED' if visible else 'EXCLUDED')
            if not visible:
                entry['exclusion'] = exclusions[key]
            rows.append(entry)
        result[kind] = dict(expected=len(expected), transferred=len(scoped[kind]),
                            excluded=len(expected) - len(scoped[kind]), rows=rows)
    return result


def pass_a_filing_context(view, final, *, exclusions=None, prohibited_refs=(), assessment=None,
                         include_reported_per_share=False):
    from scripts.m12cq_two_pass_contract import pass_a_leakage_scan

    # A filing observation can explain the archetype without becoming a supporting claim.
    eligible = {r['ref_id'] for r in final['eligible_non_price_evidence']}
    eligible &= {r['ref_id'] for r in final['source_use_projection']['source_permissions']
                 if 'PASS_A_ARCHETYPE' in r['allowed_uses'] and 'PASS_A_ARCHETYPE' not in r.get('prohibited_uses', ())}
    stocks = (view.get('packet') or {}).get('stocks', [])
    if len(stocks) != 1:
        return []
    parents = [f['fields'] for f in stocks[0].get('fact_catalog', ())
               if f['fact_type'] == 'earnings_comparison' and 'canonical:' + f['fact_id'] in eligible]
    stock = stocks[0]
    documents = {parent.get('source_receipt') for parent in parents}
    owner = view.get('selected_financial_owner') or {}
    exclusions = {} if exclusions is None else exclusions
    available = []
    filings = filing_observations(view)
    if owner.get('owner_type') == 'direct_sec' and view.get('market') == 'us':
        filings = _pass_a_sec_context(view, stock, owner, parents, filings, exclusions)
    else:
        filings = [row for row in filings if row['observation']['source_document_id'] in documents]
    if include_reported_per_share:
        filings.extend(row for row in reported_per_share_observations(view)
                       if row['observation']['accession'] in documents)
    referenced = {ref for rows in (assessment or {}).values() for row in rows for ref in row['evidence_refs']}
    balances = _pass_a_dart_balance_context(view, stock, owner, parents, referenced, exclusions)
    for row in (*filings, *_pass_a_cash_flow(view, parents), *balances):
        if row['ref_id'] in prohibited_refs:
            exclusions[row['ref_id']] = 'A_EXPLICIT_SOURCE_EXCLUSION'
        elif pass_a_leakage_scan([row])['status'] == 'PASS':
            available.append(row)
        else:
            exclusions[row['ref_id']] = 'A_PRICE_OR_TECHNICAL_CONTENT'
    return available


def _pass_a_dart_balance_context(view, stock, owner, parents, referenced, exclusions):
    """Bind referenced DART balance-sheet rows to the eligible current CFS source."""
    from app.services.kr_financial_lineage_service import opendart_field_lineage
    from app.services.unified_snapshot_contract import digest

    if not referenced or view.get('market') != 'kr' or owner.get('owner_type') != 'direct_opendart':
        return []
    rows = [row for row in stock.get('reported_absolute_context_fields', ())
            if row.get('normalized_hash') in referenced
            and (row.get('period_kind') == 'instant' or (row.get('original_lineage') or {}).get('sj_div') == 'BS')]
    if not rows:
        return []
    packet = view['packet']
    projection = view.get('projection') or {}
    issuer, ticker = owner.get('issuer_identity'), view['ticker']
    security = (view.get('valuation_view') or {}).get('security_id')
    window = packet.get('source_time_domains', {}).get('business_window') or {}
    # The producer's bound packet is the capture/availability owner. The selected
    # current projection identifies the exact CFS bytes from which the row came.
    if (owner.get('bridge_receipt') or owner.get('monitored_security') != ticker or stock.get('ticker') != ticker
            or not isinstance(issuer, str) or len(issuer) != 8 or not issuer.isascii() or not issuer.isdecimal()
            or not security or owner.get('selected_projection_sha256') != digest(projection)
            or view.get('packet_sha256') != digest(packet)):
        exclusions.update((row['normalized_hash'], 'DART_CONTEXT_PACKET_OR_OWNER_UNVERIFIED') for row in rows)
        return []

    keys = ('source_document_id', 'period_end', 'currency', 'statement_basis')
    admitted_periods = {(p.get('source_receipt'), p.get('period_end'), p.get('currency'), p.get('statement_basis'))
                        for p in parents if p.get('issuer_id') == f'DART:{issuer}' and p.get('source_ticker') == ticker
                        and p.get('statement_basis') == 'consolidated'}
    provenance_keys = (*keys, 'filing_date', 'canonical_company_id', 'raw_artifact_sha256')
    originals = {tuple(row.get(key) for key in provenance_keys)
                 for row in projection.get('fields', ())
                 if row.get('source_provider') == 'opendart' and row.get('provider_issuer_id') == issuer
                 and row.get('ticker') == ticker and row.get('canonical_security_id') == security
                 and row.get('current_prior_role') == 'current' and row.get('formal_state') == 'FORMAL'
                 and row.get('context_eligible') is True and not row.get('quality_errors')
                 and tuple(row.get(key) for key in keys) in admitted_periods}
    verified = {}
    for row in rows:
        ref = row['normalized_hash']
        dates = _pass_a_filing_dates(row, row.get('period_end'), window)
        raw_hash = row.get('raw_artifact_sha256')
        if ref != digest({key: value for key, value in row.items() if key != 'normalized_hash'}):
            reason = 'DART_CONTEXT_OBSERVATION_HASH_MISMATCH'
        elif (row.get('source_provider') != 'opendart' or row.get('provider_issuer_id') != issuer
                or row.get('ticker') != ticker or row.get('canonical_security_id') != security):
            reason = 'DART_CONTEXT_ISSUER_OR_SECURITY_MISMATCH'
        elif not dates:
            reason = 'DART_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'
        elif (row.get('currency') != 'KRW' or row.get('unit') != row['currency'] or row.get('unit_scale') != 1):
            reason = 'DART_CONTEXT_CURRENCY_OR_UNIT_MISMATCH'
        elif (not raw_hash or len(raw_hash) != 64 or not row.get('canonical_company_id')
                or tuple(row.get(key) for key in provenance_keys) not in originals):
            reason = 'DART_CONTEXT_PARENT_OR_RAW_SOURCE_UNBOUND'
        elif (row.get('context_eligible') is not True or row.get('quality_errors')
                or row.get('source_use') != 'ABSOLUTE_CONTEXT_ELIGIBLE' or row.get('direction_eligible') is not False
                or row.get('current_prior_role') != 'current'
                or row.get('formal_state') != 'FORMAL' or row.get('period_kind') != 'instant'
                or row.get('period_role') != 'point_in_time' or row.get('period_start') != row.get('period_end')
                or row.get('consolidation_explicitly_proven') is not True):
            reason = 'DART_CONTEXT_BALANCE_SHEET_SCOPE_UNQUALIFIED'
        else:
            occurrence = row.get('exact_source_occurrence') or {}
            if (occurrence.get('corp_code') != issuer or occurrence.get('rcept_no') != row['source_document_id']
                    or occurrence.get('reprt_code') != row.get('source_document_type')
                    or occurrence.get('fs_div') not in (None, '', 'CFS') or occurrence.get('sj_div') != 'BS'
                    or occurrence.get('account_id') != row.get('semantic')):
                exclusions[ref] = 'DART_CONTEXT_ORIGINAL_OCCURRENCE_MISMATCH'
                continue
            lineage = opendart_field_lineage(occurrence, logical_field=row.get('metric'),
                report_code=row['source_document_type'], source_column='thstrm_amount', selected=True,
                requested_fs_div='CFS')
            if (lineage != row.get('original_lineage') or lineage['lineage_verified'] is not True
                    or lineage['source_row_identity'] != row.get('occurrence_id')
                    or lineage['amount'] != row.get('value') or lineage['amount_period_end'] != row['period_end']):
                exclusions[ref] = 'DART_CONTEXT_ORIGINAL_LINEAGE_MISMATCH'
                continue
            verified[ref] = dates
            continue
        exclusions[ref] = reason

    return [dict(projected, observation=dict(projected['observation'], **verified[row['normalized_hash']],
                 provider_issuer_id=issuer, raw_artifact_sha256=row['raw_artifact_sha256'],
                 occurrence_id=row['occurrence_id'], valuation_or_recurring_profit_eligible=False))
            for row, projected in _absolute_context_rows(view, stock, admits=lambda row: row['normalized_hash'] in verified)]


def _pass_a_sec_context(view, stock, owner, parents, filings, exclusions):
    from app.services.bounded_financial_acquisition import sec_base
    from app.services.fpi_filing_document_graph import FINANCIAL
    from app.services.unified_snapshot_contract import digest

    projection = view.get('projection') or {}
    window = view['packet'].get('source_time_domains', {}).get('business_window') or {}
    issuer = owner.get('issuer_identity')
    if (not isinstance(issuer, str) or not issuer.isascii() or not issuer.isdecimal() or owner.get('bridge_receipt')
            or owner.get('monitored_security') != view['ticker'] or stock['ticker'] != view['ticker']
            or owner.get('selected_projection_sha256') != digest(projection)):
        return []
    parents = [parent for parent in parents if parent.get('issuer_id') == f'CIK:{issuer}'
               and parent.get('source_ticker') == view['ticker']]
    bindings = {(parent.get('source_receipt'), parent.get('period_end'),
                 parent.get('currency'), parent.get('statement_basis')) for parent in parents}
    comparisons = {(parent.get('source_receipt'), parent.get('prior_period_end'),
                    parent.get('currency'), parent.get('statement_basis'), parent.get('prior_period_start'))
                   for parent in parents}
    native = {item['ref_id']: item['observation'] for item in stock.get('reported_filing_context', ())}
    for ref in native.keys() - {row['ref_id'] for row in filings}:
        exclusions[ref] = 'FILING_CONTEXT_SOURCE_NOT_VERIFIED'
    graph = projection.get('fpi_document_graph')
    qualified = set()
    if graph and (graph.get('contract') == 'fpi-filing-document-graph-v1'
            and graph.get('financial_plan_sha256') == projection.get('plan_sha256')
            and graph.get('receipt_sha256') == digest({k: v for k, v in graph.items() if k != 'receipt_sha256'})):
        conflicts = {row['accession'] for row in graph['conflicts']}
        qualified = {(node['accession'], node['form'], node['document_identity'], node['raw_sha256'])
                     for node in graph['nodes'] if node['purpose'] in FINANCIAL and node['accession'] not in conflicts}
    report_currencies = {currency for _, _, currency, _ in bindings}
    result = []
    for row in filings:
        source = native[row['ref_id']]
        accession = source['source_document_id']
        end = source.get('report_end') or source.get('period_end')
        matches = [(currency, basis) for doc, period, currency, basis in bindings if doc == accession and period == end]
        dates = _pass_a_filing_dates(source, end, window)
        if not dates:
            exclusions[row['ref_id']] = 'SEC_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'
            continue
        if graph:
            form = source.get('document_type') or source.get('source_document_type')
            identity = sec_base({'issuer': issuer}, {'accessionNumber': accession}) + source['document']
            key = (accession, form, identity, source['raw_artifact_sha256'])
            if not bindings or key not in qualified:
                exclusions[row['ref_id']] = 'FPI_ISSUER_DOCUMENT_NOT_APPROVED'
                continue
            if source.get('currency') is not None and source['currency'] not in report_currencies:
                exclusions[row['ref_id']] = 'FPI_ISSUER_CONTEXT_CURRENCY_MISMATCH'
                continue
        elif not matches:
            exclusions[row['ref_id']] = 'SEC_CONTEXT_PARENT_DOCUMENT_OR_PERIOD_UNBOUND'
            continue
        elif source.get('currency') is not None and not any(source['currency'] == currency for currency, _ in matches):
            exclusions[row['ref_id']] = 'SEC_CONTEXT_CURRENCY_MISMATCH'
            continue
        result.append(dict(row, observation=dict(row['observation'], **dates,
            provider_issuer_id=issuer, source_provider='sec_edgar',
            **({'issuer_scope': 'issuer_business_only', 'valuation_or_recurring_profit_eligible': False}
               if graph else {}))))

    from app.services.sec_per_share_business_context import verified_fields as verified_per_share_fields
    per_share_refs = {row['normalized_hash'] for row in verified_per_share_fields(view, stock)}
    from app.services.reported_earnings_context import verified_sec_duration_comparatives
    duration_refs = {row['normalized_hash'] for row in verified_sec_duration_comparatives(view, stock)}
    from app.services.bounded_financial_projection import (verified_sec_balance_currents,
                                                          verified_sec_balance_comparatives)
    balance_current_refs = {row['normalized_hash'] for row in verified_sec_balance_currents(view, stock)}
    balance_prior_refs = {row['normalized_hash'] for row in verified_sec_balance_comparatives(view, stock)}

    def admit_absolute(row):
        ref = row['normalized_hash']
        if row.get('reported_balance_current') or row.get('reported_balance_comparison'):
            prior = row.get('reported_balance_comparison')
            current_end = prior['comparison']['current_as_of'] if ref in balance_prior_refs and prior else row.get('period_end')
            key = (row.get('source_document_id'), current_end, row.get('currency'), row.get('statement_basis'))
            if ref not in balance_current_refs | balance_prior_refs or key not in bindings:
                exclusions[ref] = 'SEC_BALANCE_OWN_CONTEXT_UNBOUND'
            elif not _pass_a_filing_dates(row, row.get('period_end'), window):
                exclusions[ref] = 'SEC_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'
            else:
                return True
            return False
        if row.get('reported_duration_comparison'):
            if ref not in duration_refs:
                exclusions[ref] = 'SEC_DURATION_OWN_CONTEXT_UNBOUND'
            elif not _pass_a_filing_dates(row, row.get('period_end'), window):
                exclusions[ref] = 'SEC_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'
            else:
                return True
            return False
        if row.get('per_share_context'):
            if ref not in per_share_refs:
                exclusions[ref] = 'SEC_PER_SHARE_OWN_CONTEXT_UNBOUND'
            elif not _pass_a_filing_dates(row, row.get('period_end'), window):
                exclusions[ref] = 'SEC_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'
            else:
                return True
            return False
        expected_unit = 'USD/shares' if row['metric'] == 'diluted_eps' else 'USD'
        key = (row.get('source_document_id'), row.get('period_end'), row.get('currency'), row.get('statement_basis'))
        if (row.get('source_provider') != 'sec_edgar' or row.get('provider_issuer_id') != issuer):
            exclusions[ref] = 'SEC_CONTEXT_ISSUER_MISMATCH'
        elif row.get('currency') != 'USD' or row.get('unit') != expected_unit:
            exclusions[ref] = 'SEC_CONTEXT_CURRENCY_OR_UNIT_MISMATCH'
        elif not _pass_a_filing_dates(row, row.get('period_end'), window):
            exclusions[ref] = 'SEC_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'
        elif (row.get('direction_eligible') is not False or not (
                row.get('current_prior_role') == 'current' and key in bindings
                or row.get('current_prior_role') == 'comparative' and (*key, row.get('period_start')) in comparisons)):
            exclusions[ref] = 'SEC_CONTEXT_PARENT_OR_SCOPE_UNBOUND'
        else:
            return True
        return False

    if not graph:
        for source, row in _absolute_context_rows(view, stock, admits=admit_absolute):
            dates = _pass_a_filing_dates(source, source['period_end'], window)
            result.append(dict(row, observation=dict(row['observation'], **dates,
                provider_issuer_id=issuer, valuation_or_recurring_profit_eligible=False)))
    return result


def _pass_a_filing_dates(source, period_end, window):
    # The frozen owner verified receipt availability when assembling this stock.
    try:
        query = datetime.fromisoformat(window['source_query_cutoff'])
        available = datetime.fromisoformat(window['business_availability_cutoff'])
        end = date.fromisoformat(period_end)
        start = date.fromisoformat(source.get('period_start', period_end))
        filed = date.fromisoformat(source['filing_date'])
        if (query.utcoffset() is not None and available.utcoffset() is not None and query <= available
                and start <= end <= filed <= query.date()
                and all(datetime.fromisoformat(source[key]) <= available
                        for key in ('received_at', 'finished_at', 'selected_at') if key in source)):
            return dict(filing_date=source['filing_date'], source_query_cutoff=window['source_query_cutoff'],
                        business_availability_cutoff=window['business_availability_cutoff'])
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _pass_a_cash_flow(view, parents):
    selected = view.get('selected_financial_owner') or {}
    if (not parents or selected.get('owner_type') != 'direct_opendart'
            or selected.get('bridge_receipt')):
        return []
    issuer = selected['issuer_identity']
    periods = {(parent.get('source_receipt'), role, parent.get(key))
               for parent in parents
               if parent.get('issuer_id') == f'DART:{issuer}' and parent.get('source_ticker') == view['ticker']
               and parent.get('statement_basis') == 'consolidated'
               for role, key in (('current', 'period_end'), ('prior', 'prior_period_end'))}
    if not periods:
        return []
    window = view['packet'].get('source_time_domains', {}).get('business_window') or {}
    stock = view['packet']['stocks'][0]
    return [projected for row, projected in _verified_cash_flow(view, stock)
            if row['provider_issuer_id'] == row['selected_filing'].get('corp_code') == issuer
            and row['selected_filing'].get('ticker') == view['ticker']
            and row['statement_basis'] == 'consolidated'
            and (row['selected_filing']['receipt_no'], row['current_prior_role'], row['period_end']) in periods
            and row['authority'].get('reported_observation') is True
            and row['authority'].get('interpretation') == 'CONTEXT_ONLY'
            and row['authority'].get('recurring_profit') is False
            and _cash_flow_within_window(row, window)]


def _cash_flow_within_window(row, window):
    # The business availability clock can be later than the quote or query cutoff.
    try:
        query = datetime.fromisoformat(window['source_query_cutoff'])
        available = datetime.fromisoformat(window['business_availability_cutoff'])
        if query.utcoffset() is None or available.utcoffset() is None:
            return False
        filed = date.fromisoformat(row['selected_filing']['receipt_date'])
        for source in (row['cfs_source'], row['xml_source']):
            cutoff = datetime.fromisoformat(source['cutoff'])
            source_query = datetime.fromisoformat(source['query_cutoff'])
            finished = datetime.fromisoformat(source['finished_at'])
            selected = datetime.fromisoformat(source['selected_at'])
            if not (filed <= source_query.date() and source_query <= query <= available
                    and max(finished, selected) <= cutoff <= available):
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


def filing_observations(view):
    from app.services.unified_snapshot_contract import digest
    stocks = (view.get('packet') or {}).get('stocks', [])
    owner = view.get('selected_financial_owner') or {}
    direct = owner.get('owner_type')
    if (len(stocks) != 1 or not stocks[0].get('reported_filing_context')
            or direct not in ('direct_sec', 'direct_opendart') or owner.get('bridge_receipt')
            or owner.get('monitored_security') != view['ticker'] or stocks[0]['ticker'] != view['ticker']
            or owner.get('selected_projection_sha256') != digest(view.get('projection'))):
        return []
    security_id = (view.get('valuation_view') or {}).get('security_id')
    result = []
    for item in stocks[0]['reported_filing_context']:
        source = item['observation']
        kind = item['kind']
        operating = kind == 'REPORTED_OPERATING_CONTEXT_ONLY'
        dart_amount = kind == 'DART_BUSINESS_METRIC_CONTEXT_ONLY'
        dart_text = kind == 'DART_BUSINESS_EXCERPT_CONTEXT_ONLY'
        if direct == 'direct_opendart':
            if not (operating or dart_amount or dart_text) or source.get('source_provider') != 'opendart':
                continue
        elif (kind not in ('FILING_EXCERPT_CONTEXT_ONLY', 'REPORTED_SEGMENT_CONTEXT_ONLY')
              or source.get('source_provider') == 'opendart'):
            continue
        narrative = dart_text or kind == 'FILING_EXCERPT_CONTEXT_ONLY'
        if narrative:
            issuer, security, ref = source['issuer_id'], source['security_id'], digest(source)
        else:
            issuer, security = source['provider_issuer_id'], source['canonical_security_id']
            if not source.get('context_eligible') or source.get('quality_errors') or source.get('direction_eligible') is not False:
                continue
            ref = digest({k: v for k, v in source.items() if k != 'normalized_hash'})
        if (ref != item['ref_id'] or source['ticker'] != view['ticker']
                or issuer != owner['issuer_identity'] or security != security_id):
            continue
        if narrative:
            as_of = source['filing_date']
            if dart_text:
                keys = ('source_document_id','document','source_document_type','report_start','report_end',
                        'filing_date','section','line','statement_basis','classification','excerpt')
                keys += tuple(k for k in ('selection_version','comparison_table','comparison_coverage',
                    'disclosure_scope','disclosure_body_verified') if k in source)
            else:
                keys = ('source_document_id','document','document_type','report_end','classification','excerpt')
                keys += tuple(k for k in ('evidence_topics','excerpt_format','numeric_authority','table_headers',
                    'table_row','table_preceding_context','coverage','selection_version','table_occurrence',
                    'reported_scope') if k in source)
        else:
            as_of = source['period_end']
            registry = item.get('numeric_registry_entry') or {}
            if (registry.get('fact_id') != ref or registry.get('registered') is not True
                    or registry.get('semantic_type') != source['metric'] or registry.get('value') != source['value']
                    or registry.get('unit') != (source['unit'] if dart_amount else source['currency'])):
                continue
            keys = ('source_document_id','document','filing_date')
            if dart_amount:
                if (registry.get('fact_type') != 'dart_business_metric' or registry.get('prose_allowed') is not True
                        or registry.get('field_path') != 'fields.' + source['metric']):
                    continue
                keys += ('section','line','classification','subject','row_header','column_header','notes',
                         'period_role','current_prior_role')
            elif operating:
                keys += ('account_name','source_column','period_role','current_prior_role')
            else:
                keys += ('dimensions',)
            keys += ('semantic','metric','value','currency','unit','period_start','period_end','statement_basis')
            keys += tuple(k for k in ('selection_version','table_group','period_reconciliation') if k in source)
        observed = {k: deepcopy(source[k]) for k in keys}
        if dart_text and 'comparison_table' in observed:
            from app.services.dart_batch2_context import VERSION, model_table
            if observed.get('selection_version') != VERSION:
                continue
            observed['comparison_table'] = model_table(source['comparison_table'])
        if dart_text and 'comparison_coverage' in observed:
            from app.services.dart_batch2_context import COVERAGE_VERSION, verify_comparison_coverage
            if observed.get('selection_version') != COVERAGE_VERSION:
                continue
            try:
                verify_comparison_coverage(observed['comparison_coverage'])
            except ValueError:
                continue
        result.append(dict(ref_id=ref, as_of=as_of, kind=kind, observation=observed))
    return result


def _verified_cash_flow(view, stock):
    from app.services.dart_cash_flow_reconciliation import CONTRACT, METRICS, EXTRA_CONCEPTS, DART_ECONOMIC_VERSION
    from app.services.new_buyer_base_contract import number
    from app.services.unified_snapshot_contract import digest

    flow = stock.get('reported_cash_flow_context')
    owner = view.get('selected_financial_owner') or {}
    if (not flow or stock['ticker'] != view['ticker']
            or owner.get('selected_projection_sha256') != digest(view.get('projection') or {})):
        return []

    bridge = owner.get('bridge_receipt')
    link = flow.get('issuer_bridge')
    if bridge:
        if (not bridge.get('ISSUER_BUSINESS_EVIDENCE_ELIGIBLE')
                or link != dict(legal_issuer_id=bridge['legal_issuer_id'],
                                receipt_sha256=bridge['receipt_sha256'], scope='issuer_business_only')):
            return []
    elif link is not None or owner.get('monitored_security') != view['ticker']:
        return []

    result = []
    security = (view.get('valuation_view') or {}).get('security_id')
    for row in flow['observations']:
        ref = row['observation_sha256']
        if (row['contract'] != CONTRACT or (row['metric'] not in METRICS and not (
                row['metric'] in EXTRA_CONCEPTS and row.get('selection_version') == DART_ECONOMIC_VERSION
                and owner.get('owner_type') == 'direct_opendart' and not bridge
                and row.get('provider_issuer_id') == owner.get('issuer_identity')
                and row.get('authority', {}).get('interpretation') == 'CONTEXT_ONLY'
                and row.get('authority', {}).get('recurring_profit') is False))
                or ref != digest({k: v for k, v in row.items() if k != 'observation_sha256'})
                or row.get('authority', {}).get('valuation_denominator') is not False
                or row.get('authority', {}).get('independent_direction') is not False
                or number(row.get('value')) is None or (not bridge and row['canonical_security_id'] != security)):
            continue
        values = {key: row[key] for key in (
            'metric', 'value', 'period_start', 'period_end', 'period_role', 'current_prior_role',
            'currency', 'unit', 'statement_basis', 'semantic', 'provider_issuer_id')}
        values.update(source_document_id=row['selected_filing']['receipt_no'],
            source_provider='opendart', filed_date=row['selected_filing']['receipt_date'],
            reported_value_basis='DOCUMENT_XML_CFS_RECONCILED',
            valuation_or_recurring_profit_eligible=False)
        if (row.get('selection_version') == DART_ECONOMIC_VERSION
                or (flow.get('selection_version') == DART_ECONOMIC_VERSION and not bridge
                    and owner.get('owner_type') == 'direct_opendart'
                    and row.get('provider_issuer_id') == owner.get('issuer_identity'))):
            values['selection_version'] = DART_ECONOMIC_VERSION
        if bridge:
            values.update(issuer_scope='issuer_business_only', legal_issuer_id=link['legal_issuer_id'])
        result.append((row, dict(ref_id=ref, as_of=row['period_end'],
                                 kind='REPORTED_ABSOLUTE_CONTEXT_ONLY', observation=values)))
    return result


def _absolute_context_rows(view, stock, *, reconciled_metrics=(), admits=None):
    """Select the original reported observations without conferring decision authority."""
    from app.services.new_buyer_base_contract import number
    from app.services.unified_snapshot_contract import digest
    from app.services.sec_per_share_business_context import verified_fields as verified_per_share_fields
    from app.services.reported_earnings_context import verified_sec_duration_comparatives

    owner = view.get('selected_financial_owner') or {}
    projection = view.get('projection') or {}
    if (owner.get('bridge_receipt') or not projection
            or owner.get('selected_projection_sha256') != digest(projection)
            or owner.get('monitored_security') != view['ticker']):
        return []
    result = []
    compared_metrics = {f.get('fields', {}).get('metric') for f in stock.get('fact_catalog', ())
                        if f.get('fact_type') == 'earnings_comparison'}
    context_metrics = {'revenue','operating_income','net_income','owners_parent_net_income',
        'gross_profit','selling_general_administrative_expense',
        'operating_cash_flow','operating_cashflow','assets','liabilities','equity',
        'stockholders_equity','noncontrolling_interest','cash_and_cash_equivalents',
        'debt_including_current','interest_bearing_debt_total','inventory',
        'ppe_capex_cash_outflow','ocf_less_ppe_capex','basic_eps','diluted_eps','diluted_shares',
        'weighted_average_basic_shares','weighted_average_diluted_shares','dividends','share_repurchases','roe','roic'}
    additional_duration_metrics, additional_balance_metrics = set(), set()
    additional_duration_current_refs, balance_currents, balance_priors = set(), {}, {}
    if owner.get('owner_type') == 'direct_sec':
        from app.services.reported_earnings_context import (SEC_EARNINGS_CONCEPTS, SEC_ADDITIONAL_DURATION_CONCEPTS,
            verified_sec_additional_duration_current_refs)
        from app.services.bounded_financial_projection import (SEC_ADDITIONAL_BALANCE_CONCEPTS,
            verified_sec_balance_currents, verified_sec_balance_comparatives)
        additional_duration_metrics = set(SEC_ADDITIONAL_DURATION_CONCEPTS.values())
        additional_balance_metrics = set(SEC_ADDITIONAL_BALANCE_CONCEPTS.values()) - context_metrics
        context_metrics.update(SEC_EARNINGS_CONCEPTS.values(), additional_duration_metrics,
                               additional_balance_metrics)
        additional_duration_current_refs = verified_sec_additional_duration_current_refs(view, stock)
        balance_currents = {row['normalized_hash']: row for row in verified_sec_balance_currents(view, stock)}
        balance_priors = {row['normalized_hash']: row for row in verified_sec_balance_comparatives(view, stock)}
    verified_per_share = {row['normalized_hash']: row for row in verified_per_share_fields(view, stock)}
    verified_duration = {row['normalized_hash']: row for row in verified_sec_duration_comparatives(view, stock)}
    fields = [row for row in (*projection.get('fields', ()), *stock.get('reported_absolute_context_fields', ()))
              if row.get('ticker') == view['ticker']
              and row.get('canonical_security_id') == (view.get('valuation_view') or {}).get('security_id')
              and row.get('context_eligible') is True and not row.get('quality_errors')
              and row.get('source_use') == 'ABSOLUTE_CONTEXT_ELIGIBLE'
              and (not row.get('per_share_context') or row.get('normalized_hash') in verified_per_share)
              and (not row.get('reported_duration_comparison') or row.get('normalized_hash') in verified_duration)
              and (row.get('metric') not in additional_duration_metrics
                   or row.get('normalized_hash') in additional_duration_current_refs
                   or row.get('normalized_hash') in verified_duration)
              and (not row.get('reported_balance_current') or row.get('normalized_hash') in balance_currents)
              and (not row.get('reported_balance_comparison') or row.get('normalized_hash') in balance_priors)
              and (row.get('metric') not in additional_balance_metrics
                   or row.get('normalized_hash') in balance_currents
                   or row.get('normalized_hash') in balance_priors)
              and row.get('metric') in context_metrics - compared_metrics - set(reconciled_metrics)
              and number(row.get('value')) is not None and row.get('normalized_hash')
              and (admits is None or admits(row))]
    by_ref = {row['normalized_hash']: row for row in fields}
    # Preserve original current/prior pairing where supplied. A prior
    # number without an admitted pair is not labeled comparable growth.
    groups = {}
    for row in fields:
        if row.get('current_prior_role') == 'current':
            key = (row['metric'], row.get('period_role'), row.get('statement_basis'), row.get('currency'))
            groups.setdefault(key, []).append(row)
    selected = set()
    for group in groups.values():
        latest = max(row.get('period_end') or '' for row in group)
        candidates = [row for row in group if row.get('period_end') == latest]
        if len({(row.get('period_start'), row['value'], row.get('semantic')) for row in candidates}) != 1:
            continue
        chosen = max(candidates, key=lambda row: (row.get('filing_date') or '', row['normalized_hash']))
        selected.add(chosen['normalized_hash'])
    for pair in projection.get('comparison_candidates', ()):
        if pair.get('current_ref') in selected and pair.get('prior_ref') in by_ref:
            selected.add(pair['prior_ref'])
    # Per-share comparative columns have their own latest-filing lineage. They
    # cannot borrow the revenue/income owner's possibly cumulative period.
    own_pairs = {row['per_share_context']['receipt_sha256'] for ref, row in verified_per_share.items()
                 if ref in selected and row['per_share_context']['comparison_status'] == 'SAME_FILING_COMPARISON_AVAILABLE'}
    selected.update(ref for ref, row in verified_per_share.items()
                    if ref in by_ref and row['current_prior_role'] == 'comparative'
                    and row['per_share_context']['receipt_sha256'] in own_pairs)
    selected.update(ref for ref, row in verified_duration.items()
                    if ref in by_ref and row['reported_duration_comparison']['current_ref'] in selected)
    selected.update(ref for ref, row in balance_priors.items()
                    if ref in by_ref and row['reported_balance_comparison']['current_ref'] in selected)
    for ref in sorted(selected):
        row = by_ref[ref]
        if ref != digest({k:v for k,v in row.items() if k != 'normalized_hash'}):
            continue
        keys = ('metric','value','period_start','period_end','period_role','period_kind',
                'current_prior_role','currency','unit','statement_basis','filing_date',
                'source_provider','source_document_id','semantic','formal_state','quality_reason_codes',
                'reported_value_basis','valuation_or_recurring_profit_eligible')
        if row.get('per_share_context'):
            keys += ('source_document_type','provider_issuer_id','occurrence_id','raw_artifact_sha256',
                     'share_basis','valuation_denominator_eligible')
        from app.services.dart_financial_sector import SEC_VERSION
        if row.get('selection_version') == SEC_VERSION:
            keys += ('selection_version',)
        observation = {k: deepcopy(row[k]) for k in keys if k in row}
        if row.get('per_share_context'):
            proof = row['per_share_context']
            observation['reported_per_share_context'] = {k: deepcopy(proof[k]) for k in
                ('contract','receipt_sha256','comparison_status','comparison','share_class_basis','split_adjustment_basis')}
        if row.get('reported_duration_comparison'):
            observation['reported_duration_comparison'] = deepcopy(row['reported_duration_comparison'])
        if ref in balance_currents:
            observation['reported_balance_current'] = {'scope': row['reported_balance_current']['scope']}
        if ref in balance_priors:
            proof = row['reported_balance_comparison']
            observation['reported_balance_comparison'] = dict(scope=proof['scope'], current_ref=proof['current_ref'],
                comparison={k: proof['comparison'][k] for k in ('current_as_of', 'earlier_as_of')},
                valuation_denominator_eligible=False, direction_eligible=False)
        result.append((row, dict(ref_id=ref, as_of=row.get('period_end'),
            kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',
            observation=observation)))
    return result


REPORTED_PER_SHARE_CONTEXT = 'dart-reported-per-share-business-context-v1'


def reported_per_share_observations(view):
    """Place the existing official owner's selected reported EPS in business context.

    The selected source and its official per-share owner are already bound by
    the session. Reuse the same selector used by price diagnostics; no new EPS,
    TTM, denominator qualification or directional proposition is constructed.
    New SEC annual originals are context only; legacy US filing context is unchanged.
    """
    owner = view.get('selected_financial_owner') or {}
    if owner.get('bridge_receipt') or owner.get('monitored_security') != view.get('ticker'):
        return []
    proof = ((view.get('valuation_view') or {}).get('official_per_share') or {}).get('PER') or {}
    # Only new dynamic SEC original-annual evidence extends this context.
    # Existing KR and archived US observations keep their current path.
    if not ((view.get('market') == 'kr' and owner.get('owner_type') == 'direct_opendart'
                and 'annual_references' in proof)
            or (view.get('market') == 'us' and owner.get('owner_type') == 'direct_sec'
                and proof.get('additional_primary_context'))):
        return []
    from app.services.new_buyer_input_owner import _filing_eps_observations
    return [dict(ref_id=row['occurrence_id'], as_of=row['period_end'],
                 kind='REPORTED_EPS_CONTEXT_ONLY', observation=row)
            for row in _filing_eps_observations(proof)]


def with_reported_per_share_context(economic, view):
    """Extend only a new model context, leaving the frozen Source untouched."""
    result = deepcopy(economic)
    rows = reported_per_share_observations(view)
    if rows:
        refs = {row['ref_id'] for row in result.get('observations', ())}
        result.setdefault('observations', []).extend(row for row in rows if row['ref_id'] not in refs)
        result['reported_per_share_context_version'] = REPORTED_PER_SHARE_CONTEXT
        result['reported_per_share_scope'] = (
            'Original reported EPS from the existing official owner. Keep basic/diluted, '
            'ordinary share class, consolidated scope, quarter/cumulative/annual periods '
            'and the current filing comparative distinct. Interpret only the supplied '
            'same-method periods; do not sum or annualize them, infer TTM/FY1 or recurring '
            'EPS, or promote these context refs to directional claims, tier support or '
            'valuation denominator authority. PER_SHARE remains optional when the '
            'reported observations do not support a useful business interpretation.')
    return result


def economic_context(view, context, classification, *, original_rows=None,
                     include_reported_per_share=False):
    """Compact existing, eligible business observations, not additional votes.

    The frozen Source and existing source-use projection own the values. Do
    not promote an absolute/context-only observation to a directional claim,
    and do not copy valuation, chart, audit-only or denied values.
    """
    from app.services.cross_market_decision_engine_service import canonical_fact_statement
    from app.services.new_buyer_base_contract import number
    from app.services.unified_snapshot_contract import digest
    rows = view.get('packet', {}).get('stocks', [])
    if len(rows) != 1 or rows[0].get('ticker') != view['ticker']:
        return dict(observations=[], relationships=[])
    facts = {f['fact_id']: f for f in rows[0].get('fact_catalog', ())}
    permissions = {r['ref_id']: set(r.get('allowed_uses', ())) - set(r.get('prohibited_uses', ()))
                   for r in context['source_use_projection']['source_permissions']}
    filing_rows = filing_observations(view)
    observed = list(filing_rows)
    originals = None if original_rows is None else {r['ref_id']: r for r in original_rows}
    comparison_keys = ('metric','current_value','prior_comparable_value','growth_pct',
        'period_start','period_end','prior_period_start','prior_period_end','period_type',
        'currency','statement_basis','issuer_id','source_ticker','source_receipt',
        'anomaly_cautions','reported_quarter_basis','fiscal_comparability','reported_value_basis')
    for row in context['decision_evidence']:
        ref = row['ref_id']
        uses = permissions.get(ref, set())
        if not uses & {'CONTEXT','OVERALL_DIRECTION'}:
            continue
        source_time = row.get('source_time') or {}
        if originals is not None:
            # Pass B strips source_time from its compact rows; recover only the
            # proof for an unchanged, visible row, not other source-only fields.
            parent = originals.get(ref)
            if parent is None or any(row.get(k) != parent.get(k) for k in ('statement', 'as_of')):
                continue
            source_time = parent.get('source_time') or {}
        fact = facts.get(ref.removeprefix('canonical:')) if ref.startswith('canonical:') else None
        fields = (fact or {}).get('fields', {})
        item = dict(ref_id=ref, as_of=row.get('as_of'))
        if (fact and fact.get('fact_type') == 'earnings_comparison'
                and fact.get('interpretation_eligible') is True
                and row.get('statement') == canonical_fact_statement(fact)
                and source_time.get('canonical_fact_sha256') == digest(fact)
                and number(fields.get('current_value')) is not None
                and number(fields.get('prior_comparable_value')) is not None):
            values = {k: deepcopy(fields[k]) for k in comparison_keys if k in fields}
            # Keep the exact reported amounts; percentage growth is unsuitable
            # for a negative base or a transition through zero.
            if number(values['prior_comparable_value']) <= 0 or number(values['current_value']) < 0:
                values.pop('growth_pct', None)
            item.update(kind='REPORTED_COMPARISON', observation=values)
        elif row.get('financial_context') and row.get('financial_value') is not None:
            item.update(kind='REPORTED_FINANCIAL_CONTEXT_ONLY',
                        observation=dict(value=row['financial_value'], context=deepcopy(row['financial_context'])))
        elif fact and fact.get('fact_type') == 'earnings' and fact.get('prose_eligible') is True:
            if source_time.get('canonical_fact_sha256') != digest(fact):
                continue
            item.update(kind='REPORTED_ABSOLUTE_CONTEXT_ONLY', observation=deepcopy(fields))
        elif ref.startswith('canonical:event:') and 'CONTEXT' in uses:
            # The current RSS owner authenticates a headline, not the contract,
            # forecast or allegation mentioned in it.
            item.update(kind='REPORTED_EVENT_CONTEXT_ONLY', observation=row['statement'])
        else:
            continue
        observed.append(item)
    # The existing selected financial projection also owns absolute context
    # fields, even when they have no comparative directional fact. Use their
    # original normalized_hash references only as economic context. No issuer
    # bridge may transfer a security denominator, and no denied comparison is
    # resurrected through a second source-field projection.
    verified = _verified_cash_flow(view, rows[0])
    observed.extend(model_row for _, model_row in verified)
    verified_cash_flow_refs = {model_row['ref_id'] for _, model_row in verified}
    cash_flow_relations = []
    if verified_cash_flow_refs:
        for relation in rows[0]['reported_cash_flow_context']['relationships']:
            refs = relation['observation_shas']
            if len(set(refs)) == 2 and set(refs) <= verified_cash_flow_refs:
                cash_flow_relations.append({k: v for k, v in relation.items() if k != 'observation_shas'}
                                           | dict(source_refs=list(refs)))
    reconciled_metrics = {row['observation']['metric'] for _, row in verified}
    observed.extend(row for _, row in _absolute_context_rows(view, rows[0], reconciled_metrics=reconciled_metrics))
    # A margin relationship uses two matched original periods, not a new
    # independent bullish/bearish vote. No denominator or period substitution.
    from app.services.dart_financial_sector import has_financial_sector_context
    financial_sector = has_financial_sector_context(observed)
    if financial_sector:
        # Keep every selected reported amount and matched-period relationship;
        # do not present this industrial residual as an economic bridge.
        cash_flow_relations = [r for r in cash_flow_relations
                               if r.get('kind') != 'OPERATING_CASH_FLOW_MINUS_PPE_CASH_ACQUISITION']
    relations = cash_flow_relations
    observed_by_ref = {row['ref_id']: row for row in observed}
    for row in observed:
        prior = row.get('observation', {})
        pair = prior.get('reported_duration_comparison')
        if not pair or pair['current_ref'] not in observed_by_ref:
            continue
        current = observed_by_ref[pair['current_ref']]['observation']
        relations.append(dict(kind='REPORTED_DURATION_COMPARISON_CONTEXT_ONLY', metric=prior['metric'],
            current_value=current['value'], prior_value=prior['value'], unit=prior['unit'],
            source_refs=[pair['current_ref'], row['ref_id']], **deepcopy(pair['comparison']),
            scope='SAME_FILING_CONTEXT_NOT_INDEPENDENT_DIRECTION_OR_VALUATION'))
    per_share_groups = {}
    for observation in observed:
        item = observation['observation']
        proof = item.get('reported_per_share_context')
        if proof and proof['comparison_status'] == 'SAME_FILING_COMPARISON_AVAILABLE':
            per_share_groups.setdefault(proof['receipt_sha256'], {})[item['current_prior_role']] = observation
    for pair in per_share_groups.values():
        if set(pair) != {'current', 'comparative'}:
            continue
        curr, prev = (pair[role]['observation'] for role in ('current', 'comparative'))
        relations.append(dict(kind='REPORTED_PER_SHARE_COMPARISON_CONTEXT_ONLY', metric=curr['metric'],
            current_value=curr['value'], prior_value=prev['value'], share_basis=curr['share_basis'],
            unit=curr['unit'], source_refs=[pair[role]['ref_id'] for role in ('current', 'comparative')],
            **deepcopy(curr['reported_per_share_context']['comparison']),
            scope='SAME_FILING_CONTEXT_NOT_INDEPENDENT_DIRECTION_OR_VALUATION'))
    comparisons = [r for r in observed if r['kind'] == 'REPORTED_COMPARISON']
    revenue = [r for r in comparisons if r['observation']['metric'] == 'revenue']
    operating = [r for r in comparisons if r['observation']['metric'] == 'operating_income']
    if len(revenue) == len(operating) == 1:
        rev, op = revenue[0]['observation'], operating[0]['observation']
        keys = ('period_start','period_end','prior_period_start','prior_period_end',
                'period_type','currency','statement_basis','issuer_id','source_ticker','source_receipt')
        if all(rev.get(k) is not None and rev[k] == op.get(k) for k in keys):
            curr, prev = number(rev['current_value']), number(rev['prior_comparable_value'])
            if curr > 0 and prev > 0:
                a = number(op['current_value']) / curr * 100
                b = number(op['prior_comparable_value']) / prev * 100
                relations.append(dict(kind='OPERATING_MARGIN_COMPARISON',
                    source_refs=[revenue[0]['ref_id'], operating[0]['ref_id']],
                    current_pct=float(a), prior_pct=float(b), change_pp=float(a-b),
                    scope='DERIVED_CONTEXT_NOT_INDEPENDENT_DIRECTION'))
    from app.services.dart_operating_quality import VERSION as DART_ECONOMIC_VERSION, margin_bridge, cash_bridge, table_relationships
    if any(r.get('observation', {}).get('selection_version') == DART_ECONOMIC_VERSION for r in observed):
        if bridge := margin_bridge(observed):
            relations.append(bridge)
        if not financial_sector and (bridge := cash_bridge(observed)):
            relations.append(bridge)
        relations.extend(table_relationships(observed))
    leads = [dict(title=r['title'], published_at=r['published_at'], source_use='HEADLINE_FOLLOWUP_ONLY')
             for r in (view.get('event_view') or {}).get('binding', {}).get('selected', ())
             if r.get('review_scope') == 'HEADLINE_FOLLOWUP_ONLY'
             and r.get('reason') == 'business_relevance_failure' and r.get('published_at')]
    scope = {}
    from app.services.sec_per_share_business_context import verified_limits as verified_per_share_limits
    per_share_limits = verified_per_share_limits(view, rows[0])
    if per_share_limits:
        scope['per_share_context_limits'] = per_share_limits
    if per_share_groups:
        scope['per_share_scope'] = ('Use the current filing\'s basic/diluted EPS and weighted-average shares only '
            'within their linked reported periods. Keep quarter and cumulative columns separate. The latest '
            'filing comparative replaces older vintages, including restated or split-adjusted columns; do not '
            'mix them. Diluted loss-period figures may exclude anti-dilutive securities. Fiscal-week count '
            'differences are disclosed, not normalized. These issuer-wide observations do not qualify a traded '
            'share class, recurring EPS, TTM, FY1, valuation denominator or independent direction.')
    if filing_rows:
        kinds = {r['kind'] for r in filing_rows}
        guidance = []
        if 'REPORTED_OPERATING_CONTEXT_ONLY' in kinds:
            guidance.append('Consolidated reported accounts. Distinguish balances from period results. '
                'Contract balances do not measure backlog. PPE carrying amounts do not measure capex or capacity. '
                'R&D expense is incurred spending. Investment income can be part of the net investment result. '
                'These accounts alone do not establish growth drivers.')
        if kinds & {'REPORTED_SEGMENT_CONTEXT_ONLY', 'FILING_EXCERPT_CONTEXT_ONLY'}:
            guidance.append('Issuer statements are attributed context. Product and segment dimensions '
                'can overlap. Keep each period, unit and classification separate; do not sum dimensions, '
                'infer a security denominator, or convert plans to realized results.')
        if kinds & {'DART_BUSINESS_EXCERPT_CONTEXT_ONLY', 'DART_BUSINESS_METRIC_CONTEXT_ONLY'}:
            guidance.append('DART business disclosures. Attribute explanations, development status, plans and '
                'conditional contract terms to the issuer. Distinguish paid, received and potential amounts. '
                'Interpret reported metrics within their named business, period, unit and table notes. '
                'Service groups can differ from accounting segments. Never sum overlapping scopes. '
                'Undisclosed or pending figures remain unresolved. Excerpts and notes confer no independent numeric authority.')
        if any(r.get('observation', {}).get('disclosure_scope') for r in filing_rows):
            guidance.append('Capital-allocation disclosures: distinguish an announced target or decision from '
                'actual execution. A list title alone does not establish an amount, timetable, or completed '
                'retirement, dividend or deleveraging. A first-page search is not an exhaustive absence finding.')
        scope['filing_scope'] = ' '.join(guidance)
    if any(row.get('observation', {}).get('reported_balance_current')
           or row.get('observation', {}).get('reported_balance_comparison') for row in observed):
        scope['balance_context_scope'] = (
            'Balance observations use literal same-filing point-in-time columns. Earlier balances are not '
            'year-over-year earnings or cash-flow changes. Distinguish dividend payables, current and '
            'noncurrent long-term debt, trade payables and operating leases; liabilities are not all borrowing. '
            'Do not sum overlapping debt categories or treat a declared dividend as a cash payment. '
            'Keep current book values, subsequent payment timing and recurring earnings separate; no '
            'security valuation denominator, price or independent directional authority is created.')
    if verified_cash_flow_refs:
        cash_scope = (' Reconciled cash-flow observations cover the reported consolidated period. Compare only '
            'the linked fiscal periods. Cash paid for PPE is a payment magnitude. Operating cash flow minus '
            'PPE cash acquisition excludes other investments and financing. Its sign does not establish '
            'recurring earnings, valuation, or action.')
        if financial_sector:
            cash_scope = (' Reconciled financial-sector cash-flow observations retain the reported consolidated '
                'periods and source references. Movements of loans, deposits and financial assets/liabilities '
                'must be understood in the operating model. An industrial operating-cash-flow less PPE '
                'residual is not distributable cash or recurring earning power.')
        scope['filing_scope'] = (scope.get('filing_scope', '') + cash_scope).strip()
    if financial_sector:
        scope['filing_scope'] = (scope.get('filing_scope', '') + ' Financial-sector context is identified '
            'only by selected source observations. Distinguish parent and bank subsidiary, signed '
            'credit losses and exact period labels; do not infer missing recurrence or valuation.').strip()
    frozen_classification = {k: deepcopy(classification[k]) for k in ('archetype', 'valuation_regime_tier')
                             if k in classification}
    result = dict(observations=observed, relationships=relations,
                **({'unverified_headlines_to_check': leads[:2]} if leads else {}),
                **scope,
                classification=frozen_classification)
    if include_reported_per_share:
        result = with_reported_per_share_context(result, view)
    refs = classification.get('archetype_context_refs') or []
    if refs and set(refs) <= {r['ref_id'] for r in result['observations']}:
        result['classification']['archetype_context_refs'] = list(refs)
    return result


REPORTED_ECONOMIC_REVIEW_PROMPT = (
    'For a material improvement or deterioration, use a supplied matched period/value/unit pair where relevant, '
    'attribute the stated cause to its filing, and explain the strongest contrary fact and a durability check. '
    'Use only evidence relevant to the conclusion; do not recite every figure. No support means unresolved, not '
    'confirmed. Context-only refs cannot independently support direction, valuation or a denominator. For mergers '
    'separate completion, actual consolidation, pro forma, explicitly reported organic basis, realized vs expected '
    'synergies, and incurred vs estimated integration costs. Do not quantify an unproven effect.'
)


def reported_economic_review(economic):
    """Index already visible context refs without changing any role or number."""
    from app.services.reported_filing_context import merger_passage_scope

    observed = {row['ref_id']: row for row in economic.get('observations', ())}
    metrics = ('operating_cash_flow', 'revenue', 'operating_income', 'gross_profit',
               'owners_parent_net_income', 'net_income', 'ppe_capex_cash_outflow')
    candidates = {}
    for observation in observed.values():
        if observation.get('kind') == 'REPORTED_COMPARISON':
            metric = observation['observation'].get('metric')
            if metric in metrics:
                candidates.setdefault(metric, [observation['ref_id']])
    for relation in economic.get('relationships', ()):
        if relation.get('kind') != 'REPORTED_DURATION_COMPARISON_CONTEXT_ONLY':
            continue
        metric = {'operating_cashflow': 'operating_cash_flow'}.get(relation.get('metric'), relation.get('metric'))
        refs = relation.get('source_refs', ())
        if (metric in metrics and len(refs) == 2 and len(set(refs)) == 2
                and all(ref in observed and observed[ref].get('kind') == 'REPORTED_ABSOLUTE_CONTEXT_ONLY'
                        for ref in refs)):
            candidates.setdefault(metric, list(refs))
    causes, merger = {}, {}
    for ref, row in observed.items():
        if row.get('kind') != 'FILING_EXCERPT_CONTEXT_ONLY':
            continue
        note = row['observation']
        if (note.get('classification') == 'MANAGEMENT_EXPLANATION'
                and note.get('excerpt_format') == 'SOURCE_PASSAGE'):
            for topic in ('cash', 'operating_cost_drivers', 'operations'):
                if topic in note.get('evidence_topics', ()):
                    causes.setdefault(topic, ref)
        if scope := merger_passage_scope(note):
            merger.setdefault(scope, ref)
    return {key: val for key, val in (
        ('comparison_refs', {metric: candidates[metric] for metric in metrics if metric in candidates}),
        ('issuer_explanation_refs_not_causal_proof', causes),
        ('merger_passage_refs_not_quantified', merger)) if val}


def b_input(view, cat, sub, chain, classification, capability, *, business_assessment=None,
            current_diagnostic_details=False, include_reported_per_share=False):
    range_subject, entries, exclusions = eligible_range_inputs(sub, cat["entry_catalog"], chain)
    valuation = valuation_policy(range_subject, classification, sub["security_valuation_basis_state"],
        historical_context_only=view.get('contract') == 'fresh-financial-stock-owner-v1')
    valuation["source_use_exclusions"] = exclusions
    common = dict(catalog=cat, source_use_view=chain["projection"], source_use_binding=chain["binding"],
        source_use_expectation=chain["expectation"], source_generation_id=chain["source_generation_id"],
        execution_generation_id=chain["execution_generation_id"], require_source_use=True)
    ctx = build_pass_b_subject_context(context=owner.m12db._source_context(view["ticker"], sub),
        ticker=view["ticker"], pass_a=classification, policy_option=valuation["option"], **common)
    common.pop("require_source_use")
    transform = validate_pass_b_transformation(context=ctx, raw_source_metadata=sub["decision_evidence"], **common)
    c._require(transform["status"] == "PASS", "pass_b_transformation_failed")
    ctx.update(r2_policy_capability=capability, r2_valuation=valuation, r2_eligible_range_catalog=entries)
    ctx, entries = restrict_entry_candidates(ctx, entries, ticker=view['ticker'],
        security_id=(view.get('valuation_view') or {}).get('security_id'),
        source_generation_id=chain['source_generation_id'])
    stocks = (view.get('packet') or {}).get('stocks', [])
    if len(stocks) == 1 and stocks[0].get('ticker') == view['ticker']:
        structure = stocks[0].get('chart_context', {}).get('structure', {})
        v3 = structure.get('price_structure_v3') or {}
        if (v3.get('ticker') == view['ticker'] and v3.get('eligible_for_b2_timing') is False
                and not structure.get('nearest_supports') and v3.get('zones')):
            ctx['reference_only_support_reason'] = 'NO_QUALIFIED_STRUCTURE_V3_REFERENCE_ONLY'
    native = native_technical_context(view, ctx)
    if native is not None:
        ctx['native_technical_context'] = native
        # The complete basis checks were already executed. The model does not
        # need duplicate audit digests for each candidate in three lists.
        # B2 recomputes the same basis from the unchanged source evidence.
        for rows in (entries['tactical_candidates'], ctx['tactical_candidates'],
                     ctx['r2_eligible_range_catalog']['tactical_candidates'],
                     ctx['entry_candidate_diagnostics']):
            for row in rows:
                row.pop('basis_proofs', None)
    if view.get('contract') == 'fresh-financial-stock-owner-v1':
        from app.services.new_buyer_input_owner import official_price_diagnostics
        ctx['official_price_diagnostics'] = official_price_diagnostics(view, sub,
            current_diagnostic_details=current_diagnostic_details)
        economic = economic_context(view, ctx, classification, original_rows=sub['decision_evidence'],
                                    include_reported_per_share=include_reported_per_share)
        if business_assessment is not None:
            economic['business_assessment'] = c.policy.visible_business_assessment(
                business_assessment, {r['ref_id'] for r in economic['observations']})
        ctx['economic_context'] = economic
    return ctx, entries, valuation
