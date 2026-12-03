"""Action-first regular Summary from already accepted, dated research records."""

from datetime import date, datetime
from math import isfinite
from zoneinfo import ZoneInfo

from app.services.unified_snapshot_contract import digest

REGULAR_ACTION_SUMMARY = 'regular-action-summary-v1'
_MARKET_REGIME = {
    'BROAD_RISK_ON': '시장 전반 위험 선호', 'NARROW_LEADERSHIP': '일부 업종 주도',
    'MIXED': '방향 혼재', 'BROAD_RISK_OFF': '시장 전반 위험 회피', 'DATA_INSUFFICIENT': '판단 자료 부족',
}
_FACET_ORDER = ('PROFIT_ENGINE', 'GROWTH_AND_CYCLE', 'EARNINGS_QUALITY', 'CASH_AND_CAPITAL', 'PER_SHARE')
_RISK_DISPOSITIONS = {'REVIEW', 'REDUCE', 'EXIT'}


def _text(value):
    return ' '.join(value.split()) if isinstance(value, str) else ''


def _units(value):
    return len(value.encode('utf-16-le')) // 2


def _quote(value, path, refs, limit):
    text = _text(value)
    if text and _units(text) <= limit and refs:
        return dict(text=text, path=path, refs=list(dict.fromkeys(refs)))
    return None


def _stock_context(ticker, core, decision, b2, limit):
    assessment = core.get('business_assessment') or {}
    b2_decision = (b2.get('result', {}).get('output') or {}).get('new_buyer_shadow') or {}
    refs = set(b2_decision.get('valuation_context', {}).get('business_evidence_refs', ()))
    refs.update((decision.get('business_reason_refs') or {}).get('overall', ()))
    priorities = {name: i for i, name in enumerate(_FACET_ORDER)}
    facets = sorted(enumerate(assessment.get('facets', ())), key=lambda pair: (
        not set(pair[1]['evidence_refs']) <= refs, priorities.get(pair[1]['facet'], len(priorities)), pair[0]))
    prefix = f'CORE/cores/{ticker}/business_assessment'
    business = next((quote for index, row in facets if (quote := _quote(row['reason'],
        f'{prefix}/facets/{index}/reason', row['evidence_refs'], limit))), None)
    if business is None:
        business = _quote(decision.get('overall_reason'), f'B/decisions/{ticker}/overall/overall_reason',
                          (*decision.get('supporting_refs', ()), *decision.get('contradicting_refs', ())), limit)
    risk = None
    if decision.get('holder') in _RISK_DISPOSITIONS:
        # Retain the entire accepted risk passage, including a counterargument if present.
        risk = next((quote for i, row in enumerate(assessment.get('risk_materiality', ()))
                     if row['assessment'] == 'CURRENT_MATERIAL' and (quote := _quote(row['reason'],
                         f'{prefix}/risk_materiality/{i}/reason', row['evidence_refs'], 155))), None)
        if risk is None:
            risk = _quote(decision.get('holder_reason'), f'B/decisions/{ticker}/holder_axis/holder_reason',
                          decision.get('holder_reason_evidence_refs', ()), 155)
    return dict(business=business, holder_risk=risk)


