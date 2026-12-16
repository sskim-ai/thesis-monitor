"""Investor-facing labels for new presentations of already accepted decisions.

These helpers only name existing axes and reasons. They do not alter the
underlying decision, Source eligibility, valuation or entry calculations.
"""

DISPLAY_REVISION = 'investor-clarity-20261211'
REFINED_DISPLAY_REVISION = 'investor-clarity-20261212-f01-f03'
FINAL_DISPLAY_REVISION = 'investor-clarity-20261212-f01-f06'
METHOD_REVIEW_DISPLAY_REVISION = 'investor-clarity-20261213-p3-method-review'
COMPARATIVE_DISPLAY_REVISION = 'investor-clarity-20261215-comparisons'
WAVE_DISPLAY_REVISION = 'investor-clarity-20261216-wave-history'
COMPARATIVE_REVISIONS = (COMPARATIVE_DISPLAY_REVISION, WAVE_DISPLAY_REVISION)
FINAL_DISPLAY_REVISIONS = (FINAL_DISPLAY_REVISION, METHOD_REVIEW_DISPLAY_REVISION, *COMPARATIVE_REVISIONS)
REFINED_DISPLAY_REVISIONS = (REFINED_DISPLAY_REVISION, *FINAL_DISPLAY_REVISIONS)
INVESTOR_DISPLAY_REVISIONS = (DISPLAY_REVISION, *REFINED_DISPLAY_REVISIONS)

AXIS_LABELS = {
    'overall': '기업 방향',
    'valuation': '현재 가격 경제성',
    'new_buyer': '경제적 신규 매력',
    'action': '현재 진입 행동',
    'holder': '기업 기준 보유',
}

VALUATION_LABELS = {
    'SUPPORTIVE': '지지', 'NEUTRAL': '중립',
    'BURDENSOME': '부담', 'UNRESOLVED': '미확정',
}
NEW_BUYER_LABELS = {
    'ATTRACTIVE': 'ATTRACTIVE · 매력 있음',
    'WAIT': 'WAIT · 매력 확인 대기',
    'AVOID': 'AVOID · 신규 투자 매력 제한',
}

REASON_LABELS = {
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
    'KIS_REGULAR_DAILY_AND_KIWOOM_RAW_WEEK_OHLC_CONFLICT': 'KIS 일봉과 키움 비조정 주봉의 가격 상충',
    'END_COMMON_OUTSTANDING_OR_ISSUED_LESS_TREASURY_UNRESOLVED': '기말 보통주 수 또는 자사주 차감 기준 미확정',
}


def reason_label(code, fallback=None):
    """Retain an unknown owner's diagnosis rather than inventing its meaning."""
    if code in REASON_LABELS:
        return REASON_LABELS[code]
    if fallback is not None:
        return fallback
    return f'세부 기준 확인 필요 (진단 코드: {code})'


def comparison_limit_text(value):
    """Keep material coverage limits; leave selection counts in their audit owner.

    The unchanged coverage object and the original full audit renderer remain
    available to evidence readers. A clean selection audit adds no investor row.
    """
    from app.services.dart_batch2_context import verify_comparison_coverage

    verify_comparison_coverage(value)
    lines = []
    if value['exclusion_reasons']:
        lines.append('일부 비교 적격 자료는 입력 크기 한도로 분석에 포함되지 않았습니다. '
                     '누락 내용을 추정하거나 0으로 가정하지 않습니다.')
    comparison_gaps = {'UNPAIRED_OR_AMBIGUOUS_PERIOD_GROUP', 'PRIOR_YEAR_PERIOD_UNMATCHED',
                       'COMPARABLE_MEASURE_OR_MEMBER_UNAVAILABLE', 'COMPARABLE_CASH_ROWS_UNAVAILABLE'}
    if comparison_gaps.intersection(value['period_candidate_exclusion_reasons']):
        lines.append('일부 자료는 대응 기간·계정·부문의 비교 기준을 확정하지 못해 비교에 사용하지 않았습니다.')
    if value['comparison_proof_status'] == 'UNAVAILABLE':
        lines.append('연결 재무제표에서 이 비교표에 필요한 기간·계정 대조 근거를 확정하지 못했습니다.')
    return '\n'.join(lines)
