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
from app.services.integrated_valuation_policy import history_enabled, current_denominator_lines


def _lead(quote, limit=170):
    """An exact, complete opening sentence; never crop words to fit a budget."""
    if not quote or not (text := _text(quote.get('text'))):
        return None
    sentence = re.split(r'(?<=[.!?。！？])\s+', text, maxsplit=1)[0]
    return sentence if sentence.endswith(('.', '!', '?', '。', '！', '？')) and _units(sentence) <= limit else None


def _independent_method_name(method_id, method):
    """Name accepted method families without upgrading provider provenance.

    Unselected reviews do not own a chosen denominator, so their labels remain
    generic. A selected source may supply its explicit period and origin.
    """
    names = {'FY1_EPS_MULTIPLE': 'FY1 이익법', 'BOOK_VALUE_MULTIPLE': '장부가법',
             'REPORTED_EPS_MULTIPLE': '보고 이익법'}
    name = names.get(method_id)
    candidate = method.get('candidate') or {}
    if candidate.get('method_id') != method_id:
        return name
    denominator = candidate.get('denominator') or {}
    source = denominator.get('source_context')
    if not isinstance(source, dict):
        return name
    basis = source.get('period_basis')
    provider = denominator.get('origin') == 'PROVIDER_REPORTED_VALUE'
    if method_id == 'REPORTED_EPS_MULTIPLE':
        period = ('TTM' if basis in {'PROVIDER_TTM', 'TTM', 'OFFICIAL_TTM'} else
                  '연간' if basis in {'PROVIDER_ANNUAL', 'ANNUAL', 'OFFICIAL_ANNUAL'} else
                  '기간 미상')
        return ('공급자 ' if provider else '보고 ') + period + ' 이익법'
    if method_id == 'BOOK_VALUE_MULTIPLE' and provider:
        period = '분기 ' if basis == 'PROVIDER_QUARTERLY' else '기간 미상 '
        return '공급자 ' + period + '장부가법'
    return name


def _method_unavailable_label(method_id, method, *, v7=False):
    """Preserve frozen wording; new input coverage includes provider values."""
    if method_id == 'REPORTED_EPS_MULTIPLE':
        return '보고 EPS 미확보'
    if method_id == 'FY1_EPS_MULTIPLE':
        return '적격 EPS 미확보' if v7 else '적격 FY1 EPS 미확보'
    if v7:
        return '적격 BPS 미확보'
    new_scope = any(item.get('method_id') == 'REPORTED_EPS_MULTIPLE'
                    for item in method.get('method_review_audit', ()))
    return 'BPS 미확보' if new_scope else '적격 공시 BPS 미확보'


def _method_line(row, *, method_coverage=False):
    method = row.get('economic_method') or {}
    review = row.get('price_review') or {}
    # Selected, accepted prices keep their existing display and comparison limits.
    if method.get('candidate') or review.get('candidate'):
        return _value_line(row, review, include_method_limits=True)
    states = {'SOURCE_UNAVAILABLE': '주당 기준값 미확보',
              'INSUFFICIENT_EVIDENCE': '가정 근거 부족', 'NOT_SUITABLE': '방법 부적합',
              'PROPOSAL_EXCLUDED': '제안 검증 미통과',
              'REVIEW_SOURCE_RESTRICTED': '사용 가능한 근거 제한',
              'PROPOSAL_COMPILED': '검토 후보 미선택'}
    reasons = []
    for item in method.get('method_review_audit', ()):
        name = _independent_method_name(item['method_id'], method)
        if name is None:
            continue
        state = states.get(item['state'], '검토 상태는 상세 참조')
        if method_coverage and item['state'] == 'SOURCE_UNAVAILABLE':
            state = _method_unavailable_label(item['method_id'], method)
        reasons.append(f'{name}: {state}')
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
    for family in (('PER', 'PBR') if history_enabled(row) else ()):
        review = reviews.get(family) or {}
        reason = _text(review.get('reason'))
        if reason and review.get('evidence_refs') and review.get('suitability') in labels:
            lines.append(f"{family} 가격법 · {labels[review['suitability']]} · {reason}")
    method = row.get('economic_method') or {}
    for review in method.get('method_review_audit', ()):
        if review.get('state') not in {'NOT_SUITABLE', 'INSUFFICIENT_EVIDENCE'}:
            continue
        reason = _text(review.get('rationale'))
        label = _independent_method_name(review.get('method_id'), method)
        if label and reason and review.get('evidence_refs'):
            lines.append(f'{label} 미제안 근거 · {reason}')
    return lines


def _coverage_lines(rows, *, purpose_specific=False):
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
    if purpose_specific:
        from app.services.price_coverage_display import coverage_lines
        lines = coverage_lines(rows)
        lines.extend(_official_comparison_coverage(rows))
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


