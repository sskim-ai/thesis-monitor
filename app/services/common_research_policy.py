"""Local pins for the exact research bridge. The public request grants no authority."""
from pathlib import Path
from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo


COMMON_ENGINE = "TM_CANONICAL_EXACT_RESEARCH_V1"
COMMON_STAGES = ("SOURCE", "MARKET", "CORE", "A", "B", "B2", "VALIDATE", "RENDER")
STANDING_RESEARCH = "AUTHENTICATED_MCP_RESEARCH"
STANDING_IDENTITY_SECONDS = 90
QUEUE_APPROVAL = "research-local-queue-approval-v1"
_IDENTITY_PROVIDERS = {"kr": "opendart", "us": "sec_edgar"}


def execution_window_budget(window, *, market, maximum_model_attempts):
    """Disclose bounds; a cap is not a promise that every retry fits the window."""
    available = (datetime.fromisoformat(window['ends_at'])-datetime.fromisoformat(window['starts_at'])).total_seconds()
    worker = 600+30
    first = len(COMMON_STAGES[1:6])
    finalization = 2*600
    return dict(contract='tm-common-execution-window-budget-v1',
        approved_window_seconds=available, model_timeout_seconds=600, model_overhead_seconds=30,
        first_model_attempts=first, maximum_model_attempts=maximum_model_attempts,
        source_ceiling_seconds=1800 if market == 'us' else 600,
        source_reserves_one_model_seconds=worker, minimum_model_start_seconds=worker,
        first_attempt_bound_excluding_source_seconds=first*worker+finalization,
        maximum_bound_excluding_source_seconds=maximum_model_attempts*worker+finalization,
        completion_guaranteed=False, automatic_window_extension=False,
        exhaustion_behavior='PARTIAL_WITHOUT_OUT_OF_WINDOW_DISPATCH')


def standing_deadline(policy, *, starts, cutoff, market, maximum_model_attempts):
    """Keep a fresh request inside the available gap in current routine operation."""
    calendars = policy.get("protected_calendar")
    if not isinstance(calendars, list) or not calendars:
        raise ValueError("standing_research_protected_calendar_required")
    bound = execution_window_budget(
        {"starts_at": starts.isoformat(), "ends_at": cutoff.isoformat()},
        market=market, maximum_model_attempts=maximum_model_attempts)
    end = cutoff + timedelta(seconds=bound["source_ceiling_seconds"]
                            + bound["maximum_bound_excluding_source_seconds"])
    for row in calendars:
        zone = ZoneInfo(row["timezone"])
        local = starts.astimezone(zone)
        days = row["weekdays"]
        if (not days or any(type(day) is not int or not 0 <= day <= 6 for day in days)
                or type(row["hour"]) is not int or type(row["minute"]) is not int):
            raise ValueError("standing_research_protected_calendar_invalid")
        for offset in range(8):
            on = local + timedelta(days=offset)
            if on.weekday() in days:
                trigger = on.replace(hour=row["hour"], minute=row["minute"], second=0, microsecond=0)
                if trigger >= local:
                    end = min(end, trigger.astimezone(starts.tzinfo))
                    break
    for row in policy.get("protected_windows", []):
        begin, finish = (datetime.fromisoformat(row[key]) for key in ("starts_at", "ends_at"))
        if begin <= starts < finish:
            end = starts
        elif starts < begin:
            end = min(end, begin)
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
    if set(profile) == {"providers", "identity_discovery"}:
        providers = profile["providers"]
        if (not isinstance(providers, list) or not providers
                or any(not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name)
                       for name in providers)
                or providers != sorted(set(providers))
                or _IDENTITY_PROVIDERS[market] not in providers or profile["identity_discovery"] is not True):
            raise ValueError("common_research_provider_policy_required")
        return dict(maximum_provider_physical_http=dict.fromkeys(providers),
                    maximum_model_attempts=2 * len(COMMON_STAGES[1:6]),
                    identity_discovery=True, authority=STANDING_RESEARCH)
    if set(profile) != {"maximum_provider_physical_http", "maximum_model_attempts", "identity_discovery"}:
        raise ValueError("common_research_market_policy_required")
    providers = profile["maximum_provider_physical_http"]
    if (not isinstance(providers, dict) or not providers or any(
        not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,39}", key)
        or type(count) is not int or count <= 0 for key, count in providers.items()
    )):
        raise ValueError("common_research_provider_caps_required")
    if (type(profile["identity_discovery"]) is not bool
        or type(profile["maximum_model_attempts"]) is not int
        or profile["maximum_model_attempts"] != 10):
        raise ValueError("common_research_model_or_identity_caps_required")
    return profile


def valid_provider_scope(providers, maximum):
    if not isinstance(providers, dict) or not providers:
        return False
    if maximum is None:
        return all(value is None for value in providers.values())
    return (type(maximum) is int and all(type(value) is int and value > 0 for value in providers.values())
            and maximum == sum(providers.values()))
