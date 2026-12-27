"""Read-only investor-report projection of already accepted render objects.

No valuation, indicator, scenario or decision calculation belongs here.  Numeric
cards use existing selected display bindings and reported comparison lineage;
missing values remain missing.  The original accepted texts stay attached.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from math import isfinite
from typing import Any, Mapping

REPORT_VERSION = 'investor-report-v1'
_FINANCIAL_LABELS = {
    'revenue': '매출액', 'operating_income': '영업이익', 'bank_net_revenue': '은행 순수익(이자비용 차감 후)', 'basic_eps': '기본 EPS',
    'diluted_eps': '희석 EPS', 'operating_cash_flow': '영업현금흐름',
    'ppe_capex_cash_outflow': '유형자산 취득 현금지출',
    'gross_profit': '매출총이익', 'selling_general_administrative_expense': '판매비와관리비',
    'net_income': '전체 순이익', 'owners_parent_net_income': '지배기업 소유주 귀속 순이익',
}
_DURATION_DISPLAY_METRICS = {
    'operating_cashflow', 'gross_profit', 'selling_general_administrative_expense',
    'net_income', 'owners_parent_net_income',
}
_REGIME_LABELS = {
    'BROAD_RISK_OFF': '시장 전반 위험 회피', 'BROAD_RISK_ON': '시장 전반 위험 선호',
    'NARROW_LEADERSHIP': '일부 업종 주도', 'MIXED': '혼조', 'UNKNOWN': '판단 자료 부족',
}


def _mapping(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _rows(value: Any) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ''


def _copy(value: Any) -> Any:
    return deepcopy(value)


def _first(values):
    return next((v for v in values if v is not None), None)


def _source_context(source):
    source = _mapping(source)
    if 'packet' in source:
        return _mapping(_mapping(source['packet']).get('market_context'))
    return source


def _fact_fields(fact):
    return _mapping(_mapping(fact).get('fields'))


def _bound_fields(item, fact_id=None):
    return {
        _text(b.get('field_path')).removeprefix('fields.'): b
        for b in _rows(item.get('bindings'))
        if isinstance(b, Mapping) and (fact_id is None or b.get('fact_id') == fact_id)
    }


def _bound_value(bindings, *names):
    return _first(_mapping(bindings.get(n)).get('value') for n in names)


def _metric(item, fact, *, label=None, fact_id=None):
    fields = _fact_fields(fact)
    bindings = _bound_fields(item, fact_id)
    value_binding = _first(bindings.get(k) for k in ('close', 'value', 'level_pct', 'level', 'price_usd_per_barrel'))
    value_binding = _mapping(value_binding)
    publication = _mapping(fields.get('publication_context'))
    return {
        'label': label or item.get('label') or fields.get('label'),
        'series': fields.get('series_code') or fields.get('symbol') or fact_id,
        'universe': fields.get('market_scope') or fields.get('venue'),
        'value': value_binding.get('value'), 'unit': value_binding.get('unit'),
        'change_pct': _bound_value(bindings, 'return_pct', 'change_pct'),
        'change_bp': _bound_value(bindings, 'change_bp'),
        'change_value': _bound_value(bindings, 'change_value'),
        'previous_value': _bound_value(bindings, 'previous_close', 'previous_value', 'previous_level_pct'),
        'observed_date': fact.get('as_of_date') or publication.get('observation_date'),
        'previous_observed_date': fields.get('previous_observation_date'),
        'provider': fields.get('provider') or fact.get('source'),
        'source_ref': fact_id, 'source_refs': _copy(item.get('fact_ids', [])),
        'publication_state': publication.get('freshness_state'),
        'note': item.get('text', ''), 'available': item.get('status') == 'AVAILABLE',
    }


def project_market_display(display_plan, source_market_context, decision=None):
    """Project only the numbers selected by the existing MarketDisplayPlan owner.

    ``source_market_context`` is packet.market_context; a full source wrapper is
    also accepted.  The plan and source must already belong to the same accepted
    render.  This is presentation, not a new authorization or validation layer.
    """
    display = _mapping(display_plan)
    source = _source_context(source_market_context)
    decision = _mapping(decision)
    facts = {f.get('fact_id'): f for f in _rows(source.get('fact_catalog')) if isinstance(f, Mapping)}
    result = {
        'indices': [], 'auxiliary': [], 'sectors': [], 'flows': [], 'breadth': [],
        'fx': [], 'rates': [], 'night_futures': [], 'unavailable': [],
        'regime': decision.get('market_regime') or decision.get('regime'),
        'confidence': decision.get('confidence'), 'completed': display.get('completed_session'),
        'notes': [], 'interpretation': {},
    }
    regime = result['regime']
    result['regime_label'] = _REGIME_LABELS.get(regime, regime or '시장 판단 자료 부족')
    for key in ('breadth_state', 'leadership', 'flows_or_participation', 'rates_or_macro_context'):
        if isinstance(decision.get(key), str):
            result['interpretation'][key] = decision[key]
    universes = {}
    for item in _rows(display.get('items')):
        if not isinstance(item, Mapping):
            continue
        block = item.get('block_id')
        if block in {'header', 'judgment'}:
            continue
        if item.get('status') != 'AVAILABLE':
            result['unavailable'].append({'section': block, 'label': item.get('label'), 'text': item.get('text')})
            continue
        refs = _rows(item.get('fact_ids'))
        primary = refs[0] if refs else None
        fact = _mapping(facts.get(primary))
        fields = _fact_fields(fact)
        if block in {'indices', 'style', 'macro', 'fx'}:
            metric = _metric(item, fact, fact_id=primary)
            if block == 'fx' and not _number(metric['value']):
                # Retained ECOS display-only rows may carry a typed proof rather
                # than a numeric registry binding.  Never parse their text.
                proof = _mapping(item.get('proof'))
                observation = _mapping(proof.get('observation'))
                metric.update({k: observation[k] for k in (
                    'value', 'change_pct', 'change_value', 'observation_date', 'comparison_date') if k in observation})
                if 'observation_date' in metric:
                    metric['observed_date'] = metric.pop('observation_date')
                if 'comparison_date' in metric:
                    metric['previous_observed_date'] = metric.pop('comparison_date')
            result[{'indices': 'indices', 'style': 'auxiliary', 'macro': 'rates', 'fx': 'fx'}[block]].append(metric)
        elif block == 'sectors':
            proof = _mapping(item.get('proof'))
            universe = proof.get('venue')
            if not universe:
                continue
            group = universes.setdefault(universe, {
                'universe': universe, 'top': [], 'bottom': [], 'partial': bool(proof.get('partial')),
                'taxonomy': proof.get('taxonomy'), 'observed_date': proof.get('session'),
            })
            ranking = 'top' if _text(item.get('label')).endswith('TOP3') else 'bottom'
            for binding in _rows(item.get('bindings')):
                ref = binding.get('fact_id')
                f = _mapping(facts.get(ref)); ff = _fact_fields(f)
                if binding.get('field_path') != 'fields.return_pct':
                    continue
                group[ranking].append({
                    'label': ff.get('sector') or ff.get('label') or ref,
                    'change_pct': binding.get('value'), 'observed_date': f.get('as_of_date'),
                    'source_ref': ref, 'unit': binding.get('unit'),
                })
        elif block == 'sector_auxiliary':
            for binding in _rows(item.get('bindings')):
                ref = binding.get('fact_id'); f = _mapping(facts.get(ref)); ff = _fact_fields(f)
                result['auxiliary'].append({
                    'label': ff.get('sector') or ff.get('label') or ff.get('series_code') or ref,
                    'series': ff.get('series_code') or ff.get('sector_code') or ref,
                    'universe': ff.get('market_scope') or ff.get('venue'),
                    'value': None, 'unit': None, 'change_pct': binding.get('value'), 'change_bp': None,
                    'observed_date': f.get('as_of_date'), 'source_ref': ref,
                    'note': item.get('text'), 'available': True,
                })
        elif block == 'flows':
            for binding in _rows(item.get('bindings')):
                ref = binding.get('fact_id'); f = _mapping(facts.get(ref)); ff = _fact_fields(f)
                value = binding.get('value')
                result['flows'].append({
                    'universe': ff.get('market_scope'), 'participant': ff.get('actor'),
                    'value': value, 'unit': binding.get('unit'), 'observed_date': f.get('as_of_date'),
                    'display_value': value / 100000000 if _number(value) and binding.get('unit') == 'KRW' else value,
                    'display_unit': '억원' if binding.get('unit') == 'KRW' else binding.get('unit'),
                    'exchange_basis': ff.get('exchange_basis', 'KRX_NXT_INTEGRATED'),
                    'source_ref': ref, 'scope': _mapping(item.get('proof')).get('scope'),
                })
        elif block == 'breadth':
            bound = _bound_fields(item)
            result['breadth'].append({
                'universe': fields.get('market_scope') or fields.get('venue') or _text(item.get('label')).removesuffix(' 등락 종목'),
                'up': _bound_value(bound, 'advance_count', 'advancers'),
                'down': _bound_value(bound, 'decline_count', 'decliners'),
                'flat': _bound_value(bound, 'unchanged_count', 'unchanged'),
                'observed': _bound_value(bound, 'eligible_count', 'observed_count'),
                'observed_date': fact.get('as_of_date'), 'source_ref': primary,
                'scope': _mapping(item.get('proof')).get('scope'),
            })
        elif block == 'night':
            if not primary or ':w' in primary or ':m' in primary:
                result['notes'].append(item.get('text', ''))
                continue
            metric = _metric(item, fact, fact_id=primary)
            if not _number(metric['value']):
                result['notes'].append(item.get('text', ''))
                continue
            metric.update({k: fields.get(k) for k in (
                'session_start_at', 'session_end_at', 'contract_code', 'contract_maturity',
                'reference_session', 'reference_date', 'reference_price', 'comparison_reason',
                'provider_raw_bas_dd', 'observation_scope')})
            metric['unit'] = metric['unit'] or 'points'
            metric['comparison_reference_session'] = fields.get('reference_session') or fields.get('comparison_reference_session')
            metric['comparison_reference_date'] = fields.get('reference_date') or fields.get('comparison_reference_date')
            metric['comparison_note'] = ('동일 계약 직전 야간 종가 대비'
                if fields.get('comparison_reason') == 'SAME_CONTRACT_PREVIOUS_NIGHT_CLOSE_VERIFIED'
                else '비교 기준 확인 필요')
            result['night_futures'].append(metric)
        else:
            if item.get('text'):
                result['notes'].append(item['text'])
    result['sectors'] = list(universes.values())
    return result


def _period(lineage):
    start = lineage.get('amount_period_start') or lineage.get('period_start')
    end = lineage.get('amount_period_end') or lineage.get('period_end')
    return {'start': start, 'end': end, 'label': f'{start}~{end}' if start and end else end,
            'role': lineage.get('amount_period_type') or lineage.get('period_role') or lineage.get('period_type')}


def _financial_pair(metric, prior, current, *, refs, basis, unit, note='', change_pct=None, provider=None):
    divisor, display_unit = (100000000, '억원') if unit == 'KRW' else (1000000, '백만 USD') if unit == 'USD' else (1, unit)
    return {'metric': metric, 'label': _FINANCIAL_LABELS.get(metric, metric),
        'previous': {'value': prior['value'], 'display_value': prior['value'] / divisor, 'display_unit': display_unit, 'period': _period(prior), 'label': _period(prior)['label']},
        'current': {'value': current['value'], 'display_value': current['value'] / divisor, 'display_unit': display_unit, 'period': _period(current), 'label': _period(current)['label']},
        'unit': unit, 'display_unit': display_unit, 'basis': basis, 'note': note, 'source_ref': refs[0], 'source_refs': refs,
        'change_pct': change_pct, 'provider': provider,
        'scope': 'REPORTED_CONTEXT_NOT_NEW_VALUATION_OR_DECISION'}


def _display_financial_metric(metric):
    return 'operating_cash_flow' if metric == 'operating_cashflow' else metric


def _matches_duration_pair(proof, metric, current, prior):
    if (proof.get('basis') != 'SAME_FILING_SAME_REPORTED_PERIOD'
            or _display_financial_metric(proof.get('metric')) != metric
            or proof.get('unit') != current['unit']
            or proof.get('current_value') != current['value'] or proof.get('prior_value') != prior['value']
            or not current.get('source_provider') or current.get('source_provider') != prior.get('source_provider')
            or current.get('currency') != prior.get('currency')
            or current['period_start'] <= prior['period_end']):
        return False
    for side, observation in (('current', current), ('prior', prior)):
        period = _mapping(proof.get(side))
        if (period.get('period_start') != observation['period_start']
                or period.get('period_end') != observation['period_end']
                or period.get('period_role') != (observation.get('period_role') or observation.get('period_type'))
                or observation['period_start'] >= observation['period_end']):
            return False
    return True


def project_financial_pairs(core_input=None, source_view=None):
    """Return only explicit reported comparisons with their original lineage.

    Revenue/operating profit use the existing comparison owner. Observation
    pairs keep the same filing, unit, scope and period role. Newly displayed
    metrics must also match the already supplied same-filing duration proof.
    """
    core = _mapping(core_input); view = _mapping(source_view)
    result = []
    for comparison in _rows(_mapping(view.get('projection')).get('comparisons')):
        metric = comparison.get('metric')
        if metric not in {'revenue', 'operating_income', 'bank_net_revenue'}:
            continue
        cur = _mapping(comparison.get('current')); prev = _mapping(comparison.get('comparison'))
        c = _mapping(cur.get('lineage')); p = _mapping(prev.get('lineage'))
        if (cur.get('prose_eligible') is not True or prev.get('prose_eligible') is not True
                or cur.get('hard_denial_reasons') or prev.get('hard_denial_reasons')
                or not _number(c.get('amount')) or not _number(p.get('amount'))
                or not c.get('amount_period_start') or not p.get('amount_period_start')
                or not c.get('amount_period_end') or not p.get('amount_period_end')
                or not c.get('statement_basis') or c.get('statement_basis') != p.get('statement_basis')
                or not c.get('currency') or c.get('currency') != p.get('currency')):
            continue
        cf = c.get('source_filing') or c.get('receipt'); pf = p.get('source_filing') or p.get('receipt')
        if not cf or cf != pf:
            continue
        refs = [c.get('source_row_identity'), p.get('source_row_identity')]
        if not all(refs):
            continue
        cautions = list(dict.fromkeys(_rows(cur.get('quality_reason_codes')) + _rows(prev.get('quality_reason_codes'))))
        result.append(_financial_pair(metric, dict(p, value=p['amount']), dict(c, value=c['amount']),
            refs=refs, basis=c['statement_basis'], unit=c['currency'],
            change_pct=comparison.get('growth_pct'), note=' · '.join(cautions),
            provider=cur.get('provider') or c.get('source_provider')))
    economic = _mapping(core.get('economic_context'))
    duration_proofs = {}
    for item in _rows(economic.get('relationships')):
        refs = _rows(_mapping(item).get('source_refs'))
        if (_mapping(item).get('kind') == 'REPORTED_DURATION_COMPARISON_CONTEXT_ONLY'
                and len(refs) == 2 and all(isinstance(ref, str) and ref for ref in refs)):
            duration_proofs.setdefault(tuple(refs), []).append(item)
    groups = {}
    for row in _rows(economic.get('observations')):
        observation = _mapping(row.get('observation'))
        original_metric = observation.get('metric')
        if original_metric not in ({'basic_eps', 'diluted_eps', 'operating_cash_flow',
                                    'ppe_capex_cash_outflow'} | _DURATION_DISPLAY_METRICS):
            continue
        if (original_metric in _DURATION_DISPLAY_METRICS
                and row.get('kind') != 'REPORTED_ABSOLUTE_CONTEXT_ONLY'):
            continue
        metric = _display_financial_metric(original_metric)
        if row.get('kind') == 'FILING_EXCERPT_CONTEXT_ONLY' or not _number(observation.get('value')):
            continue
        doc = observation.get('source_document_id') or observation.get('accession')
        role = observation.get('current_prior_role') or observation.get('role')
        role = 'prior' if role in {'prior', 'comparative', 'comparison'} else role
        unit = observation.get('unit'); basis = observation.get('statement_basis')
        period_role = observation.get('period_role') or observation.get('period_type')
        if (not doc or not unit or not basis or not period_role or role not in {'current', 'prior'}
                or not observation.get('period_start') or not observation.get('period_end') or not row.get('ref_id')):
            continue
        key = (metric, doc, unit, basis, period_role, observation.get('share_basis'),
               observation.get('subject_class'), observation.get('profit_scope'),
               observation.get('semantic'), observation.get('xml_sha256'), observation.get('raw_artifact_sha256'))
        groups.setdefault(key, {'current': [], 'prior': []})[role].append((observation, row['ref_id']))
    for key, pair in groups.items():
        if len(pair['current']) != 1 or len(pair['prior']) != 1:
            continue
        current, cr = pair['current'][0]; prior, pr = pair['prior'][0]
        # Period labels stay as reported; no annualization, normalization, or
        # mixing of different fiscal-week calendars is performed.
        if cr == pr or current['period_end'] <= prior['period_end']:
            continue
        metric = key[0]
        if any(row['metric'] in _DURATION_DISPLAY_METRICS for row in (current, prior)):
            proofs = duration_proofs.get((cr, pr), ())
            if len(proofs) != 1 or not _matches_duration_pair(proofs[0], metric, current, prior):
                continue
        per_share = metric in {'basic_eps', 'diluted_eps'}
        note = ('공시 주당 수치 · 거래 주식 가치평가 분모 적격성과 별개' if per_share
                else '보고된 현금흐름 · 기업가치·반복이익 별도 판단'
                if metric in {'operating_cash_flow', 'ppe_capex_cash_outflow'}
                else '동일 공시 기간 비교 · 기업가치·반복이익 별도 판단')
        result.append(_financial_pair(metric, prior, current, refs=[cr, pr], basis=key[3], unit=key[2], note=note,
            provider=current.get('source_provider')))
    order = {key: idx for idx, key in enumerate(_FINANCIAL_LABELS)}
    return sorted(result, key=lambda r: (order.get(r['metric'], 99), r['current']['period']['start'] or ''))


def _separate_provider_lines(rows):
    """Both fresh projections and reused regular rows may have a provider annotation."""
    clean = _copy(rows)
    for r in clean:
        if not isinstance(r, dict) or r.get('price_basis') != 'OFFICIAL_CURRENT_MULTIPLE':
            continue
        text = _text(r.get('display'))
        if not _number(r.get('value')) or not any(x in text for x in ('Finnhub', 'Kiwoom snapshot', '공급자')):
            continue
        r['provider_comparison_display'] = text
        r['display'] = f"{r['value']:,.2f}배"
    return clean


def project_valuation_rows(row, reasons, source_view=None, forward=None):
    metrics = {m.get('metric'): _copy(m) for m in _rows(row.get('valuation_metrics')) if isinstance(m, Mapping)}
    for candidate in _rows(_mapping(_mapping(source_view).get('valuation_view')).get('metrics')):
        metric = candidate.get('metric')
        metric = 'fPER' if metric == 'FORWARD_PE' else metric
        if metric not in metrics and candidate.get('display_eligible') is True:
            native = _mapping(candidate.get('native_snapshot'))
            metrics[metric] = dict(candidate, provider=native.get('provider'),
                metric_asof=native.get('metric_asof'), retrieval_timestamp=native.get('retrieval_timestamp'),
                caveats=_copy(native.get('caveats', [])), source_kind=candidate.get('source_method'),
                reference_only=candidate.get('status') != 'QUALIFIED')
    fper = _mapping(_mapping(_mapping(forward).get('kis')).get('current_fper'))
    if fper.get('display_value') is not None and 'VALUATION' in _rows(fper.get('allowed_roles')):
        # The owner supplies both a decimal value and its rounded display. The
        # presentation does not divide price by EPS again.
        value = fper.get('value')
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                value = None
        metrics['fPER'] = dict(value=value if _number(value) else None,
            display=str(fper['display_value'])+'배', provider='kis', metric_asof=fper.get('session'),
            price_date=fper.get('session'), estimate_date=fper.get('eps_estimate_date'),
            source_kind=fper.get('basis'), evidence_ref=fper.get('receipt_sha256'),
            status='QUALIFIED', reference_only=False)
    approved_lines = {}
    for line in _rows(reasons.get('valuation_lines')):
        txt = _text(_mapping(line).get('text'))
        for prefix, metric in (('PER:', 'PER'), ('PBR:', 'PBR'), ('fPER(FY1):', 'fPER')):
            if txt.startswith(prefix):
                approved_lines[metric] = txt
    result = []
    for metric in ('PER', 'PBR', 'fPER'):
        value = _mapping(metrics.get(metric))
        display = approved_lines.get(metric) or (row.get('fper_basis') if metric == 'fPER' else None) or value.get('display')
        reference_only = bool(value.get('reference_only')) or '참조 전용' in _text(display)
        notes = []
        if 'PROVIDER_SNAPSHOT_NOT_SAME_SESSION_RECOMPUTATION' in _rows(value.get('caveats')):
            notes.append('공급자 스냅샷 · 차트 기준가격과 별도')
        if 'PROVIDER_METRIC_ASOF_NOT_EXPLICIT' in _rows(value.get('caveats')):
            notes.append('지표 기준일 미제공')
        result.append({
            'label': 'fPER(FY1)' if metric == 'fPER' else metric,
            'value': value.get('value'), 'unit': '배', 'display': display or '판단 자료 부족',
            'provider': value.get('provider'), 'observed_date': value.get('metric_asof'),
            'price_basis': value.get('source_kind'), 'price_date': value.get('price_date'),
            'retrieval_timestamp': value.get('retrieval_timestamp'), 'source_ref': value.get('evidence_ref'),
            'note': ' · '.join(notes), 'reference_only': reference_only,
            'eligible': (False if reference_only else True if value else None),
        })
    return _separate_provider_lines(result)


def _stock_prices(row):
    context = _mapping(row.get('preopen')); current = _mapping(context.get('current_scenario'))
    support = _mapping(context.get('support')); chart = _mapping(row.get('chart_reference'))
    barrier = _mapping(current.get('possible_barrier_basis'))
    bars = []
    if barrier:
        bars.append({'low': barrier.get('zone_low', current.get('possible_barrier')),
                     'high': barrier.get('zone_high', current.get('possible_barrier')),
                     'timeframe': barrier.get('timeframe'), 'role': barrier.get('role_basis')})
    quality = _mapping(row.get('source_quality'))
    completed_row = _mapping(chart.get('completed_row'))
    chart_integrity = (chart.get('state') == 'TARGET_ROW_INTEGRITY_PASS_AUTHORITY_SEPARATE'
        or (chart.get('contract') == 'kr-completed-chart-reference-display-v1'
            and completed_row.get('availability') == 'AVAILABLE'
            and _mapping(completed_row.get('target_integrity')).get('valid') is True))
    chart_available = (chart_integrity
        and bool(current) and bool(support) and _number(context.get('close'))
        and _number(current.get('stop')) and _number(current.get('target')))
    return {
        'current': context.get('close'), 'current_text': row.get('price'),
        **({'completed_observation':_copy(context['completed_observation'])}
           if context.get('completed_observation') else {}),
        'support': {'low': support.get('low'), 'high': support.get('high'), 'label': row.get('support'), 'timeframe': support.get('timeframe')},
        'invalidation': {'value': current.get('stop'), 'timeframe': current.get('stop_timeframe'), 'label': row.get('invalidation')},
        'target': {'value': current.get('target'), 'timeframe': _mapping(current.get('target_basis')).get('timeframe')},
        'rr': current.get('rr'), 'rr_text': row.get('rr'), 'rr_status': current.get('reason'),
        'rr2': _copy(context.get('support_scenario')), 'rr2_text': row.get('rr2'), 'rr_basis': row.get('rr_basis'),
        'barriers': bars, 'currency': context.get('currency'), 'reference_date': context.get('close_session'),
        'price_basis': context.get('price_basis'), 'chart_available': chart_available,
        'chart_reference': _copy(chart), 'native_coverage': _copy(_mapping(quality.get('technical')).get('periods', [])),
    }


def _stock_limitations(row, prices):
    from app.services.price_coverage_display import denied_bar_note
    limits = []
    if note := denied_bar_note(prices):
        limits.append(note)
    if row.get('status') not in (None, 'COMPLETE'):
        limits.append('제한 분석 · ' + str(row.get('status')))
    if row.get('financial_limitation'):
        from app.services.financial_limitation_presentation import limitation_lines
        limits.extend(limitation_lines(row['financial_limitation'], compact=True))
    if not prices['chart_available']:
        limits.append('차트 도식 표시 제한 · 보존 정규 가격 조건과 별도'
                      if prices.get('reference_date') and prices.get('current') else
                      '완료봉·차트 연결 제한 · 가격 구조를 새 진입 근거로 사용하지 않음')
    for period in prices['native_coverage']:
        if (period.get('timeframe') == 'daily' and 'daily_last_completed_session_mismatch'
                in (period.get('reasons') or ()) and period.get('as_of')):
            limits.append(f"사용 가능한 일봉은 {period['as_of']}까지입니다. 대상 완료장과 달라 기존 일봉을 현재 근거로 승격하지 않습니다.")
        available = period.get('usable_indicator_count'); total = period.get('indicator_count')
        if _number(available) and _number(total) and available < total:
            tf = {'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}.get(period.get('timeframe'), period.get('timeframe'))
            limits.append(f'{tf} 적격 지표 {available}/{total} · 원본 사용 범위 유지')
    if prices['barriers']:
        limits.append('목표 도달 전 중간 장벽 존재 · 손익비와 별도 확인')
    if row.get('current_obstacle'):
        obstacle = row['current_obstacle']
        limits.append(_text(obstacle) or _text(_mapping(obstacle).get('text')) or '가격 제한 · 상세 원문 참조')
    return list(dict.fromkeys(limits))


def _fallback_market(market_message, regime):
    data = {'indices': [], 'auxiliary': [], 'sectors': [], 'flows': [], 'breadth': [], 'fx': [],
            'rates': [], 'night_futures': [], 'unavailable': [], 'notes': [],
            'regime': regime, 'regime_label': _REGIME_LABELS.get(regime, regime or '시장 판단 자료 부족')}
    for observation in _rows(market_message.get('preopen_market')):
        metric = _copy(observation); series = _text(metric.get('series'))
        metric['label'] = metric.get('label') or series
        category = ('night_futures' if 'NIGHT_FUT' in series else 'indices' if series in {'KOSPI','KOSDAQ','SPY','QQQ','IWM'}
                    else 'auxiliary' if series in {'RSP','SOXX'} else 'fx' if 'KRW' in series else 'rates')
        if category == 'night_futures':
            metric['comparison_note'] = ('동일 계약 직전 야간 종가 대비'
                if metric.get('comparison_reason') == 'SAME_CONTRACT_PREVIOUS_NIGHT_CLOSE_VERIFIED' else '비교 기준 확인 필요')
        data[category].append(metric)
    # Old accepted MARKET text is quoted, never parsed into new numeric facts.
    lines = _text(market_message.get('text')).splitlines()
    data['retained_sector_lines'] = [line for line in lines if line.startswith(tuple(
        f'{name} 상대 {strength} {rank}' for name in ('KOSPI','KOSDAQ','US')
        for strength,rank in (('강세','TOP3'),('약세','BOTTOM3'))))]
    data['retained_flow_lines'] = [line for line in lines if line.startswith(('KOSPI 순매수 (','KOSDAQ 순매수 ('))]
    data['unavailable'].append({'section': 'sectors', 'label': '업종', 'text': '구조화된 선택 표시 자료 미포함 · 보존 원문 참조'})
    return data


def compare_previous_regular(document, previous, expected_previous):
    """Display-only comparison; caller must verify the exact prior completed regular.

    No search, date inference, acceptance or promotion of limited rows.
    """
    if (document.get('kind') != 'regular' or not isinstance(previous, Mapping)
            or previous.get('kind') != 'regular' or previous.get('market') != document.get('market')
            or not expected_previous or previous.get('completed') != expected_previous
            or not document.get('completed') or expected_previous >= document['completed']
            or not previous.get('generation') or previous.get('generation') == document.get('generation')):
        return {'status': 'UNAVAILABLE'}
    def key(stock):
        return (stock.get('ticker'), stock.get('security_id'))
    before_rows = [r for r in _rows(previous.get('stocks')) if isinstance(r, Mapping)
                   and r.get('status') == 'COMPLETE' and all(key(r))]
    after_rows = [r for r in _rows(document.get('stocks')) if isinstance(r, Mapping)
                  and r.get('status') == 'COMPLETE' and all(key(r))]
    before = {key(r):r for r in before_rows}; after = {key(r):r for r in after_rows}
    labels = {'overall':'기업 방향','valuation':'가격 경제성','new_buyer':'신규 매력','entry':'진입','holder':'보유'}
    lines=[]; compared=0; skipped_axes=Counter()
    revisions = []
    if len(before)!=len(before_rows) or len(after)!=len(after_rows):
        return {'status':'UNAVAILABLE'}
    for identity, stock in after.items():
        old=before.get(identity)
        if not old:
            continue
        a,b=_mapping(old.get('axes')),_mapping(stock.get('axes'))
        eligible = [k for k in labels if all(isinstance(v.get(k),str) and v[k] not in ('UNKNOWN','') for v in (a,b))
                    and all(_mapping(r.get('axis_available')).get(k,True) is True for r in (old,stock))]
        skipped_axes.update(k for k in labels if k not in eligible)
        if not eligible:
            continue
        compared+=1
        delta = old.get('same_day_observation')
        if delta and delta['day']==expected_previous:
            from app.services.completed_observation_change import difference_line
            revisions.append(difference_line(stock.get('name') or stock['ticker'], delta))
        changes=[f'{labels[k]} {a[k]} → {b[k]}' for k in eligible if a[k]!=b[k]]
        if changes:
            if a.get('entry') == b.get('entry') == 'WAIT' and 'entry' in eligible:
                changes.append('신규 진입 대기 유지')
            lines.append(f"{stock.get('name') or stock['ticker']} · " + ' / '.join(changes))
    return {'status':'COMPARED','previous_completed':expected_previous,'compared':compared,'lines':lines,'skipped_axes':dict(skipped_axes),
            **({'same_day_observations':revisions} if revisions else {})} if compared else {'status':'UNAVAILABLE'}


def _public_opening_coverage(item):
    from app.services.preopen_collection_report import opening_query_time
    row = {k: item[k] for k in ('ticker', 'topic', 'provider', 'status', 'reason') if k in item}
    if stamp := opening_query_time(item):
        row['queried_at'] = stamp
    return row


def build_report_document(messages, *, report_context=None):
    """Build a channel-neutral document without mutating accepted messages.

    Context: ``market_display`` + ``market_source`` for older preserved messages;
    ``financial_contexts[ticker] = {core_input, view}`` for original reported
    comparisons. New renderers may carry ``report_market`` and
    ``report_financial_pairs`` directly on each accepted render object.
    """
    context = _mapping(report_context)
    source_messages = [m for m in messages if isinstance(m, Mapping)]
    # Opening messages describe newly checked conditions, while company actions
    # and financial analysis retain the accepted regular parent and its dates.
    regular_messages = [m for m in _rows(context.get('regular_messages')) if isinstance(m, Mapping)]
    analysis_messages = regular_messages or source_messages
    summary = next((m for m in analysis_messages if isinstance(m.get('summary_binding'), Mapping)), {})
    binding = _mapping(summary.get('summary_binding')); regular = _mapping(binding.get('regular_context'))
    market_message = next((m for m in analysis_messages if _text(m.get('message_id')).startswith('MARKET_')), {})
    market = _text(context.get('market') or binding.get('market')).lower()
    if not market and market_message:
        market = _text(market_message.get('message_id')).removeprefix('MARKET_').lower()
    kind = context.get('kind') or context.get('report_kind') or 'regular'
    regime = _mapping(regular.get('market_view')).get('regime')
    if isinstance(context.get('market_data'), Mapping):
        market_data = _copy(context['market_data'])
    elif isinstance(market_message.get('report_market'), Mapping):
        market_data = _copy(market_message['report_market'])
    elif context.get('market_display') is not None:
        market_data = project_market_display(context['market_display'], context.get('market_source'), context.get('market_decision'))
    else:
        market_data = _fallback_market(market_message, regime)
    if not market_data.get('regime') and regime:
        market_data['regime'] = regime
        market_data['regime_label'] = _REGIME_LABELS.get(regime, regime)
    if kind == 'preopen':
        market_data['base_completed'] = binding.get('completed')
        market_data['basis_note'] = '지수·업종은 각 관측일 기준 · 장전 신규 관측과 기존 정규 자료 구분'
        for category in ('indices', 'auxiliary', 'sectors', 'flows', 'breadth', 'fx', 'rates', 'night_futures'):
            for observation in _rows(market_data.get(category)):
                if isinstance(observation, dict):
                    observation.setdefault('scope', 'REGULAR_BASE_OBSERVATION')
        opening_market_message = next((m for m in source_messages
            if _text(m.get('message_id')).startswith('MARKET_')), {})
        opening_market = _mapping(opening_market_message.get('report_opening_market'))
        if not opening_market:
            market_data['opening_capture_status'] = 'METADATA_NOT_INCLUDED'
            market_data.setdefault('notes', []).append('장전 수치 구조화 자료 미포함 · 장전 원문 참조')
        else:
            market_data['opening_capture_status'] = 'SELECTED_DISPLAY_CAPTURE'
        # Only the existing opening market display owner's selected projection
        # supplies overlays. Raw collector rows could be future-dated, conflicted
        # or otherwise not selected, and are never rendered as accepted here.
        for conflict in _rows(opening_market.get('conflicts')):
            series = _mapping(conflict).get('series')
            for category in ('indices', 'auxiliary', 'fx', 'rates', 'night_futures'):
                market_data[category] = [row for row in _rows(market_data.get(category)) if row.get('series') != series]
            market_data.setdefault('unavailable', []).append({'section': 'opening_market', 'label': series,
                'text': f'{series} · 같은 관측일 계약·통화·가격·비교일 기준 상충 · 수치 선택 보류'})
        for observation in _rows(opening_market.get('selected_rows')):
            if not isinstance(observation, Mapping):
                continue
            metric = _copy(observation)
            series = _text(metric.get('series'))
            state = metric.get('report_observation_state')
            category = ('opening_futures' if state == 'CURRENT_FIXED_CONTRACT_TRADE'
                else 'night_futures' if state == 'COMPLETED_NIGHT' else 'indices'
                if series in {'KOSPI','KOSDAQ','SPY','QQQ','IWM'} else 'auxiliary'
                if series in {'RSP','SOXX'} else 'fx' if 'KRW' in series else 'rates')
            existing = market_data.setdefault(category, [])
            previous = next((row for row in existing if row.get('series') == series), {})
            metric['label'] = metric.get('label') or metric.get('contract_name') or previous.get('label') or series
            metric['scope'] = ('REGULAR_BASE_OBSERVATION'
                if metric.get('observation_origin') == 'SAVED_REGULAR' else 'OPENING_SELECTED_OBSERVATION')
            existing[:] = [row for row in existing if row.get('series') != series]
            if category == 'night_futures':
                metric['comparison_note'] = ('동일 계약 직전 야간 종가 대비'
                    if metric.get('comparison_reference_session') == 'NIGHT' and _number(metric.get('change_pct'))
                    else '같은 계약 직전 야간 비교 미확보')
            existing.append(metric)
    stocks = []
    names = _mapping(regular.get('names')); contexts = _mapping(context.get('financial_contexts'))
    summary_rows = {r.get('ticker'): r for r in _rows(binding.get('rows')) if isinstance(r, Mapping)}
    message_rows = {m.get('message_id'): m for m in analysis_messages
                    if isinstance(m.get('summary_row') or m.get('report_row'), Mapping)}
    opening_messages = {m.get('message_id'): m for m in source_messages
                        if isinstance(m.get('report_opening'), Mapping)} if kind == 'preopen' else {}
    if kind == 'preopen':
        # The compact owner has already chosen the current roster. It may
        # include a subject absent from the prior regular result; never drop it
        # or silently add a formerly monitored stock from the regular parent.
        opening_ids = {m.get('message_id') for m in source_messages
                       if not _text(m.get('message_id')).startswith(('MARKET_', 'SUMMARY_'))}
        if opening_ids or "current_monitoring_subjects" in context:
            message_rows = {t: m for t, m in message_rows.items() if t in opening_ids}
        for ticker, opening_message in opening_messages.items():
            opening_row = _mapping(opening_message.get('report_row'))
            if opening_row and (ticker not in message_rows or opening_row.get('status') != 'COMPLETE'):
                message_rows[ticker] = opening_message
    for ticker, message in message_rows.items():
        row = _mapping(message.get('summary_row') or message.get('report_row'))
        reasons = dict(_mapping(_mapping(regular.get('stocks')).get(ticker)) or _mapping(message.get('report_reasons')))
        no_base = kind == 'preopen' and row.get('status') == 'NO_BASE_ANALYSIS'
        if no_base:
            reasons = {}
        detail = _mapping(message.get('report_detail'))
        for key in ('overall_reason', 'holder_reason', 'economic_reason', 'technical_reason'):
            if key not in reasons and detail.get(key):
                reasons[key] = detail[key] if isinstance(detail[key], Mapping) else {'text': detail[key]}
        if not reasons.get('valuation_state') and detail.get('valuation_state'):
            reasons['valuation_state'] = {'state': detail['valuation_state']}
        prices = _stock_prices(row); preopen = _mapping(row.get('preopen'))
        name = _mapping(names.get(ticker)).get('name') or _mapping(preopen.get('security')).get('company_name') or ticker
        valuation_state = _mapping(reasons.get('valuation_state')).get('state')
        financial = _mapping(contexts.get(ticker))
        core = _mapping(financial.get('core_input')) or financial
        view = _mapping(financial.get('view'))
        financial_pairs = message.get('report_financial_pairs')
        if not isinstance(financial_pairs, list):
            financial_pairs = project_financial_pairs(core, view) if row.get('status') == 'COMPLETE' else []
        axes = {'overall': row.get('overall', 'UNKNOWN'), 'valuation': valuation_state or 'UNRESOLVED',
                'new_buyer': row.get('economic', 'UNKNOWN'), 'entry': row.get('action_class', 'UNKNOWN'),
                'holder': row.get('holder', 'UNKNOWN')}
        approved_opening = _mapping(_mapping(opening_messages.get(ticker)).get('report_opening'))
        opening_assessment = _copy(approved_opening) if approved_opening else None
        # The existing opening applicability owner decides whether a captured
        # quote is confirmed. Raw quote/price dictionaries cannot provide this
        # presentation authority and are never promoted here.
        opening_price = (opening_assessment if approved_opening.get('confirmed') is True
            and _number(approved_opening.get('value')) else None)
        if opening_assessment is not None and opening_price is None:
            opening_assessment['value'] = None
        stocks.append({
            'ticker': ticker, 'name': name, 'status': row.get('status'), 'axes': axes,
            'security_id': _mapping(preopen.get('security')).get('canonical_security_id'),
            'axis_available': {'valuation': valuation_state is not None},
            'action_text': row.get('action', '판단 자료 부족'), 'technical_text': row.get('technical'),
            'prices': prices, 'valuation': _separate_provider_lines(message.get('report_valuation')) if isinstance(message.get('report_valuation'), list) else project_valuation_rows(row, reasons, view, financial.get('forward')),
            'financial_pairs': _copy(financial_pairs),
            **({'material_financials': _copy(message['report_material_financials'])}
               if row.get('status') == 'COMPLETE' and _rows(message.get('report_material_financials')) else {}),
            'reasons': _copy(reasons), 'sections': _copy(detail.get('sections', [])),
            'limitations': _stock_limitations(row, prices),
            'source_quality': _copy(row.get('source_quality')), 'economic_method': _copy(row.get('economic_method')),
            'plan_sha256': message.get('plan_sha256'), 'content_sha256': message.get('content_sha256'),
            'decision_basis_session': None if no_base else preopen.get('close_session') or binding.get('completed'),
            'opening_observation': opening_price,
            'opening_assessment': opening_assessment,
            'entry_basis_note': '첫 정규 분석 대기' if no_base else '기존 정규 판단 재사용' if kind == 'preopen' else '수락된 종목 판단',
            'original_text': message.get('text', ''),
        })
    # A summary can exist without every detailed message. Keep the absence clear
    # rather than synthesizing a full stock report from unrelated source data.
    missing_subjects = [str(t) for t in summary_rows if t not in message_rows]
    if kind == 'preopen':
        missing_subjects = [str(m.get('message_id')) for m in source_messages
            if not _text(m.get('message_id')).startswith(('MARKET_', 'SUMMARY_'))
            and m.get('message_id') not in message_rows]
    counts = {axis: dict(Counter(stock['axes'][axis] for stock in stocks))
              for axis in ('overall', 'valuation', 'new_buyer', 'entry', 'holder')}
    completed = context.get('completed') or binding.get('completed') or market_data.get('completed')
    result = {
        'version': REPORT_VERSION, 'market': market, 'kind': kind, 'completed': completed,
        'cutoff': context.get('cutoff') or binding.get('cutoff'),
        'generation': context.get('generation') or binding.get('generation') or market_message.get('generation_id'),
        'market_data': market_data, 'stocks': stocks, 'counts': counts,
        'original_messages': [{'message_id': m.get('message_id'), 'text': m.get('text', '')} for m in source_messages],
        'regular_original_messages': [{'message_id': m.get('message_id'), 'text': m.get('text', '')} for m in regular_messages
            if not context.get("monitoring_cohort_changed") or not _text(m.get("message_id")).startswith("SUMMARY_")],
        'opening_coverage': [_public_opening_coverage(item)
            for item in _rows(_mapping(context.get('opening_sources')).get('coverage'))
            if isinstance(item, Mapping)],
        'base_status': context.get('base_status'),
        'missing_subjects': missing_subjects, 'excluded_subjects': _copy(context.get('excluded_subjects', [])),
        'NO_SEND': (context['NO_SEND'] if isinstance(context.get('NO_SEND'), bool)
                    else True if source_messages and all(m.get('NO_SEND') is True for m in source_messages)
                    else None),
        'generated_at': context.get('generated_at'), 'opening_session': context.get('opening_session'),
        'basis_note': ('장전 관측과 기존 정규 판단 재사용 · 종목 판단 기준일은 각 카드 참조'
                       if kind == 'preopen' else '수락된 분석 결과와 원본 관측값'),
    }
    if kind == 'preopen':
        for key in ('expected_base_session', 'identity_only', 'prior_collector_unknown'):
            if context.get(key):
                result[key] = context[key]
        result['opening_capture_present'] = bool(stocks) and all(
            isinstance(stock.get('opening_assessment'), Mapping) for stock in stocks) and not missing_subjects
        summary_message = next((m for m in source_messages if _text(m.get('message_id')).startswith('SUMMARY_')), {})
        changes = _mapping(summary_message.get('report_opening_summary')).get('changes')
        if isinstance(changes, list) and all(isinstance(item,str) for item in changes):
            result['opening_changes'] = _copy(changes)
        else:
            # Quote a bounded section of the accepted legacy SUMMARY; do not
            # create new event/price facts or assert the scope was complete.
            lines = _text(summary_message.get('text')).splitlines()
            def retained_section(heading):
                if heading not in lines:
                    return []
                start = lines.index(heading) + 1
                end = next((i for i in range(start,len(lines)) if lines[i].startswith('[')),len(lines))
                return [line for line in lines[start:end] if line.strip()]
            result['retained_opening_changes'] = retained_section('[공시·뉴스 확인 사항]')
            result['retained_opening_actions'] = retained_section('[오늘 할 일]')
    elif kind == 'regular':
        # No comparison until an existing verified predecessor owner supplies it.
        if 'previous_lookup' in context:
            result['previous_lookup'] = _copy(context['previous_lookup'])
        result['decision_changes'] = compare_previous_regular(result, context.get('previous_regular_document'),
                                                              context.get('expected_previous_completed'))
    return result
