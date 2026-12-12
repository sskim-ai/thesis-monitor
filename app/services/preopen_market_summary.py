"""Read the regular market projection and qualified opening observations for display."""

from copy import deepcopy
from datetime import date, datetime
from math import isfinite

from app.services.market_session import NEW_YORK, preceding_exchange_session_date
from app.services.night_futures import night_comparison_label
from app.services.preopen_retained_kis import SYNTHETIC


_ETFS = ('SPY', 'QQQ', 'IWM', 'RSP', 'SOXX')
_KR_INDICES = ('KOSPI', 'KOSDAQ')
_RATES = ('DGS10', 'DGS3', 'DGS5', 'DGS30')
_MACRO = (*_RATES, 'USDKRW', 'VIXCLS', 'BAMLH0A0HYM2', 'DCOILWTICO', 'DTWEXBGS',
          'BOK_BASE_RATE', 'KR_GOVT_3Y', 'KR_GOVT_5Y', 'KR_CORP_3Y_AA_MINUS')
_NIGHTS = {'KRX_KOSPI200_NIGHT_FUT': '코스피200 야간선물',
           'KRX_KOSDAQ150_NIGHT_FUT': '코스닥150 야간선물'}
_NIGHT_SCOPES = {'COMPLETED_KR_NIGHT', 'COMPLETED_KRX_NIGHT'}
_CURRENT_TRADE = 'CURRENT_FIXED_CONTRACT_TRADE'
_LABELS = {'RSP': 'RSP 동일가중', 'SOXX': 'SOXX 반도체', 'USDKRW': '원/달러',
           'VIXCLS': 'VIX', 'BAMLH0A0HYM2': '미 하이일드 스프레드', 'DCOILWTICO': 'WTI',
           'DTWEXBGS': '미 광역 달러지수', 'BOK_BASE_RATE': '한은 기준금리',
           'KR_GOVT_3Y': '국고 3년', 'KR_GOVT_5Y': '국고 5년', 'KR_CORP_3Y_AA_MINUS': '회사채 AA- 3년',
           **{series: '미 국채 ' + series[3:] + '년' for series in _RATES}}
_PROVIDERS = {'ohlcv_analyst': 'OHLCV Analyst', 'kiwoom': '키움', 'kis': '한투',
              'kis_night_rest': '한투', 'fred': 'FRED', 'ecos': 'ECOS',
              'krx': 'KRX', 'krx_night_futures': 'KRX'}
_UNITS = {'usd': 'USD', 'usd_per_barrel': 'USD/배럴', 'krw': '원', '원': '원',
          'percent': '%', 'pct': '%', 'index': 'pt', 'index_points': 'pt', '%': '%'}
_ORIGIN_ORDER = {'SAVED_REGULAR': 0, 'REUSED_ORIGINAL': 1, 'OPENING_HTTP': 2}


