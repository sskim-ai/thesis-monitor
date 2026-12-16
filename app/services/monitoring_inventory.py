"""Combine the current operating Watchlist with accepted research and the historical shortlist."""

from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool
from sqlmodel import Session, create_engine, select

from app.models.security import SecurityMaster
from app.models.thesis import InvestmentThesis
from app.services.monitoring_regular_status import attach_regular
from app.services.dated_research_model import _timestamp
from app.services.market_session import KR_EXCHANGES, US_EXCHANGES
from app.services.monitoring_registration_preview import _saved_registration_identity
from app.services import canonical_research_publication as canonical
from app.services.onboarding_readiness_service import OnboardingRequirement
from app.services.readonly_schema_startup import SchemaStartupDenied, readonly_connection
from app.services.security_identity_service import identity_source_tier, TIER_A_AUTHORITATIVE
from app.services.stock_chart_saved_research import read_pinned, saved_research_as_of, saved_research_market
from app.services.watchlist_service import list_watchlist_items
from app.utils.tickers import normalize_ticker


SHORTLIST = Path(__file__).with_name("monitoring_inventory_shortlist.json")
RESEARCH_ERRORS = (OSError, ValueError, KeyError, TypeError, LookupError, AttributeError)
_OPERATING_READ = ContextVar("inventory_operating_read", default=None)
_ONBOARDING_REQUIREMENTS = frozenset(requirement.value for requirement in OnboardingRequirement)


def inventory_connection_allowed(uri):
    return uri is not None and uri == _OPERATING_READ.get()


def read_operating_inventory(database, candidate_tickers, *, theses=None):
    """Use the existing Watchlist listing inside a single SQLite read-only snapshot."""
    url = f"sqlite:///{database}"

    def connect():
        expected = database.as_uri() + "?mode=ro"
        token = _OPERATING_READ.set(expected)
        try:
            columns = {("investmentthesis", key) for key in (
                "ticker", "status", "version", "created_at")} if theses is not None else ()
            return readonly_connection(url, read_tables={"watchlistitem", "securitymaster"}, read_columns=columns)
        finally:
            _OPERATING_READ.reset(token)

    engine = create_engine("sqlite://", creator=connect, poolclass=NullPool)
    try:
        with Session(engine, autoflush=False) as session:
            session.connection().exec_driver_sql("BEGIN")
            watchlist = list_watchlist_items(session)
            tickers = set(candidate_tickers) | {row.ticker for row in watchlist}
            identity = session.exec(select(
                SecurityMaster.ticker, SecurityMaster.exchange, SecurityMaster.country, SecurityMaster.company_name,
                SecurityMaster.identity_provider, SecurityMaster.identity_quality, SecurityMaster.canonical_security_id,
            ).where(SecurityMaster.ticker.in_(tickers))).all()
            if theses is not None and watchlist:
                t = InvestmentThesis
                try:
                    current = session.exec(select(t.ticker, t.version, t.created_at).where(
                        t.ticker.in_([row.ticker for row in watchlist]), t.status == "active"
                    ).order_by(t.version.desc())).all()
                    for row in current:
                        theses.setdefault(normalize_ticker(row.ticker), row)
                except (SQLAlchemyError, sqlite3.Error, ValueError, TypeError):
                    # Older DBs still expose membership. Never reuse a decision
                    # without a verified activation and current thesis date.
                    theses.clear()
            return watchlist, {normalize_ticker(row.ticker): row for row in identity}
    finally:
        engine.dispose()


def _exchange(value):
    return " ".join(str(value or "").upper().replace("_", " ").split()) or None


def _market(exchange):
    if exchange in KR_EXCHANGES:
        return "KR"
    if exchange in US_EXCHANGES:
        return "US"
    return None


def _official_identity(row, exchange, market):
    return (row is not None and _exchange(row.exchange) == exchange and row.country == market
            and row.identity_quality in {"verified", "full"}
            and identity_source_tier(row.identity_provider, row.identity_quality) == TIER_A_AUTHORITATIVE
            and bool(row.canonical_security_id and row.company_name.strip()))


