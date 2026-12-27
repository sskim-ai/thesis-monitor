"""Compact numerical briefing from the same document used by the HTML report."""
from __future__ import annotations

from collections import defaultdict
from math import isfinite
import re
from datetime import datetime
from zoneinfo import ZoneInfo


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _plain(value):
    return ' '.join(str(value or '').split())


def _date(value):
    value = _plain(value)
    return value[:10] if value else '관측일 미확보'


def _label(row):
    labels = {
        'USDKRW': '원/달러', 'USDKRW_KR_CLOSE': '원/달러',
        'JPYKRW100_KR_CLOSE': '원/100엔', 'EURKRW_KR_CLOSE': '원/유로',
        'DTWEXBGS': '미 달러지수(광의)', 'DGS10': '미국 10년물', 'VIXCLS': 'VIX',
        'DGS3': '미국 3년물', 'DGS5': '미국 5년물', 'DGS30': '미국 30년물',
        'BAMLH0A0HYM2': '미 하이일드 스프레드', 'DCOILWTICO': 'WTI',
        'DFII10': '미국 10년 실질금리', 'T10YIE': '미국 기대인플레이션',
        'BOK_BASE_RATE': '한국은행 기준금리', 'KR_GOVT_3Y': '국고채 3년',
        'KR_GOVT_5Y': '국고채 5년', 'KR_CORP_3Y_AA_MINUS': '회사채 AA- 3년',
        'KRX_KOSPI200_NIGHT_FUT': '코스피200 야간',
        'KRX_KOSDAQ150_NIGHT_FUT': '코스닥150 야간',
    }
    series = row.get('series')
    raw_label = row.get('label')
    label = _plain((labels.get(series) if not raw_label or raw_label == series else raw_label) or raw_label or series)
    if series in {'RSP', 'SOXX'} and series not in label:
        return series + ' ' + label
    return label


def _change(row):
    if _number(row.get('change_bp')):
        return f"{row['change_bp']:+.2f}bp"
    if _number(row.get('change_pct')):
        return f"{row['change_pct']:+.2f}%"
    return '비교 자료 미확보'


def _level(row):
    value = row.get('value')
    if not _number(value):
        return '수치 미확보'
    suffix = {'krw': '원', '원': '원', 'usd': ' USD', 'usd_per_barrel': ' USD/배럴',
              'pct': '%', 'percent': '%', '%': '%', 'points': 'pt', 'index_points': 'pt',
              'pt': 'pt'}.get(str(row.get('unit') or '').lower(), '')
    digits = 3 if row.get('series') in {'KR_GOVT_3Y', 'KR_GOVT_5Y', 'KR_CORP_3Y_AA_MINUS'} else 2
    return f'{value:,.{digits}f}{suffix}'


def _metric_line(row, *, dated=False):
    parts = [_label(row)]
    if _number(row.get('value')):
        parts.append(_level(row))
    parts += ['|', _change(row)]
    if dated:
        parts.append('(' + _date(row.get('observed_date')) + ')')
    return ' '.join(parts)


def _names(stocks, limit=5):
    # US symbols are the user's compact lookup key; Korean names remain legible.
    values = [_plain(s['ticker'] if not str(s['ticker']).isdigit()
                     else s.get('name') or s['ticker']) for s in stocks]
    return (' / '.join(values[:limit]) + (f' 외 {len(values)-limit}종목' if len(values) > limit else '')) or '없음'


