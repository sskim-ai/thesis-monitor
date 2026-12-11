"""Opt-in current-multiple inputs for the integrated analysis topology.

This is a working-input projection, never a Source or acceptance rewrite.  Old
requests without the explicit policy retain their historical valuation path.
Financial reporting history, technical prices and independent FY1/book methods
are separate inputs and are deliberately not removed here.
"""
from copy import deepcopy


CURRENT_ONLY = 'CURRENT_MULTIPLES_ONLY_V1'
HISTORICAL_METHODS = frozenset({
    'HISTORICAL_TRAILING_PE_QUANTILE', 'HISTORICAL_PB_QUANTILE',
    'FORWARD_BOOK_HISTORICAL_PB', 'FORWARD_EPS_HISTORICAL_TRAILING_PE',
})
CURRENT_DENOMINATOR_REASON_LABELS = {
    'MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY': '복수 주식 종류의 보통주 귀속 자본 배분 미확정',
    'FOUR_REPORTED_STANDALONE_QUARTERS_INCOMPLETE': 'TTM을 구성할 개별 분기 EPS 네 개 미확보',
    'SOURCE_USE_RESTRICTED': '현재 분모 근거의 사용 범위 제한',
    'DART_FY_CROSS_FILING_BASIS_UNRESOLVED': '연간 공시와 현재 공시의 TTM 연결 기준 미확정',
    'DART_FY_ORDINARY_EARNINGS_OR_WEIGHTS_UNRESOLVED': '연간 보통주 이익·가중평균 주식수 미확정',
    'DART_VERIFIED_PRIOR_ANNUAL_OR_SAME_FILING_OPERANDS_MISSING': 'TTM 연결에 필요한 연간·동기 공시 피연산자 미확보',
    'COMMON_CLASS_EQUITY_NOT_UNIQUELY_REPORTED_AT_INSTANT': '해당 시점 보통주 귀속 자본 미확정',
    'END_ORDINARY_SHARES_NOT_UNIQUELY_REPORTED_AT_INSTANT': '해당 시점 보통주 유통주식수 미확정',
    'COMMON_EQUITY_CFS_ACCOUNT_NOT_RECONCILED': '공통 기준의 연결 자본 계정 대조 미완료',
    'OTHER_EQUITY_CLAIM_ALLOCATION_UNRESOLVED': '기타 자본 청구권 배분 미확정',
    'INCONSISTENT_REPORTED_END_SHARE_COUNTS': '기말 주식수 원표 상충',
    'CONFLICTING_SAME_INSTANT_COMMON_BOOK_OPERANDS': '동일 시점 장부가 피연산자 상충',
    'TRADED_ORDINARY_SECURITY_UNRESOLVED': '거래 보통주와 공시 주식 기준 미확정',
}


def history_enabled(context):
    """Missing markers mean the frozen legacy behavior, never an implicit opt-in."""
    return context.get('valuation_history_policy') != CURRENT_ONLY


def without_historical_candidates(rows):
    """Filter only the named historical multiple families; keep other methods."""
    return [deepcopy(row) for row in rows
            if row.get('method_family') not in HISTORICAL_METHODS]


def _current_diagnostic(row):
    result = deepcopy(row)
    for key in ('history_status', 'history_observations', 'archive_history_sample',
                'arithmetic_count', 'selectable_count'):
        result.pop(key, None)
    # Mixed legacy reasons cannot establish a current denominator failure.
    # The separately bound current reasons are authoritative when present.
    if row.get('diagnostic_version') == 'official-current-denominator-diagnostic-v1':
        result['reasons'] = deepcopy(row.get('current_reasons') or [])
    elif 'reasons' in result:
        result['reasons'] = [reason for reason in result['reasons']
                             if 'HISTORICAL' not in reason and 'HISTORY' not in reason]
    return result


def current_only_projection(context):
    """Explicitly select the new policy on an unsealed input copy.

    Call before the new request/schema/hash is built.  Do not apply to a saved
    request or pass it off as that request's original input.  The B range owner
    should first receive ``without_historical_candidates`` so its own normal
    transformation remains the authority for all surviving candidate numbers.
    """
    result = deepcopy(context)
    result['valuation_history_policy'] = CURRENT_ONLY
    for key in ('historical_price_context', 'historical_valuation_reference',
                'retained_multiple_history', 'historical_pe_statistics', 'historical_pb_statistics'):
        result.pop(key, None)
    if isinstance(result.get('provider_reference_context'), dict):
        # The direct provider observations remain exact; an empty list retains
        # the provider envelope shape without manufacturing an unavailable state.
        result['provider_reference_context']['history'] = []
    if isinstance(result.get('official_price_diagnostics'), dict):
        result['official_price_diagnostics'] = {
            method: _current_diagnostic(row)
            for method, row in result['official_price_diagnostics'].items()}
    if isinstance(result.get('economic_price_diagnostics'), dict):
        old = result['economic_price_diagnostics']
        result['economic_price_diagnostics'] = {
            origin: {method: _current_diagnostic(row) for method, row in old.get(origin, {}).items()}
            for origin in ('official', 'provider')}
    for key in ('fundamental_candidates',):
        if isinstance(result.get(key), list):
            result[key] = without_historical_candidates(result[key])
    if isinstance(result.get('r2_eligible_range_catalog'), dict):
        catalog = result['r2_eligible_range_catalog']
        if 'fundamental_candidates' in catalog:
            catalog['fundamental_candidates'] = without_historical_candidates(catalog['fundamental_candidates'])
    return result


def current_denominator_lines(projection, *, investor_clarity=False):
    """Describe today's actual denominator limits without history-gap wording."""
    result = []
    states = projection.get('current_denominator_diagnostics') or {}
    for family, metric in (('PER', 'EPS'), ('PBR', 'BPS')):
        state = states.get(family) or {}
        status = state.get('status')
        facts = []
        if status == 'NONPOSITIVE':
            facts.append('비양수')
        elif status == 'MISSING':
            facts.append('미확보')
        elif status and status != 'QUALIFIED':
            facts.append('기준 미확정')
        for reason in state.get('current_reasons') or ():
            # Preserve unknown current owner codes; never translate them into a
            # historical or company-quality assertion by guess.
            if investor_clarity:
                from app.services.investor_display import reason_label
                facts.append(reason_label(reason))
            else:
                facts.append(CURRENT_DENOMINATOR_REASON_LABELS.get(reason, reason))
        if state.get('quote_comparable') is False:
            facts.append('현재 가격·주식 기준 비교 제한')
        if facts:
            result.append(f'현재 공시 {metric} · ' + ' · '.join(dict.fromkeys(facts)))
    return result
