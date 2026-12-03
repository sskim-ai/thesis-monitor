"""Respect the approved exact-research window without enlarging model limits."""
from datetime import datetime, timezone

MODEL_CALL_SECONDS = 600
MODEL_OVERHEAD_SECONDS = 30
MINIMUM_MODEL_START_SECONDS = MODEL_CALL_SECONDS + MODEL_OVERHEAD_SECONDS


class ExactResearchModelWindowInsufficient(RuntimeError):
    """No worker was dispatched and no model attempt was charged."""


def source_window(ends_at, market, *, now=None):
    end = datetime.fromisoformat(ends_at) if isinstance(ends_at, str) else ends_at
    now = now or datetime.now(timezone.utc)
    if end.utcoffset() is None or now.utcoffset() is None or market not in {'kr', 'us'}:
        raise ValueError('exact_research_window_identity_invalid')
    remaining = max(0.0, (end - now).total_seconds())
    maximum = 1800 if market == 'us' else 600
    return dict(contract='tm-exact-research-window-v1', observed_at=now.isoformat(),
        approved_ends_at=end.isoformat(), remaining_seconds=remaining,
        source_ceiling_seconds=maximum, minimum_model_start_seconds=MINIMUM_MODEL_START_SECONDS,
        source_budget_seconds=max(0.0, min(maximum, remaining-MINIMUM_MODEL_START_SECONDS)),
        completion_guaranteed=False, automatic_window_extension=False)


def require_model_window(timer):
    if timer is None or timer.campaign_end - timer.loop.time() < MINIMUM_MODEL_START_SECONDS:
        raise ExactResearchModelWindowInsufficient('EXACT_RESEARCH_MODEL_WINDOW_INSUFFICIENT')