def _material_financial_block(stocks):
    """A bounded brief extract; the full preserved rows remain in HTML/JSON."""
    wanted_groups = (
        ("cash_dividends_declared", "cash_dividends_paid", "dividends_payable_current"),
        ("net_interest_income", "net_fee_commission_income", "credit_loss_impairment_expense"),
    )
    budget = 480
    heading = '[주요 공시 수치 | 별도 판단 없음]'
    lines = []
    omitted = 0
    for stock in stocks:
        if stock.get('status') != 'COMPLETE':
            continue
        rows = defaultdict(list)
        for r in stock.get("material_financials", []):
            if r.get("scope") == "REPORTED_CONTEXT_NOT_NEW_VALUATION_OR_DECISION":
                rows[r.get("metric")].append(r)
        selected = []
        for group in wanted_groups:
            for first in rows[group[0]]:
                period = (first.get("current") or {}).get("period") or {}
                if not period.get("start") or not period.get("end"):
                    continue
                matches = [first]
                for metric in group[1:]:
                    candidates = [r for r in rows[metric]
                        if r.get("source_document_id") == first.get("source_document_id")
                        and ((r.get("current") or {}).get("period") or {}).get("end") == period["end"]
                        and (metric == "dividends_payable_current"
                             or ((r.get("current") or {}).get("period") or {}).get("start") == period["start"])]
                    if len(candidates) != 1:
                        break
                    matches.append(candidates[0])
                if len(matches) == len(group):
                    selected = matches
                    break
            if selected:
                break
        if not selected:
            continue
        parts = []
        for row in selected:
            value = row.get('current') or {}
            amount = value.get('display_value')
            if not _number(amount) or not value.get('label'):
                break
            parts.append(f"{row['label']} {amount:,.2f}{value['display_unit']} ({value['label']})")
        if len(parts) != len(selected):
            continue
        name = _plain(stock.get('ticker') if not str(stock.get('ticker')).isdigit()
                      else stock.get('name') or stock.get('ticker'))[:40]
        line = name + ' · ' + ' / '.join(parts)
        # Reserve a small explicit omission count. Bound by UTF-16 units.
        if len('\n'.join([heading, *lines, line]).encode('utf-16-le')) // 2 + 32 > budget:
            omitted += 1
            continue
        lines.append(line)
    if omitted:
        lines.append(f'외 {omitted}종목 · 상세 HTML 참조')
    return '\n'.join([heading, *lines]) if lines else ''