def _accepted_research(catalog):
    results = {}
    invalid = 0
    for ticker, generations in (catalog or {}).get("research", {}).items():
        ordered = []
        for reference, entry in generations.items():
            try:
                model = read_pinned(entry["accepted"])
                as_of = saved_research_as_of(model)
                ordered.append((_timestamp(as_of), reference, as_of))
            except RESEARCH_ERRORS:
                invalid += 1
        for _, reference, as_of in sorted(ordered, reverse=True):
            try:
                entry = generations[reference]
                source = read_pinned(entry["input"])
                market = saved_research_market(source).upper()
                identity, _ = _saved_registration_identity(catalog, ticker, reference, market)
            except RESEARCH_ERRORS:
                invalid += 1
                continue
            results[ticker] = dict(
                market=market, exchange=identity["exchange"], company_name=identity["company_name"],
                research_reference=reference, analysis_as_of=as_of, research_status="RESEARCH_RESULT_READY",
                canonical_registration_source=source.get("contract")==canonical.CONTRACT,
            )
            break
    return results, invalid


def _production_readiness(item):
    try:
        readiness = json.loads(item.onboarding_readiness)
    except (TypeError, ValueError):
        readiness = None
    blockers = readiness.get("blocking_requirements") if isinstance(readiness, dict) else None
    from app.services.monitoring_membership import KEY, ENROLLMENT
    marker = readiness.get(KEY) if isinstance(readiness,dict) else None
    source_only = bool(item.monitoring_member and isinstance(marker,dict)
                       and marker.get("contract") == ENROLLMENT)
    return dict(
        status="ELIGIBLE" if item.production_eligible else "MONITORING_SOURCE_READY" if source_only else "NOT_ELIGIBLE",
        blocking_requirements=[reason for reason in blockers if isinstance(reason, str)
                               and reason in _ONBOARDING_REQUIREMENTS] if isinstance(blockers, list) else [],
    )


def _operating_row(item, identity):
    row_exchange = _exchange(item.exchange)
    official_exchange = _exchange(identity.exchange) if identity is not None else None
    exchange = official_exchange if row_exchange in (None, "KRX") and official_exchange else row_exchange
    country = identity.country if identity is not None else None
    market = _market(exchange) or (country if country in {"KR", "US"} else None)
    verified = _official_identity(identity, exchange, market)
    state = item.onboarding_state
    if item.monitoring_member:
        category, next_step = "ACTIVE", "ALREADY_ACTIVE"
    elif item.monitoring_requested and state in {"PENDING_ONBOARDING", "READY", "ONBOARDING_FAILED"}:
        category = "PENDING"
        next_step = "REVIEW_ONBOARDING_FAILURE" if state == "ONBOARDING_FAILED" else "ONBOARDING_IN_PROGRESS"
    else:
        category = "INACTIVE" if state in {"PAUSED", "INACTIVE"} or not item.monitoring_requested else "OPERATING_OTHER"
        next_step = "RESUME" if category == "INACTIVE" else "REVIEW_EXISTING_REGISTRATION"
    from app.services.monitoring_membership import readiness
    prior = readiness(item).get("last_monitoring_change")
    change = prior.get("result") if isinstance(prior,dict) else None
    status = state if state != "ACTIVE" or category == "ACTIVE" else "ACTIVE_FLAGS_CONFLICT"
    return dict(
        membership_status="PAUSED" if category == "INACTIVE" and state == "PAUSED" else category,
        market=market, ticker=normalize_ticker(item.ticker), exchange=exchange, category=category,
        company_name=identity.company_name if verified else item.company_name,
        operating_status=status, onboarding_state=state, active=item.active, production_eligible=item.production_eligible,
        production_readiness=_production_readiness(item),
        last_managed_thesis_version=change.get("thesis_version") if isinstance(change,dict) else None,
        monitoring_requested=item.monitoring_requested,
        first_eligible_session=str(item.first_eligible_session) if item.first_eligible_session else None, identity_status="OFFICIAL_SECURITY_MASTER" if verified else "OPERATING_WATCHLIST",
        registration_next_step=next_step, candidate_origin=[], registration_approved=False,
        research_status="NOT_VERIFIED", research_reference=None, analysis_as_of=None,
    )


