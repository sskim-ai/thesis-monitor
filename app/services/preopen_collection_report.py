"""Describe an opening's existing collection decisions without performing I/O.

Logical reads, captured HTTP attempts, and saved observations are deliberately
separate. A retained quote or a zero-attempt opening is not a successful fresh
provider check.
"""

CONTRACT = 'PREOPEN_COLLECTION_REPORT_V1'


def opening_quote_scope(coverage):
    """Report dispatch and retained observations separately; no price authority."""
    rows = [row for row in coverage if row.get('topic') == 'quotes']
    route_missing = any(row.get('provider') == 'premarket'
                        and row.get('status') == 'NOT_QUERIED'
                        and row.get('reason') == 'ELIGIBLE_SOURCE_UNVERIFIED'
                        for row in rows)
    queried = {row['ticker'] for row in rows if row.get('ticker') and row.get('queried_at')}
    if route_missing and not queried:
        return 'NOT_REQUESTED_UNVERIFIED_SOURCE'
    if queried:
        return 'REQUESTED'
    return 'NOT_ESTABLISHED'


def opening_quote_scope_note(coverage):
    if opening_quote_scope(coverage) == 'NOT_REQUESTED_UNVERIFIED_SOURCE':
        return '장전 주식 시세 자동 요청 미실행 · 적격 수집 경로 미연결 · 새 완료봉 수집 아님'
    return None


def collection_report(market, result, *, network_requested, network_client_ready,
                      capture_configured, roster_count, identity_count):
    coverage = result.get('coverage', ())
    attempts = [attempt for row in coverage
                for attempt in row.get('http_capture', {}).get('attempts', ())]
    night = result.get('night_futures', {})
    night_attempts = night.get('physical_http', 0)
    # Without capture, a logical read may have made zero, one, or multiple HTTP
    # requests. Never present its count as a verified transport count.
    logical = dict(result.get('requests', {}))
    capture_complete = capture_configured or not network_requested or (
        not network_client_ready and not logical)
    captured = len(attempts) + night_attempts if capture_complete else None
    reasons = []
    if not network_requested:
        reasons.append('NETWORK_NOT_REQUESTED')
    elif not network_client_ready:
        reasons.append('NETWORK_CLIENT_UNAVAILABLE')
    if not roster_count:
        reasons.append('LOOKUP_ROSTER_EMPTY')
    elif not identity_count:
        reasons.append('LOOKUP_IDENTITIES_UNAVAILABLE')
    if market == 'us':
        reasons.extend(('US_MARKET_RETAINED_ONLY', 'US_NIGHT_RETAINED_ONLY'))
    if not sum(logical.values()):
        reasons.extend(sorted({row['reason'] for row in coverage if row.get('reason')}))
        if any(row.get('status') == 'TIMEOUT' for row in coverage):
            reasons.append('COLLECTION_DEADLINE_REACHED')
        if any(row.get('status') == 'SAVED' for row in coverage):
            reasons.append('RETAINED_OBSERVATIONS_USED')
    return dict(
        contract=CONTRACT, market=market,
        network_requested=bool(network_requested), network_client_ready=bool(network_client_ready),
        capture_configured=bool(capture_configured), lookup_roster_count=roster_count,
        verified_identity_count=identity_count,
        market_read_policy=('RETAINED_KR_MARKET_ONLY' if market == 'us' else
                            'RETAINED_OR_EXISTING_US_ETF_FRED_ECOS'),
        night_read_policy='RETAINED_ONLY' if market == 'us' else 'EXISTING_KR_NIGHT_POLICY',
        issuer_read_policy='SEC_AND_GOOGLE' if market == 'us' else 'DART_AND_NAVER',
        opening_quote_collection_status=opening_quote_scope(coverage),
        logical_read_attempts=logical,
        captured_http_attempts=captured,
        http_count_status='CAPTURED' if capture_complete else 'CAPTURE_NOT_CONFIGURED',
        saved_coverage_count=sum(row.get('status') == 'SAVED' for row in coverage),
        queried_coverage_count=sum(bool(row.get('queried_at')) for row in coverage),
        unchecked_coverage_count=sum(row.get('status') in {
            'DISABLED', 'NOT_QUERIED', 'UNAVAILABLE', 'TIMEOUT', 'LOCK_BUSY'} for row in coverage),
        zero_http_reasons=list(dict.fromkeys(reasons)) if captured == 0 else [],
    )