def _legacy_brief(document):
    """No new recommendation, ranking, price, or prose inference is introduced."""
    market = document['market']
    country = '한국' if market == 'kr' else '미국'
    kind = document.get('kind', 'regular')
    title = {'regular': '정규', 'research': '개별 연구', 'preopen': '장전'}[kind]
    data = document.get('market_data') or {}
    stocks = document.get('stocks') or []
    counts = document.get('counts') or {}
    completed = _date(document.get('completed'))
    header = [f'THESIS MONITOR | {country} {title}']
    if kind == 'preopen':
        header.append(f"개장일 {_date(document.get('opening_session'))} · 정규 판단 기준 {completed}")
    else:
        header.append(f"{completed} 완료장 · {_plain(data.get('regime_label')) or '시장 판단 자료 부족'}")
    blocks = ['\n'.join(header)]

    indices = data.get('indices') or []
    if indices:
        label = '[주요 지수]' if market == 'kr' else '[주요 지수 대용 ETF]'
        blocks.append('\n'.join([label, *[_metric_line(r, dated=kind == 'preopen') for r in indices]]))
    else:
        blocks.append('[주요 지수]\n수치 미확보')
    if market == 'us':
        auxiliary = [r for r in data.get('auxiliary', ())
                     if r.get('series') in {'RSP', 'SOXX'} or _label(r) in {'RSP', 'SOXX'}]
        if auxiliary:
            blocks[-1] += '\n' + '\n'.join(_metric_line(r, dated=kind == 'preopen') for r in auxiliary)

    sector_lines = ['[업종 상대 강세·약세 | 정규 보존]' if kind == 'preopen' else '[업종 상대 강세·약세]']
    for group in data.get('sectors') or []:
        universe = _plain(group.get('universe'))
        for key, label in (('top', 'TOP3'), ('bottom', 'BOTTOM3')):
            rows = group.get(key) or []
            values = ' / '.join(f"{_label(r)} {_change(r)}" for r in rows[:3]) or '자료 미확보'
            sector_lines.append(f'{universe} {label} · {values}')
    if len(sector_lines) == 1:
        sector_lines.append('비교 가능한 업종 자료 미확보')
    blocks.append('\n'.join(sector_lines))

    groups = defaultdict(list)
    for row in data.get('flows') or []:
        value = row.get('display_value')
        actor = {'foreign': '외국인', 'institution': '기관', 'individual': '개인', 'retail': '개인',
                 'FOREIGN': '외국인', 'INSTITUTION': '기관', 'INDIVIDUAL': '개인'}.get(
                    row.get('participant'), row.get('participant'))
        if _number(value):
            groups[_plain(row.get('universe'))].append(
                f"{_plain(actor)} {value:+,.0f}{_plain(row.get('display_unit'))}")
    if groups:
        basis = {r.get('exchange_basis') for r in data.get('flows') or []}
        heading = '[수급 | KRX·NXT]' if basis == {'KRX_NXT_INTEGRATED'} else '[수급]'
        if kind == 'preopen':
            heading += ' · 정규 보존 ' + completed
        blocks.append('\n'.join([heading, *[k + ' · ' + ' / '.join(groups[k]) for k in sorted(groups, reverse=True)]]))
    elif market == 'us' and not data.get('breadth'):
        blocks.append('[시장 참여] 거래소 등락 종목·실제 수급 미확보')

    fx = data.get('fx') or []
    blocks.append('\n'.join(['[환율 | 관측일]', *([_metric_line(r, dated=True) for r in fx]
                                                 or ['환율 관측 자료 미확보'])]))
    if market == 'us':
        # Broad-dollar is an FX condition; retain the existing selected series.
        selected_rates = [r for r in data.get('rates') or []
                          if r.get('series') in {'DGS10', 'VIXCLS', 'DTWEXBGS'}
                          or (not r.get('series') and _label(r) in {'미국 10년물 금리', 'VIX', '미 달러지수(광의)'})]
        if selected_rates:
            blocks.append('\n'.join(['[금리·변동성 | 관측일]',
                                      *[_metric_line(r, dated=True) for r in selected_rates]]))

    night = data.get('night_futures') or []
    night_lines = ['[국내 야간선물]']
    for row in night:
        start, end = row.get('session_start_at'), row.get('session_end_at')
        session = ''
        if start and end:
            session = f" · {_plain(start)[:16].replace('T',' ')}–{_plain(end)[:16].replace('T',' ')}"
        else:
            session = ' · ' + _date(row.get('observed_date'))
        night_lines.append(_metric_line(row) + session)
    if night:
        notes = list(dict.fromkeys(_plain(r.get('comparison_note')) for r in night if r.get('comparison_note')))
        night_lines.extend(notes)
    else:
        night_lines.append('적격 야간선물 자료 미확보')
    blocks.append('\n'.join(night_lines))

    opening_futures = data.get('opening_futures') or []
    if opening_futures:
        blocks.append('\n'.join(['[장전 확인 선물]', *[
            _metric_line(row) + ' · ' + _plain(row.get('observation_timestamp') or row.get('observed_date'))
            for row in opening_futures]]))

    entry = counts.get('entry') or {}
    economic = counts.get('new_buyer') or {}
    decisions = [
        '[신규·보유 판단]',
        '경제적 매력 · ' + _names([s for s in stocks if s['axes']['new_buyer'] == 'ATTRACTIVE']),
        ('현재 진입 · 신규 검토 {0} · 조건부 {1} · 대기 {2} · 회피 {3}').format(
            entry.get('REVIEW_NOW', 0), entry.get('CONDITIONAL', 0), entry.get('WAIT', 0), entry.get('AVOID', 0)),
        ('경제적 신규 매력 · ATTRACTIVE {0} · WAIT {1} · AVOID {2}').format(
            economic.get('ATTRACTIVE', 0), economic.get('WAIT', 0), economic.get('AVOID', 0)),
        '보유 재검토 · ' + _names([s for s in stocks if s['axes']['holder'] == 'REVIEW']),
    ]
    reduce = [s for s in stocks if s['axes']['holder'] in {'REDUCE', 'EXIT'}]
    if reduce:
        decisions.append('보유 축소 검토 · ' + _names(reduce))
    if kind == 'preopen':
        decisions.append('위 판단은 기준 정규 분석 재사용 · 장전 변경·실제 가격은 HTML 확인')
    blocks.append('\n'.join(decisions))
    if kind != 'preopen' and (material := _material_financial_block(stocks)):
        blocks.append(material)
    incomplete = [s for s in stocks if s.get('status') not in (None, 'COMPLETE')]
    footer = ([f'대상 {len(stocks)}종목', f'완료 {len(stocks)-len(incomplete)} · 제한/미완료 {len(incomplete)}']
              if incomplete else [f'분석 {len(stocks)}종목'])
    missing = document.get('missing_subjects') or []
    excluded = document.get('excluded_subjects') or []
    if missing:
        footer.append('상세 미완료 ' + ' / '.join(map(str, missing)))
    if excluded:
        footer.append('비교 제외 ' + ' / '.join(map(str, excluded)))
    blocks.append(' · '.join(footer) + '\n상세 리포트 · HTML 첨부')
    return '\n\n'.join(blocks)


