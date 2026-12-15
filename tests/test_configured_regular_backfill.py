"""Pure routing tests: no provider, model, DB or scheduler calls."""
from types import SimpleNamespace
from pathlib import Path
import pytest
from app.services.configured_regular_backfill import (
    uses_regular_source, uses_regular_backfill, uses_regular_us_backfill, regular_night_run_root,
)

TAG = 'us-20261205-abcd1234'


def config(**overrides):
    return SimpleNamespace(**dict(dict(one_shot=SimpleNamespace(tag=TAG), market='us',
        mode='LIVE_NO_SEND', all_stage_timeout_retry=True,
        model_execution_policy='ALL_MODEL_STAGE_TWO_RETRY_V2',
        core_timeout_retry_mode='SPLIT_SINGLETON_V2', market_b2_timeout_retry=False,
        kr_market_timeout_retry=False, run_root='/tmp/us-regular'), **overrides))


def test_explicit_full_us_uses_normal_source_and_cache():
    c = config()
    assert uses_regular_us_backfill(c, TAG)
    assert uses_regular_source(c, TAG)
    assert regular_night_run_root(c, Path(c.run_root)/'one-shot/2026-12-05'/TAG, TAG) == Path(c.run_root)


@pytest.mark.parametrize('override', [dict(one_shot=None), dict(market='kr'), dict(mode='SEND'),
    dict(all_stage_timeout_retry=False), dict(model_execution_policy='ALL_MODEL_STAGE_ONE_RETRY_V1'),
    dict(core_timeout_retry_mode=None), dict(core_timeout_retry_mode='SPLIT_SINGLETON_V1'),
    dict(market_b2_timeout_retry=True), dict(kr_market_timeout_retry=True)])
def test_no_policy_expansion_for_other_scopes(override):
    assert not uses_regular_us_backfill(config(**override), TAG)
    assert not uses_regular_source(config(**override), TAG)


@pytest.mark.parametrize('tag', ['us-20261205-abcd1235', 'us2-20261205-abcd1234', 'kr-20261205-abcd1234'])
def test_tag_must_be_explicit_matching_us_full_market(tag):
    assert not uses_regular_us_backfill(config(), tag)
    if not tag.startswith('us-'):
        assert not uses_regular_us_backfill(config(one_shot=SimpleNamespace(tag=tag)), tag)


def test_recurring_schedule_unchanged():
    c=config(one_shot=None)
    directory=Path(c.run_root)/'us-2026-12-04'
    assert uses_regular_source(c, None)
    assert not uses_regular_us_backfill(c, None)
    assert regular_night_run_root(c, directory, None) == directory.parent


def test_kr_uses_own_market_root_and_not_us_exception():
    tag = 'kr-20261215-abcd1234'
    slot = SimpleNamespace(tag=tag)
    c = config(one_shot=slot, market='kr', run_root='/tmp/kr-regular')
    assert uses_regular_backfill(c, tag) and uses_regular_source(c, tag)
    assert not uses_regular_us_backfill(c, tag)
    assert regular_night_run_root(c, Path(c.run_root)/'one-shot/2026-12-15'/tag, tag) == Path(c.run_root)
    for bad in [dict(mode='LIVE_REPORT_SEND'), dict(market='us'), dict(kr_market_timeout_retry=True),
                dict(core_timeout_retry_mode='SPLIT_SINGLETON_V1')]:
        assert not uses_regular_backfill(SimpleNamespace(**(vars(c) | bad)), tag)
