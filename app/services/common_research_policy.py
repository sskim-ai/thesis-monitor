"""Local pins for the exact research bridge. The public request grants no authority."""
from pathlib import Path
from datetime import datetime, timedelta
import re

from app.services.research_schedule_priority import protected_boundary


COMMON_ENGINE = "TM_CANONICAL_EXACT_RESEARCH_V1"
COMMON_STAGES = ("SOURCE", "MARKET", "CORE", "A", "B", "B2", "VALIDATE", "RENDER")
STANDING_RESEARCH = "AUTHENTICATED_MCP_RESEARCH"
STANDING_IDENTITY_SECONDS = 90
QUEUE_APPROVAL = "research-local-queue-approval-v1"
_IDENTITY_PROVIDERS = {"kr": "opendart", "us": "sec_edgar"}
EXECUTION_FIELDS = frozenset(('execution_profile', 'analysis_topology'))


def execution_fields(value):
    return {key: value[key] for key in EXECUTION_FIELDS if key in value}


def research_execution(maximum_model_attempts, *, execution_profile=None, analysis_topology=None):
    from app.services.vnext_execution_profile import exact_research_profile
    from app.services.analysis_execution_policy import runtime_policy_for_profile
    profile = exact_research_profile(maximum_model_attempts, execution_profile=execution_profile,
                                     analysis_topology=analysis_topology)
    return runtime_policy_for_profile(profile)


def common_stages(profile):
    from app.services.analysis_topology import LEGACY, research_stages
    return ('SOURCE', *research_stages(profile.get('analysis_topology', LEGACY)))


def model_profile(profile):
    runtime = research_execution(profile['maximum_model_attempts'], **execution_fields(profile))
    modern = runtime.timeout_retry_limit == 2
    return dict(model=runtime.profile.model, reasoning_effort=runtime.profile.effort,
        timeout_seconds=runtime.timeout_seconds,
        **(dict(outer_timeout_retries=runtime.timeout_retry_limit,
                maximum_attempts_per_context=1 + runtime.timeout_retry_limit,
                inter_call_seconds=runtime.minimum_spacing_seconds) if modern else {}),
        maximum_prompt_bytes=640 * 1024, maximum_schema_bytes=384 * 1024, owner='COMMON_ENGINE')


def execution_window_budget(window, *, market, maximum_model_attempts,
                            execution_profile=None, analysis_topology=None):
    """Disclose bounds; a cap is not a promise that every retry fits the window."""
    available = (datetime.fromisoformat(window['ends_at'])-datetime.fromisoformat(window['starts_at'])).total_seconds()
    runtime = research_execution(maximum_model_attempts, execution_profile=execution_profile,
                                 analysis_topology=analysis_topology)
    current = runtime.timeout_retry_limit == 2
    model_seconds, gap = runtime.timeout_seconds, runtime.minimum_spacing_seconds
    worker = model_seconds + runtime.worker_cleanup_seconds
    from app.services.analysis_topology import LEGACY, model_stages
    first = len(model_stages(analysis_topology or LEGACY))
    finalization = 2*600
    return dict(contract=('tm-common-execution-window-budget-v3' if execution_profile else
                          'tm-common-execution-window-budget-v2' if current else 'tm-common-execution-window-budget-v1'),
        **(dict(execution_profile=execution_profile, analysis_topology=analysis_topology) if execution_profile else {}),
        **(dict(model_inter_call_seconds=gap, maximum_attempts_per_context=3, outer_timeout_retries=2) if current else {}),
        approved_window_seconds=available, model_timeout_seconds=model_seconds, model_overhead_seconds=30,
        first_model_attempts=first, maximum_model_attempts=maximum_model_attempts,
        source_ceiling_seconds=1800 if market == 'us' else 600,
        source_reserves_one_model_seconds=worker, minimum_model_start_seconds=worker,
        first_attempt_bound_excluding_source_seconds=first*worker+(first-1)*gap+finalization,
        maximum_bound_excluding_source_seconds=maximum_model_attempts*worker+(maximum_model_attempts-1)*gap+finalization,
        completion_guaranteed=False, automatic_window_extension=False,
        exhaustion_behavior='PARTIAL_WITHOUT_OUT_OF_WINDOW_DISPATCH')


