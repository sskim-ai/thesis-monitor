"""Describe an opening's existing collection decisions without performing I/O.

Logical reads, captured HTTP attempts, and saved observations are deliberately
separate. A retained quote or a zero-attempt opening is not a successful fresh
provider check.
"""

from datetime import date, datetime

CONTRACT = 'PREOPEN_COLLECTION_REPORT_V1'


def opening_query_time(row):
    """Keep only a quote query marker. Receipt arrival and retained reads do not count."""
    stamp = row.get('queried_at')
    capture = row.get('http_capture') or {}
    if (row.get('topic') != 'quotes' or not isinstance(row.get('ticker'), str)
            or not row['ticker'].strip() or not isinstance(stamp, str)
            or row.get('status') in ('NOT_QUERIED', 'DISABLED', 'SAVED')
            or row.get('reason') == 'RETAINED_TRADE'
            or row.get('evidence_class') in ('SYNTHETIC_CONTRACT_FIXTURE', 'PROVIDER_RETAINED')
            or (row.get('transport') != 'WEBSOCKET'
                and (not isinstance(capture, dict) or capture.get('status') == 'NO_REQUEST'))
            or (row.get('transport') == 'REST'
                and (capture.get('status') != 'ATTEMPTED' or not capture.get('attempts')))):
        return None
    try:
        if len(stamp) == 10:  # Historical coverage can have a calendar date only.
            return stamp if date.fromisoformat(stamp).isoformat() == stamp else None
        if len(stamp) > 40 or stamp[10:11] not in ('T', ' ') or datetime.fromisoformat(stamp).utcoffset() is None:
            return None
    except ValueError:
        return None
    return stamp


def opening_quote_scope(coverage):
    """Report dispatch and retained observations separately; no price authority."""
    rows = [row for row in coverage if row.get('topic') == 'quotes']
    route_missing = any(row.get('provider') == 'premarket'
                        and row.get('status') == 'NOT_QUERIED'
                        and row.get('reason') == 'ELIGIBLE_SOURCE_UNVERIFIED'
                        for row in rows)
    queried = {row['ticker'] for row in rows if opening_query_time(row)}
    if route_missing and not queried:
        return 'NOT_REQUESTED_UNVERIFIED_SOURCE'
    if queried:
        return 'REQUESTED'
    # An interrupted collector is not equivalent to a proven zero-request scope.
    if any(row.get('reason') == 'OPENING_REST_COLLECTOR_UNCONFIRMED' for row in rows):
        return 'NOT_ESTABLISHED'
    if any(row.get('transport') == 'REST' and row.get('status') in
           {'NOT_QUERIED', 'DISABLED', 'UNAVAILABLE', 'TIMEOUT'}
           and isinstance(row.get('http_capture'), dict)
           and row['http_capture'].get('status') == 'NO_REQUEST' for row in rows):
        return 'NOT_REQUESTED'
    return 'NOT_ESTABLISHED'


def opening_quote_scope_note(coverage):
    scope = opening_quote_scope(coverage)
    if scope == 'NOT_REQUESTED_UNVERIFIED_SOURCE':
        return '장전 주식 시세 자동 요청 미실행 · 적격 수집 경로 미연결 · 새 완료봉 수집 아님'
    if scope == 'NOT_REQUESTED':
        return '장전 주식 시세 자동 요청 미실행 · 조회 조건·잔여 시간 또는 계정 검증 제한 · 새 완료봉 수집 아님'
    if scope == 'NOT_ESTABLISHED' and any(row.get('reason') == 'OPENING_REST_COLLECTOR_UNCONFIRMED'
                                             for row in coverage):
        return '장전 주식 시세 조회 결과 미확인 · 수집 상태 미확정'
    return None


