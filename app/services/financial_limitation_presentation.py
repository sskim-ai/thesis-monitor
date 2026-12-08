"""Explain an existing financial limitation without changing its eligibility."""


def project(source):
    if source.get('financial_state', {}).get('status') != 'STALE_REPORTED_FINANCIAL_LIMITATION':
        return None
    from app.services.reported_financial_limitation import bound_quality

    receipt = bound_quality(source['projection'], source['quality_view'])
    if receipt is None:
        raise ValueError('financial_limitation_presentation_missing_bound_receipt')
    return {key: receipt[key] for key in (
        'reason', 'selected_period', 'filing_date', 'market_date', 'age_days',
        'cadence_days', 'receipt_sha256')}


def limitation_lines(view, *, compact=False):
    """Dates and age are receipt metadata, never current financial amounts."""
    period = f"보고기간 말 {view['selected_period']} · 공시일 {view['filing_date']}"
    age = f"{view['market_date']} 현지 기준 보고기간 말로부터 {view['age_days']}일 경과 · 최신성 기준 {view['cadence_days']}일"
    if compact:
        return [f'재무자료 최신성 제한 · {period} · {age}']
    return [f'재무자료 최신성 제한 · {period}', age,
            '이 기간의 재무 수치는 현재 사업 방향과 공식 가치평가 분모에서 제외했습니다.']