def _candidate(ticker, research, historical, identity, operating_ready):
    seed = research or historical
    market = seed["market"]
    exchange = _exchange(seed.get("exchange"))
    if exchange is None and identity is not None and identity.country == market:
        exchange = _exchange(identity.exchange)
    verified = _official_identity(identity, exchange, market)
    if research:
        category = "RESEARCH_ACCEPTED_NOT_ACTIVE" if operating_ready else "RESEARCH_REGISTRATION_UNKNOWN"
        next_step = ("NEEDS_THESIS_AND_TRIGGERS" if research.get("canonical_registration_source")
                     else "NEEDS_CANONICAL_RESEARCH")
    else:
        category, next_step = "WATCH_CANDIDATE", "NEEDS_RESEARCH"
    return dict(
        market=market, ticker=ticker, exchange=exchange, category=category,
        company_name=identity.company_name if verified else seed.get("company_name"),
        identity_status="OFFICIAL_SECURITY_MASTER" if verified else "ARCHIVED_OFFICIAL_PROFILE" if research else "UNVERIFIED",
        operating_status="NOT_REGISTERED" if operating_ready else "UNKNOWN",
        research_status=research["research_status"] if research else "NOT_VERIFIED",
        research_reference=research["research_reference"] if research else None,
        analysis_as_of=research["analysis_as_of"] if research else None,
        candidate_origin=(["ACCEPTED_RESEARCH_CATALOG"] if research else []) + ([historical["origin"]] if historical else []),
        registration_approved=False,
        registration_next_step=next_step if operating_ready else "OPERATING_DB_UNAVAILABLE",
    )