def opening_quote_report_line(coverage, tickers):
    """Count covered subjects once. Quote acceptance belongs to assess_stock."""
    roster = {ticker for ticker in tickers if ticker}
    rows = [row for row in coverage if row.get('topic') == 'quotes'
            and (not row.get('ticker') or row['ticker'] in roster)]
    note = opening_quote_scope_note(rows)
    if note:
        return note + (f' · 요청 0/{len(roster)}종목' if roster and
                       opening_quote_scope(rows) != 'NOT_ESTABLISHED' else '')
    requested = {}
    for row in rows:
        if not opening_query_time(row):
            continue
        status, reason = row.get('status'), row.get('reason')
        if status == 'OBSERVED':
            outcome = 'observed'
        elif status == 'NO_TRADE' or reason == 'NO_TRADE':
            outcome = '무체결'
        elif status == 'STALE' or reason in ('STALE', 'WRONG_SESSION', 'TRADE_OUTSIDE_OPENING_OR_STALE'):
            outcome = '시각·세션 제한'
        elif status in ('TIMEOUT', 'FAILED', 'ERROR', 'DENIED') or reason in ('TIMEOUT', 'PERMISSION_DENIED'):
            outcome = '요청 오류'
        else:
            outcome = '결과 미확인'
        requested.setdefault(row['ticker'], set()).add(outcome)
    if not requested:
        return None
    parts = [f'장전 주식 시세 요청 {len(requested)}/{len(roster)}종목']
    observed = sum(items == {'observed'} for items in requested.values())
    if observed and any(row.get('transport') == 'REST' for row in rows):
        parts.append(f'실체결 응답 {observed}종목')
    for label in ('무체결', '시각·세션 제한', '요청 오류', '결과 미확인'):
        total = sum(items == {label} for items in requested.values())
        if total:
            parts.append(f'{label} {total}종목')
    mixed = sum(len(items) > 1 for items in requested.values())
    if mixed:
        parts.append(f'복수 결과 {mixed}종목')
    if any(row.get('reason') == 'OPENING_REST_COLLECTOR_UNCONFIRMED' for row in rows):
        parts.append('나머지 요청 상태 미확정')
    return ' · '.join(parts)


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
    unconfirmed = result.get('_opening_quote_attempts_unconfirmed') is True
    captured = len(attempts) + night_attempts if capture_complete and not unconfirmed else None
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
        http_count_status=('OPENING_QUOTE_OUTCOME_UNCONFIRMED' if unconfirmed else
                           'CAPTURED' if capture_complete else 'CAPTURE_NOT_CONFIGURED'),
        saved_coverage_count=sum(row.get('status') == 'SAVED' for row in coverage),
        queried_coverage_count=sum(bool(row.get('queried_at')) for row in coverage),
        unchecked_coverage_count=sum(row.get('status') in {
            'DISABLED', 'NOT_QUERIED', 'UNAVAILABLE', 'TIMEOUT', 'LOCK_BUSY'} for row in coverage),
        zero_http_reasons=list(dict.fromkeys(reasons)) if captured == 0 else [],
    )


def opening_event_note(coverage, total, *, prior_unknown=False, identity_only=False):
    """Describe what is known, without treating absent markers as zero requests."""
    if prior_unknown:
        return '공시·뉴스 조회 결과 미확인 · 수집 중단 후 보존 자료 사용'
    rows = [r for r in coverage if r.get('topic') in ('filings', 'news')]
    if (rows and {r['topic'] for r in rows} == {'filings', 'news'}
            and all(r.get('status') == 'NOT_QUERIED' and r.get('reason') == 'LOOKUP_ROSTER_EMPTY'
                    and not r.get('ticker') for r in rows)):
        scope = f' 0/{total}종목' if total else ''
        return f'공시·뉴스 미조회{scope} · 조회 대상 확인 불가, 신규 여부 미확인'
    if identity_only:
        return '종목 식별정보만 복구 · 직전 조회 기준이 없어 공시·뉴스 신규 여부 미확인'
    return None


def opening_reference_only(document):
    if document.get('kind') != 'preopen' or not document.get('completed'):
        return False
    if document.get('expected_base_session'):
        return document['expected_base_session'] != document['completed']
    # Retained documents may predate the explicit expected-session field.
    states = [(s.get('opening_assessment') or {}).get('base_is_current')
              for s in document.get('stocks') or [] if s.get('status') != 'NO_BASE_ANALYSIS']
    return bool(states) and all(state is False for state in states)


def report_event_note(document):
    return opening_event_note(document.get('opening_coverage') or [], len(document.get('stocks') or []),
        prior_unknown=document.get('prior_collector_unknown') is True, identity_only=document.get('identity_only') is True)
