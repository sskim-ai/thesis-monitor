"""Inspect detached registration inputs and supplied isolated records only."""
from datetime import timezone
import re

from app.models.company import Company
from app.models.security import SecurityMaster
from app.models.thesis import InvestmentThesis
from app.models.watchlist import WatchlistItem
from app.services import canonical_research_publication as canonical
from app.services.market_session import KR_EXCHANGES, US_EXCHANGES, market_scope_for_security
from app.services.onboarding_readiness_service import canonical_registration_eligibility
from app.services.security_identity_service import IDENTITY_CONFLICT, resolve_security_identity
from app.services.dated_research_model import _timestamp
from app.services.stock_chart_saved_research import load_saved_research, read_pinned
from app.services.unified_run_artifacts import durable_json
from app.utils.tickers import normalize_ticker


REGISTRATION_WRITE_STARTED = "REGISTRATION_WRITE_STARTED"


def detached_registration_preview(arguments, *, observed_identity=None, records=None, cutoff=None):
    """Review feasibility without a Session or any registration/onboarding writer."""
    ticker = normalize_ticker(arguments["ticker"])
    records = records or {}
    item = records.get("item")
    security = records.get("security")
    company = records.get("company")
    thesis = records.get("thesis")
    identity = security.model_dump() if security is not None else observed_identity or {}
    venue = identity.get("exchange")
    market = market_scope_for_security(ticker, venue)
    supported = ((market == "kr" and venue in KR_EXCHANGES and identity.get("country") == "KR")
                 or (market == "us" and venue in US_EXCHANGES and identity.get("country") == "US"))
    explicit = arguments.get("registration_requested") is True
    user_thesis = bool((arguments.get("monitoring_thesis") or "").strip())
    triggers = any(s.strip() for s in arguments.get("triggers", []))
    expected = arguments.get("exchange")
    row_conflict = any(row.ticker != ticker for row in (item, security, company, thesis) if row is not None)
    security_conflict = resolve_security_identity(company_name=identity.get("company_name"),
        watchlist_item=item, security_master=security)["identity_state"] == IDENTITY_CONFLICT
    issuer_conflict = (
        bool(expected and expected != venue) or row_conflict or security_conflict
        or company is not None and company.exchange not in (None, venue)
    )
    identity_ready = (identity.get("ticker") == ticker and bool(identity.get("company_name"))
        and bool(identity.get("canonical_security_id")) and supported and not issuer_conflict)
    company_ready = bool(company and company.company_name.strip() and company.ticker == ticker and not issuer_conflict)
    if not company and observed_identity and security is None:
        company_ready = bool((observed_identity.get("corp_code") or observed_identity.get("cik"))
                             and (observed_identity.get("dart_profile_raw_sha256")
                                  or observed_identity.get("official_profile_sha256")))
    checked = records.get("duplicate_check") is True
    missing = [name for name, ready in (
        ("EXPLICIT_REGISTRATION_INTENT", explicit), ("USER_MONITORING_THESIS", user_thesis),
        ("USER_MONITORING_TRIGGER", triggers), ("OFFICIAL_COMPANY_PROFILE", company_ready),
        ("ISOLATED_DUPLICATE_CHECK", checked),
    ) if not ready]
    if item is not None and item.ticker == ticker and checked:
        state = "ALREADY_REGISTERED"
    elif not identity_ready:
        state = "IDENTITY_BLOCKED"
    elif missing:
        state = "MISSING_INPUT"
    else:
        state = "ELIGIBLE_FOR_REQUEST"
    canonical = None
    if item is not None and checked and cutoff is not None:
        canonical = canonical_registration_eligibility(ticker=ticker, item=item, security=security,
            thesis=thesis, company=company, cutoff=cutoff)
    return dict(
        status=state, ticker=ticker, explicit_registration_intent=explicit, thesis_supplied=user_thesis,
        triggers_supplied=triggers, missing=missing, identity_conflict=issuer_conflict,
        identity_status="VERIFIED_RESEARCH_OR_ISOLATED_IDENTITY" if identity_ready else "UNVERIFIED_OR_CONFLICTING",
        company_profile_status="AVAILABLE" if company_ready else "NOT_VERIFIED",
        duplicate_status=("PRESENT_IN_ISOLATED_SNAPSHOT" if item is not None else "ABSENT_IN_ISOLATED_SNAPSHOT")
            if checked else "NOT_CHECKED",
        canonical_read_only_checks=canonical["flags"] if canonical else None,
        actual_holdings="NOT_ACCESSED", monitoring_registration="NOT_EXECUTED", database_modified=False,
        ACTIVE_changed=False, production_eligible=False, decision_readiness="NOT_ISSUED",
        telegram_eligible=False, NO_SEND=True,
    )


