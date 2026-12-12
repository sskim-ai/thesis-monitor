"""Regular role COMPACT V3 projection boundaries; the engine does not own that job."""
from copy import deepcopy
import pytest


@pytest.mark.parametrize('confirmed', [False, True])
def test_preopen_projection_copies_existing_assessment_once_and_keeps_current_roster(monkeypatch, confirmed):
    from app.services import preopen_briefing, preopen_compact
    from tests.test_batch4_render_compact import AT, fixture

    base, sources = fixture()
    base.rows[0]['preopen']['security_id'] = 'us:accepted'
    quote = dict(market='us', security_id='us:accepted', currency='USD',
        adjustment_basis='adjusted', share_basis_comparable=True, value=101,
        observation_timestamp='2026-12-07T08:30:00-05:00' if confirmed else '2026-12-08T08:30:00-05:00',
        retrieved_at='2026-12-07T08:30:30-05:00', market_session='pre_market',
        latency_seconds=30, max_age_seconds=180, source='accepted-test-quote')
    monkeypatch.setattr(preopen_briefing, '_quote_from_capture', lambda *_: quote)
    seen, actual = {}, preopen_compact.assess_stock
    def capture(row, **kwargs):
        result = actual(row, **kwargs)
        assert row['ticker'] not in seen
        seen[row['ticker']] = result
        return result
    monkeypatch.setattr(preopen_compact, 'assess_stock', capture)
    before = deepcopy((base.rows, base.messages, sources, quote))
    messages = preopen_briefing.render_briefing('us', preopen_briefing.preopen_window('us', AT),
        base, sources, AT, roster=[{'ticker': 'AAA'}, {'ticker': 'NEW'}],
        presentation_version=preopen_briefing.PREOPEN_COMPACT_V3)
    assert set(seen) == {'AAA', 'NEW'}
    stock, missing = messages[2:]
    observed, expected = stock['report_opening'], seen['AAA']
    assert observed['confirmed'] is expected.price.confirmed is confirmed
    assert observed['state'] == expected.state and observed['action'] == expected.action
    assert observed['price_status'] == expected.price.status
    if confirmed:
        assert observed['value'] == 101 and observed['close_change_pct'] == 1
        assert observed['price_line'] in stock['text']
    else:
        assert observed['value'] is observed['close_change_pct'] is observed['price_line'] is None
    assert missing['report_row']['status'] == 'NO_BASE_ANALYSIS'
    assert not missing['report_opening']['confirmed']
    assert (base.rows, base.messages, sources, quote) == before


def test_preopen_market_projection_adds_no_selection_and_uses_only_existing_display_deltas(monkeypatch):
    from app.services import preopen_briefing, preopen_market_summary
    from tests.test_batch4_render_compact import AT, fixture, obs

    base, sources = fixture()
    fx = dict(obs('USDKRW', 1400), unit='KRW', change_pct=1)
    sources['market'] = [fx, dict(fx, unit='USD', source_ref='conflict'),
        dict(obs('QQQ', 100), unit='USD', provider='ohlcv_analyst', observed_date='2026-12-08'),
        dict(obs('DGS10', 4), change_bp=3, previous_observed_date='2026-12-04'),
        dict(obs('DGS5', 3.5), change_bp=2)]
    calls, original = [], preopen_market_summary._selected_observations
    def select(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(preopen_market_summary, '_selected_observations', select)
    before = deepcopy(sources)
    messages = preopen_briefing.render_briefing('us', preopen_briefing.preopen_window('us', AT),
        base, sources, AT, presentation_version=preopen_briefing.PREOPEN_COMPACT_V3)
    projected = messages[0]['report_opening_market']
    rows = {row['series']: row for row in projected['selected_rows']}
    # The existing compact MARKET and Summary each select once; projection adds none.
    assert len(calls) == 2 and set(rows) == {'DGS10', 'DGS5'}
    assert rows['DGS10']['change_bp'] is None and rows['DGS5']['change_bp'] == 2
    assert projected['conflicts'][0]['series'] == 'USDKRW'
    assert sources == before