# Presentation policy only; these groups never select or authorize a source.
KR_INDEX = ('KOSPI', 'KOSDAQ')
US_INDEX = ('SPY', 'QQQ', 'IWM', 'RSP', 'SOXX')
KR_RATES = ('BOK_BASE_RATE', 'KR_GOVT_3Y', 'KR_GOVT_5Y', 'KR_CORP_3Y_AA_MINUS')
US_RATES = ('DGS10', 'VIXCLS', 'DTWEXBGS', 'BAMLH0A0HYM2')
KR_NIGHT = ('KRX_KOSPI200_NIGHT_FUT', 'KRX_KOSDAQ150_NIGHT_FUT')

def market_index_rows(data, market):
    keys = KR_INDEX if market == 'kr' else US_INDEX
    rows = [r for r in [*(data.get('indices') or []), *(data.get('auxiliary') or [])]
            if (r.get('series') or r.get('label')) in keys]
    return sorted(rows, key=lambda r: keys.index(r.get('series') or r.get('label')))

def opening_night_rows(document):
    data = document.get('market_data') or {}
    # Older regular night observations may be useful historical references,
    # but cannot stand in for an opening's selected completed session.
    return [r for r in data.get('night_futures') or []
            if r.get('report_observation_state') == 'COMPLETED_NIGHT'
            and r.get('scope') == 'OPENING_SELECTED_OBSERVATION'
            and r.get('series') in KR_NIGHT
            and r.get('evidence_class') not in {'SYNTHETIC', 'SYNTHETIC_REPLAY', 'RETAINED_EXCERPT'}]

def us_opening_futures(document):
    # Do not infer a US futures quote from an ETF or an unidentified contract.
    return [r for r in (document.get('market_data') or {}).get('opening_futures') or []
            if r.get('report_observation_state') == 'CURRENT_FIXED_CONTRACT_TRADE'
            and r.get('scope') == 'OPENING_SELECTED_OBSERVATION'
            and r.get('series') not in KR_NIGHT
            and str(r.get('market_scope') or r.get('market') or '').lower() in {'us', 'usa'}
            and r.get('evidence_class') not in {'SYNTHETIC', 'SYNTHETIC_REPLAY', 'RETAINED_EXCERPT'}]

def _market_block(data, market, heading, *, dated):
    rows = market_index_rows(data, market)
    return '\n'.join([heading, *([_metric_line(r, dated=dated) for r in rows] or ['자료 미확보'])])

def _night_session(row):
    try:
        start, end = (datetime.fromisoformat(str(row[k]).replace('Z', '+00:00'))
                      for k in ('session_start_at', 'session_end_at'))
        if start.utcoffset() is not None and end.utcoffset() is not None:
            start, end = (x.astimezone(ZoneInfo('Asia/Seoul')) for x in (start,end))
            return f'{start:%Y-%m-%d %H:%M}–{end:%Y-%m-%d %H:%M} KST'
    except (KeyError, ValueError, TypeError):
        pass
    return _date(row.get('observed_date')) + ' 완료'


def _night_block(document):
    rows = opening_night_rows(document)
    result = ['[국내 야간선물]']
    for row in rows:
        result.append(_metric_line(row) + ' · ' + _night_session(row))
    if rows:
        result.extend(dict.fromkeys(_plain(r.get('comparison_note')) for r in rows if r.get('comparison_note')))
    for series in KR_NIGHT:
        if not any(r.get('series') == series for r in rows):
            result.append(('코스피200' if series == KR_NIGHT[0] else '코스닥150') + ' · 적격 야간선물 자료 미확보')
    return '\n'.join(result)

