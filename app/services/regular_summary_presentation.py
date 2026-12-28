"""Action-first regular Summary from already accepted, dated research records."""

from datetime import date, datetime
from math import isfinite
from zoneinfo import ZoneInfo

from app.services.unified_snapshot_contract import digest
from app.services.investor_display import DISPLAY_REVISION, REFINED_DISPLAY_REVISIONS, INVESTOR_DISPLAY_REVISIONS

REGULAR_ACTION_SUMMARY = 'regular-action-summary-v1'
REGULAR_ACTION_SUMMARY_V2 = 'regular-action-summary-v2'
REGULAR_ACTION_SUMMARY_V3 = 'regular-action-summary-v3'
REGULAR_ACTION_SUMMARY_V4 = 'regular-action-summary-v4'
REGULAR_ACTION_SUMMARY_V5 = 'regular-action-summary-v5'
REGULAR_ACTION_SUMMARY_V6 = 'regular-action-summary-v6'
REGULAR_ACTION_SUMMARY_V7 = 'regular-action-summary-v7'
REGULAR_ACTION_SUMMARIES = {REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARY_V2,
                            REGULAR_ACTION_SUMMARY_V3, REGULAR_ACTION_SUMMARY_V4,
                            REGULAR_ACTION_SUMMARY_V5, REGULAR_ACTION_SUMMARY_V6, REGULAR_ACTION_SUMMARY_V7}
_QUALITY_PRESENTATIONS = {REGULAR_ACTION_SUMMARY_V2, REGULAR_ACTION_SUMMARY_V3,
                         REGULAR_ACTION_SUMMARY_V4, REGULAR_ACTION_SUMMARY_V5, REGULAR_ACTION_SUMMARY_V6, REGULAR_ACTION_SUMMARY_V7}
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
    if text and (limit is None or _units(text) <= limit) and refs:
        return dict(text=text, path=path, refs=list(dict.fromkeys(refs)))
    return None


def _stock_context(ticker, core, decision, b2, limit, *, quality=False, investor_conditions=False,
                   complete_risk=False):
    assessment = core.get('business_assessment') or {}
    b2_decision = (b2.get('result', {}).get('output') or {}).get('new_buyer_shadow') or {}
    refs = set(b2_decision.get('valuation_context', {}).get('business_evidence_refs', ()))
    refs.update((decision.get('business_reason_refs') or {}).get('overall', ()))
    priorities = {name: i for i, name in enumerate(_FACET_ORDER)}
    def facet_order(pair):
        cited = not set(pair[1]['evidence_refs']) <= refs
        priority = priorities.get(pair[1]['facet'], len(priorities))
        return (priority, cited, pair[0]) if quality else (cited, priority, pair[0])

    facets = sorted(enumerate(assessment.get('facets', ())), key=facet_order)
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
                         f'{prefix}/risk_materiality/{i}/reason', row['evidence_refs'],
                         None if complete_risk else 155))), None)
        if risk is None:
            risk = _quote(decision.get('holder_reason'), f'B/decisions/{ticker}/holder_axis/holder_reason',
                          decision.get('holder_reason_evidence_refs', ()), None if complete_risk else 155)
    result = dict(business=business, holder_risk=risk)
    if complete_risk:
        # Accepted risk prose is already contract-bounded. Display length is not
        # another risk-admission rule; keep every distinct material passage and
        # its complete counterevidence. The existing transport splitter owns size.
        material = []
        seen = set()
        for i, row in enumerate(assessment.get('risk_materiality', ())):
            quote = (_quote(row['reason'], f'{prefix}/risk_materiality/{i}/reason',
                            row['evidence_refs'], None)
                     if row.get('assessment') == 'CURRENT_MATERIAL' else None)
            if quote is not None and quote['text'] not in seen:
                material.append(quote)
                seen.add(quote['text'])
        result['material_risks'] = material
    if quality:
        # Ordinary burdens are meaningful even with a HOLDABLE conclusion.
        # Quote an accepted assessment; never infer polarity from a sector/name.
        order = {'CURRENT_MATERIAL': 0, 'ORDINARY_BURDEN': 1, 'UNRESOLVED': 2}
        risks = sorted(enumerate(assessment.get('risk_materiality', ())),
                       key=lambda pair: (order.get(pair[1].get('assessment'), 3), pair[0]))
        counter = next((quote for i, row in risks if (quote := _quote(row['reason'],
            f'{prefix}/risk_materiality/{i}/reason', row['evidence_refs'], 230))), None)
        if counter is None:
            counter = next((quote for i, row in facets
                if row['facet'] in {'EARNINGS_QUALITY', 'CASH_AND_CAPITAL', 'PER_SHARE'}
                and (quote := _quote(row['reason'], f'{prefix}/facets/{i}/reason',
                                    row['evidence_refs'], 230)) and quote != business), None)
        result['economic_check'] = counter
    if investor_conditions:
        # Preserve a whole accepted cash/per-share explanation when the compact
        # business and risk quotations do not already show it.
        shown = {quote['text'] for quote in result.values() if quote}
        result['cash_and_share'] = next((quote for i, row in facets
            if row['facet'] in {'CASH_AND_CAPITAL', 'PER_SHARE'}
            and (quote := _quote(row['reason'], f'{prefix}/facets/{i}/reason',
                                row['evidence_refs'], 230)) and quote['text'] not in shown), None)
    return result


