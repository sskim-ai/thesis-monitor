from types import SimpleNamespace

import pytest

from app.jobs.unified_market_snapshot import LocalScheduleConfiguration, _local_model_cap
from app.services import research_no_send_run as research
from tests.test_local_launchd_entry import configuration


MODE = 'SPLIT_SINGLETON_V1'


@pytest.mark.parametrize('market,count,previous,updated', [('kr', 8, 36, 41), ('us', 14, 60, 69), ('us', 100, 406, 472)])
def test_regular_core_recovery_configuration_keeps_legacy_pins(tmp_path, market, count, previous, updated):
    _, raw = configuration(tmp_path)
    raw.update(market=market, all_stage_timeout_retry=True)
    roster = tuple(str(i) for i in reversed(range(count)))
    legacy = LocalScheduleConfiguration.model_validate(raw)
    assert 'core_timeout_retry_mode' not in legacy.model_dump(mode='json')
    assert _local_model_cap(legacy, None, subjects=roster) == previous
    active = LocalScheduleConfiguration.model_validate(dict(raw, core_timeout_retry_mode=MODE))
    assert active.model_dump(mode='json')['core_timeout_retry_mode'] == MODE
    assert _local_model_cap(active, None, subjects=roster) == updated
    with pytest.raises(ValueError, match='local_core_singleton_requires_regular_full_retry_policy'):
        LocalScheduleConfiguration.model_validate(dict(raw, all_stage_timeout_retry=False, core_timeout_retry_mode=MODE))


def test_core_recovery_reserves_worker_and_finalization_time_only(monkeypatch):
    limit = SimpleNamespace(value=0.0)
    timer = SimpleNamespace(phase='local', campaign_end=1830.0, loop=SimpleNamespace(time=lambda: limit.value),
        deadline=dict(stage='CORE', planned_calls=34, overhead_seconds=30, per_call_seconds=600))
    monkeypatch.setattr(research, 'current_stage_timer', lambda: timer)
    assert research.core_recovery_has_time()
    limit.value = 0.01
    assert not research.core_recovery_has_time()
    limit.value = 0.0
    timer.phase = 'worker'
    assert not research.core_recovery_has_time()