def standing_deadline(policy, *, starts, cutoff, market, maximum_model_attempts,
                       execution_profile=None, analysis_topology=None):
    """Keep a fresh request inside the available gap in current routine operation."""
    calendars = policy.get("protected_calendar")
    if not isinstance(calendars, list) or not calendars:
        raise ValueError("standing_research_protected_calendar_required")
    bound = execution_window_budget(
        {"starts_at": starts.isoformat(), "ends_at": cutoff.isoformat()},
        market=market, maximum_model_attempts=maximum_model_attempts,
        execution_profile=execution_profile, analysis_topology=analysis_topology)
    end = cutoff + timedelta(seconds=bound["source_ceiling_seconds"]
                            + bound["maximum_bound_excluding_source_seconds"])
    end = protected_boundary(policy, starts=starts, ends=end).astimezone(starts.tzinfo)
    minimum = bound["source_ceiling_seconds"] + bound["first_attempt_bound_excluding_source_seconds"]
    if end < cutoff + timedelta(seconds=minimum):
        raise ValueError("standing_research_protected_window_insufficient")
    return end


def _absolute(value):
    if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError("common_research_absolute_pin_required")
    return Path(value)


def _digest(value, width):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{" + str(width) + r"}", value):
        raise ValueError("common_research_release_pin_required")


def _file(pin):
    if not isinstance(pin, dict) or set(pin) != {"path", "sha256"}:
        raise ValueError("common_research_file_pin_required")
    _digest(pin["sha256"], 64)
    return _absolute(pin["path"])


def common_profile(config, market):
    if not isinstance(config, dict) or set(config) != {"root", "python", "entry", "engine_policy", "commit", "tree", "markets"}:
        raise ValueError("common_research_worker_policy_required")
    root = _absolute(config["root"])
    _file(config["python"])
    if not _file(config["entry"]).is_relative_to(root):
        raise ValueError("common_research_entry_outside_checkout")
    _file(config["engine_policy"])
    _digest(config["commit"], 40)
    _digest(config["tree"], 40)
    profile = config["markets"].get(market)
    if profile is None:
        return None
    selected = execution_fields(profile)
    if selected and set(selected) != EXECUTION_FIELDS:
        raise ValueError('common_research_explicit_execution_policy_required')
    fields = set(profile) - set(selected)
    if fields in ({"providers", "identity_discovery"},
                        {"providers", "identity_discovery", "model_execution_policy"}):
        current = profile.get("model_execution_policy") == "ALL_MODEL_STAGE_TWO_RETRY_V2"
        if "model_execution_policy" in profile and not current:
            raise ValueError("common_research_execution_policy_required")
        if selected:
            from app.services.analysis_execution_policy import runtime_policy_for_profile
            from app.services.analysis_topology import model_stages
            runtime = runtime_policy_for_profile(selected['execution_profile'])
            maximum = (1 + runtime.timeout_retry_limit) * len(model_stages(selected['analysis_topology']))
            research_execution(maximum, **selected)
            if not current:
                raise ValueError('common_research_execution_policy_required')
        else:
            maximum = (3 if current else 2) * len(COMMON_STAGES[1:6])
        providers = profile["providers"]
        if (not isinstance(providers, list) or not providers
                or any(not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name)
                       for name in providers)
                or providers != sorted(set(providers))
                or _IDENTITY_PROVIDERS[market] not in providers or profile["identity_discovery"] is not True):
            raise ValueError("common_research_provider_policy_required")
        return dict(maximum_provider_physical_http=dict.fromkeys(providers),
                    maximum_model_attempts=maximum, **selected,
                    identity_discovery=True, authority=STANDING_RESEARCH)
    if fields != {"maximum_provider_physical_http", "maximum_model_attempts", "identity_discovery"}:
        raise ValueError("common_research_market_policy_required")
    providers = profile["maximum_provider_physical_http"]
    if (not isinstance(providers, dict) or not providers or any(
        not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,39}", key)
        or type(count) is not int or count <= 0 for key, count in providers.items()
    )):
        raise ValueError("common_research_provider_caps_required")
    if (type(profile["identity_discovery"]) is not bool
        or type(profile["maximum_model_attempts"]) is not int):
        raise ValueError("common_research_model_or_identity_caps_required")
    research_execution(profile['maximum_model_attempts'], **selected)
    return profile


def valid_provider_scope(providers, maximum):
    if not isinstance(providers, dict) or not providers:
        return False
    if maximum is None:
        return all(value is None for value in providers.values())
    return (type(maximum) is int and all(type(value) is int and value > 0 for value in providers.values())
            and maximum == sum(providers.values()))