def sector_presentation(data, market):
    """Display selected sector groups, or quote exact legacy ranking text.

    Legacy rows are temporary presentation objects, not observations or new
    ranking evidence. Only the known full-line format is recognized. No
    numeric parsing from general analysis prose, re-ranking, missing-value
    imputation, or merging structured and legacy ranks is permitted.
    """
    universes = KR_INDEX if market == 'kr' else ('US',)
    structured = [g for g in (data.get('sectors') or [])
                  if isinstance(g, dict) and g.get('universe') in universes]
    if structured:
        return structured, [], False
    lines = [line for line in (data.get('retained_sector_lines') or [])
             if isinstance(line, str)]
    groups = {}
    ambiguous = set()
    unmatched = []
    pattern = r'(KOSPI|KOSDAQ|US) 상대 (강세 TOP3|약세 BOTTOM3)(?: \(업종 ETF\))? · (.+)'
    for line in lines:
        match = re.fullmatch(pattern, line)
        if not match:
            unmatched.append(line)
            continue
        universe, rank, content = match.groups()
        if universe not in universes:
            continue
        side = 'top' if rank == '강세 TOP3' else 'bottom'
        parts = content.split(' / ')  # Do not split labels like 전기/전자.
        parsed = [re.fullmatch(r'([^:\r\n%]+): ([+-]?[0-9]+\.[0-9]{2})%', item) for item in parts]
        if not 1 <= len(parts) <= 3 or not all(parsed):
            unmatched.append(line)
            continue
        rows = [{'label': item[1], 'change_pct': float(item[2]),
                 'quoted_pct': item[2] + '%'} for item in parsed]
        if not all(isfinite(r['change_pct']) for r in rows) or len({r['label'] for r in rows}) != len(rows):
            unmatched.append(line)
            continue
        group = groups.setdefault(universe, {'universe': universe,
            'retained_quote': True, 'quoted_lines': [], 'observed_date': data.get('base_completed')})
        group['quoted_lines'].append(line)
        if side in group:
            ambiguous.add(universe)
        group[side] = rows
    for universe in ambiguous:
        unmatched.extend(groups.pop(universe)['quoted_lines'])
    return [groups[u] for u in universes if u in groups], unmatched, bool(lines)


def _sector_block(data, market, preopen):
    heading = '[업종 상대 강세·약세 | 정규 보존]' if preopen else '[업종 상대 강세·약세]'
    groups, unmatched, retained = sector_presentation(data, market)
    blocks = []
    for group in groups:
        universe = _plain(group.get('universe'))
        sides = []
        for key, label in (('top', 'TOP3'), ('bottom', 'BOTTOM3')):
            rows = group.get(key) or []
            values = [f"{_label(r)} {r.get('quoted_pct') or _change(r)}" for r in rows[:3]]
            sides.append('\n'.join([f'{universe} {label}', *(values or ['자료 미확보'])]))
        blocks.extend(sides)
    # Unrecognized legacy rows remain an explicit quotation. Break only the
    # existing display separators, never slash characters inside industry names.
    blocks.extend('\n'.join(line.split(' · ', 1)[0:1] +
                            (line.split(' · ', 1)[1].split(' / ') if ' · ' in line else []))
                  for line in unmatched)
    prefix = heading + ('\n기준 정규 원문 인용 · 구조화 순위 미포함' if retained else '')
    return prefix + '\n' + '\n\n'.join(blocks or ['비교 가능한 업종 자료 미확보'])


def _flow_block(data, completed, preopen):
    groups = defaultdict(list)
    for row in data.get('flows') or []:
        actor = {'foreign':'외국인','institution':'기관','individual':'개인','retail':'개인',
                 'FOREIGN':'외국인','INSTITUTION':'기관','INDIVIDUAL':'개인'}.get(row.get('participant'),row.get('participant'))
        if _number(row.get('display_value')) and row.get('universe') in KR_INDEX:
            groups[row['universe']].append(f"{_plain(actor)} {row['display_value']:+,.0f}{_plain(row.get('display_unit'))}")
    basis = {r.get('exchange_basis') for r in data.get('flows') or []}
    heading = '[수급 | KRX·NXT]' if groups and basis == {'KRX_NXT_INTEGRATED'} else '[수급]'
    if preopen:
        heading += ' · 정규 보존 ' + completed
    lines = [k + ' · ' + ' / '.join(groups[k]) for k in KR_INDEX if k in groups]
    if not lines:
        lines = list(data.get('retained_flow_lines') or [])
        if lines:
            lines.insert(0, '기준 정규 원문 인용 · 구조화 수급 미포함')
    return '\n'.join([heading, *(lines or ['수급 자료 미확보'])])

