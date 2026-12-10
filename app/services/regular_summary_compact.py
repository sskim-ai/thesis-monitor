"""Versioned compact Summary from accepted decisions and retained method reasons.

This display has no collection, model, source-admission or price-calculation role.
Older Summary versions remain rendered by their original implementation.
"""
from datetime import datetime
from math import isfinite
import re
from zoneinfo import ZoneInfo

from app.services.regular_summary_presentation import (
    _MARKET_REGIME, _RISK_DISPOSITIONS, _action_line, _dated_check, _label,
    _pending_label, _text, _units, _value_line,
)
from app.services.source_quality_presentation import limitation_periods


def _lead(quote, limit=170):
    """An exact, complete opening sentence; never crop words to fit a budget."""
    if not quote or not (text := _text(quote.get('text'))):
        return None
    sentence = re.split(r'(?<=[.!?。！？])\s+', text, maxsplit=1)[0]
    return sentence if sentence.endswith(('.', '!', '?', '。', '！', '？')) and _units(sentence) <= limit else None


def _method_line(row, *, method_coverage=False):
    method = row.get('economic_method') or {}
    review = row.get('price_review') or {}
    # Selected, accepted prices keep their existing display and comparison limits.
    if method.get('candidate') or review.get('candidate'):
        return _value_line(row, review, include_method_limits=True)
    names = {'FY1_EPS_MULTIPLE': 'FY1 이익법', 'BOOK_VALUE_MULTIPLE': '장부가법'}
    states = {'SOURCE_UNAVAILABLE': '주당 기준값 미확보',
              'INSUFFICIENT_EVIDENCE': '가정 근거 부족', 'NOT_SUITABLE': '방법 부적합',
              'PROPOSAL_EXCLUDED': '제안 검증 미통과',
              'REVIEW_SOURCE_RESTRICTED': '사용 가능한 근거 제한',
              'PROPOSAL_COMPILED': '검토 후보 미선택'}
    reasons = []
    for item in method.get('method_review_audit', ()):
        name = item['method_id']
        if name not in names:
            continue
        state = states.get(item['state'], '검토 상태는 상세 참조')
        if method_coverage and item['state'] == 'SOURCE_UNAVAILABLE':
            state = '적격 FY1 EPS 미확보' if name == 'FY1_EPS_MULTIPLE' else '적격 공시 BPS 미확보'
        reasons.append(f'{names[name]}: {state}')
    if reasons:
        return ' · '.join(reasons)
    return _value_line(row, review) or '경제 가격 미선택 · 사유는 종목 상세 참조'


def _method_reviews(row):
    """Quote each accepted method explanation; one unavailable family hides none.

    These are already accepted reasons, not new model choices or inferred
    suitability. Whole passages survive, including counterevidence and conditions.
    """
    labels = {'PRIMARY': '주 방법', 'SUPPORTING': '보조 방법',
              'UNSUITABLE': '부적합', 'INSUFFICIENT': '판단 유보'}
    reviews = (row.get('price_review') or {}).get('methods') or {}
    lines = []
    for family in ('PER', 'PBR'):
        review = reviews.get(family) or {}
        reason = _text(review.get('reason'))
        if reason and review.get('evidence_refs') and review.get('suitability') in labels:
            lines.append(f"{family} 가격법 · {labels[review['suitability']]} · {reason}")
    for review in (row.get('economic_method') or {}).get('method_review_audit', ()):
        if review.get('state') not in {'NOT_SUITABLE', 'INSUFFICIENT_EVIDENCE'}:
            continue
        reason = _text(review.get('rationale'))
        label = {'FY1_EPS_MULTIPLE': 'FY1 이익법',
                 'BOOK_VALUE_MULTIPLE': '장부가법'}.get(review.get('method_id'))
        if label and reason and review.get('evidence_refs'):
            lines.append(f'{label} 미제안 근거 · {reason}')
    return lines