def monitoring_inventory(catalog, database, *, market="ALL", view="ALL", limit=100, ticker=None, regular_roots=None):
    requested_ticker=ticker.upper() if ticker else None
    now = datetime.now(timezone.utc).isoformat
    sources = {}
    historical = {}
    try:
        record = json.loads(SHORTLIST.read_bytes())
        historical = {item["ticker"]: item for item in record["items"]}
        sources["historical_shortlist"] = dict(status="READY", observed_at=now(), as_of=record["as_of"],
                                               origin=record["origin"], entries=len(historical))
    except RESEARCH_ERRORS:
        sources["historical_shortlist"] = dict(status="UNAVAILABLE", observed_at=now())
    research, invalid = _accepted_research(catalog)
    sources["accepted_research_catalog"] = dict(
        status="UNAVAILABLE" if catalog is None else "PARTIAL" if invalid else "READY",
        observed_at=now(), listings=len(research), rejected_entries=invalid,
    )
    candidates = set(research) | set(historical)
    operating = {}
    identities = {}
    theses, watches = {}, {}
    observed = datetime.now(timezone.utc)
    try:
        if database is None:
            raise SchemaStartupDenied("inventory_database_not_configured")
        options = {"theses": theses} if regular_roots and view not in ("RESEARCH_READY", "WATCH_CANDIDATES") else {}
        watchlist, identities = read_operating_inventory(database, candidates, **options)
        watches = {normalize_ticker(item.ticker): item for item in watchlist}
        operating = {normalize_ticker(item.ticker): _operating_row(item, identities.get(normalize_ticker(item.ticker)))
                     for item in watchlist}
        sources["operating_db"] = dict(status="READY", observed_at=now(), access="READ_ONLY")
    except (SchemaStartupDenied, SQLAlchemyError, sqlite3.Error, OSError, ValueError):
        sources["operating_db"] = dict(status="OPERATING_DB_UNAVAILABLE", observed_at=now(), access="READ_ONLY")
    operating_ready = sources["operating_db"]["status"] == "READY"

    entries = list(operating.values())
    for ticker in sorted(candidates):
        accepted, interest = research.get(ticker), historical.get(ticker)
        if ticker in operating:
            item = operating[ticker]
            if accepted and item["market"] == accepted["market"] and item["exchange"] in (None, "KRX", accepted["exchange"]):
                item.update({k: accepted[k] for k in ("research_status", "research_reference", "analysis_as_of")})
                item["candidate_origin"].append("ACCEPTED_RESEARCH_CATALOG")
            if interest and item["market"] == interest["market"]:
                item["candidate_origin"].append(interest["origin"])
        else:
            if accepted and interest and accepted["market"] != interest["market"]:
                interest = None
            entries.append(_candidate(ticker, accepted, interest, identities.get(ticker), operating_ready))

    by_market = [item for item in entries if market == "ALL" or item["market"] == market]
    categories = {
        "ACTIVE": {"ACTIVE"}, "PENDING": {"PENDING"}, "INACTIVE": {"INACTIVE"},
        "RESEARCH_READY": {"RESEARCH_ACCEPTED_NOT_ACTIVE", "RESEARCH_REGISTRATION_UNKNOWN"},
        "WATCH_CANDIDATES": {"WATCH_CANDIDATE"},
    }
    matched = by_market if view == "ALL" else [item for item in by_market if item["category"] in categories[view]]
    if requested_ticker:
        matched = [item for item in matched if item["ticker"] == requested_ticker]
    active = [item for item in by_market if item["category"] == "ACTIVE"]
    active_production_eligible = sum(bool(item["production_eligible"]) for item in active)
    counts = dict(
        active_by_market={country: sum(item["market"] == country for item in active)
                          for country in ("KR", "US") if market in ("ALL", country)} if operating_ready else None,
        operating_paused=sum(item["membership_status"] == "PAUSED" for item in operating.values()
                             if market in ("ALL", item["market"])) if operating_ready else None,
        operating_active=len(active) if operating_ready else None,
        operating_active_production_eligible=active_production_eligible if operating_ready else None,
        operating_active_not_production_eligible=(len(active) - active_production_eligible) if operating_ready else None,
        operating_pending=sum(item["category"] == "PENDING" for item in by_market) if operating_ready else None,
        operating_inactive=sum(item["category"] == "INACTIVE" for item in by_market) if operating_ready else None,
        operating_other=sum(item["category"] == "OPERATING_OTHER" for item in by_market) if operating_ready else None,
        research_accepted=sum(item["research_status"] == "RESEARCH_RESULT_READY" for item in by_market),
        research_accepted_not_active=sum(item["category"] == "RESEARCH_ACCEPTED_NOT_ACTIVE" for item in by_market)
        if operating_ready else None,
        watch_candidates=sum(item["category"] == "WATCH_CANDIDATE" for item in by_market),
        matching=len(matched), returned=min(len(matched), limit),
    )
    status = "READY" if all(source["status"] == "READY" for source in sources.values()) else "PARTIAL"
    if not operating_ready and not matched:
        status = "OPERATING_DB_UNAVAILABLE"
    view_status = status
    if view in ("ACTIVE", "INACTIVE", "PENDING"):
        view_status = sources["operating_db"]["status"]
    elif view in ("RESEARCH_READY", "WATCH_CANDIDATES") and operating_ready:
        owner = "accepted_research_catalog" if view == "RESEARCH_READY" else "historical_shortlist"
        view_status = sources[owner]["status"]
        if view == "WATCH_CANDIDATES" and sources["accepted_research_catalog"]["status"] != "READY":
            view_status = "PARTIAL" if view_status == "READY" else view_status
    regular = attach_regular(matched[:limit], regular_roots, watches, identities, theses, observed)
    counts["returned_active_regular_status"] = dict(Counter(
        item.get("regular", {}).get("selected_status", "UNCONFIRMED")
        for item in matched[:limit] if item["category"] == "ACTIVE"
    )) if operating_ready else None
    return dict(
        view_status=view_status, truncated=len(matched) > limit, regular_by_market=regular,
        production_readiness_scope="STORED_ONBOARDING_DIAGNOSTIC_ONLY",
        status=status, queried_at=now(), sources=sources, market=market, view=view, limit=limit,
        counts=counts, items=matched[:limit], NO_SEND=True,
        scope_note="Use view_status for membership. Legacy eligibility is not a regular outcome. "
                   "The shortlist is historical. Any exact new ticker may be submitted for research preparation. "
                   "A new registration uses an accepted common research result; a verified prior membership may resume.",
    )