def project_regular_summary(*, market, generation, subjects, roster, market_decision, cores, decisions, b2_rows):
    """Take bounded quotations and parent references, without changing detailed plan rows."""
    if (market_decision.get('market') != market.upper() or market_decision.get('regime') not in _MARKET_REGIME
            or roster['market'] != market or roster['generation'] != generation
            or [row['ticker'] for row in roster['rows']] != list(subjects)
            or roster['sha256'] != digest({k: v for k, v in roster.items() if k != 'sha256'})):
        raise ValueError('regular_summary_projection_scope')
    names = {}
    for row in roster['rows']:
        ticker = row['ticker']
        security = (row.get('preopen') or {}).get('security') or {}
        if (security.get('ticker') == ticker and security.get('canonical_company_id')
                and security.get('canonical_security_id') and (name := _text(security.get('company_name')))):
            names[ticker] = dict(name=name, security_id=security['canonical_security_id'])
    refs = (*market_decision.get('supporting_refs', ()), *market_decision.get('contradicting_refs', ()))
    market_view = dict(regime=market_decision['regime'], decision_sha256=digest(market_decision),
        breadth=_quote(market_decision.get('breadth_state'), 'MARKET/breadth_state', refs, 156),
        caution=_quote(market_decision.get('rates_or_macro_context'), 'MARKET/rates_or_macro_context',
                       market_decision.get('macro_context_refs', ()), 140))
    # When the cohort grows, keep the accepted action/condition lines and refer to detail
    # rather than chopping a rationale mid-statement to fit a transport target.
    limit = max(100, min(150, 1500 // max(len(b2_rows), 1)))
    stocks = {ticker: _stock_context(ticker, cores.get(ticker, {}), decisions.get(ticker, {}), b2_rows[ticker], limit)
              for ticker in subjects if ticker in b2_rows}
    return dict(market=market, generation=generation, roster_sha256=roster['sha256'], names=names,
                market_view=market_view, stocks=stocks)


def verify_regular_context(context, *, market, generation, subjects, rows):
    if (not isinstance(context, dict) or set(context) != {'market', 'generation', 'roster_sha256', 'names',
            'market_view', 'stocks'} or (context['market'], context['generation']) != (market, generation)
            or set(context['names']) - set(subjects) or set(context['stocks']) - set(subjects)
            or context['market_view']['regime'] not in _MARKET_REGIME):
        raise ValueError('regular_summary_projection_scope')
    for row in rows:
        parent = (row.get('preopen') or {}).get('security') or {}
        name = context['names'].get(row['ticker'])
        if (name and parent.get('ticker') == row['ticker'] and parent.get('canonical_security_id')
                and (name['security_id'] != parent['canonical_security_id']
                     or name['name'] != _text(parent.get('company_name')))):
            raise ValueError('regular_summary_security_identity_changed')


def _label(row, names):
    ticker = row['ticker']
    name = names.get(ticker, {}).get('name')
    if name is None:
        security = (row.get('preopen') or {}).get('security') or {}
        if (security.get('ticker') == ticker and security.get('canonical_security_id')
                and security.get('canonical_company_id')):
            name = _text(security.get('company_name'))
    if name and _units(name) > 180:
        return f'{ticker} (긴 회사명은 상세 참조)'
    return f'{name}({ticker})' if name and name != ticker else ticker


def _dated_check(market, completed, market_message):
    preferred = ('KR_GOVT_3Y', 'BOK_BASE_RATE') if market == 'kr' else ('DGS10', 'VIXCLS')
    eligible = {}
    for row in market_message.get('preopen_market', ()):
        series, value, observed = row.get('series'), row.get('value'), row.get('observed_date')
        if (series in preferred and isinstance(value, (int, float)) and not isinstance(value, bool)
                and isfinite(value) and row.get('source_ref') and isinstance(observed, str)):
            try:
                if date.fromisoformat(observed) <= date.fromisoformat(completed):
                    eligible[series] = row
            except ValueError:
                continue
    for series in preferred:
        if row := eligible.get(series):
            label = {'BOK_BASE_RATE': '한은 기준금리', 'KR_GOVT_3Y': '국고채 3년',
                     'DGS10': '미 국채 10년', 'VIXCLS': 'VIX'}[series]
            suffix = '%' if row.get('unit') in {'pct', 'percent', '%'} else ''
            return f"확인 · {label} {row['value']:.3f}".rstrip('0').rstrip('.') + f"{suffix} ({row['observed_date']} 관측)"
    return None


def _pending_label(status, row, omission_labels):
    if status == 'UNKNOWN_LIMIT':
        return '판단 자료 부족 (OBSERVE) · 보유 미확인 · ' + row.get('price', '가격 미확보')
    if status in omission_labels:
        return omission_labels[status]
    return status.split('_', 1)[0] + ' 타임아웃'


def _value_line(row, review):
    if (method := row.get('economic_method')) and method.get('candidate'):
        from app.services.valuation_method_owner import presentation_lines
        return presentation_lines(method, compact=True)[0]
    if candidate := review.get('candidate'):
        from app.services.new_buyer_v2_contract import price_method
        from app.services.price_structure_v3_renderer_service import _price_display

        low, high = (_price_display(candidate[k], candidate['currency']) for k in ('low', 'high'))
        line = f'조건부 {price_method(candidate)} 가치 범위 {low}–{high}'
        side = review.get('preferred_boundary')
        if side in {'LOW', 'HIGH'} and row['economic_preferred'] not in {'미산출', '선호가 미선택'}:
            line += f" · {row['economic_preferred']}"
        else:
            line += ' · 선호가 미선택'
        if candidate.get('quote_basis_comparable') is not True and '가격기준 미확정' not in line:
            line += ' · 현재가 비교 기준 미확정'
        return line
    if review.get('arithmetic_count'):
        return ('경제 가치 범위 미선택' if review.get('selectable_count') else '경제 가격 후보 선택 제한')
    if review.get('archive_outcome') == 'FILING_BASIS_UNAVAILABLE':
        return '경제 가격 미산출 (공시 분모 기준 미확보)'
    return None


def _technical_line(row):
    fields = []
    rr = row.get('rr')
    rr2 = row.get('rr2')
    if rr and rr not in {'미산출', '구조 재검토'}:
        fields.append('현재 RR ' + rr)
    if rr2 and rr2 not in {'미산출', '구조 재검토'} and (not fields or rr2 != '교집합 없음'):
        fields.append('지지 진입 가정 RR2 ' + rr2)
    return ' · '.join(fields)


def _action_line(row):
    action = _text(row['action']).removeprefix('신규 ')
    if _units(action) <= 62 or row['action_class'] in {'REVIEW_NOW', 'CONDITIONAL'}:
        return action, False
    main, marker, observation = action.partition(' · 가격 관찰: ')
    if marker:
        first_condition = observation.split(' · ', 1)[0]
        action = f'{main} · {first_condition}'
        return action, first_condition != observation
    conditions = action.split(' · ')
    if len(conditions) > 2:
        stance = '대기' if row['action_class'] == 'WAIT' else '회피'
        return f"{stance} · {' · '.join(conditions[:2])}", True
    return action, False


def render_regular_summary(*, market, completed, cutoff, rows, context, market_message, omission_labels):
    stamp = datetime.fromisoformat(cutoff).astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()
    done = [row for row in rows if row['status'] == 'COMPLETE']
    counts = {state: sum(row['action_class'] == state for row in done)
              for state in ('REVIEW_NOW', 'CONDITIONAL', 'WAIT', 'AVOID')}
    view = context['market_view']
    lines = [('한국' if market == 'kr' else '미국') + ' 종목 Summary',
        f'기준 완료장 {completed} · 분석 기준일 {stamp} KST',
        f"분석 완료 {len(done)}/{len(rows)} · 신규 검토 {counts['REVIEW_NOW']} · 조건부 {counts['CONDITIONAL']}"
        f" · 대기 {counts['WAIT']} · 회피 {counts['AVOID']} · 미완료·제한 {len(rows) - len(done)}", '',
        '시장 · ' + _MARKET_REGIME[view['regime']]]
    if breadth := view['breadth']:
        lines[-1] += ' · ' + breadth['text']
    dated = _dated_check(market, completed, market_message)
    if view['caution']:
        lines.append('확인 · ' + view['caution']['text'])
    elif dated:
        lines.append(dated)
    nights = market_message.get('completed_kr_night_summary') or []
    if nights:
        first = nights[0]
        lines.append(f"한국 완료 야간 {first['date']} · 계약별 비교는 시장 상세 참조")
    for caution in market_message.get('kis_night_missing', ()):
        lines.append(caution)
    if done:
        lines.extend(('', '신규 투자자'))
    names, stocks = context['names'], context['stocks']
    missing_history = set()
    no_preferred = 0
    condensed = False
    for row in done:
        ticker = row['ticker']
        label = _label(row, names)
        action, shorter = _action_line(row)
        condensed |= shorter
        lines.append(f"{label} · 기업 평가 {row['overall']} · 신규 {action}"
                     f"{' · 보유 ' + row['holder'] if row['holder'] not in _RISK_DISPOSITIONS else ''}")
        business = (stocks.get(ticker) or {}).get('business')
        review = row.get('price_review') or {}
        if business:
            lines.append('사업 · ' + business['text'])
        else:
            lines.append('사업 근거는 종목 상세 참조')
        if technical := _technical_line(row):
            lines.append('기술 · ' + technical)
        if (row.get('preopen') or {}).get('close_reason') == 'COMPLETED_CLOSE_UNAVAILABLE':
            lines.append('완료 종가 미확보 · 가격 비교 제한')
        if value := _value_line(row, review):
            lines.append('가치 · ' + value)
        if ((row.get('preopen') or {}).get('economics') or {}).get('price') is None:
            no_preferred += 1
        for entries in review.get('inputs', {}).values():
            missing_history.update(method for method, sample in entries.items()
                                   if sample.get('history_status') in {'MISSING', 'INSUFFICIENT'})
    if risks := [row for row in done if row['holder'] in _RISK_DISPOSITIONS]:
        lines.extend(('', '보유 위험'))
        for row in risks:
            risk = (stocks.get(row['ticker']) or {}).get('holder_risk')
            reason = risk['text'] if risk else '보유 판단 근거는 종목 상세 참조'
            lines.append(f"{_label(row, names)} · 보유 {row['holder']} · {reason}")
    if pending := [row for row in rows if row['status'] != 'COMPLETE']:
        lines.extend(('', '미완료·제한'))
        for row in pending:
            lines.append(f"{_label(row, names)} — {_pending_label(row['status'], row, omission_labels)}")
    if no_preferred or missing_history or condensed:
        lines.extend(('', '공통 제약'))
        if no_preferred:
            lines.append(f'경제적 선호가격 미채택 {no_preferred}/{len(done)}종목 · 기술 지지·RR 조건과 별개')
        if missing_history:
            lines.append('·'.join(sorted(missing_history)) + ' 적격 역사분포 부족 또는 미확보 · 종목별 범위는 상세 참조')
        if condensed:
            lines.append('행동별 추가 가격 조건은 종목 상세 참조')
    return '\n'.join(lines)