def _coverage_lines(rows):
    """Count typed observations separately from completed model processing."""
    count = len(rows)
    if not count:
        return []
    prices = [row.get('preopen') or {} for row in rows]
    confirmed = sum(isinstance(p.get('close'), (int, float)) and not isinstance(p['close'], bool)
                    and isfinite(p['close']) and p['close'] > 0
                    and bool(p.get('close_ref')) and bool(p.get('close_session'))
                    for p in prices)
    denied = sum(p.get('close_reason') == 'COMPLETED_CLOSE_UNAVAILABLE' for p in prices)
    lines = [f'완료가격 확인 {confirmed}/{count} · 가격 사용 제한 {denied}/{count}'
             + (f' · 가격 범위 미확인 {count - confirmed - denied}/{count}'
                if confirmed + denied < count else '')]
    periods = [((row.get('source_quality') or {}).get('technical') or {}).get('periods')
               for row in rows]
    observed = [value for value in periods if value]
    limited = sum(any(p['status'] != 'AVAILABLE' or not p['usable_indicator_count']
                      or p['usable_indicator_count'] < p['indicator_count']
                      for p in value) for value in observed)
    if observed:
        lines.append(f'기술지표 일부 또는 전체 제한 {limited}/{len(observed)}'
                     + (f' · 지표 범위 미확인 {count - len(observed)}' if len(observed) < count else '')
                     + ' · 처리 완료와 자료 범위는 별도')
    else:
        lines.append(f'기술지표 범위 미확인 {count}/{count} · 처리 완료와 자료 범위는 별도')
    return lines


def _technical(row):
    fields = [_text(row.get('technical'))]
    if row.get('entry_quality') == 'BLOCKED':
        fields.append('지지 이탈 구조 재검토')
    else:
        rr, rr2 = row.get('rr'), row.get('rr2')
        if rr and rr not in {'미산출', '구조 재검토'}:
            fields.append('현재 RR ' + rr)
            if '중간 장벽' in row.get('rr_basis', ''):
                fields.append('중간 장벽 역할 미확정')
        if rr2 and rr2 not in {'미산출', '구조 재검토'}:
            fields.append('지지 진입 가정 RR2 ' + rr2)
        support = row.get('support')
        if support and support not in {'미산출', '구조 재검토', rr2}:
            fields.append('관찰 지지 ' + support)
    if row.get('invalidation'):
        fields.append(row['invalidation'])
    return ' · '.join(filter(None, fields))