def _official_comparison_coverage(rows):
    """Count the existing denominator and quote states without equating them.

    A usable chart close does not approve an official multiple. Conversely a
    quote conflict does not erase a qualified filing denominator.
    """
    result = []
    total = len(rows)
    for family, denominator in (('PER', 'EPS'), ('PBR', 'BPS')):
        items = [((row.get('price_review') or {}).get('current_denominator_diagnostics') or {}).get(family) or {}
                 for row in rows]
        if not any(items):
            continue
        qualified = [item for item in items if item.get('status') == 'QUALIFIED']
        comparable = sum(item.get('quote_comparable') is True for item in qualified)
        restricted = sum(item.get('quote_comparable') is False for item in qualified)
        quote_unknown = len(qualified) - comparable - restricted
        parts = [f'공시 {family} · {denominator} 적격 {len(qualified)}/{total}',
                 f'가격 비교 가능 {comparable} · 가격 비교 제한 {restricted}']
        if quote_unknown:
            parts.append(f'가격 비교 미확인 {quote_unknown}')
        for status, label in (('BASIS_UNRESOLVED', '분모 기준 미확정'),
                              ('MISSING', '분모 미확보'), ('NONPOSITIVE', '분모 비양수')):
            count = sum(item.get('status') == status for item in items)
            if count:
                parts.append(f'{label} {count}')
        unknown = sum(item.get('status') not in {'QUALIFIED', 'BASIS_UNRESOLVED', 'MISSING', 'NONPOSITIVE'}
                      for item in items)
        if unknown:
            parts.append(f'분모 상태 미확인 {unknown}')
        result.append(' · '.join(parts))
    return result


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


