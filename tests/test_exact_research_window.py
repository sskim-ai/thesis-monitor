from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.exact_research_window import (
    ExactResearchModelWindowInsufficient, require_model_window, source_window,
)
from app.services.research_no_send_run import _first_failure


@pytest.mark.parametrize('market,seconds,expected', [
    ('kr',1500,600), ('us',1500,870), ('us',600,0), ('us',630,0), ('us',631,1), ('kr',7200,600),
])
def test_source_keeps_worker_reserve_without_extending_approved_window(market, seconds, expected):
    now = datetime(2026,12,3,9,tzinfo=timezone.utc)
    end = now+timedelta(seconds=seconds)
    result = source_window(end,market,now=now)
    assert result['source_budget_seconds'] == expected
    assert result['approved_ends_at'] == end.isoformat()
    assert not result['completion_guaranteed'] and not result['automatic_window_extension']


def test_insufficient_time_is_typed_before_worker_consumption():
    clock=SimpleNamespace(time=lambda: 100)
    for remaining in (0,629.999):
        timer=SimpleNamespace(loop=clock,campaign_end=100+remaining)
        with pytest.raises(ExactResearchModelWindowInsufficient) as failure:
            require_model_window(timer)
        assert _first_failure(failure.value,'CORE')['code']=='EXACT_RESEARCH_MODEL_WINDOW_INSUFFICIENT'
    require_model_window(SimpleNamespace(loop=clock,campaign_end=730))
    with pytest.raises(ExactResearchModelWindowInsufficient):
        require_model_window(None)
