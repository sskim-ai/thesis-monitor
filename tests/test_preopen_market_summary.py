from datetime import datetime
from types import SimpleNamespace

from app.services.preopen_briefing import preopen_window
from app.services.preopen_market_summary import market_environment_lines


def _window(market):
    hour = '07:30' if market == 'kr' else '22:30'
    return preopen_window(market, datetime.fromisoformat(f'2026-12-03T{hour}:00+09:00'))


def _base(market, window, rows=(), *, text=''):
    return SimpleNamespace(session=window.base_session, messages=[{
        'message_id': 'MARKET_' + market.upper(), 'preopen_market': list(rows), 'text': text,
    }])


def _observation(series, value, *, day='2026-12-02', previous='2026-12-01',
                 provider='ohlcv_analyst', unit='usd', origin='OPENING_HTTP', **changes):
    return dict(series=series, value=value, observed_date=day, previous_observed_date=previous,
                provider=provider, unit=unit, source_ref=f'{series}:{day}:{origin}',
                observation_origin=origin, **changes)


def test_kr_uses_qualified_dated_observations_and_preserves_opposing_directions():
    market = 'kr'
    window = _window(market)
    base = _base(market, window, [
        _observation('USDKRW', 1300, provider='ecos', unit='KRW'),
    ], text='시장 환경 종합 판단 · 방향 혼재\n시장 폭 판단 · 상승세 확산 확인 필요\n임의 숫자 12345는 읽지 않음')
    sources = dict(market=[
        _observation('IWM', 276.53, change_pct=0.37),
        _observation('RSP', 219.41, change_pct=0.38),
        _observation('SOXX', 140.4, change_pct=-3.08),
        _observation('USDKRW', 1326.2, provider='ecos', unit='KRW'),
        _observation('DGS10', 5.06, day='2026-12-01', previous='2026-11-30',
                     provider='fred', unit='percent', change_bp=13),
        _observation('BAMLH0A0HYM2', 3.51, day='2026-12-01', previous='2026-11-30',
                     provider='fred', unit='percent', change_bp=-9),
    ], coverage=[dict(topic='market', series=series, status='TIMEOUT') for series in ('SPY', 'QQQ')])
    text = '\n'.join(market_environment_lines(market, window, base, sources))
    assert '미국 완료장 ETF 2026-12-02' in text
    assert 'IWM 276.53 USD +0.37%' in text and 'SOXX 반도체 140.4 USD -3.08%' in text
    assert '각 비교일 기준 IWM·RSP 상승과 SOXX 하락이 엇갈림' in text
    assert '금융 여건 관측일 2026-12-01' in text
    assert '5.06% +13.0bp' in text and '3.51% -9.0bp' in text
    assert '원/달러 1,326.2원' in text and '1,300원' not in text
    assert '해당 완료장 ETF 3/5 확인 · 미확보 SPY·QQQ (시간 초과 SPY·QQQ)' in text
    assert '미국 시장 전반의 방향 확인 제한' in text
    assert '본 분석 해석 참고 (2026-12-02) · 시장 환경 종합 판단 · 방향 혼재' in text
    assert text.splitlines()[1] == '시장 폭 판단 · 상승세 확산 확인 필요 · 본 분석 기준'
    assert text.index('시장 환경 종합 판단') < text.index('개장 후 동반 움직임 확인')
    assert text.index('개장 후 동반 움직임 확인') < text.index('미국 완료장 ETF')
    assert '12345' not in text


def test_us_distinguishes_local_reference_korean_close_and_live_futures():
    market = 'us'
    window = _window(market)
    night = _observation('KRX_KOSPI200_NIGHT_FUT', 834, day='2026-12-03', previous=None,
        provider='kis', unit='INDEX_POINTS', observation_scope='COMPLETED_KR_NIGHT',
        contract_code='A01612', night_end_date='2026-12-03',
        comparison_reference_session='NIGHT', comparison_reference_date='2026-12-02', change_pct=-0.72)
    base = _base(market, window, (
        _observation('SPY', 700, change_pct=0.63),
        _observation('QQQ', 658, change_pct=1.1),
        _observation('SOXX', None, change_pct=2.86, unit='pct'),
        dict(night, observed_date='2026-12-01', night_end_date='2026-12-01'),
    ), text='업종 주도력 · 정보기술 강세와 방어주 약세가 공존했다.')
    sources = dict(market=[
        _observation('KOSPI', 5348.86, day='2026-12-03', provider='kiwoom', unit='index', change_pct=1.22),
        _observation('KOSDAQ', 732.2, day='2026-12-03', provider='kiwoom', unit='index', change_pct=-0.07),
        night,
    ], coverage=[dict(topic='futures', provider='futures', status='UNAVAILABLE')])
    text = '\n'.join(market_environment_lines(market, window, base, sources))
    assert '미국 완료장 ETF 2026-12-02' in text
    assert '개장 전 확인한 한국 완료장 2026-12-03' in text
    assert '한국 두 지수의 완료장 방향이 엇갈림' in text
    assert '업종 주도력 · 정보기술 강세와 방어주 약세가 공존했다. · 본 분석 기준' in text
    assert '한국 완료 야간선물 (이전 완료 세션 참고)' in text
    assert '같은 계약 직전 야간 종가 대비 -0.72% (2026-12-02 종료)' in text
    assert '장전 현재 선물 미확보' in text
    assert text.count('코스피200 야간선물') == 1

    bad = dict(night, comparison_reference_session='DAY', change_pct=33.0)
    current = _observation('ESZ6', 6023.25, day='2026-12-03', provider='kis', unit='index_points',
        observation_scope='CURRENT_FIXED_CONTRACT_TRADE', observation_timestamp='2026-12-03T08:31:00-05:00')
    text = '\n'.join(market_environment_lines(market, window, base, dict(sources, market=[bad, current])))
    assert '장전 선물 ESZ6 · 6,023.25pt (12/03 08:31:00 ET · 한투) · 동일계약 비교 미확보' in text
    assert '33.00%' not in text and '장전 현재 선물 미확보' not in text


def test_market_rows_with_future_invalid_or_stale_basis_remain_reference_only():
    market = 'us'
    window = _window(market)
    base = _base(market, window, (
        _observation('SPY', 720, day='2026-12-01', previous='2026-11-30', change_pct=1.0),
        _observation('QQQ', 650, day='2026-12-02', previous='2026-12-03', change_pct=9.0),
    ))
    sources = dict(market=[
        _observation('SPY', 999, day='2026-12-04', change_pct=5.0),
        _observation('QQQ', 777, recorded_at='2026-12-03T09:01:00-05:00', change_pct=3.0),
    ], coverage=[])
    text = '\n'.join(market_environment_lines(market, window, base, sources))
    assert '미국 완료장 ETF 2026-12-01 · SPY 720 USD +1.00%' in text
    assert '999' not in text and '777' not in text and '+9.00%' not in text
    assert 'SPY·QQQ의 해당 완료장 비교값 미확보' in text
