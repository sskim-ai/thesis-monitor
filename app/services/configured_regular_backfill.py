"""Use the normal V2 Source policy only for an explicit new full-market one-shot.

Authorization, calendar, code pin, roster and lease remain owned by the existing
scheduler. This predicate does not issue grants, create retries or resume runs.
"""
from pathlib import Path


def uses_regular_backfill(config, tag):
    slot = getattr(config, 'one_shot', None)
    return bool(tag is not None and slot is not None and tag == slot.tag
        and config.market in ('kr', 'us') and tag.startswith(config.market + '-')
        and config.mode == 'LIVE_NO_SEND'
        and config.all_stage_timeout_retry
        and config.model_execution_policy == 'ALL_MODEL_STAGE_TWO_RETRY_V2'
        and config.core_timeout_retry_mode == 'SPLIT_SINGLETON_V2'
        and not config.market_b2_timeout_retry and not config.kr_market_timeout_retry)


def uses_regular_us_backfill(config, tag):
    return uses_regular_backfill(config, tag) and config.market == 'us'


def uses_regular_source(config, tag):
    return tag is None or uses_regular_backfill(config, tag)


def regular_report_comparison_root(config, tag):
    # Report-only prior comparison follows the existing full-market scope.
    return config.run_root if uses_regular_source(config, tag) else None


def regular_night_run_root(config, directory, tag):
    # A one-shot directory is three levels below the configured market root.
    # Never create a second night-cache root under a one-shot date directory.
    return Path(config.run_root) if uses_regular_backfill(config, tag) else Path(directory).parent