def _snapshot(entry, ticker):
    source = read_pinned(entry)
    if source["ticker"] != ticker or source["scope"] != "ISOLATED_REGISTRATION_SNAPSHOT":
        raise ValueError("invalid_isolated_registration_preview")
    cutoff = _timestamp(source["as_of"]).astimezone(timezone.utc)
    records = {"duplicate_check": source.get("duplicate_check") is True}
    for key, cls in (("item", WatchlistItem), ("security", SecurityMaster), ("company", Company),
                     ("thesis", InvestmentThesis)):
        if source.get(key) is not None:
            records[key] = cls.model_validate(source[key])
    return records, dict(identity=source.get("official_research_identity"), cutoff=cutoff)


def preview_registration(catalog, arguments):
    ticker = normalize_ticker(arguments["ticker"])
    entry = (catalog or {}).get("registration_preview", {}).get(ticker)
    try:
        if entry:
            records, proof = _snapshot(entry, ticker)
            return detached_registration_preview(arguments, observed_identity=proof["identity"],
                                                 records=records, cutoff=proof["cutoff"])
        generations = (catalog or {}).get("research", {}).get(ticker, {})
        if len(generations) == 1:
            reference, = generations
            market = "KR" if ticker.isdigit() else "US"
            identity, _ = _saved_registration_identity(catalog, ticker, reference, market)
            return detached_registration_preview(arguments, observed_identity=identity)
        return detached_registration_preview(arguments)
    except (OSError, KeyError, ValueError, TypeError, LookupError, AttributeError):
        result = detached_registration_preview(arguments)
        result["evidence_status"] = "ISOLATED_REGISTRATION_EVIDENCE_REJECTED"
        return result



def _saved_registration_identity(catalog, ticker, reference, market):
    entry = (catalog or {}).get("research", {}).get(ticker, {}).get(reference)
    if entry is None:
        raise LookupError("ACCEPTED_RESEARCH_REFERENCE")
    source, model, _ = load_saved_research(entry, ticker)
    if source.get("contract") == canonical.CONTRACT:
        scope = source["request_scope"]
        if scope["market"].upper() != market or scope["run_id"] != reference:
            raise ValueError("RESEARCH_SCOPE_MISMATCH")
        identity = canonical.registration_identity(source, model)
        return identity, {key: entry[key]["sha256"] for key in ("input", "accepted")}
    view = source["research_view"]
    if view["market"].upper() != market:
        raise ValueError("RESEARCH_MARKET_MISMATCH")
    scope = source.get("research_request_scope") or {}
    listings = {row["original_fact"].get("canonical_security_id") for row in view["valuation"]}
    listings.discard(None)
    if scope:
        if (scope.get("ticker") != ticker or scope.get("market", "").upper() != market
                or _timestamp(scope["analysis_as_of"]) != _timestamp(model["as_of"])):
            raise ValueError("RESEARCH_SCOPE_MISMATCH")
        listings.add(f"{scope['exchange']}:{ticker}")
    listing, = listings
    exchange, _, symbol = listing.partition(":")
    if symbol != ticker or not _supported_exchange(market, exchange):
        raise ValueError("RESEARCH_LISTING_MISMATCH")

    prefix, width = ("DART", 8) if market == "KR" else ("CIK", 10)
    issuer_ids = set()
    for issuer in view["issuer_ids"]:
        office, _, number = issuer.rpartition(":")
        if office not in ("", prefix) or not re.fullmatch(r"[0-9]{1," + str(width) + r"}", number):
            raise ValueError("RESEARCH_ISSUER_MISMATCH")
        issuer_ids.add(number.zfill(width))
    issuer, = issuer_ids
    profile, = [
        row for row in view["business_mechanism"]["source_context"]
        if row["ticker"] == ticker and row["source_ref"].startswith(("official-profile:", "opendart-profile:"))
        and row["source_ref"].partition(":")[2] == row["source_sha256"]
        and re.fullmatch(r"[a-f0-9]{64}", row["source_sha256"])
        and _timestamp(row["as_of"]) <= _timestamp(model["as_of"])
        and (row["content"].get("name") or "").strip()
    ]
    identity = dict(ticker=ticker, country=market, exchange=exchange, canonical_security_id=listing,
                    company_name=profile["content"]["name"], official_profile_sha256=profile["source_sha256"],
                    **{"corp_code" if market == "KR" else "cik": issuer})
    return identity, {key: entry[key]["sha256"] for key in ("input", "accepted")}


def _supported_exchange(market, exchange):
    if market == "KR":
        return exchange in KR_EXCHANGES and exchange != "KRX"
    return market == "US" and exchange in US_EXCHANGES


def _registration_selection(arguments):
    from app.services.research_jobs import _selection

    if arguments.get("action") != "REGISTER":
        raise ValueError("explicit_registration_request_required")
    return dict(_selection(arguments), action="REGISTER",
                research_reference=arguments.get("research_reference"),
                monitoring_thesis=(arguments.get("monitoring_thesis") or "").strip(),
                triggers=[item.strip() for item in arguments.get("triggers", []) if item.strip()],
                change_reason=(arguments.get("change_reason") or "").strip())