def _opening_actions(document):
    stocks = document.get('stocks') or []
    actual = [s for s in stocks if (s.get('opening_observation') or {}).get('confirmed') is True
              and not (s.get('opening_observation') or {}).get('synthetic_price')]
    lines = ['[오늘의 투자 대응]', f'장전 실제 가격 확인 {len(actual)}/{len(stocks)}종목'
             if document.get('opening_capture_present') else '장전 가격 확인 구조화 자료 미포함']
    raw_only = sum((s['opening_observation'].get('comparison_reference') or {}).get('scope')
                   == 'RAW_PRICE_DIFFERENCE_ONLY' for s in actual)
    if raw_only:
        chart_compare = sum(s['opening_observation'].get('close_change_pct') is not None
                            for s in actual) - raw_only
        lines.append(f'무조정 종가 비교 {raw_only}종목 · 차트 기준 비교 {chart_compare}종목')
    from app.services.preopen_collection_report import opening_quote_report_line
    if quote_note := opening_quote_report_line(
        document.get('opening_coverage') or [], (stock.get('ticker') for stock in stocks)):
        lines.append(quote_note)
    candidates = [s for s in stocks if s.get('opening_assessment') and (s in actual or s['axes']['new_buyer']=='ATTRACTIVE'
                  or s['axes']['holder'] in {'REVIEW','REDUCE','EXIT','SELL'})]
    groups = {}
    for stock in candidates:
        action = _plain(stock['opening_assessment'].get('action'))
        if action:
            groups.setdefault(action, []).append(stock)
    if not actual and stocks:
        lines.append('개장 후 실제 시세를 기준 정규의 지지·저항과 대조하세요. 완료봉 판정은 별도입니다.')
    for action, members in groups.items():
        lines.append(action)
        for stock in members:
            assessment = stock['opening_assessment']
            checks = []
            if stock in actual and assessment.get('price_line'):
                checks.append(_plain(assessment['price_line']))
            prices = stock.get('prices') or {}
            # A historical accepted support can be quoted as such even when
            # that version did not ship a chart illustration. No live repricing.
            levels = prices.get('support') or {}
            stop = prices.get('invalidation') or {}
            retained = (not prices.get('chart_reference') and stock.get('status') == 'COMPLETE'
                and prices.get('reference_date') and prices['reference_date'] == assessment.get('base_session')
                == stock.get('decision_basis_session') == document.get('completed')
                and prices.get('price_basis') == 'adjusted_close'
                and prices.get('currency') == {'kr':'KRW','us':'USD'}.get(document.get('market'))
                and all(_number(n) and n > 0 for n in
                        (prices.get('current'), levels.get('low'), levels.get('high'), stop.get('value')))
                and levels['low'] <= levels['high'])
            if (prices.get('chart_available') or retained) and assessment.get('base_is_current') is True:
                if retained and not prices.get('chart_available'):
                    checks.append('보존 정규 ' + prices['reference_date'])
                support = _plain(levels.get('label'))
                if prices.get('rr_status')=='ACTIVE_RESISTANCE_OVERLAP':
                    checks.append('저항 중첩 해소 여부')
                if support:
                    checks.append('지지 '+support)
                if _number(stop.get('value')) and prices.get('currency') in ('USD','KRW'):
                    tf = {'daily':'일봉','weekly':'주봉'}.get(stop.get('timeframe'),'완료봉')
                    label = (f"{stop['value']:,.0f}원" if prices['currency']=='KRW'
                             else f"${stop['value']:,.2f}")
                    checks.append(tf+' 무효화 참고선 '+label)
                elif stop.get('label'):
                    checks.append(_plain(stop['label']))
            lines.append(' · '.join([_names([stock]), *checks]))
    if not candidates:
        retained=document.get('retained_opening_actions') or []
        if retained:
            lines.extend(['보존 장전 원문 인용', *retained[:2]])
        else:
            lines.append('개장 후 실제 가격과 기준 정규 조건 대조 · HTML 참조')
    changes = document.get('opening_changes')
    if isinstance(changes,list):
        lines.append('[공시·뉴스 확인 사항]')
        from app.services.preopen_collection_report import report_event_note
        note = report_event_note(document)
        if note:
            lines.append(note)
        lines.extend(changes[:3] or ([] if note else ['표시할 확인 사항 없음 · 조회 범위는 HTML 참조']))
        if len(changes)>3:
            lines.append(f'외 {len(changes)-3}건 · HTML 확인')
    else:
        retained=document.get('retained_opening_changes') or []
        if retained:
            lines.extend(['[공시·뉴스 확인 사항 | 보존 장전 원문 인용]', *retained[:3]])
            if len(retained)>3:
                lines.append(f'외 {len(retained)-3}건 · HTML 확인')
        else:
            lines.append('공시·뉴스 확인 사항 · 구조화 자료 미포함, 장전 원문 참조')
    return '\n'.join(lines)