def project_regular_summary(*, market, generation, subjects, roster, market_decision, cores, decisions, b2_rows,
                            presentation_version=REGULAR_ACTION_SUMMARY, display_revision=DISPLAY_REVISION):
    """Take bounded quotations and parent references, without changing detailed plan rows."""
    if (presentation_version not in REGULAR_ACTION_SUMMARIES
            or market_decision.get('market') != market.upper() or market_decision.get('regime') not in _MARKET_REGIME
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
    market_refs = (*market_decision.get('supporting_refs', ()), *market_decision.get('contradicting_refs', ()))
    market_view = dict(regime=market_decision['regime'], decision_sha256=digest(market_decision),
        breadth=_quote(market_decision.get('breadth_state'), 'MARKET/breadth_state', market_refs,
                       None if presentation_version == REGULAR_ACTION_SUMMARY_V7 else 156),
        caution=_quote(market_decision.get('rates_or_macro_context'), 'MARKET/rates_or_macro_context',
                       market_decision.get('macro_context_refs', ()),
                       None if presentation_version == REGULAR_ACTION_SUMMARY_V7 else 140))
    # When the cohort grows, keep the accepted action/condition lines and refer to detail
    # rather than chopping a rationale mid-statement to fit a transport target.
    quality = presentation_version in _QUALITY_PRESENTATIONS
    limit = 230 if quality else max(100, min(150, 1500 // max(len(b2_rows), 1)))
    stocks = {ticker: _stock_context(ticker, cores.get(ticker, {}), decisions.get(ticker, {}), b2_rows[ticker], limit,
                                    quality=quality,
                                    investor_conditions=presentation_version == REGULAR_ACTION_SUMMARY_V3,
                                    complete_risk=presentation_version in {REGULAR_ACTION_SUMMARY_V6, REGULAR_ACTION_SUMMARY_V7})
              for ticker in subjects if ticker in b2_rows}
    if presentation_version in {REGULAR_ACTION_SUMMARY_V4, REGULAR_ACTION_SUMMARY_V5, REGULAR_ACTION_SUMMARY_V6, REGULAR_ACTION_SUMMARY_V7}:
        for ticker, stock in stocks.items():
            accepted = (b2_rows[ticker].get('result', {}).get('output') or {}).get('new_buyer_shadow') or {}
            valuation = accepted.get('valuation_context') or {}
            refs = (*valuation.get('valuation_evidence_refs', ()),
                    *valuation.get('business_evidence_refs', ()), *accepted.get('reason_evidence_refs', ()))
            stock['economic_reason'] = _quote(accepted.get('economic_reason'),
                f'B2/{ticker}/output/new_buyer_shadow/economic_reason', refs,
                None if presentation_version == REGULAR_ACTION_SUMMARY_V7 else 600)
            if presentation_version == REGULAR_ACTION_SUMMARY_V7:
                # row.economic is the accepted new_buyer action. Preserve the
                # distinct accepted valuation context in this new view only.
                state_refs = (*valuation.get('valuation_evidence_refs', ()),
                              *valuation.get('business_evidence_refs', ()))
                if proof := valuation.get('all_metrics_unusable_proof_ref'):
                    state_refs += (proof,)
                state = valuation.get('state')
                stock['valuation_state'] = (dict(state=state,
                    path=f'B2/{ticker}/output/new_buyer_shadow/valuation_context/state',
                    refs=list(dict.fromkeys(state_refs)), authority=valuation.get('authority'))
                    if state in {'SUPPORTIVE', 'NEUTRAL', 'BURDENSOME', 'UNRESOLVED'} and state_refs else None)
    if presentation_version == REGULAR_ACTION_SUMMARY_V7:
        # Whole accepted reasons are bounded by their model contract. A display
        # length target must not remove the holder alternatives or macro risk.
        for ticker, stock in stocks.items():
            decision = decisions.get(ticker) or {}
            stock['holder_reason'] = _quote(decision.get('holder_reason'),
                f'B/decisions/{ticker}/holder_axis/holder_reason',
                (*decision.get('holder_reason_evidence_refs', ()),
                 *(decision.get('business_reason_refs') or {}).get('holder', ()),
                 *decision.get('holder_valuation_refs', ())), None)
        market_view['leadership'] = _quote(market_decision.get('leadership'),
                                           'MARKET/leadership', market_refs, None)
        # New views opt into investor-facing clarifications. Retained V7
        # contexts have no marker and continue to reconstruct their own bytes.
        if display_revision not in INVESTOR_DISPLAY_REVISIONS:
            raise ValueError('regular_summary_display_revision')
        market_view['display_revision'] = display_revision
    result = dict(market=market, generation=generation, roster_sha256=roster['sha256'], names=names,
                  market_view=market_view, stocks=stocks)
    if quality:
        partials = {}
        for ticker in subjects:
            if ticker in b2_rows or not (cores.get(ticker) or decisions.get(ticker)):
                continue
            core, decision = cores.get(ticker, {}), decisions.get(ticker, {})
            partials[ticker] = dict(accepted_stage='B' if decision else 'CORE',
                core_sha256=digest(core) if core else None,
                decision_sha256=digest(decision) if decision else None,
                business=_stock_context(ticker, core, decision, {}, 230, quality=True)['business'],
                final_judgment=False)
        result.update(projection_version=presentation_version, partials=partials)
    return result


def verify_regular_context(context, *, market, generation, subjects, rows,
                           presentation_version=REGULAR_ACTION_SUMMARY):
    quality = presentation_version in _QUALITY_PRESENTATIONS
    fields = {'market', 'generation', 'roster_sha256', 'names', 'market_view', 'stocks'}
    if quality:
        fields.update(('projection_version', 'partials'))
    if (not isinstance(context, dict) or set(context) != fields
            or (context['market'], context['generation']) != (market, generation)
            or set(context['names']) - set(subjects) or set(context['stocks']) - set(subjects)
            or context['market_view']['regime'] not in _MARKET_REGIME):
        raise ValueError('regular_summary_projection_scope')
    if quality:
        import re
        complete = {row['ticker'] for row in rows if row['status'] == 'COMPLETE'}
        if (context['projection_version'] != presentation_version
                or set(context['partials']) - (set(subjects) - complete)):
            raise ValueError('regular_summary_partial_scope')
        for value in context['partials'].values():
            parent = value.get('decision_sha256') if value.get('accepted_stage') == 'B' else value.get('core_sha256')
            if (set(value) != {'accepted_stage', 'core_sha256', 'decision_sha256', 'business', 'final_judgment'}
                    or value['accepted_stage'] not in {'CORE', 'B'} or value['final_judgment'] is not False
                    or not re.fullmatch(r'[a-f0-9]{64}', parent or '')):
                raise ValueError('regular_summary_partial_stage')
    for row in rows:
        if 'source_quality' in row:
            from app.services.source_quality_presentation import verify_projection
            verify_projection(row['source_quality'], ticker=row['ticker'])
        parent = (row.get('preopen') or {}).get('security') or {}
        name = context['names'].get(row['ticker'])
        if (name and parent.get('ticker') == row['ticker'] and parent.get('canonical_security_id')
                and (name['security_id'] != parent['canonical_security_id']
                     or name['name'] != _text(parent.get('company_name')))):
            raise ValueError('regular_summary_security_identity_changed')


def supplement_regular_context(context, completed):
    """Project successful B2 supplements without rewriting the retained base."""
    if not context or context.get('projection_version') not in _QUALITY_PRESENTATIONS:
        return context
    from copy import deepcopy

    result = deepcopy(context)
    for ticker in completed:
        partial = result['partials'].pop(ticker, None)
        if partial is not None:
            result['stocks'][ticker] = dict(business=partial['business'], holder_risk=None, economic_check=None)
    return result


def bind_v7_detail_quotes(context, messages):
    """Reuse accepted display text, including provider-native US forward P/E.

    US forward ratios can be display-eligible in the detailed plan while their
    generic numeric registry row is audit-only. Reusing the accepted line keeps
    that distinction; it does not promote a registry field to prose or derive
    an EPS. The existing Summary binding still owns the complete stock rows.
    """
    from copy import deepcopy

    if context.get('projection_version') != REGULAR_ACTION_SUMMARY_V7:
        return context
    result = deepcopy(context)
    from app.services.investor_display import AXIS_LABELS
    revision = result.get('market_view', {}).get('display_revision')
    clarity = revision in INVESTOR_DISPLAY_REVISIONS
    refined = revision in REFINED_DISPLAY_REVISIONS
    # Reconstruct these display-only quotes on every readback; a retained quote
    # is never a replacement for its accepted detailed message.
    for stock in result['stocks'].values():
        stock.pop('valuation_lines', None)
        if clarity:
            stock.pop('barrier_sensitivity', None)
            stock.pop('price_basis_lines', None)
        if refined:
            stock.pop('judgment_price_scope', None)
        if (stock.get('holder_reason') or {}).get('path', '').startswith('DETAIL/'):
            stock.pop('holder_reason', None)
    for message in messages:
        ticker = message.get('message_id')
        row = message.get('summary_row') or {}
        text = message.get('text')
        if (ticker not in result['stocks'] or row.get('status') != 'COMPLETE'
                or row.get('ticker') != ticker or not isinstance(text, str)
                or message.get('generation_id') != result['generation']
                or not message.get('plan_sha256')
                or row.get('plan_sha256') != message['plan_sha256']
                or message.get('content_sha256') != digest(text)):
            continue
        stock = result['stocks'][ticker]
        lines = text.splitlines()
        quotes = []
        # Exact labels are already produced by the existing detailed renderer.
        # Ambiguous repeated labels are not silently resolved by this view.
        for label in ('PER:', 'PBR:', 'fPER(FY1):'):
            matches = [(index, line) for index, line in enumerate(lines) if line.startswith(label)]
            if len(matches) != 1:
                continue
            index, line = matches[0]
            quotes.append(dict(text=line, path=f'DETAIL/{ticker}/lines/{index}',
                parent_plan_sha256=message['plan_sha256'],
                parent_content_sha256=message['content_sha256'],
                source_kind='ACCEPTED_DETAIL_DISPLAY'))
        stock['valuation_lines'] = quotes
        if refined:
            from app.services.judgment_price_scope_display import PREFIX
            matches = [(index, line) for index, line in enumerate(lines) if line.startswith(PREFIX)]
            if len(matches) == 1:
                index, line = matches[0]
                stock['judgment_price_scope'] = dict(text=line, path=f'DETAIL/{ticker}/lines/{index}',
                    parent_plan_sha256=message['plan_sha256'],
                    parent_content_sha256=message['content_sha256'],
                    source_kind='ACCEPTED_DETAIL_DISPLAY')
        if clarity:
            # Both passages already belong to the detailed accepted plan.
            # Copy their exact numbers and role qualifiers; this view does
            # not call a ratio owner or combine chart and valuation prices.
            for prefix, key in (
                ('중간 관찰 장벽 기준 RR 민감도 ', 'barrier_sensitivity'),
                ('가격 기준 제한 · ', 'price_basis_lines'),
            ):
                matches = [(index, line) for index, line in enumerate(lines) if line.startswith(prefix)]
                if len(matches) != 1:
                    continue
                index, line = matches[0]
                stock[key] = dict(text=line, path=f'DETAIL/{ticker}/lines/{index}',
                    parent_plan_sha256=message['plan_sha256'],
                    parent_content_sha256=message['content_sha256'],
                    source_kind='ACCEPTED_DETAIL_DISPLAY')
        if not stock.get('holder_reason'):
            markers = ['\n기업 기준 보유 판단: ' + str(row.get('holder')) + '\n']
            if clarity:
                markers.append('\n' + AXIS_LABELS['holder'] + ': ' + str(row.get('holder')) + '\n')
            matches = [marker for marker in markers if text.count(marker) == 1]
            if len(matches) == 1:
                marker, = matches
                paragraph, end, _ = text.partition(marker)[2].partition('\n판단 균형:')
                if end and paragraph.strip() and '\n\n' not in paragraph:
                    stock['holder_reason'] = dict(text=paragraph.strip(),
                        path=f'DETAIL/{ticker}/holder_reason', refs=[message['plan_sha256']],
                        parent_content_sha256=message['content_sha256'])
    return result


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


def _value_line(row, review, *, include_method_limits=False):
    base = _value_line_base(row, review, include_method_limits=include_method_limits)
    from app.services.valuation_price_implications import compact_expectation_line
    expectation = compact_expectation_line(row.get('economic_method') or {})
    if base and expectation:
        return base + ' · ' + expectation
    return expectation or base


def _value_line_base(row, review, *, include_method_limits=False):
    method = row.get('economic_method')
    if method and method.get('candidate'):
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
    if include_method_limits and method:
        # The filing-history outcome owns only that historical method. An
        # independent FY1/book method has its own accepted selection and limits.
        from app.services.valuation_method_owner import presentation_lines
        return presentation_lines(method, compact=True)[0]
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


def _investor_technical_lines(row):
    """Show the already accepted conditions; no price or RR recalculation."""
    fields = []
    if state := _text(row.get('technical')):
        fields.append(state)
    if technical := _technical_line(row):
        fields.append(technical)
        if row.get('rr2') == '교집합 없음' and 'RR2 교집합 없음' not in technical:
            fields.append('지지 진입 가정 RR2 교집합 없음')
    if (row.get('rr') not in {None, '', '미산출', '구조 재검토'}
            and (basis := _text(row.get('rr_basis')))):
        fields.append(basis)
    lines = ['기술 · ' + ' · '.join(fields)] if fields else []
    support = _text(row.get('support'))
    if (row.get('entry_quality') != 'BLOCKED' and support
            and support not in {'미산출', '구조 재검토'} and support != row.get('rr2')):
        lines.append('관찰 지지 · ' + support)
    if invalidation := _text(row.get('invalidation')):
        lines.append(invalidation)
    return lines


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
    if context.get('projection_version') == REGULAR_ACTION_SUMMARY_V7:
        from app.services.regular_summary_compact import render_v7
        return render_v7(market=market, completed=completed, cutoff=cutoff, rows=rows,
            context=context, market_message=market_message, omission_labels=omission_labels)
    if context.get('projection_version') == REGULAR_ACTION_SUMMARY_V6:
        from app.services.regular_summary_compact import render_v6
        return render_v6(market=market, completed=completed, cutoff=cutoff, rows=rows,
            context=context, market_message=market_message, omission_labels=omission_labels)
    if context.get('projection_version') in {REGULAR_ACTION_SUMMARY_V4, REGULAR_ACTION_SUMMARY_V5}:
        from app.services.regular_summary_compact import render
        return render(market=market, completed=completed, cutoff=cutoff, rows=rows,
            context=context, market_message=market_message, omission_labels=omission_labels,
            method_coverage=context.get('projection_version') == REGULAR_ACTION_SUMMARY_V5)
    stamp = datetime.fromisoformat(cutoff).astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()
    done = [row for row in rows if row['status'] == 'COMPLETE']
    counts = {state: sum(row['action_class'] == state for row in done)
              for state in ('REVIEW_NOW', 'CONDITIONAL', 'WAIT', 'AVOID')}
    view = context['market_view']
    investor_conditions = context.get('projection_version') == REGULAR_ACTION_SUMMARY_V3
    from app.services.source_quality_presentation import limitation_periods, presentation_lines
    quality_marked = [row for row in done if 'source_quality' in row]
    quality_rows = [row for row in quality_marked
                    if (row['source_quality'].get('technical') or {}).get('periods')]
    limited_rows = [row for row in quality_rows if limitation_periods(row['source_quality'])]
    completion = ('미완료 ' if quality_marked else '미완료·제한 ') + str(len(rows) - len(done))
    lines = [('한국' if market == 'kr' else '미국') + ' 종목 Summary',
        f'기준 완료장 {completed} · 분석 기준일 {stamp} KST',
        f"분석 완료 {len(done)}/{len(rows)} · 신규 검토 {counts['REVIEW_NOW']} · 조건부 {counts['CONDITIONAL']}"
        f" · 대기 {counts['WAIT']} · 회피 {counts['AVOID']} · {completion}", '',
        '시장 · ' + _MARKET_REGIME[view['regime']]]
    if quality_marked:
        lines.insert(3, (f'기술지표 자료 제한 {len(limited_rows)}/{len(quality_rows)}종목 확인 · 분석 완료와 별도 집계'
                        if quality_rows else '기술지표 자료 제한 집계 불가 · 확인 자료 없음'))
        if len(quality_rows) < len(done):
            lines.insert(4, f'기술지표 제한 집계 미확인 {len(done) - len(quality_rows)}종목')
        lines.insert(5 if len(quality_rows) < len(done) else 4,
                     '뉴스·가치평가 자료의 완전성을 뜻하지 않으며 각 자료의 제한은 상세 참조')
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
        quoted_price = f" · 기준가격 {row['price']}" if investor_conditions and row.get('price') else ''
        lines.append(f"{label}{quoted_price} · 기업 평가 {row['overall']} · 신규 {action}"
                     f"{' · 보유 ' + row['holder'] if row['holder'] not in _RISK_DISPOSITIONS else ''}")
        business = (stocks.get(ticker) or {}).get('business')
        review = row.get('price_review') or {}
        if business:
            lines.append('사업 · ' + business['text'])
        else:
            lines.append('사업 근거는 종목 상세 참조')
        stock = stocks.get(ticker) or {}
        check = stock.get('economic_check')
        if check and check not in (business, stock.get('holder_risk')):
            lines.append('점검 · ' + check['text'])
        if investor_conditions and stock.get('cash_and_share'):
            lines.append('현금·주당가치 · ' + stock['cash_and_share']['text'])
        if investor_conditions:
            lines.extend(_investor_technical_lines(row))
        elif technical := _technical_line(row):
            lines.append('기술 · ' + technical)
        if 'source_quality' in row:
            lines.extend(presentation_lines(row['source_quality']))
        if investor_conditions and row.get('financial_limitation'):
            from app.services.financial_limitation_presentation import limitation_lines
            lines.extend(limitation_lines(row['financial_limitation'], compact=True))
        if (row.get('preopen') or {}).get('close_reason') == 'COMPLETED_CLOSE_UNAVAILABLE':
            lines.append('완료 종가 미확보 · 가격 비교 제한')
        if value := _value_line(row, review, include_method_limits=investor_conditions):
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
            pending_label = _pending_label(row['status'], row, omission_labels)
            if investor_conditions and row['status'] == 'UNKNOWN_LIMIT':
                pending_label = '판단 자료 부족 (OBSERVE) · 신규·보유 판단 미확정 · ' + row.get('price', '가격 미확보')
            lines.append(f"{_label(row, names)} — {pending_label}")
            if investor_conditions and row.get('financial_limitation'):
                from app.services.financial_limitation_presentation import limitation_lines
                lines.extend(limitation_lines(row['financial_limitation'], compact=True))
            deferred = row.get('retry_not_attempted')
            if deferred in {'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET'}:
                reason = ('보호 일정·실행 마감' if deferred == 'NOT_ATTEMPTED_DEADLINE' else '실행 계획 호출 한도')
                lines.append(f'남은 재시도 미실행 · {reason}')
            partial = context.get('partials', {}).get(row['ticker'])
            if partial:
                lines.append(f"중간 결과 · {partial['accepted_stage']} 단계 수락자료 보존 · 최종 종목 판단 미완료")
                if partial['business']:
                    lines.append('중간 사업 근거 · ' + partial['business']['text'])
                lines.append('신규 가격·진입 및 최종 보유 판단은 완료되지 않음')
    if no_preferred or missing_history or condensed:
        lines.extend(('', '공통 제약'))
        if no_preferred:
            lines.append(f'경제적 선호가격 미채택 {no_preferred}/{len(done)}종목 · 기술 지지·RR 조건과 별개')
        if missing_history:
            lines.append('·'.join(sorted(missing_history)) + ' 적격 역사분포 부족 또는 미확보 · 종목별 범위는 상세 참조')
        if condensed:
            lines.append('행동별 추가 가격 조건은 종목 상세 참조')
    return '\n'.join(lines)