# V6 is deliberately separate: older Summary verification reconstructs the
# original text, including its historical omission and quotation limits.
_CURRENT_REASON_LABELS = {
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
_SELECTION_LIMIT_LABELS = {
    'ACTIVE_RISK': '현재 중대 위험', 'BUSINESS_GATE': '기업 근거 요건',
    'CONFIDENCE_VETO': '확신 제한', 'VALUATION_UNRESOLVED': '가치평가 미확정',
}
_METHOD_STATE_LABELS = {
    'SOURCE_UNAVAILABLE': '적격 주당 기준값 미확보',
    'INSUFFICIENT_EVIDENCE': '가정 근거 부족', 'NOT_SUITABLE': '방법 부적합',
    'PROPOSAL_EXCLUDED': '제안 후 검증 미통과',
    'REVIEW_SOURCE_RESTRICTED': '사용 가능한 근거 제한',
    'PROPOSAL_COMPILED': '검토 후보 미선택',
}


def _method_excerpt(value):
    """Exact complete opening context plus conclusion, explicitly an excerpt.

    The first sentence may only establish an input. Keep the next sentence and
    the last complete sentence so the observed limitation/conclusion is not
    replaced with that positive opening. An unfinished tail stays in detail;
    nothing here repairs or silently completes accepted model prose.
    """
    text = _text(value)
    if not text:
        return None
    sentences = [part for part in re.split(r'(?<=[.!?。！？])\s+', text)
                 if part.endswith(('.', '!', '?', '。', '！', '？'))]
    selected = sentences if len(sentences) <= 3 else [*sentences[:2], sentences[-1]]
    return ' '.join(dict.fromkeys(selected)) or None


def _historical_method_lines(row):
    """Show independent input dimensions and actual review stages side by side.

    A missing candidate is not a model rejection. Historical exclusion counts
    describe past weeks, never today's denominator. Exact duplicate facts alone
    are removed; one stage's explanation does not suppress another stage.
    """
    if not history_enabled(row):
        return current_denominator_lines(row.get('price_review') or {})
    from app.services.detailed_stock_message_v2 import _PIT_EXCLUSION_LABELS

    review = row.get('price_review') or {}
    archive = review.get('archive_history') or {}
    states = review.get('archive_method_status') or {}
    current = review.get('current_denominator_diagnostics') or {}
    inputs = (review.get('inputs') or {}).get('official') or {}
    models = review.get('methods') or {}
    lines = []
    for family, metric in (('PER', 'EPS'), ('PBR', 'BPS')):
        state, sample, today = states.get(family) or {}, archive.get(family) or {}, current.get(family) or {}
        simple = inputs.get(family) or {}
        denominator = today.get('status', state.get('denominator', simple.get('denominator_status')))
        history = state.get('history', simple.get('history_status', sample.get('status')))
        facts = []
        if denominator == 'QUALIFIED':
            facts.append(f'현재 공시 {metric} 가용')
        elif denominator == 'NONPOSITIVE':
            facts.append(f'현재 공시 {metric} 비양수')
        elif denominator == 'MISSING':
            facts.append(f'현재 공시 {metric} 미확보')
        elif denominator:
            facts.append(f'현재 공시 {metric} 기준 미확정')
        # Only the versioned producer's explicit current reasons belong here.
        for code in today.get('current_reasons') or ():
            if label := _CURRENT_REASON_LABELS.get(code):
                facts.append(label)
        comparable = today.get('quote_comparable', state.get('quote_comparable'))
        if comparable is False:
            facts.append('현재 가격·주식 기준 비교 제한')
        if 'valid_weeks' in sample and 'target_weeks' in sample:
            facts.append(f"역사 유효 {sample['valid_weeks']}/{sample['target_weeks']}주")
        if history in {'MISSING', 'INSUFFICIENT'}:
            facts.append('역사 표본 미확보' if history == 'MISSING' else '역사 표본 부족')
        elif history == 'QUALIFIED':
            facts.append('역사 표본 가용')
        excluded = sample.get('exclusion_counts') or {}
        # Every phrase has an explicit historical qualifier.
        facts.extend('과거 이력: ' + label for label, codes in _PIT_EXCLUSION_LABELS
                     if any(excluded.get(code) for code in codes))
        if any(count for code, count in excluded.items()
               if code.startswith(('DART_', 'NO_', 'COMMON_', 'UNRESOLVED_DENOMINATOR_', 'MISSING_DENOMINATOR'))
               and code != 'UNRESOLVED_DENOMINATOR_PRICE_SHARE_BASIS'):
            facts.append('과거 공시 분모 검증 미충족')
        if 'candidates' in state:
            facts.append('산술 후보 없음' if state['candidates'] == 0 else f"산술 후보 {state['candidates']}개")
        if not facts:
            facts.append('입력 진단 미관측')
        lines.append('역사 ' + family + ' · ' + ' · '.join(dict.fromkeys(facts)))
        model = models.get(family) or {}
        labels = {'PRIMARY': '주 방법', 'SUPPORTING': '보조 방법',
                  'UNSUITABLE': '부적합', 'INSUFFICIENT': '판단 유보'}
        if model.get('suitability') in labels and model.get('evidence_refs'):
            reason = _text(model.get('reason'))
            if reason:
                # Keep input context and the concluding complete sentence; the
                # full accepted passage remains in the bound detailed plan.
                excerpt = _method_excerpt(reason)
                if excerpt:
                    lines.append(f"역사 {family} 모델 검토 · {labels[model['suitability']]} · 근거 발췌: {excerpt}")
                else:
                    lines.append(f"역사 {family} 모델 검토 · {labels[model['suitability']]} · 전체 수락 사유는 상세 참조")
    if review.get('arithmetic_count'):
        restrictions = [_SELECTION_LIMIT_LABELS[code] for code in review.get('selection_limits', ())
                        if code in _SELECTION_LIMIT_LABELS]
        if restrictions:
            lines.append('역사 후보 선택 제한 · ' + ' · '.join(dict.fromkeys(restrictions)))
    return lines


def _independent_method_lines(row):
    """Keep nonproposal, unavailable input and actual proposal exclusion distinct."""
    method = row.get('economic_method') or {}
    lines = []
    for review in method.get('method_review_audit', ()):
        name = _independent_method_name(review.get('method_id'), method)
        if not name:
            continue
        name = '독립 ' + name
        state = review.get('state')
        label = _METHOD_STATE_LABELS.get(state, '검토 상태 미확인')
        if state == 'SOURCE_UNAVAILABLE':
            label = _method_unavailable_label(review['method_id'], method)
        text = name + ' · ' + label
        if state in {'NOT_SUITABLE', 'INSUFFICIENT_EVIDENCE'} and review.get('evidence_refs'):
            if excerpt := _method_excerpt(review.get('rationale')):
                text += ' · 근거 발췌: ' + excerpt
            else:
                text += ' · 전체 수락 사유는 상세 참조'
        lines.append(text)
        # Only a real proposal audit can establish downstream exclusion. Unknown
        # codes are retained as reported codes rather than translated by guess.
        if state == 'PROPOSAL_EXCLUDED' and review.get('reasons'):
            lines.append(name + ' 후단 제외 기록 · ' + ' · '.join(dict.fromkeys(review['reasons'])))
    return lines


def _registered_metric_lines(metrics):
    """Display registered multiples by origin; never merge unlike denominators.

    A provider P/E and an official filing-derived P/E can both be useful and
    different. Keeping their accepted canonical display values on separate
    lines prevents an apparent duplicate or recomputation against chart price.
    """
    groups = {}
    for metric in metrics:
        if metric.get('metric') in {'PER', 'PBR'}:
            groups.setdefault((metric.get('source_kind'), metric.get('provider')), []).append(metric)
    lines = []
    providers = {'kiwoom': '키움', 'kis': 'KIS', 'opendart': 'OpenDART'}
    for (kind, provider), group in groups.items():
        official = kind == 'OFFICIAL_CURRENT_MULTIPLE'
        label = '공시 기준 현재 배수' if official else ('공급자 관측' if provider else '제공 지표')
        if provider:
            label += '(' + providers.get(provider, provider) + ')'
        values = []
        for metric in group:
            text = f"{metric['metric']} {metric['display']}"
            period = metric.get('period')
            if official and metric.get('denominator_period_end'):
                start, end = metric.get('denominator_period_start'), metric['denominator_period_end']
                period = str(start) + '~' + str(end) if start and start != end else str(end)
            if period:
                text += ' (분모 기간 ' + str(period) + ')'
            if metric.get('price_date'):
                text += ' · 가격일 ' + str(metric['price_date'])
            if official:
                basis = {'adjusted_close': '조정종가', 'close': '종가',
                         'regular_close': '정규장 종가', 'unadjusted_close': '비조정종가'}.get(metric.get('price_basis'))
                if basis:
                    text += ' · ' + basis
            values.append(text)
        line = label + ' · ' + ' · '.join(values)
        if official:
            if any(not metric.get('period') and not metric.get('denominator_period_end') for metric in group):
                line += ' · 공시 분모·가격 기준은 상세 참조'
        elif any(metric.get('metric') == 'PER' and not metric.get('period') for metric in group):
            line += ' · PER 이익기간 미제공'
        lines.append(line)
    return lines


def render_v6(*, market, completed, cutoff, rows, context, market_message, omission_labels):
    """New action-first display. All judgments and prices remain accepted inputs."""
    stamp = datetime.fromisoformat(cutoff).astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()
    done = [row for row in rows if row['status'] == 'COMPLETE']
    limited = [row for row in rows if row['status'] == 'UNKNOWN_LIMIT']
    pending = [row for row in rows if row['status'] not in {'COMPLETE', 'UNKNOWN_LIMIT'}]
    counts = {state: sum(row['action_class'] == state for row in done)
              for state in ('REVIEW_NOW', 'CONDITIONAL', 'WAIT', 'AVOID')}
    lines = [('한국' if market == 'kr' else '미국') + ' 종목 Summary',
        f'기준 완료장 {completed} · 분석 기준일 {stamp} KST',
        f'일반 분석 완료 {len(done)} · 제한 분석 {len(limited)} · 미발행 {len(pending)} / 전체 {len(rows)}',
        f"신규 검토 {counts['REVIEW_NOW']} · 조건부 {counts['CONDITIONAL']} · 대기 {counts['WAIT']} · 회피 {counts['AVOID']}",
        *_coverage_lines(done), '']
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
    economic_labels = {'ATTRACTIVE': '매력 있음', 'WAIT': '판단 유보', 'AVOID': '회피'}
    for economic_state in ('ATTRACTIVE', 'WAIT', 'AVOID'):
        group = [row for row in done if row['economic'] == economic_state]
        if not group:
            continue
        lines.extend(('', f"경제 {economic_labels[economic_state]} · {len(group)}종목"))
        for row in group:
            stock = stocks.get(row['ticker']) or {}
            lines.extend(('', f"{_label(row, names)} · 기준가격 {row['price']}",
                f"Overall {row['overall']} · 경제 {economic_labels[economic_state]} · 보유 {row['holder']}",
                '신규 · ' + _text(row['action']).removeprefix('신규 ')))
            # Exact accepted field text; no reinterpretation of Overall's contract.
            if business := _lead(stock.get('business'), 230):
                lines.append('사업 근거 발췌 · ' + business)
            if reason := stock.get('economic_reason'):
                lines.append('경제 판단 · ' + reason['text'])
            metrics = [metric for metric in row.get('valuation_metrics', ())
                       if isinstance(metric, dict) and metric.get('display') and metric.get('evidence_ref')
                       and metric.get('registry_sha256') and metric.get('source_fact_sha256')]
            lines.extend(_registered_metric_lines(metrics))
            if fper := row.get('fper_basis'):
                lines.append(fper)
            else:
                for metric in metrics:
                    if metric.get('metric') == 'CURRENT_FY1_FPER':
                        line = 'FY1 제공 배수 · ' + metric['display']
                        if metric.get('period'):
                            line += ' · ' + metric['period']
                        if metric.get('estimate_date'):
                            line += ' · ' + metric['estimate_date'] + ' 추정'
                        if metric.get('price_date'):
                            line += ' · ' + metric['price_date'] + ' 가격'
                        lines.append(line)
            if (row.get('economic_method') or {}).get('candidate') or (row.get('price_review') or {}).get('candidate'):
                lines.append('조건부 가치 · ' + _method_line(row, method_coverage=True))
            lines.extend(_historical_method_lines(row))
            lines.extend(_independent_method_lines(row))
            if technical := _technical(row):
                lines.append('가격 조건 · ' + technical)
            obstacle = row.get('current_obstacle') or {}
            if obstacle.get('text') and obstacle.get('numeric_registry_keys') and obstacle.get('source_hashes'):
                lines.append(obstacle['text'])
            observations = row.get('entry_observations') or {}
            # Identical wording for another issuer is still that issuer's own
            # observed state. Deduplicate only within the present subject.
            lines.extend(dict.fromkeys(observations.get('lines', ())))
            risks = stock.get('material_risks') or []
            if not risks and row['holder'] in _RISK_DISPOSITIONS and stock.get('holder_risk'):
                risks = [stock['holder_risk']]
            for risk in risks:
                lines.append('보유 위험 근거 · ' + risk['text'])
            if not risks and row['holder'] in _RISK_DISPOSITIONS:
                lines.append('보유 위험 근거 · 수락한 위험 근거는 종목 상세 참조')
            if limits := _technical_limits(row):
                lines.append('자료 제한 · ' + limits + ' · 상세 참조')
            if row.get('financial_limitation'):
                from app.services.financial_limitation_presentation import limitation_lines
                lines.extend(limitation_lines(row['financial_limitation'], compact=True))
            if (row.get('preopen') or {}).get('close_reason') == 'COMPLETED_CLOSE_UNAVAILABLE':
                lines.append('완료 종가 미확보 · 가격 비교 제한')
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
            '방법 근거 발췌의 전체 사유·반대 근거·재평가 조건은 종목 상세에 보존합니다.',
            '무효화선은 참고선이며 완료봉 확인·갭에 따라 실제 실행 가격과 손실이 달라질 수 있습니다.'))
    return '\n'.join(lines)