def _decision_changes(document):
    change = document.get('decision_changes') or {}
    if change.get('status') != 'COMPARED':
        return '[주요 판단 변경]\n직전 적격 정규 비교 자료 미확보'
    lines = change.get('lines') or []
    heading = '[주요 판단 변경 | ' + str(change['previous_completed']) + ' 대비]'
    return '\n'.join([heading, *(lines[:3] or ['비교 가능 종목의 판단 축 변경 없음']),
        *([f'외 {len(lines)-3}종목 · HTML 확인'] if len(lines)>3 else []),
        f"비교 {change['compared']}/{len(document.get('stocks') or [])}종목",
        *([f"직전 거래일 자료 차이 {len(change['same_day_observations'])}종목 · HTML 참조"]
          if change.get('same_day_observations') else []),
        *(['일부 이전 판단 축 구조화 미확보 · 해당 축 제외'] if change.get('skipped_axes') else [])])

def _market_evidence(data, market, completed):
    if market != 'us' or data.get('regime_label') != 'DATA_INSUFFICIENT':
        return None
    changes = {}
    for row in market_index_rows(data, market):
        key = row.get('series')
        if (not key or key in changes or row.get('available') is not True
                or not _number(row.get('change_pct')) or row.get('observed_date') != completed):
            return None
        changes[key] = row['change_pct']
    if not changes:
        return None
    return (f"동일 완료장 ETF {len(changes)}개 중 상승 {sum(x > 0 for x in changes.values())}개"
            f" · 하락 {sum(x < 0 for x in changes.values())}개 · 시장 국면 판정 유보")