def _registration_response(selection, status, missing=()):
    from app.services.research_jobs import SUBJECT

    public = {key: selection[key] for key in (*SUBJECT, "action")}
    if selection["research_reference"]:
        public["research_reference"] = selection["research_reference"]
    return dict(public, status=status, executed=False, missing=list(missing), NO_SEND=True)


def registration_plan(catalog, selection):
    missing = [label for label, field in (("RESEARCH_REFERENCE", "research_reference"),
        ("USER_MONITORING_THESIS", "monitoring_thesis"), ("USER_MONITORING_TRIGGER", "triggers"))
        if not selection[field]]
    if missing:
        return _registration_response(selection, "MISSING_INPUT", missing), None
    ticker, market, exchange = (selection[key] for key in ("ticker", "market", "exchange"))
    if not _supported_exchange(market, exchange):
        return _registration_response(selection, "BLOCKED", ["EXACT_LISTING_EXCHANGE"]), None
    try:
        identity, pins = _saved_registration_identity(catalog, ticker, selection["research_reference"], market)
    except (OSError, KeyError, TypeError, LookupError, ValueError, AttributeError):
        # A pinned entry can exist but its stored proof may fail to read or bind.
        entry = (catalog or {}).get("research", {}).get(ticker, {}).get(selection["research_reference"])
        has_other_subject = any(selection["research_reference"] in generations for other, generations
                                in (catalog or {}).get("research", {}).items() if other != ticker)
        status = "BLOCKED" if entry is not None or has_other_subject else "NOT_READY"
        return _registration_response(selection, status, ["MATCHING_ACCEPTED_RESEARCH_IDENTITY"]), None
    if identity["exchange"] != exchange:
        return _registration_response(selection, "BLOCKED", ["RESEARCH_LISTING_MISMATCH"]), None

    args = {**selection, "registration_requested": True}
    entry = (catalog or {}).get("registration_preview", {}).get(ticker)
    try:
        records, _ = _snapshot(entry, ticker) if entry else ({}, {})
    except (OSError, KeyError, TypeError, ValueError):
        return _registration_response(selection, "BLOCKED", ["REGISTRATION_SNAPSHOT_UNVERIFIED"]), None
    preview = detached_registration_preview(args, observed_identity=identity, records=records)
    security = records.get("security")
    issuer_key = "corp_code" if market == "KR" else "cik"
    observed_issuer = getattr(security, issuer_key, None)
    issuer_conflict = bool(observed_issuer and observed_issuer != identity[issuer_key])
    if preview["identity_conflict"] or issuer_conflict:
        return _registration_response(selection, "BLOCKED", ["REGISTRATION_IDENTITY_CONFLICT"]), None
    item = records.get("item")
    if records.get("duplicate_check") and item is not None:
        status = "ALREADY_ACTIVE" if item.monitoring_member else "ALREADY_REGISTERED"
        return _registration_response(selection, status), None
    plan = dict(selection=selection, archived_identity=identity, research_pins=pins, NO_SEND=True)
    return _registration_response(selection, "APPROVAL_REQUIRED",
                                  ["OPERATING_IDENTITY_AND_DUPLICATE_CHECK"]), plan


def request_registration(jobs, arguments):
    selection = _registration_selection(arguments)
    request_id = selection["request_id"]
    try:
        previous = jobs.request_record(request_id)
    except FileNotFoundError:
        previous = None
    if previous is not None and (
            "monitoring_registration" not in previous or previous["selection"] != selection):
        return _registration_response(selection, "REQUEST_CONFLICT")
    catalog, _ = jobs.catalog_snapshot(strict=True)
    public, plan = registration_plan(catalog, selection)
    if previous is not None:
        state = jobs.read_state(previous)
        if state["status"] in {"REGISTERED_PENDING_ONBOARDING", "ALREADY_ACTIVE", "ALREADY_REGISTERED"}:
            return _registration_response(selection, state["status"])
        if state["status"] == REGISTRATION_WRITE_STARTED:
            return _registration_response(selection, "BLOCKED", ["VERIFY_PRIOR_WRITE_LOCALLY"])
        if plan is not None and plan != previous["monitoring_registration"]:
            return _registration_response(selection, "REQUEST_CONFLICT", ["BOUND_RESEARCH_CHANGED"])
        return public
    if plan is None:
        return public
    record = dict(selection=selection, execution=None, public=public, monitoring_registration=plan)
    try:
        durable_json(jobs.requests / (request_id + ".json"), record, exclusive=True)
    except FileExistsError:
        if jobs.request_record(request_id) != record:
            return _registration_response(selection, "REQUEST_CONFLICT")
    return public

