"""Respect the approved exact-research window without enlarging model limits."""
from datetime import datetime, timezone

MODEL_CALL_SECONDS = 600
MODEL_OVERHEAD_SECONDS = 30
MINIMUM_MODEL_START_SECONDS = MODEL_CALL_SECONDS + MODEL_OVERHEAD_SECONDS


class ExactResearchModelWindowInsufficient(RuntimeError):
    """No worker was dispatched and no model attempt was charged."""


def source_window(ends_at, market, *, now=None, maximum_model_attempts=10,
                  execution_profile=None, analysis_topology=None):
    from app.services.vnext_execution_profile import exact_research_profile
    model_seconds = exact_research_profile(maximum_model_attempts, execution_profile=execution_profile,
        analysis_topology=analysis_topology).timeout_seconds
    minimum_start = model_seconds + MODEL_OVERHEAD_SECONDS
    end = datetime.fromisoformat(ends_at) if isinstance(ends_at, str) else ends_at
    now = now or datetime.now(timezone.utc)
    if end.utcoffset() is None or now.utcoffset() is None or market not in {'kr', 'us'}:
        raise ValueError('exact_research_window_identity_invalid')
    remaining = max(0.0, (end - now).total_seconds())
    maximum = 1800 if market == 'us' else 600
    return dict(contract=('tm-exact-research-window-v3' if execution_profile is not None else
                         'tm-exact-research-window-v2' if maximum_model_attempts == 15 else 'tm-exact-research-window-v1'),
        **(dict(execution_profile=execution_profile, analysis_topology=analysis_topology) if execution_profile else {}),
        observed_at=now.isoformat(),
        approved_ends_at=end.isoformat(), remaining_seconds=remaining,
        source_ceiling_seconds=maximum, minimum_model_start_seconds=minimum_start,
        source_budget_seconds=max(0.0, min(maximum, remaining-minimum_start)),
        completion_guaranteed=False, automatic_window_extension=False)


def require_model_window(timer):
    seconds = (getattr(timer, 'deadline', {}) or {}).get('per_call_seconds', MODEL_CALL_SECONDS) + MODEL_OVERHEAD_SECONDS
    if timer is None or timer.campaign_end - timer.loop.time() < seconds:
        raise ExactResearchModelWindowInsufficient('EXACT_RESEARCH_MODEL_WINDOW_INSUFFICIENT')