def _date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _instant(value):
    try:
        at = datetime.fromisoformat(value)
        return at if at.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def _finite(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and isfinite(value)


def _regular_market(market, base):
    return next((message for message in base.messages
                 if message['message_id'] == f'MARKET_{market.upper()}'), {})


def _selected_observations(regular, sources, window, *, conflicts=None, not_after=None, modern=False):
    candidates = {}
    # The collector admits completed night rows against its current session
    # mapping. A historical MARKET projection alone cannot replace that check.
    from_base = (dict(row, observation_origin='SAVED_REGULAR')
                 for row in regular.get('preopen_market', ()) if isinstance(row, dict)
                 and row.get('observation_scope') not in _NIGHT_SCOPES | {_CURRENT_TRADE})
    for row in (*from_base, *sources['market']):
        series, scope = row.get('series'), row.get('observation_scope')
        day = _date(row.get('observed_date'))
        provider = row.get('provider')
        if (not isinstance(series, str) or not isinstance(provider, str) or not provider
                or not row.get('source_ref') or not day or day > window.opening_session
                or not any(_finite(row.get(field)) for field in ('value', 'change_bp', 'change_pct'))):
            continue
        recorded = _instant(row.get('recorded_at'))
        latest = min(window.collection_end, not_after) if not_after is not None else window.collection_end
        if recorded and recorded > latest:
            continue
        if scope == _CURRENT_TRADE:
            at = _instant(row.get('observation_timestamp'))
            if not at or not window.collection_start <= at <= latest:
                continue
            key = (series, _CURRENT_TRADE)
        elif scope in _NIGHT_SCOPES:
            if not row.get('contract_code') or _date(row.get('night_end_date')) != day:
                continue
            key = (series, 'COMPLETED_NIGHT')
        elif series in (*_ETFS, *_KR_INDICES, *_MACRO):
            key = (series, 'DATED')
        else:
            continue
        # Repeated data can arrive from both the verified base and the opening lookup.
        # Dates win first; an opening observation wins a same-date tie.
        rank = (day, _ORIGIN_ORDER.get(row.get('observation_origin'), 0),
                recorded or window.collection_start, str(row['source_ref']))
        candidates.setdefault(key, []).append((rank, row))
    chosen = {}
    for key, records in candidates.items():
        newest = max(rank[0] for rank, _ in records)
        contemporaries = [row for rank, row in records if rank[0] == newest]
        # Same-date records with explicitly different contracts/currencies or
        # adjustment/session scopes cannot be merged by arrival-time priority.
        # Keep the conflict observable instead of silently selecting a number.
        dimensions = ('contract_code', 'currency', 'unit', 'price_basis',
                      'adjustment_basis', 'exchange', 'market_session')
        if modern:
            dimensions += ('previous_observed_date',)
        def basis_value(row, field):
            value = str(row[field]).strip().casefold()
            return str(_UNITS.get(value, value)).casefold() if field == 'unit' else value
        different = [field for field in dimensions if len({
            basis_value(row, field) for row in contemporaries
            if row.get(field) is not None and str(row[field]).strip()
        }) > 1]
        if different:
            if conflicts is not None:
                conflicts.append(dict(series=key[0], observed_date=newest.isoformat(), fields=different))
            continue
        chosen[key] = max(records, key=lambda record: record[0])[1]
    return chosen


def _level(row):
    value = row.get('value')
    if not _finite(value):
        return None
    raw_unit = row.get('unit')
    unit = _UNITS.get(raw_unit.lower(), raw_unit) if isinstance(raw_unit, str) else ''
    amount = f'{value:,.4f}'.rstrip('0').rstrip('.')
    return f'{amount}{unit if unit in {"%", "pt", "원"} else " " + unit}'.rstrip()


def _capture_observation(row, state, report_capture):
    if report_capture is None:
        return None
    projected = dict(deepcopy(row), report_observation_state=state, change_bp=None, change_pct=None)
    report_capture['selected_rows'].append(projected)
    return projected


def _point(row, report_capture=None):
    series = row['series']
    projected = _capture_observation(row, 'DATED', report_capture)
    values = [_LABELS.get(series, series)]
    if amount := _level(row):
        values.append(amount)
    if _comparison_date(row) or (not row.get('previous_observed_date')
                                 and series in (*_ETFS, *_KR_INDICES)):
        if _finite(row.get('change_bp')):
            values.append(f"{row['change_bp']:+.1f}bp")
            if projected is not None:
                projected['change_bp'] = row['change_bp']
        elif _finite(row.get('change_pct')):
            values.append(f"{row['change_pct']:+.2f}%")
            if projected is not None:
                projected['change_pct'] = row['change_pct']
    return ' '.join(values)


def _comparison_date(row):
    previous = _date(row.get('previous_observed_date'))
    return previous if previous and previous < _date(row['observed_date']) else None


def _dated_lines(rows, label, report_capture=None):
    groups = {}
    for row in rows:
        previous = _comparison_date(row)
        comparison = ''
        if any(_finite(row.get(field)) for field in ('change_bp', 'change_pct')):
            if previous:
                comparison = f' · {previous} 대비'
            elif not row.get('previous_observed_date') and row['series'] in (*_ETFS, *_KR_INDICES):
                comparison = ' · 직전 완료장 대비'
        origin = {'OPENING_HTTP': '장전 조회', 'REUSED_ORIGINAL': '보존 원문 재사용',
                  'SAVED_REGULAR': '본 분석 보존'}.get(row.get('observation_origin'), '확보 경로 미확인')
        key = (row['observed_date'], comparison, row['provider'], origin)
        groups.setdefault(key, []).append(_point(row, report_capture))
    return [f'{label} {day} · ' + ' / '.join(points)
            + f' ({_PROVIDERS.get(provider, provider)} · {origin}{comparison})'
            for (day, comparison, provider, origin), points in groups.items()]


def _night_text(row, report_capture=None):
    projected = _capture_observation(row, 'COMPLETED_NIGHT', report_capture)
    label = _NIGHTS[row['series']]
    if row.get('evidence_class') in {SYNTHETIC, 'SYNTHETIC'}:
        label = '합성 · ' + label
    elif row.get('evidence_class') == 'RETAINED_EXCERPT':
        label = '보존 표본 · ' + label
    if _finite(row.get('value')):
        label += f" 종가 {row['value']:,.2f}pt"
    provider = _PROVIDERS.get(row['provider'], row['provider'])
    label += f" ({row['night_end_date']} 완료 · {row['contract_code']} · {provider})"
    previous = _date(row.get('comparison_reference_date'))
    if (row.get('comparison_reference_session') == 'NIGHT'
            and _finite(row.get('change_pct')) and previous and previous < _date(row['night_end_date'])):
        label += f" · 같은 계약 {night_comparison_label('NIGHT')} {row['change_pct']:+.2f}% ({previous} 종료)"
        if projected is not None:
            projected['change_pct'] = row['change_pct']
    else:
        label += ' · 같은 계약 직전 야간 비교 미확보'
    names = {'W': '주봉', 'M': '월봉'}
    in_progress = [names[key] for key, status in (row.get('period_statuses') or {}).items()
                   if key in names and status in {'IN_PROGRESS', 'PARTIAL_PERIOD', 'SAME_CONTRACT_PARTIAL_PERIOD'}]
    if in_progress:
        label += ' · ' + '/'.join(sorted(in_progress, reverse=True)) + ' 진행 중 참고'
    return label


def _regular_interpretation(message, session, market):
    if not session:
        return []
    lines = message.get('text', '').splitlines()
    regime = next((line for line in lines if line.startswith('시장 환경 종합 판단 · ')), None)
    breadth = next((line for line in lines if line.startswith('시장 폭 판단 · ')), None)
    sectors = next((line for line in lines if line.startswith('업종 주도력 · ')), None)
    # Existing qualitative lines are quotations of the dated MARKET message.
    # Their text never supplies a numeric input or a new direction / action.
    result = [f'본 분석 해석 참고 ({session}) · {regime}'] if regime and len(regime) <= 65 else []
    if breadth and len(breadth) <= 180:
        result.append(breadth + ' · 본 분석 기준')
    if market == 'us' and sectors and len(sectors) <= 180:
        result.append(sectors + ' · 본 분석 기준')
    elif sectors:
        result.append('업종별 강·약세 내용은 본 분석 MARKET 상세 참조')
    if market == 'us':
        flows = next((line for line in lines if line.startswith('동일가중·소형주 가격 흐름과 실제 수급 · ')), None)
        if flows and len(flows) <= 180:
            result.append(flows + ' · 본 분석 기준')
    return result


def _return_basis(row):
    unit = _UNITS.get(str(row.get('unit', '')).casefold())
    basis = row.get('price_basis')
    adjustment = str(row.get('adjustment_basis') or '').casefold()
    if (not basis and 'observation_unit' not in row
            and row.get('provider') == 'ohlcv_analyst' and row.get('series') in _ETFS
            and unit == 'USD' and row.get('observation_origin') in _ORIGIN_ORDER):
        # Legacy rows from the admitted regular/opening collectors predate this
        # display field. Both paths bound adjusted=True: the regular receipt's
        # adjusted_close and the opening _etf meta.adjusted check, respectively.
        basis = 'adjusted_close'
    if ((basis == 'adjusted_close' and adjustment in {'raw', 'unadjusted', 'unadjusted_close'})
            or (basis == 'unadjusted_close' and adjustment in {'adjusted', 'adjusted_close'})):
        return None
    return (unit, basis) if unit and basis else None


def _relative_lines(by_series):
    lines = []
    for subject, benchmark, label in (('SOXX', 'QQQ', '반도체'), ('IWM', 'SPY', '소형주'),
                                       ('RSP', 'SPY', '동일가중')):
        left, right = by_series.get(subject), by_series.get(benchmark)
        if not left or not right:
            continue
        comparable = (
            _comparison_date(left) is not None and _comparison_date(left) == _comparison_date(right)
            and left['observed_date'] == right['observed_date']
            and _return_basis(left) is not None and _return_basis(left) == _return_basis(right)
            and all(_finite(row.get('change_pct')) for row in (left, right))
            and all(not left.get(key) or not right.get(key) or left[key] == right[key]
                    for key in ('currency', 'adjustment_basis', 'market_session'))
        )
        if not comparable:
            lines.append(f'{subject}/{benchmark} 상대 비교 보류 · 비교일·단위·가격 기준 미일치 또는 미확인')
            continue
        spread = left['change_pct'] - right['change_pct']
        relative = '상대 강세' if spread > 0 else '상대 약세' if spread < 0 else '동일 수익률'
        lines.append(f'{label} {subject} vs {benchmark} {spread:+.2f}%p · {relative}'
                     f" ({left['observed_date']} · {_comparison_date(left)} 대비 수익률 차이)")
        if subject == 'SOXX':
            lines.append(f'개장 후 반도체 {relative} 지속 여부와 기존 지지·저항·거래량 조건 재확인')
    return lines


def _conditions(etfs, expected, korea, macro, coverage, *, modern=False):
    by_series = {row['series']: row for row in etfs if _date(row['observed_date']) == expected}
    signs = {series: row['change_pct'] for series, row in by_series.items()
             if _finite(row.get('change_pct'))
             and (_comparison_date(row) or (not modern and not row.get('previous_observed_date')))}
    lines = []
    etf_checks = [row for row in coverage if row.get('series') in _ETFS and row.get('topic') == 'market']
    missing_series = [series for series in _ETFS if series not in by_series]
    if by_series or etf_checks:
        etf_scope = f'해당 완료장 ETF {len(by_series)}/{len(_ETFS)} 확인'
        if missing_series:
            etf_scope += ' · 미확보 ' + '·'.join(missing_series)
        if timeouts := [row['series'] for row in etf_checks if row.get('status') == 'TIMEOUT'
                        and row['series'] in missing_series]:
            timed_out = [series for series in _ETFS if series in timeouts]
            etf_scope += ' (시간 초과 ' + '·'.join(timed_out) + ')'
    else:
        etf_scope = '해당 완료장 ETF 자료·조회 범위 미확인'
    if missing := [series for series in ('SPY', 'QQQ') if series not in signs]:
        lines.append(f'{"·".join(missing)}의 해당 완료장 비교값 미확보 · 미국 시장 전반의 방향 확인 제한')
    mixed = bool(signs and min(signs.values()) < 0 < max(signs.values()))
    if mixed:
        up = '·'.join(series for series in _ETFS if signs.get(series, 0) > 0)
        down = '·'.join(series for series in _ETFS if signs.get(series, 0) < 0)
        lines.append(f'각 비교일 기준 {up} 상승과 {down} 하락이 엇갈림 · 개장 후 동반 움직임 확인')
    if modern:
        lines.extend(_relative_lines(by_series))
    elif (not mixed and 'QQQ' in signs and 'SOXX' in signs
          and by_series['QQQ'].get('previous_observed_date') == by_series['SOXX'].get('previous_observed_date')
          and signs['QQQ'] != signs['SOXX']):
        relative = '높음' if signs['SOXX'] > signs['QQQ'] else '낮음'
        lines.append(f'반도체 SOXX의 해당 완료장 수익률은 QQQ보다 {relative} · 개장 후 격차 확인')
    if len(korea) == 2 and korea[0]['observed_date'] == korea[1]['observed_date']:
        first, second = (row.get('change_pct') for row in korea)
        if _finite(first) and _finite(second) and first * second < 0:
            lines.append('한국 두 지수의 완료장 방향이 엇갈림 · 해당 관측은 미국 장전 시세와 별개')
    by_macro = {row['series']: row for row in macro}
    rate, credit = (by_macro.get(series) for series in ('DGS10', 'BAMLH0A0HYM2'))
    if rate and credit and rate['observed_date'] == credit['observed_date'] and (
        rate.get('previous_observed_date') and rate['previous_observed_date'] == credit.get('previous_observed_date')
        and _finite(rate.get('change_bp')) and _finite(credit.get('change_bp'))
        and rate['change_bp'] * credit['change_bp'] < 0
    ):
        origin = ('장전 조회 관측' if all(row.get('observation_origin') == 'OPENING_HTTP'
                                        for row in (rate, credit)) else '저장·재사용 관측 포함')
        if modern:
            if (_comparison_date(rate) and _comparison_date(rate) == _comparison_date(credit)
                    and _UNITS.get(str(rate.get('unit', '')).casefold()) == '%'
                    and _UNITS.get(str(credit.get('unit', '')).casefold()) == '%'):
                meaning = ('금리 부담 완화와 신용 스프레드 확대가 엇갈림' if rate['change_bp'] < 0
                           else '금리 부담 확대와 신용 스프레드 축소가 엇갈림')
                lines.append(f"미 국채 10년 {rate['change_bp']:+.1f}bp / 하이일드 스프레드 {credit['change_bp']:+.1f}bp · "
                             f"{meaning} ({rate['observed_date']} · {_comparison_date(rate)} 대비) · "
                             + origin + ' · 추가 공표 여부 별도 확인')
        else:
            lines.append('국채 금리와 하이일드 스프레드의 직전 관측 대비 방향이 엇갈림 · '
                         + origin + ' · 추가 공표 여부 별도 확인')
    return [*lines, etf_scope]


def market_environment_lines(market, window, base, sources, *, compact=False, as_of=None, modern=False,
                             report_capture=None):
    """Return dated environment and limited observations mapped to the two sessions."""
    regular = _regular_market(market, base)
    conflicts = []
    selected = _selected_observations(regular, sources, window, conflicts=conflicts, not_after=as_of, modern=modern)
    if report_capture is not None:
        report_capture.update(selected_rows=[], conflicts=deepcopy(conflicts))
    dated = {series: row for (series, state), row in selected.items() if state == 'DATED'}
    etfs = [dated[series] for series in _ETFS if series in dated]
    korea = [dated[series] for series in _KR_INDICES if series in dated]
    macro = [dated[series] for series in _MACRO if series in dated]
    expected = (window.base_session if market == 'us'
                else preceding_exchange_session_date('XNYS', window.opening_session))
    lines = _regular_interpretation(regular, base.session, market)
    if compact:
        lines = [line if line.startswith('본 분석 해석 참고 (') else
                 f'본 분석 해석 참고 ({base.session}) · {line.removesuffix(" · 본 분석 기준")}'
                 for line in lines]
    conflict_label = '계약·통화·가격·비교일 기준' if modern else '계약·통화·가격 기준'
    lines.extend(f'{row["series"]} {row["observed_date"]} · {conflict_label} 상충으로 수치 선택 보류'
                 for row in conflicts)
    lines.extend(_conditions(etfs, expected, korea if market == 'us' else (), macro, sources['coverage'], modern=modern))
    for rows, label in (
        (etfs, '미국 완료장 ETF'),
        (korea, '한국 완료장 참고' if market == 'us' and compact else
         '개장 전 확인한 한국 완료장' if market == 'us' else '한국 완료장'),
        (macro, '금융 여건 관측일'),
    ):
        lines.extend(_dated_lines(rows, label, report_capture))
    night_rows = {series: row for (series, state), row in selected.items() if state == 'COMPLETED_NIGHT'}
    missing_night = {row.get('series') for row in sources['coverage']
                     if row.get('reason') == 'ELIGIBLE_COMPLETED_NIGHT_UNAVAILABLE'}
    for series, label in _NIGHTS.items():
        if row := night_rows.get(series):
            text = _night_text(row, report_capture)
        elif series in missing_night:
            text = label + ' 완료 종가 자료 부족'
        else:
            continue
        lines.append(('한국 완료 야간선물' + (' (이전 완료 세션 참고)' if market == 'us' else '')) + ' · ' + text)
    if market == 'us' and not night_rows:
        # The verified regular MARKET has its own completed-session binding.
        # Its rows supply dated reference text without entering opening selection.
        for row in regular.get('completed_kr_night_summary', ()):
            day, prior = _date(row.get('date')), _date(row.get('reference_date'))
            if (not row.get('claim_id') or not row.get('fact_ref') or not row.get('label')
                    or not day or day > window.opening_session or not _finite(row.get('close'))):
                continue
            text = f"한국 완료 야간선물 · {row['label']} {row['close']:,.2f}pt ({day} · 본 분석 보존)"
            if row.get('reference_session') == 'NIGHT' and prior and prior < day and _finite(row.get('change_pct')):
                text += f" · 같은 계약 직전 야간 종가 대비 {row['change_pct']:+.2f}% ({prior})"
            lines.append(text)
    trades = [row for (_, state), row in sorted(selected.items()) if state == _CURRENT_TRADE]
    for row in trades:
        _capture_observation(row, _CURRENT_TRADE, report_capture)
        at = _instant(row['observation_timestamp']).astimezone(NEW_YORK)
        provider = _PROVIDERS.get(row['provider'], row['provider'])
        prefix = '합성 ' if row.get('evidence_class') == SYNTHETIC else ''
        lines.append(f"{prefix}장전 선물 {row['series']} · {_level(row) or '수치 미확인'}"
                     f' ({at:%m/%d %H:%M:%S} ET · {provider}) · 동일계약 비교 미확보')
    if not trades and (market == 'us' or any(
        row.get('provider') == 'futures' and row.get('status') == 'UNAVAILABLE' for row in sources['coverage']
    )):
        lines.append('장전 현재 선물 미확보')
    return lines