# V7 is a separate presentation. The V1--V6 functions above are intentionally
# unchanged so retained readback reconstructs the originally accepted bytes.
_V7_CURRENT_REASONS = {
    **_CURRENT_REASON_LABELS,
    'SECURITY_CLASS_DIMENSIONS_UNRESOLVED': '주식 종류별 기준 미확정',
    'ANNUAL_OR_FOUR_CONTIGUOUS_SAME_SHARE_BASIS_QUARTERS_MISSING': '동일 주식 기준 연간·연속 4분기 미확보',
    'COMMON_EQUITY_PREFERRED_ATTRIBUTION_UNRESOLVED': '보통주·우선주 자본 귀속 미확정',
    'SAME_INSTANT_OUTSTANDING_COMMON_SHARES_UNPROVEN': '동일 시점 보통주수 미확정',
    'ROUNDED_CLASS_SHARE_COUNT_OBSERVATION_ONLY': '반올림된 보통주 수는 참고 관측만 가능',
    'UNADJUSTED_CLOSE_OR_FILING_PERIOD_PRICE_ANCHOR_MISSING': '비조정종가·공시기간 가격 근거 미확보',
    'DEPOSITARY_OR_ISSUER_BRIDGE_HAS_NO_TRADED_SHARE_CONVERSION': '예탁증권·기초주식 환산 근거 미확보',
}
_V7_VALUATION_LABELS = {'SUPPORTIVE': '지지', 'NEUTRAL': '중립', 'BURDENSOME': '부담',
                        'UNRESOLVED': '미확정', 'UNKNOWN': '근거 미확인'}