def _technical_limits(row):
    if not row.get('source_quality'):
        return None
    labels = {'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}
    parts = []
    for period in limitation_periods(row['source_quality']):
        label = labels.get(period['timeframe'], period['timeframe'])
        if period['status'] != 'AVAILABLE' or not period['usable_indicator_count']:
            parts.append(label + ' 지표 사용 제한')
        else:
            parts.append(f"{label} 적격 지표 {period['usable_indicator_count']}/{period['indicator_count']}")
    return ' · '.join(parts) if parts else None


def render(*, market, completed, cutoff, rows, context, market_message, omission_labels,
           method_coverage=False):
    stamp = datetime.fromisoformat(cutoff).astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()
    done = [row for row in rows if row['status'] == 'COMPLETE']
    limited = [row for row in rows if row['status'] == 'UNKNOWN_LIMIT']
    pending = [row for row in rows if row['status'] not in {'COMPLETE', 'UNKNOWN_LIMIT'}]
    counts = {state: sum(row['action_class'] == state for row in done)
              for state in ('REVIEW_NOW', 'CONDITIONAL', 'WAIT', 'AVOID')}
    attractive = sum(row['economic'] == 'ATTRACTIVE' for row in done)
    lines = [('한국' if market == 'kr' else '미국') + ' 종목 Summary',
        f'기준 완료장 {completed} · 분석 기준일 {stamp} KST',
        f'일반 분석 완료 {len(done)} · 제한 분석 {len(limited)} · 미발행 {len(pending)} / 전체 {len(rows)}',
        f"신규 검토 {counts['REVIEW_NOW']} · 조건부 {counts['CONDITIONAL']} · 대기 {counts['WAIT']} · 회피 {counts['AVOID']}",
        f'경제적 매력 있음 {attractive}종목 · 실제 진입 조건과 별도 판단', '']
    if method_coverage:
        lines[3:3] = _coverage_lines(done)
    view = context['market_view']
    market_line = '시장 · ' + _MARKET_REGIME[view['regime']]
    if breadth := _lead(view.get('breadth')):
        market_line += ' · ' + breadth
    lines.append(market_line)
    if caution := _lead(view.get('caution'), 140):
        lines.append('확인 · ' + caution)
    elif dated := _dated_check(market, completed, market_message):
        lines.append(dated)
    if nights := market_message.get('completed_kr_night_summary'):
        lines.append(f"한국 완료 야간 {nights[0]['date']} · 계약별 비교는 시장 상세 참조")
    lines.extend(market_message.get('kis_night_missing', ()))
    names, stocks = context['names'], context['stocks']
    for row in done:
        label = _label(row, names)
        action, _ = _action_line(row)
        economic = {'ATTRACTIVE': '매력 있음', 'WAIT': '판단 유보', 'AVOID': '회피'}[row['economic']]
        lines.extend(('', f"{label} · 기준가격 {row['price']} · 신규 {action}",
            f"기업 {row['overall']} · 경제 {economic} · 보유 {row['holder']}"))
        stock = stocks.get(row['ticker']) or {}
        if lead := _lead(stock.get('economic_reason')):
            lines.append('판단 · ' + lead)
        if technical := _technical(row):
            lines.append('가격 조건 · ' + technical)
        lines.append('가치 · ' + _method_line(row, method_coverage=method_coverage))
        if method_coverage:
            lines.extend(_method_reviews(row))
        if limits := _technical_limits(row):
            lines.append('자료 제한 · ' + limits + ' · 상세 참조')
        if row.get('financial_limitation'):
            from app.services.financial_limitation_presentation import limitation_lines
            lines.extend(limitation_lines(row['financial_limitation'], compact=True))
        if (row.get('preopen') or {}).get('close_reason') == 'COMPLETED_CLOSE_UNAVAILABLE':
            lines.append('완료 종가 미확보 · 가격 비교 제한')
        if row['holder'] in _RISK_DISPOSITIONS:
            risk = stock.get('holder_risk')
            lines.append('보유 근거 · ' + (risk['text'] if risk else '수락한 위험 근거는 종목 상세 참조'))
    for group, title in ((limited, '제한 분석'), (pending, '미발행')):
        if group:
            lines.extend(('', title))
        for row in group:
            label = ('판단 자료 부족 (OBSERVE) · 신규·보유 판단 미확정'
                     if row['status'] == 'UNKNOWN_LIMIT' else _pending_label(row['status'], row, omission_labels))
            lines.append(f"{_label(row, names)} — {label}")
            if row.get('financial_limitation'):
                from app.services.financial_limitation_presentation import limitation_lines
                lines.extend(limitation_lines(row['financial_limitation'], compact=True))
            deferred = row.get('retry_not_attempted')
            if deferred in {'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET'}:
                reason = '보호 일정·실행 마감' if deferred == 'NOT_ATTEMPTED_DEADLINE' else '실행 계획 호출 한도'
                lines.append('남은 재시도 미실행 · ' + reason)
            if row['status'] != 'UNKNOWN_LIMIT' and (partial := context.get('partials', {}).get(row['ticker'])):
                lines.append(f"{partial['accepted_stage']} 단계 수락자료 보존 · 최종 종목 판단 미완료")
    if done:
        no_preferred = sum(((row.get('preopen') or {}).get('economics') or {}).get('price') is None
                           for row in done)
        lines.extend(('', f'경제적 선호가격 미채택 {no_preferred}/{len(done)}종목 · 기술 지지·RR 조건과 별개',
                      '사업·현금흐름·방법별 사유와 전체 가격 조건은 종목 상세 참조.'))
    return '\n'.join(lines)
