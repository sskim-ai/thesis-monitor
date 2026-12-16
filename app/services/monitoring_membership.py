"""Monitoring membership only. No financial or investment-decision authority."""
from datetime import datetime, timezone, timedelta
import json
import re

from app.services.market_session import market_scope_for_security
from app.services.security_identity_service import identity_source_tier, TIER_A_AUTHORITATIVE

ENROLLMENT = "canonical-monitoring-membership-v1"
KEY = "monitoring_membership"
SECURITY_FIELDS = ("ticker", "exchange", "country", "canonical_company_id", "canonical_security_id",
                   "corp_code", "cik", "security_type", "share_class", "issuer_type",
                   "adr_identifier", "ordinary_share_identifier", "adr_ratio")


def readiness(item):
    try:
        value = json.loads(item.onboarding_readiness or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_readiness(item, value):
    item.onboarding_readiness = json.dumps(value, ensure_ascii=False, sort_keys=True)


def security_basis(security):
    return {key: getattr(security, key) for key in SECURITY_FIELDS}


def next_regular_session(market, now):
    """Use the existing regular calendar (KST date), not new timing rules."""
    from app.services.unified_market_run import target_session, scheduled_slots
    from zoneinfo import ZoneInfo

    day = now.astimezone(ZoneInfo("Asia/Seoul")).date()
    for _ in range(14):
        slot = scheduled_slots(market, day)[0]
        if slot >= now and target_session(market, slot) is not None:
            return day
        day += timedelta(days=1)
    raise ValueError("monitoring_next_eligible_cycle_unverified")


def membership_proof(item, security, *, now, research=None, prior=False):
    """Only the trusted writer calls this after validating accepted research or prior membership."""
    if (research is None) == (not prior):
        raise ValueError("monitoring_membership_origin_required")
    return dict(contract=ENROLLMENT, ticker=item.ticker,
                market=market_scope_for_security(item.ticker, item.exchange),
                security=security_basis(security),
                registered_at=now.astimezone(timezone.utc).isoformat(),
                origin="ACCEPTED_CANONICAL_RESEARCH" if research is not None else "EXISTING_MONITORING",
                research=research)


def membership_valid(item, security, thesis, company, *, cutoff, policy, intake):
    """Alternative to legacy baseline for the regular SOURCE-only membership gate.
    Never claims legacy decision readiness, investment valuation, or provider authority.
    """
    value = readiness(item).get(KEY)
    if not isinstance(value, dict) or value.get("contract") != ENROLLMENT:
        return False
    try:
        stamp = datetime.fromisoformat(value["registered_at"])
        reference = value["research"]
        origin = value["origin"]
        reference_ok = (origin == "EXISTING_MONITORING" and reference is None)
        if origin == "ACCEPTED_CANONICAL_RESEARCH" and isinstance(reference, dict):
            as_of = datetime.fromisoformat(reference["as_of"])
            reference_ok = (as_of.utcoffset() is not None and as_of <= stamp
                and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,159}", reference["reference"]))
                and all(re.fullmatch(r"[a-f0-9]{64}", reference[k]) for k in ("input_sha256", "accepted_sha256")))
        return bool(reference_ok and stamp.utcoffset() is not None and stamp <= cutoff
            and value["ticker"] == item.ticker and value["market"] == market_scope_for_security(item.ticker, item.exchange)
            and value["security"] == security_basis(security)
            and (origin == "EXISTING_MONITORING" or (
                security.identity_quality in {"verified", "full"} and
                identity_source_tier(security.identity_provider, security.identity_quality) == TIER_A_AUTHORITATIVE))
            and item.first_eligible_session is not None
            and intake(item, security, company, thesis, cutoff=cutoff, policy=policy)["registered_source_intake_eligible"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