def _valuation_state_v7(stock):
    accepted = stock.get('valuation_state') or {}
    state = accepted.get('state')
    return state if state in _V7_VALUATION_LABELS and accepted.get('refs') else 'UNKNOWN'


def _current_inputs_v7(row, *, investor_clarity=False):
    """State current inputs without confusing source gaps and model decisions."""
    if history_enabled(row):
        # Retained legacy material keeps its historical and current dimensions.
        return _historical_method_lines(row)
    diagnostics = (row.get('price_review') or {}).get('current_denominator_diagnostics') or {}
    names = {'QUALIFIED': '가용', 'NONPOSITIVE': '비양수', 'MISSING': '미확보',
             'BASIS_UNRESOLVED': '기준 미확정'}
    parts = []
    for family, name in (('PER', 'EPS'), ('PBR', 'BPS')):
        item = diagnostics.get(family) or {}
        status = item.get('status')
        facts = [names.get(status, str(status) if status else '미관측')]
        from app.services.investor_display import reason_label
        facts.extend(_V7_CURRENT_REASONS.get(code, reason_label(code) if investor_clarity else code)
                     for code in item.get('current_reasons', ()))
        if item.get('quote_comparable') is False:
            facts.append('현재 가격·주식 기준 비교 제한')
        parts.append(name + ' ' + ' · '.join(dict.fromkeys(facts)))
    return ['공시 분모 · ' + ' / '.join(parts)]


def _methods_v7(row):
    method = row.get('economic_method') or {}
    review = row.get('price_review') or {}
    result = []
    if method.get('candidate') or review.get('candidate'):
        result.append('조건부 가치 · ' + _method_line(row, method_coverage=True))
    statuses = []
    for item in method.get('method_review_audit', ()):
        name = _independent_method_name(item.get('method_id'), method)
        if name is None:
            continue
        state = item.get('state')
        label = _METHOD_STATE_LABELS.get(state, '검토 상태 미확인')
        if state == 'SOURCE_UNAVAILABLE':
            label = _method_unavailable_label(item['method_id'], method, v7=True)
        text = name + ' ' + label
        if state == 'PROPOSAL_EXCLUDED' and item.get('reasons'):
            text += ' (' + ' · '.join(dict.fromkeys(item['reasons'])) + ')'
        statuses.append(text)
    if statuses:
        result.append('독립 방법 · ' + ' / '.join(statuses))
    elif not result:
        result.append('독립 방법 · 검토 상태 미관측 · 상세 참조')
    return result


def _price_v7(value, currency):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(value) or value <= 0:
        return None
    from app.services.price_structure_v3_renderer_service import _price_display
    return _price_display(value, currency) if currency in {'USD', 'KRW'} else None


