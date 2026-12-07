"""Bound, descriptive source limitations for newly constructed B2 requests.

Execution completion and source coverage are different dimensions. This owner
does not repair bars, recalculate indicators, or grant any valuation permission.
Requests without the explicit marker keep their original rendering and hashes.
"""
from app.services.unified_snapshot_contract import digest

CONTRACT = 'source-quality-presentation-v1'
CONTRACT_V2 = 'source-quality-presentation-v2'
_LABELS = {'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}


def project(context, *, contract=CONTRACT):
    if contract not in (CONTRACT, CONTRACT_V2):
        raise ValueError('source_quality_contract_unknown')
    native = context.get('native_technical_context')
    technical = None
    if native is not None:
        periods = []
        for timeframe in _LABELS:
            row = native.get('periods', {}).get(timeframe)
            if row is None:
                continue
            refs = row.get('evidence_refs') or {}
            periods.append(dict(timeframe=timeframe, status=row['status'],
                reasons=list(row.get('reasons', ())), source_sha256=row.get('source_hash'),
                as_of=row.get('as_of'), indicator_count=len(row.get('indicators', {})),
                usable_indicator_count=len(refs),
                withheld_indicator_count=sum(value is None for value in row.get('indicators', {}).values())))
            if contract == CONTRACT_V2:
                periods[-1]['completed_row_count'] = row.get('completed_row_count')
                periods[-1]['calculation_row_count'] = row.get('calculation_row_count')
                periods[-1]['unavailable_indicators'] = {
                    field: row.get('indicator_quality', {}).get(field, 'UNAVAILABLE_FOR_MONITORING')
                    for field in row.get('indicators', {}) if field not in refs}
        technical = dict(input_sha256=digest(native), periods=periods,
            price_structure_available=bool(context.get('technical_structure_context')),
            price_structure_sha256=digest(context.get('technical_structure_context', [])))
    qualification = ((context.get('provider_reference_context') or {}).get('economic_qualification')
                     or context.get('provider_valuation_economic_qualification'))
    result = dict(contract=contract, ticker=context['ticker'], source_generation=context['source_generation'],
        technical=technical, valuation_qualification_sha256=digest(qualification) if qualification else None)
    return dict(**result, sha256=digest(result))


def attach(context):
    context['source_quality_context'] = project(context, contract=CONTRACT_V2)


def verify(context):
    value = context.get('source_quality_context')
    if value is not None and (not isinstance(value, dict) or value != project(context, contract=value.get('contract'))):
        raise ValueError('source_quality_context_changed')
    return value


def verify_projection(value, *, ticker):
    if (not isinstance(value, dict) or value.get('contract') not in (CONTRACT, CONTRACT_V2)
            or value.get('ticker') != ticker
            or value.get('sha256') != digest({k: v for k, v in value.items() if k != 'sha256'})):
        raise ValueError('source_quality_summary_changed')


def limitation_periods(value):
    return [row for row in (value.get('technical') or {}).get('periods', ())
            if row['status'] != 'AVAILABLE' or not row['usable_indicator_count']
            or (value.get('contract') == CONTRACT_V2
                and row['usable_indicator_count'] < row['indicator_count'])]


def presentation_lines(value):
    technical = value.get('technical') or {}
    limited = limitation_periods(value)
    if not limited:
        return []
    lines = []
    invalid = [row for row in limited if row['status'] == 'INVALID']
    unavailable = [row for row in limited if row['status'] != 'INVALID'
                   and (row['status'] != 'AVAILABLE' or not row['usable_indicator_count'])]
    partial = [row for row in limited if row['status'] == 'AVAILABLE' and row['usable_indicator_count']]
    if invalid:
        labels = '·'.join(_LABELS[row['timeframe']] for row in invalid)
        source_invalid = any('NATIVE_INDICATOR_SOURCE_ROWS_INVALID' in row['reasons'] for row in invalid)
        lines.append(f"자료 제한 · {labels} 지표는 " +
            ('원본 가격 자료의 오류로 사용하지 않습니다.' if source_invalid else '원본 검증을 통과하지 못해 사용하지 않습니다.'))
    if unavailable:
        labels = '·'.join(_LABELS[row['timeframe']] for row in unavailable)
        lines.append(f'자료 제한 · {labels}의 적격 기술지표를 확보하지 못했습니다.')
    for row in partial:
        label = _LABELS[row['timeframe']]
        names = ', '.join(sorted(row.get('unavailable_indicators', {})))
        lines.append(f"자료 제한 · {label} 적격 지표 {row['usable_indicator_count']}/{row['indicator_count']}개"
            + (f" · 미산출/사용 제한: {names}" if names else '')
            + (f" · 완료봉 {row['completed_row_count']}개" if row.get('completed_row_count') is not None else '')
            + '. 해당 지표만 사용 제한하며 나머지 적격 지표는 유지합니다.')
    available = [row for row in technical.get('periods', ())
                 if row['status'] == 'AVAILABLE' and row['usable_indicator_count']]
    remaining = ['·'.join(_LABELS[row['timeframe']] for row in available) + '의 제공된 적격 지표'] if available else []
    if technical.get('price_structure_available'):
        remaining.append('별도 수락된 가격 구조')
    if remaining:
        lines.append('사용 범위 · ' + '와 '.join(remaining) + '는 각 근거 범위에서 참고합니다.')
    return lines


PROMPT = '''The source_quality_context describes source availability independently of execution
completion and investment opinion. Invalid or unavailable native periods supply
no indicator evidence. Do not infer daily or weekly momentum from monthly data.
Independently supplied qualified price-structure evidence retains its own scope.
The renderer will disclose these source limits; explain only the actual material
interpretive gap in your qualitative reason. A successful run does not prove
complete news, indicator, or valuation coverage.'''
