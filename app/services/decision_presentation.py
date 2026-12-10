"""Versioned explanatory projections; no prices, judgments or frozen gates change."""
from copy import deepcopy
from datetime import date
from math import isfinite

from app.services.unified_snapshot_contract import digest


VERSION = 'decision-comparison-v2'
CURRENT_DIAGNOSTIC_VERSION = 'official-current-denominator-diagnostic-v1'


def enabled(context):
    return context.get('decision_comparison_version') == VERSION


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def bar_label(scenario):
    """Use an explicitly supplied source bar label, never a guessed period end."""
    frame = scenario.get('timeframe')
    key = {'daily': 'daily_bar_date', 'weekly': 'weekly_bar_date',
           'monthly': 'monthly_bar_date'}.get(frame)
    return _date(scenario.get(key)) if key else None


def current_denominator_projection(diagnostics):
    result = {}
    for family in ('PER', 'PBR'):
        current = diagnostics.get('official', {}).get(family)
        if not isinstance(current, dict):
            continue
        projected = dict(status=current.get('denominator_status'),
                         quote_comparable=(current.get('reported_per_share') or {}).get('quote_basis_comparable'),
                         source_path='economic_price_diagnostics.official.' + family,
                         diagnostics_sha256=digest(current))
        # Combined reasons include historical gaps. Only the separately bound
        # current owner can certify a current denominator cause and its scope.
        if current.get('diagnostic_version') == CURRENT_DIAGNOSTIC_VERSION:
            for key in ('current_reasons', 'current_basis', 'diagnostic_sha256'):
                if key in current:
                    projected[key] = deepcopy(current[key])
        result[family] = projected
    return result


def entry_observations(context, assessment):
    """Explain historical events and present obstacles without changing assessment.

    The source scenario has already been admitted and rebound by the ordinary
    entry owner. These extra lines are not serialized into frozen v1 warnings.
    """
    if not enabled(context):
        return None
    scenario = getattr(assessment, 'scenario', None)
    if not isinstance(scenario, dict):
        return None
    projected = {key: deepcopy(scenario.get(key)) for key in
        ('candidate_id', 'evidence_ref', 'as_of', 'timeframe', 'confirmation_bar',
         'status', 'current_position', 'observed_support_reclaim', 'current_overlap', 'band_overlap')}
    projected.update(contract='entry-observation-presentation-v1', bar_label=bar_label(scenario))
    lines = []
    reclaim = scenario.get('observed_support_reclaim')
    if isinstance(reclaim, dict):
        broken, recovered = _date(reclaim.get('break_date')), _date(reclaim.get('reclaim_date'))
        if broken and recovered:
            former = (scenario.get('status') in {'hard_invalid', 'accelerated_invalid'}
                      or scenario.get('current_position') == 'BELOW_SUPPORT')
            label = '과거 재회복 관측' if former else '고정 지지 하단 이탈·재회복 관측'
            lines.append(f'{label}: 종가 이탈 {broken} → 재회복 {recovered}.')
            position = {'ABOVE_SUPPORT': '지지 구간 위', 'INSIDE_SUPPORT': '지지 구간 안',
                        'BELOW_SUPPORT': '지지 구간 아래'}.get(scenario.get('current_position'))
            status = {'intact': '무효화되지 않은 상태', 'hard_invalid': '무효화 상태',
                      'accelerated_invalid': '가속 무효화 상태', 'wick_only_review': '저가 이탈 관찰 상태',
                      'recovered_review': '재회복 후 확인 필요',
                      'lower_timeframe_review': '하위 시간축 확인 필요',
                      'higher_timeframe_review': '상위 시간축 확인 필요'}.get(scenario.get('status'))
            current = ' · '.join(value for value in (position, status) if value)
            lines.append('현재 상태: ' + (current or '관측 상태 상세 참조') +
                         '. 과거 재회복만으로 현재 돌파나 진입 조건 충족을 뜻하지 않습니다.')
    if scenario.get('current_overlap') or scenario.get('active_obstacle'):
        lines.append('현재가에 적격 저항이 중첩되어 있습니다. 재회복 이력과 현재 장애물을 함께 확인합니다.'
                     if lines else '현재가에 적격 저항이 중첩되어 있습니다.')
    if scenario.get('band_overlap'):
        lines.append('가정 지지 접근 구간에도 저항이 겹칩니다. 현재가 중첩과 구별합니다.')
    projected['lines'] = lines
    return projected