def _prices_v7(row, *, barrier_sensitivity=None):
    """Format existing P/I/T/RR owners; choose and calculate no new number."""
    projection = row.get('preopen') or {}
    current = projection.get('current_scenario') or {}
    hypothetical = projection.get('support_scenario') or {}
    currency = projection.get('currency')
    frames = {'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}
    reasons = {'ACTIVE_RESISTANCE_OVERLAP': '기준가격이 활성 저항과 중첩',
               'SUPPORT_RESISTANCE_OVERLAP': '가정 지지와 저항이 중첩',
               'INTERMEDIATE_ROLE_UNCONFIRMED': '중간 장벽 역할 미확정'}
    parts = [_text(row.get('technical'))]
    if row.get('entry_quality') == 'BLOCKED':
        parts.append('지지 구조 재검토')
    else:
        if row.get('support') not in {None, '', '미산출', '구조 재검토'}:
            parts.append('관찰 지지 ' + row['support'])
        stop = _price_v7(current.get('stop'), currency)
        if stop and current.get('stop_ref'):
            frame = frames.get(current.get('stop_timeframe'))
            parts.append('무효화 ' + stop + (f' ({frame} 완료봉)' if frame else ''))
        elif row.get('invalidation'):
            parts.append(row['invalidation'])
        target = _price_v7(current.get('target'), currency)
        if target and current.get('target_basis'):
            frame = frames.get(current['target_basis'].get('timeframe'))
            parts.append('기준 시나리오 저항 ' + target + (f' ({frame})' if frame else ''))
        else:
            parts.append('기준 시나리오 저항 미확보')
        rr = row.get('rr')
        if rr not in {None, '', '미산출', '구조 재검토'}:
            parts.append('기준가격 RR ' + rr)
        else:
            reason = current.get('reason')
            parts.append('기준가격 RR 미산출' + (' (' + reasons.get(reason, reason) + ')' if reason else ''))
        if row.get('rr2') not in {None, '', '미산출', '구조 재검토'}:
            parts.append('지지 진입 가정 RR≥2 구간 ' + row['rr2'])
        elif hypothetical.get('reason'):
            reason = hypothetical['reason']
            parts.append('지지 진입 가정 RR≥2 구간 미산출 (' + reasons.get(reason, reason) + ')')
    result = ['가격 조건 · ' + ' · '.join(filter(None, parts))]
    if barrier_sensitivity:
        # This exact line is rebound to the accepted detailed content upstream.
        # No fallback calculation, target replacement or action authority.
        result.append(barrier_sensitivity['text'])
    current_barrier = current.get('possible_barrier_basis') or {}
    support_barrier = hypothetical.get('blocker_basis') or {}

    def barrier(basis):
        low, high = (_price_v7(basis.get(key), currency) for key in ('zone_low', 'zone_high'))
        if not low or not high:
            return None
        frame = frames.get(basis.get('timeframe'))
        return (frame + ' ' if frame else '') + low + '–' + high

    def same_barrier():
        # A missing zone ID or a support overlap is not an equality proof.
        keys = ('zone_id', 'timeframe', 'source', 'role_basis', 'zone_low', 'zone_high')
        return (bool(current_barrier.get('zone_id')) and bool(current_barrier.get('anchor_refs'))
                and hypothetical.get('overlap') is False
                and all(current_barrier.get(k) == support_barrier.get(k) for k in keys)
                and all(current_barrier.get(k, projection.get(k)) == support_barrier.get(k, projection.get(k))
                        for k in ('currency', 'price_basis'))
                and set(current_barrier.get('anchor_refs', ())) == set(support_barrier.get('anchor_refs', ())))

    current_text, support_text = barrier(current_barrier), barrier(support_barrier)
    if current_text and support_text and same_barrier():
        label = '두 진입 경로 공통 중간 장벽 '
        result.append(label + current_text + (' · 역할 미확정'
            if current_barrier.get('role_basis') == 'ROLE_TRANSITION_UNCONFIRMED' else ''))
    else:
        if current_text:
            result.append('기준가격 경로 중간 장벽 ' + current_text + (' · 역할 미확정'
                if current_barrier.get('role_basis') == 'ROLE_TRANSITION_UNCONFIRMED' else ''))
        if support_text:
            result.append('지지 접근 가정 ' + ('중첩 저항 ' if hypothetical.get('overlap') else '중간 장벽 ')
                + support_text + (' · 지지와 중첩' if hypothetical.get('overlap') else ' · 역할 미확정'
                if support_barrier.get('role_basis') == 'ROLE_TRANSITION_UNCONFIRMED' else ''))
    obstacle = row.get('current_obstacle') or {}
    if obstacle.get('text') and obstacle.get('numeric_registry_keys') and obstacle.get('source_hashes'):
        result.append(obstacle['text'])
    result.extend(dict.fromkeys((row.get('entry_observations') or {}).get('lines', ())))
    return result


def _remaining_exact_sentences(value, already_shown):
    """Remove identical complete sentences only, never paraphrase a risk."""
    text = _text(value)
    sentences = re.split(r'(?<=[.!?。！？])\s+', text)
    known = {part for shown in already_shown for part in re.split(r'(?<=[.!?。！？])\s+', _text(shown))}
    return ' '.join(part for part in sentences if not (part in known and part.endswith(('.', '!', '?', '。', '！', '？'))))


def _metric_lines_v7(quotes):
    """Print an identical provenance suffix once, with its exact metric scope.

    Retain the full accepted lines in the binding. Only a shared terminal set
    of complete delimiter-separated fields can move to the common line; each
    metric value and its own provider/period field stay beside the metric.
    """
    lines = [quote['text'] for quote in quotes]
    eligible = [(index, line.split(' · ')) for index, line in enumerate(lines)
                if len(line.split(' · ')) > 2]
    if len(eligible) < 2:
        return lines
    count = 0
    while (all(len(parts) > count + 2 for _, parts in eligible)
           and len({parts[-1 - count] for _, parts in eligible}) == 1):
        count += 1
    if not count:
        return lines
    labels = []
    for index, parts in eligible:
        labels.append(parts[0].partition(':')[0])
        lines[index] = ' · '.join(parts[:-count])
    common = ' · '.join(eligible[0][1][-count:])
    lines.append('·'.join(labels) + ' 공통 자료 기준 · ' + common)
    return lines


def _pending_v7(row, omission_labels):
    status = row['status']
    if status in omission_labels:
        return omission_labels[status]
    for suffix, label in (('_UNISSUED_TIMEOUT', '시간 초과'), ('_NOT_ATTEMPTED_DEADLINE', '마감으로 미시도'),
                          ('_NOT_ATTEMPTED_BUDGET', '계획 한도로 미시도')):
        if status.endswith(suffix):
            return status.removesuffix(suffix) + ' · ' + label
    return status


def _common_notices_v7(rows, stocks, names):
    """Move identical explanatory lines once with their explicit subject scope.

    This allowlist contains presentation limits and method states only. It
    deliberately excludes economic/holder reasons, material risks, scenario
    prices, conditional values and model method rationales. Equal wording for
    two issuers is not a shared fact: the affected issuers remain named.
    """
    groups = {}
    for row in rows:
        stock = stocks.get(row['ticker']) or {}
        notices = []
        for key in ('judgment_price_scope', 'price_basis_lines'):
            if text := (stock.get(key) or {}).get('text'):
                notices.append(text)
        notices.extend(line for line in _current_inputs_v7(row, investor_clarity=True)
                       if line.startswith('공시 분모 · '))
        notices.extend(line for line in _methods_v7(row) if line.startswith('독립 방법 · '))
        if limits := _technical_limits(row):
            notices.append('자료 제한 · ' + limits)
        if (row.get('preopen') or {}).get('close_reason') == 'COMPLETED_CLOSE_UNAVAILABLE':
            notices.append('완료 종가 미확보 · 가격 비교 제한')
        for notice in dict.fromkeys(notices):
            groups.setdefault(notice, []).append(row)
    common, omitted = [], {}
    for notice, subjects in groups.items():
        if len(subjects) < 2:
            continue
        scope = ', '.join(_label(row, names) for row in subjects)
        common.append(notice + ' · 적용: ' + scope)
        for row in subjects:
            omitted.setdefault(row['ticker'], set()).add(notice)
    return common, omitted


def render_v7(*, market, completed, cutoff, rows, context, market_message, omission_labels):
    """Decision-first view of immutable accepted economic and holder arguments."""
    stamp = datetime.fromisoformat(cutoff).astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()
    done = [row for row in rows if row['status'] == 'COMPLETE']
    limited = [row for row in rows if row['status'] == 'UNKNOWN_LIMIT']
    pending = [row for row in rows if row['status'] not in {'COMPLETE', 'UNKNOWN_LIMIT'}]
    names, stocks = context['names'], context['stocks']
    from app.services.investor_display import (
        INVESTOR_DISPLAY_REVISIONS, REFINED_DISPLAY_REVISIONS, FINAL_DISPLAY_REVISIONS,
        AXIS_LABELS, VALUATION_LABELS,
    )
    revision = context.get('market_view', {}).get('display_revision')
    clarity = revision in INVESTOR_DISPLAY_REVISIONS
    compact_notices = revision in FINAL_DISPLAY_REVISIONS
    common, omitted_notices = _common_notices_v7(done, stocks, names) if compact_notices else ([], {})
    valuation_labels = {**_V7_VALUATION_LABELS, **VALUATION_LABELS} if clarity else _V7_VALUATION_LABELS
    lines = [('한국' if market == 'kr' else '미국') + ' 종목 Summary',
        f'기준 완료장 {completed} · 분석 기준일 {stamp} KST',
        f'일반 분석 완료 {len(done)} · 제한 분석 {len(limited)} · 미발행 {len(pending)} / 전체 {len(rows)}',
        *_coverage_lines(done, purpose_specific=clarity), '']
    view = context['market_view']
    lines.append('시장 · ' + _MARKET_REGIME[view['regime']])
    for key, label in (('breadth', '시장 범위'), ('leadership', '업종'), ('caution', '금융 여건')):
        quote = view.get(key)
        if quote and quote.get('text'):
            lines.append(label + ' · ' + quote['text'])
    if not view.get('caution') and (dated := _dated_check(market, completed, market_message)):
        lines.append(dated)
    if nights := market_message.get('completed_kr_night_summary'):
        lines.append(f"한국 완료 야간 {nights[0]['date']} · 계약별 비교는 시장 상세 참조")
    lines.extend(market_message.get('kis_night_missing', ()))
    index_start = len(lines)
    lines.extend(('', '신규·보유 인덱스'))
    counts = {state: sum(_valuation_state_v7(stocks.get(row['ticker']) or {}) == state for row in done)
              for state in _V7_VALUATION_LABELS}
    labels = [f'{valuation_labels[state]} {counts[state]}'
              for state in ('SUPPORTIVE', 'NEUTRAL', 'BURDENSOME', 'UNRESOLVED')]
    if counts['UNKNOWN']:
        labels.append(f"근거 미확인 {counts['UNKNOWN']}")
    lines.append((AXIS_LABELS['valuation'] if clarity else '경제 상태') + ' · ' + ' · '.join(labels))
    actions = {state: sum(row['economic'] == state for row in done) for state in ('ATTRACTIVE', 'WAIT', 'AVOID')}
    lines.append((AXIS_LABELS['new_buyer'] if clarity else '신규 판단') + ' · '
                 + ' · '.join(f'{state} {count}' for state, count in actions.items()))
    action_names = {'REVIEW_NOW': '신규 검토', 'CONDITIONAL': '조건부 진입', 'WAIT': '진입 대기', 'AVOID': '신규 회피'}
    holder_names = {'HOLD': '보유 유지', 'REVIEW': '보유 재검토', 'REDUCE': '보유 축소'}
    if clarity:
        execution_counts = {key: sum(row['action_class'] == key for row in done) for key in action_names}
        lines.append(AXIS_LABELS['action'] + ' · ' + ' · '.join(
            f'{action_names[key]} {count}' for key, count in execution_counts.items()))
    groups = {}
    for row in done:
        state = _valuation_state_v7(stocks.get(row['ticker']) or {})
        groups.setdefault((state, row['economic'], row['action_class'], row['holder']), []).append(row['ticker'])
    for (state, new_buyer, action, holder), tickers in groups.items():
        labels = ((f"{AXIS_LABELS['valuation']} {valuation_labels[state]}",
                   f"{AXIS_LABELS['new_buyer']} {new_buyer}",
                   f"{AXIS_LABELS['action']} {action_names.get(action, action)}",
                   f"{AXIS_LABELS['holder']} {holder_names.get(holder, holder)}")
                  if clarity else (f'경제 {valuation_labels[state]}', f'신규 {new_buyer}',
                                   action_names.get(action, action), holder_names.get(holder, holder)))
        lines.append(' / '.join(labels) + f' {len(tickers)} · ' + ', '.join(tickers))
    lines.append('기업 방향은 현재 가격 경제성·경제적 신규 매력·현재 진입 행동·기업 기준 보유와 별도입니다.'
                 if clarity else 'Overall은 기업 방향이며 신규 진입·보유 판단과 별도입니다.')
    if compact_notices:
        # Keep decisions directly below the run identity, before market/detail
        # explanations. Reorder complete lines without shortening a judgment.
        index_lines = lines[index_start:]
        del lines[index_start:]
        lines[3:3] = [*index_lines, '']
        if common:
            lines.extend(('', '공통 자료 안내 · 아래에 적힌 적용 종목에만 해당', *common))
    for row in done:
        stock = stocks.get(row['ticker']) or {}
        projection = row.get('preopen') or {}
        basis = {'adjusted_close': '조정종가', 'unadjusted_close': '비조정종가',
                 'regular_close': '정규장 종가'}.get(projection.get('price_basis'))
        price_label = row['price'] + (f" · {projection.get('close_session') or completed} {basis}" if basis else '')
        state = _valuation_state_v7(stock)
        axes = (f"{AXIS_LABELS['overall']} {row['overall']} · {AXIS_LABELS['valuation']} {valuation_labels[state]}"
                f" · {AXIS_LABELS['new_buyer']} {row['economic']} · {AXIS_LABELS['holder']} {row['holder']}"
                if clarity else
                f"Overall {row['overall']} · 경제 {valuation_labels[state]} · 신규 {row['economic']} · 보유 {row['holder']}")
        lines.extend(('', f"{_label(row, names)} · {price_label}", axes,
            (AXIS_LABELS['action'] if clarity else '행동') + ' · ' + _text(row['action']).removeprefix('신규 ')))
        omitted = omitted_notices.get(row['ticker'], set())
        if revision in REFINED_DISPLAY_REVISIONS and stock.get('judgment_price_scope'):
            if stock['judgment_price_scope']['text'] not in omitted:
                lines.append(stock['judgment_price_scope']['text'])
        reason = (stock.get('economic_reason') or {}).get('text')
        if reason:
            lines.append('경제 판단 · ' + reason)
        if business := _lead(stock.get('business'), 230):
            if business not in (reason or ''):
                lines.append('사업 근거 · ' + business)
        metrics = [metric for metric in row.get('valuation_metrics', ())
            if isinstance(metric, dict) and metric.get('display') and metric.get('evidence_ref')
            and metric.get('registry_sha256') and metric.get('source_fact_sha256')]
        quotes = stock.get('valuation_lines') or []
        if quotes:
            lines.extend(_metric_lines_v7(quotes))
            # Provider lines above do not suppress a distinct official multiple.
            lines.extend(_registered_metric_lines([m for m in metrics if m.get('source_kind') == 'OFFICIAL_CURRENT_MULTIPLE']))
        else:
            lines.extend(_registered_metric_lines(metrics))
        if row.get('fper_basis') and not any(item['text'].startswith('fPER(FY1):') for item in quotes):
            lines.append(row['fper_basis'])
        if clarity and stock.get('price_basis_lines'):
            if stock['price_basis_lines']['text'] not in omitted:
                lines.append(stock['price_basis_lines']['text'])
        lines.extend(line for line in _current_inputs_v7(row, investor_clarity=clarity) if line not in omitted)
        lines.extend(line for line in _methods_v7(row) if line not in omitted)
        lines.extend(_prices_v7(row, barrier_sensitivity=stock.get('barrier_sensitivity') if clarity else None))
        holder = (stock.get('holder_reason') or {}).get('text')
        if holder:
            lines.append('보유 판단 · ' + holder)
        elif row.get('holder'):
            lines.append('보유 판단 근거 · 수락 문안 연결 미확인 · 상세 참조')
        risks = stock.get('material_risks') or ([stock['holder_risk']] if stock.get('holder_risk') else [])
        shown = [reason or '', holder or '']
        for risk in risks:
            if text := _remaining_exact_sentences(risk['text'], shown):
                lines.append('중요 위험 · ' + text)
                shown.append(text)
        if limits := _technical_limits(row):
            if '자료 제한 · ' + limits not in omitted:
                lines.append('자료 제한 · ' + limits)
        if row.get('financial_limitation'):
            from app.services.financial_limitation_presentation import limitation_lines
            lines.extend(limitation_lines(row['financial_limitation'], compact=True))
        if projection.get('close_reason') == 'COMPLETED_CLOSE_UNAVAILABLE':
            if '완료 종가 미확보 · 가격 비교 제한' not in omitted:
                lines.append('완료 종가 미확보 · 가격 비교 제한')
    for group, title in ((limited, '제한 분석'), (pending, '미발행')):
        if group:
            lines.extend(('', title))
        for row in group:
            label = ('판단 자료 부족 (OBSERVE) · 신규·보유 판단 미확정'
                if row['status'] == 'UNKNOWN_LIMIT' else _pending_v7(row, omission_labels))
            lines.append(_label(row, names) + ' — ' + label)
            if row.get('financial_limitation'):
                from app.services.financial_limitation_presentation import limitation_lines
                lines.extend(limitation_lines(row['financial_limitation'], compact=True))
            if row.get('retry_not_attempted'):
                lines.append('남은 재시도 · ' + row['retry_not_attempted'])
            if partial := context.get('partials', {}).get(row['ticker']):
                lines.append(partial['accepted_stage'] + ' 보존 논리 뷰 · 최종 종목 판단 미완료')
    if done:
        missing = sum(((row.get('preopen') or {}).get('economics') or {}).get('price') is None for row in done)
        lines.extend(('', f'경제적 선호가격 미채택 {missing}/{len(done)}종목 · 기술 지지·RR 조건과 별개',
            '방법별 전체 가정·반대 근거·제외 기록과 상세 계산은 원래 종목 문안에 보존합니다.',
            '무효화선은 완료봉 기준 참고선이며 실제 실행가격·손실은 갭 등에 따라 달라집니다.'))
    return '\n'.join(lines)
