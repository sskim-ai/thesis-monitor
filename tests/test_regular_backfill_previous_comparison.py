"""Report-only route: full-market backfills use same previous-result owner."""
from types import SimpleNamespace

import pytest

from app.services.configured_regular_backfill import regular_report_comparison_root
from app.services import investor_report_integration as report
from tests.test_configured_regular_backfill import config, TAG


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_normal_schedule_and_explicit_matching_backfill_route(market, monkeypatch):
    tag = market + '-20261217-abcdef01'
    c = config(market=market, one_shot=SimpleNamespace(tag=tag), run_root='/tmp/'+market+'-regular')
    observed = []
    def previous(root, **kwargs):
        observed.append((root, kwargs))
        return {'previous_lookup': {'status': 'VERIFIED_EXACT_PREVIOUS_REGULAR'}}
    monkeypatch.setattr(report, 'previous_regular_context', previous)
    session = SimpleNamespace(market=market, gen='synthetic', captured={}, projected={
        market: {'packet': {'market_context': {'session': {
            'latest_completed_regular_session_date': '2026-12-17'}}}}})
    request = {'snapshot': {'child_binding': {'cutoff': '2026-12-17T09:00:00+00:00'}}}
    for selected in (None, tag):
        root = regular_report_comparison_root(c, selected)
        assert root == c.run_root
        result = report.session_report_context(session, request, include_summary=True,
                                                  regular_run_root=root)
        assert result['previous_lookup']['status'] == 'VERIFIED_EXACT_PREVIOUS_REGULAR'
    assert len(observed) == 2
    assert all(root == c.run_root and args['market'] == market for root, args in observed)
    # A research/diagnostic render or unmatched tag must not read prior regulars.
    for selected, summary in ((tag, False), (market+'2-invalid', True), (tag+'-wrong', True)):
        result = report.session_report_context(session, request, include_summary=summary,
                             regular_run_root=regular_report_comparison_root(c, selected))
        assert 'previous_lookup' not in result
    assert len(observed) == 2


def test_nonregular_config_cannot_get_comparison_root_from_one_shot():
    for c in (config(mode='LIVE_REPORT_SEND'), config(one_shot=None),
              config(core_timeout_retry_mode='SPLIT_SINGLETON_V1')):
        assert regular_report_comparison_root(c, TAG) is None
