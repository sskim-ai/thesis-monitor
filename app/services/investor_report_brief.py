"""Compact numerical briefing from the same document used by the HTML report."""
from __future__ import annotations

from collections import defaultdict
from math import isfinite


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
        'KRX_KOSPI200_NIGHT_FUT': '코스피200 야간',
        'KRX_KOSDAQ150_NIGHT_FUT': '코스닥150 야간',
    }
    label = _plain(row.get('label') or labels.get(row.get('series')) or row.get('series'))
    series = row.get('series')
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
    suffix = {'KRW': '원', 'USD': ' USD', 'pct': '%', 'percent': '%',
              'points': 'pt', 'index_points': 'pt'}.get(row.get('unit'), '')
    return f'{value:,.2f}{suffix}'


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


def render_telegram_brief(document):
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