def render_telegram_brief(document):
    market = document['market']; kind = document.get('kind','regular')
    if kind == 'research':
        return _legacy_brief(document)
    if market not in {'kr','us'} or kind not in {'regular','preopen'}:
        raise ValueError('investor_brief_profile_invalid')
    data = document.get('market_data') or {}; stocks = document.get('stocks') or []
    completed = _date(document.get('completed')); preopen = kind=='preopen'
    country = '한국' if market=='kr' else '미국'
    blocks = ['THESIS MONITOR | '+country+(' 장전' if preopen else ' 정규')+'\n'+
              (f"개장일 {_date(document.get('opening_session'))} · 정규 판단 기준 {completed}" if preopen else
               f"{completed} 완료장 · {_plain(data.get('regime_label')) or '시장 판단 자료 부족'}")]
    from app.services.preopen_collection_report import opening_reference_only
    reference = opening_reference_only(document)
    if reference:
        blocks[0] += '\n직전 정규 분석 미확보 · 과거 판단 참고용'
    if preopen and market=='kr':
        blocks.extend([_market_block(data,'us','[미국 완료장 ETF]',dated=True), _night_block(document),
                       _market_block(data,'kr','[한국 보존 지수]' if reference else '[한국 직전 완료장]',dated=True)])
    elif preopen:
        futures = us_opening_futures(document)
        blocks.append('\n'.join(['[미국 장전 선물]', *([_metric_line(r)+' · '+_plain(r.get('observation_timestamp') or r.get('observed_date')) for r in futures] or ['적격 미국 장전 선물 미확보'])]))
        blocks.append(_market_block(data,'us','[미국 보존 ETF]' if reference else '[미국 직전 완료장 ETF]',dated=True))
    else:
        blocks.append(_market_block(data,market,'[주요 지수]' if market=='kr' else '[주요 지수 대용 ETF]',dated=False))
    if not preopen and (observed := _market_evidence(data, market, completed)):
        blocks.append(observed)
    blocks.append(_sector_block(data,market,preopen))
    if market=='kr':
        blocks.append(_flow_block(data,completed,preopen))
    elif preopen:
        blocks.append(_market_block(data,'kr','[한국 완료장 참고]',dated=True))
    elif not data.get('breadth'):
        blocks.append('[시장 참여] 거래소 등락 종목·실제 수급 미확보')
    fx = data.get('fx') or []
    # Broad dollar index belongs to the US macro block; it is not a KRW pair.
    fx = [r for r in fx if r.get('series')!='DTWEXBGS']
    blocks.append('\n'.join(['[환율 | 관측일]', *([_metric_line(r,dated=True) for r in fx] or ['환율 관측 자료 미확보'])]))
    keys = (US_RATES if market=='us' or preopen else KR_RATES) + (('DCOILWTICO',) if market=='us' and preopen else ())
    rows = [r for r in [*(data.get('rates') or []),*(data.get('fx') or [])] if r.get('series') in keys]
    rows.sort(key=lambda r: keys.index(r['series']))
    blocks.append('\n'.join(['[금리·경제 | 관측일]', *([_metric_line(r,dated=True) for r in rows] or ['금리·경제 자료 미확보'])]))
    counts = document.get('counts') or {}; entry=counts.get('entry') or {}; econ=counts.get('new_buyer') or {}
    lines = ['[신규·보유 판단'+(' | 정규 재사용]' if preopen else ']'),
             '기업 방향 BUY · '+_names([s for s in stocks if s['axes'].get('overall')=='BUY']),
             '현재 가격 경제성 지지 · '+_names([s for s in stocks if s['axes'].get('valuation')=='SUPPORTIVE']),
             ('신규 경제적 매력 · '+_names([s for s in stocks if s['axes']['new_buyer']=='ATTRACTIVE'])
              +' | ATTRACTIVE {} · WAIT {} · AVOID {}'.format(
                  econ.get('ATTRACTIVE',0),econ.get('WAIT',0),econ.get('AVOID',0))),
             ('현재 진입 · 신규 검토 {} · 조건부 {} · 대기 {} · 회피 {}').format(
                 sum(entry.get(k,0) for k in ('REVIEW_NOW','REVIEW','ENTRY_REVIEW')),sum(entry.get(k,0) for k in ('CONDITIONAL','CONDITIONAL_ENTRY')),entry.get('WAIT',0),entry.get('AVOID',0)),
             '보유 재검토 · '+_names([s for s in stocks if s['axes']['holder']=='REVIEW'])]
    reduce=[s for s in stocks if s['axes']['holder'] in {'REDUCE','EXIT','SELL'}]
    if reduce:
        lines.append('보유 축소 검토 · '+_names(reduce))
    if preopen:
        lines.append('위 판단은 기준 정규 분석 재사용 · 실제 장전 적용은 아래 확인 조건 참조')
    blocks.append('\n'.join(lines))
    if not preopen and (material := _material_financial_block(stocks)):
        blocks.append(material)
    blocks.append(_opening_actions(document) if preopen else _decision_changes(document))
    if not preopen:
        from app.services.price_coverage_display import denied_bar_note
        denied = defaultdict(list)
        for stock in stocks:
            if note := denied_bar_note(stock.get('prices') or {}):
                denied[note].append(stock)
        for note, rows in denied.items():
            more = f' 외 {len(rows)-3}종목' if len(rows) > 3 else ''
            blocks.append(_names(rows[:3]) + more + ' · ' + note)
    incomplete=[s for s in stocks if s.get('status') not in (None,'COMPLETE')]
    for stock in incomplete:
        reason = next((t for t in stock.get('limitations', ()) if t.startswith('재무자료 최신성 제한')), None)
        if reason:
            blocks.append(_names([stock]) + ' · ' + reason)
    footer=[f'대상 {len(stocks)}종목 · 완료 {len(stocks)-len(incomplete)} · 제한/미완료 {len(incomplete)}' if incomplete else f'분석 {len(stocks)}종목']
    if document.get('missing_subjects'):
        footer.append('상세 미완료 '+' / '.join(map(str,document['missing_subjects'])))
    if document.get('excluded_subjects'):
        footer.append('비교 제외 '+' / '.join(map(str,document['excluded_subjects'])))
    blocks.append(' · '.join(footer)+'\n상세 리포트 · HTML 첨부')
    return '\n\n'.join(blocks)