def qualified_metric_projection(context):
    """Retain exact registered metric values, basis and provenance for Summary.

    This is display only. It does not recompute provider P/E/P/B, promote their
    EPS periods, or combine them with a different price session.
    """
    if not enabled(context):
        return []
    result = []
    for ref, row in context.get('qualified_usable_valuation_facts', {}).items():
        registry = row.get('registry') or {}
        metadata = row.get('metadata') or {}
        metric = row.get('metric')
        value = registry.get('value')
        try:
            same = (not isinstance(value, bool) and isfinite(float(value))
                    and float(value) == float(metadata.get('value')))
        except (TypeError, ValueError, OverflowError):
            same = False
        if (metric not in {'PER', 'PBR', 'CURRENT_FY1_FPER', 'FORWARD_PER', 'FY1_PER'}
                or registry.get('registered') is not True or registry.get('prose_allowed') is not True
                or registry.get('unit') != 'x' or not same or metadata.get('fact_ref') != ref):
            continue
        projected = dict(metric=metric, value=value,
            display=registry.get('canonical_display_value'), evidence_ref=ref,
            registry_sha256=digest(registry), source_fact_sha256=digest(row.get('source_fact')),
            provider=metadata.get('provider'), metric_asof=metadata.get('metric_asof'),
            retrieval_timestamp=metadata.get('retrieval_timestamp'),
            period=metadata.get('period'), estimate_date=metadata.get('estimate_date'),
            price_date=metadata.get('price_date'), source_kind=row.get('source_kind'),
            caveats=deepcopy(metadata.get('caveats') or []))
        source_fact = row.get('source_fact') or {}
        official = source_fact.get('official_current_multiple') or {}
        if (row.get('source_kind') == 'OFFICIAL_CURRENT_MULTIPLE'
                and source_fact.get('fact_id') == ref and official.get('metric') == metric
                and official.get('value') == value):
            projected.update({key: deepcopy(official[key]) for key in
                ('denominator_period_start', 'denominator_period_end', 'publication_date',
                 'price_basis', 'share_basis', 'provider') if key in official})
            if 'price_session' in official:
                projected['price_date'] = official['price_session']
        result.append(projected)
    return result


def current_overlap_projection(packet, base, assessment, session):
    """Show an already admitted blocker only when its registered bounds contain P.

    A hypothetical band blocker is not automatically the current obstacle. This
    display reuses its existing role and number owners and never selects one.
    """
    scenario = getattr(assessment, 'scenario', None)
    if (not isinstance(scenario, dict) or scenario.get('as_of') != session
            or scenario.get('current_overlap') is not True
            or scenario.get('band_overlap') is not True
            or scenario.get('band_reason') != 'SUPPORT_RESISTANCE_OVERLAP'):
        return None
    key = 'band_blocker_basis'
    if scenario.get(key) == 'SAME_AS_CURRENT_BARRIER':
        key = 'possible_current_barrier_basis'
    basis = scenario.get(key)
    frame_labels = {'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}
    if not isinstance(basis, dict) or basis.get('timeframe') not in frame_labels:
        return None
    ref = scenario.get('evidence_ref') or ''
    if not ref.startswith('canonical:'):
        return None
    from app.services.detailed_stock_message_service import _source_number
    from app.services.new_buyer_base_contract import number
    from app.services.price_structure_v3_renderer_service import _price_display
    fact_id = ref.removeprefix('canonical:')
    currency = {'kr': 'KRW', 'us': 'USD'}[packet.market]
    values, hashes, paths = {}, set(), []
    for part, expected in (('reference_price', scenario.get('reference_price')),
                           (key + '.zone_low', basis.get('zone_low')),
                           (key + '.zone_high', basis.get('zone_high'))):
        path = 'fields.entry_scenario.' + part
        try:
            fact, node, registry, value = _source_number(fact_id, path, base.source_stock)
        except (KeyError, ValueError):
            return None
        if (fact['fact_type'] != 'chart_support_zone' or fact['as_of_date'] != session
                or node.get('ticker') != packet.ticker or fact['fields'].get('currency') != currency
                or fact['fields']['entry_scenario'].get('chart_only') is not True
                or registry.get('unit') != currency or number(value) != number(expected)):
            return None
        values[part] = value
        paths.append(fact_id + ':' + path)
        hashes.update((digest(fact), digest(node), digest(registry)))
    low, high, price = values[key + '.zone_low'], values[key + '.zone_high'], values['reference_price']
    if not 0 < low <= price <= high:
        return None
    text = (f"현재가와 겹친 적격 저항: {frame_labels[basis['timeframe']]} "
            f"{_price_display(low, currency)}–{_price_display(high, currency)}.")
    return dict(text=text, timeframe=basis['timeframe'], low=low, high=high, currency=currency,
        role='CURRENT_AND_HYPOTHETICAL_BAND_OVERLAP', source_path='selected_entry_scenario.' + key,
        evidence_ref=ref, numeric_registry_keys=paths, source_hashes=sorted(hashes))
