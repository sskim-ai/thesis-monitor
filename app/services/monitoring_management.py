"""Existing authenticated MCP ingress -> existing private queue -> single DB writer.

Only membership and user-selected thesis fields change; no collection/model/send.
The legacy local registration approval path remains readable and executable.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3

from sqlalchemy.pool import NullPool
from sqlalchemy.exc import SQLAlchemyError, OperationalError
from sqlmodel import Session, create_engine, select

from app.models.company import Company
from app.models.security import SecurityMaster
from app.models.thesis import InvestmentThesis
from app.models.watchlist import WatchlistItem
from app.schemas.thesis import MonitoringItemCreate
from app.services.dated_research_model import digest, encoded
from app.services.monitoring_membership import (KEY, SECURITY_FIELDS, membership_proof, membership_valid, next_regular_session,
                                                readiness, save_readiness, security_basis)
from app.services.monitoring_registration_preview import _supported_exchange
from app.services.on_demand_research import _venue
from app.utils.tickers import normalize_ticker
from app.services.research_artifact_budget import plain_path
from app.services.research_jobs import _selection, SUBJECT, REQUEST_ID, private_file
from app.services.stock_chart_saved_research import load_saved_research
from app.services import canonical_research_publication as canonical
from app.services.security_identity_service import identity_source_tier, TIER_A_AUTHORITATIVE, resolve_security_identity, IDENTITY_CONFLICT
from app.services.unified_run_artifacts import durable_json

CONTRACT = "authenticated-monitoring-change-v1"
QUEUED = "MONITORING_QUEUED"
STARTED = "MONITORING_WRITE_STARTED"
TERMINAL = {"MONITORING_APPLIED", "MONITORING_NO_CHANGE", "BLOCKED", "NOT_READY", "MISSING_INPUT", "NOT_FOUND"}
ACTIONS = {"REGISTER", "UPDATE_THESIS", "PAUSE", "RESUME", "REMOVE"}


def selection(args):
    value = _selection(args)
    action = args["action"]
    venue_ok = _supported_exchange(value["market"], value["exchange"]) or (
        action in {"PAUSE","REMOVE"} and value["market"] == "KR" and value["exchange"] == "KRX")
    if (action not in ACTIONS or not venue_ok or normalize_ticker(value["ticker"]) != value["ticker"]
        or not re.fullmatch(r"[0-9]{6}" if value["market"] == "KR" else r"[A-Z][A-Z0-9.\-]{0,11}", value["ticker"])):
        raise ValueError("monitoring_exact_subject_required")
    return dict(value, action=action, research_reference=args.get("research_reference"),
                monitoring_thesis=(args.get("monitoring_thesis") or "").strip(),
                triggers=[row.strip() for row in args.get("triggers", []) if row.strip()],
                change_reason=(args.get("change_reason") or "").strip())


def response(sel, status, *, executed=False, missing=(), **fields):
    return dict({key: sel[key] for key in (*SUBJECT, "action")}, status=status,
                executed=executed, missing=list(missing), NO_SEND=True,
                **({"research_reference": sel["research_reference"]} if sel.get("research_reference") else {}), **fields)


def database_binding(path):
    path = plain_path(Path(path))
    if not path.is_absolute() or not path.is_file():
        raise ValueError("existing_monitoring_database_required")
    stat = path.stat()
    return dict(path=str(path), device=stat.st_dev, inode=stat.st_ino)


def managed(record):
    return (record.get("monitoring_registration") or {}).get("contract") == CONTRACT


def request_change(jobs, args, *, authenticated, database):
    sel = selection(args)
    if not authenticated or database is None:
        return response(sel, "BLOCKED", missing=["AUTHENTICATED_MONITORING_INGRESS_REQUIRED"])
    try:
        previous = jobs.request_record(sel["request_id"])
    except FileNotFoundError:
        previous = None
    if previous is not None:
        if not managed(previous):
            if "monitoring_registration" in previous and previous["selection"] == sel and sel["action"] == "REGISTER":
                from app.services.monitoring_registration_preview import request_registration
                return request_registration(jobs,args)  # preserve old pending approval; never auto-convert
            return response(sel,"REQUEST_CONFLICT")
        if previous["selection"] != sel:
            return response(sel,"REQUEST_CONFLICT")
        return jobs.read_state(previous)
    # A request must not have a second, implicit effect. In particular
    # RESUME cannot edit a thesis and UPDATE_THESIS cannot replace an identity.
    if (sel["action"] not in {"REGISTER","UPDATE_THESIS"} and (sel["monitoring_thesis"] or sel["triggers"])
            or sel["action"] not in {"REGISTER","RESUME"} and sel["research_reference"]):
        return response(sel,"BLOCKED",missing=["MONITORING_ACTION_INPUT_MISMATCH"])
    if sel["action"] == "UPDATE_THESIS" and not (sel["monitoring_thesis"] or sel["triggers"]):
        return response(sel, "MISSING_INPUT", missing=["MONITORING_THESIS_OR_TRIGGERS"])
    # New registration/resume may need an accepted research reference. It is
    # resolved against the existing immutable catalog, never from model text.
    if sel["research_reference"]:
        catalog, _ = jobs.catalog_snapshot(strict=True)
        entry = catalog.get("research", {}).get(sel["ticker"], {}).get(sel["research_reference"])
        if entry is None:
            return response(sel, "NOT_READY", missing=["MATCHING_ACCEPTED_RESEARCH"])
        pins = {k: entry[k]["sha256"] for k in ("input", "accepted")}
    else:
        pins = None
    public = response(sel, QUEUED)
    plan = dict(contract=CONTRACT, database=database_binding(database), selection=sel,
                pins=pins, admitted_at=datetime.now(timezone.utc).isoformat())
    record = dict(selection=sel, execution=None, public=public, monitoring_registration=plan)
    try:
        durable_json(jobs.requests / (sel["request_id"] + ".json"), record, exclusive=True)
    except FileExistsError:
        previous = jobs.request_record(sel["request_id"])
        if not managed(previous) or previous["selection"] != sel:
            return response(sel, "REQUEST_CONFLICT")
        return jobs.read_state(previous)
    return public


def save_state(jobs, record, value):
    durable_json(jobs.states / (record["selection"]["request_id"] + ".json"), value)
    return value


def pending_changes(jobs):
    rows = []
    for path in jobs.requests.glob("*.json"):
        if not re.fullmatch(REQUEST_ID, path.stem):
            continue
        try:
            state_path = jobs.states / path.name
            if state_path.is_file() and json.loads(private_file(state_path)).get("status") not in {QUEUED, STARTED}:
                continue
            record = jobs.request_record(path.stem)
            if not managed(record):
                continue
            state = jobs.read_state(record)
            if state["status"] in {QUEUED, STARTED}:
                rows.append((state["status"] != STARTED, record["monitoring_registration"]["admitted_at"], path.stem, record, state))
        except (OSError, ValueError, KeyError, TypeError):
            continue  # research worker retains its own reconciliation contract
    return sorted(rows, key=lambda row: row[:3])


@contextmanager
def operating_session(database, expected):
    if database_binding(database) != expected:
        raise ValueError("monitoring_database_binding_changed")
    path = Path(expected["path"])
    def connect():
        if database_binding(path) != expected:
            raise ValueError("monitoring_database_binding_changed")
        return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3)
    engine = create_engine("sqlite://", creator=connect, poolclass=NullPool)
    try:
        with Session(engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield session
    finally:
        engine.dispose()


def _research(jobs, record):
    plan, sel = record["monitoring_registration"], record["selection"]
    ref = sel["research_reference"]
    if not ref:
        return None
    catalog, _ = jobs.catalog_snapshot(strict=True)
    entry = catalog.get("research", {}).get(sel["ticker"], {}).get(ref)
    if not entry or {k: entry[k]["sha256"] for k in ("input", "accepted")} != plan["pins"]:
        raise ValueError("BOUND_RESEARCH_CHANGED")
    source, accepted, _ = load_saved_research(entry, sel["ticker"])
    if source.get("contract") != canonical.CONTRACT:
        raise ValueError("CANONICAL_ACCEPTED_RESEARCH_REQUIRED")
    scope = source["request_scope"]
    if scope["run_id"] != ref or scope["market"].upper() != sel["market"]:
        raise ValueError("RESEARCH_SCOPE_MISMATCH")
    identity = canonical.registration_identity(source, accepted)
    if any(identity[k] != sel[v] for k,v in (("ticker","ticker"),("country","market"),("exchange","exchange"))):
        raise ValueError("RESEARCH_LISTING_MISMATCH")
    observed = SecurityMaster.model_validate(accepted["source_proof"]["security"])
    observed.id = None
    if identity_source_tier(observed.identity_provider, observed.identity_quality) != TIER_A_AUTHORITATIVE:
        raise ValueError("AUTHORITATIVE_RESEARCH_IDENTITY_REQUIRED")
    proof = dict(reference=ref, as_of=source["request_scope"]["analysis_as_of"],
                 input_sha256=plan["pins"]["input"], accepted_sha256=plan["pins"]["accepted"])
    return observed, proof


def _rows(session, ticker):
    # Identity is always matched against the exact operating row, not a
    # caller-supplied company name or ticker-only duplicate.
    def get(cls):
        return session.exec(select(cls).where(cls.ticker == ticker)).first()
    item, sec, company = get(WatchlistItem), get(SecurityMaster), get(Company)
    thesis = session.exec(select(InvestmentThesis).where(InvestmentThesis.ticker == ticker,
        InvestmentThesis.status == "active").order_by(InvestmentThesis.version.desc())).first()
    return item, sec, company, thesis


def _listing_matches(sel, item, security):
    from app.services.market_session import market_scope_for_security
    venue = _venue(item.exchange) or None
    exact = sel["exchange"]
    if sel["market"] == "KR" and (venue in (None,"KRX") or exact == "KRX"):
        if security and security.exchange not in (None,"KRX"):
            return exact in ("KRX",security.exchange) and venue in (None,"KRX",security.exchange)
        return venue == exact == "KRX"
    if security and security.exchange and _venue(security.exchange) != exact:
        return False
    return (venue or (_venue(security.exchange) if security else None)) == exact and (
        market_scope_for_security(item.ticker, exact) == sel["market"].lower())


def _authorized_identity(sel, item, security, company):
    from app.services.market_session import market_scope_for_security
    if security is None or (security.ticker, _venue(security.exchange)) != (sel["ticker"],sel["exchange"]):
        return False
    if market_scope_for_security(security.ticker, security.exchange) != sel["market"].lower():
        return False
    if item is not None and not _listing_matches(sel,item,security):
        return False
    allowed = (None, "KRX", sel["exchange"]) if sel["market"] == "KR" else (None,sel["exchange"])
    if company is not None and (_venue(company.exchange) or None) not in allowed:
        return False
    return resolve_security_identity(company_name=security.company_name, watchlist_item=item,
                                     security_master=security)["identity_state"] != IDENTITY_CONFLICT


def _reuse_verified_identity(existing, observed):
    """Preserve every unrelated local field. A partial but same identity can be
    completed from the exact accepted source; never overwrite a conflicting issuer."""
    same = security_basis(existing) == security_basis(observed)
    if (identity_source_tier(existing.identity_provider, existing.identity_quality) == TIER_A_AUTHORITATIVE
            and existing.identity_quality in {"verified", "full"}):
        return same
    before, after = security_basis(existing), security_basis(observed)
    for key in SECURITY_FIELDS:
        value = before[key]
        if value == after[key] or value in (None,"","unknown") or (
            key == "exchange" and value == "KRX" and observed.country == "KR"):
            continue
        return False
    for key, value in after.items():
        setattr(existing,key,value)
    existing.identity_provider = observed.identity_provider
    existing.identity_quality = observed.identity_quality
    existing.updated_at = datetime.now(timezone.utc)
    existing.identity_warnings = observed.identity_warnings
    return True


def _payload(sel, security, thesis):
    # Only these two user fields are writable. Other fields are copied by
    # the version writer, without round-tripping historical JSON via schemas.
    return MonitoringItemCreate(ticker=sel["ticker"], company_name=security.company_name,
        exchange=sel["exchange"], core_thesis=sel["monitoring_thesis"] or thesis.core_thesis,
        validation_metrics=sel["triggers"] or (json.loads(thesis.validation_metrics) if thesis else []))


def _activate(item, security, now, *, proof=None, production=False):
    item.monitoring_requested = True
    item.active = True
    item.onboarding_state = "ACTIVE"
    item.production_eligible = production
    item.registration_requested_at = now
    item.activated_at = now
    item.onboarding_ready_at = now
    from app.services.market_session import market_scope_for_security
    item.first_eligible_session = next_regular_session(market_scope_for_security(item.ticker,security.exchange), now)
    value = readiness(item)
    value.pop("monitoring_suspension", None)
    if proof is not None:
        value[KEY] = proof
        value["monitoring_ready"] = True
    save_readiness(item, value)


def _receipt(sel, item, thesis, *, executed=True):
    return response(sel, "MONITORING_APPLIED" if executed else "MONITORING_NO_CHANGE", executed=executed,
        onboarding_state=item.onboarding_state, active=item.active,
        monitoring_requested=item.monitoring_requested, production_eligible=item.production_eligible,
        thesis_version=thesis.version if thesis else None,
        first_eligible_session=str(item.first_eligible_session) if item.first_eligible_session else None)


def apply_change(jobs, record, session):
    from app.services.monitoring_service import register_monitoring_item
    from app.services.onboarding_readiness_service import (deactivate_onboarding, evaluate_source_intake,
        canonical_registration_eligibility)
    from app.services.production_source_context import POLICY

    sel = record["selection"]
    action, ticker = sel["action"], sel["ticker"]
    item, security, company, thesis = _rows(session, ticker)
    now = datetime.now(timezone.utc)
    if item is not None:
        prior = readiness(item).get("last_monitoring_change")
        if isinstance(prior, dict) and prior.get("request_id") == sel["request_id"]:
            if prior.get("selection_sha256") != digest(encoded(sel)):
                raise ValueError("MONITORING_WRITE_WITNESS_CONFLICT")
            return prior["result"]
    if action in {"PAUSE", "REMOVE"}:
        if item is None:
            return response(sel, "NOT_FOUND")
        # Stopping collection is safe even when official financial identity is
        # incomplete, but must still match recorded exact listing and market.
        if not _listing_matches(sel,item,security):
            return response(sel, "BLOCKED", missing=["MONITORING_LISTING_MISMATCH"])
        desired = "PAUSED" if action == "PAUSE" else "INACTIVE"
        if not item.monitoring_requested and not item.active and item.onboarding_state == desired:
            return _receipt(sel,item,thesis,executed=False)
        value = readiness(item)
        if item.monitoring_requested or item.active:
            value["monitoring_suspension"] = dict(active=item.monitoring_member,
                production_eligible=item.production_eligible and item.monitoring_member,
                security=security_basis(security) if security else None,
                thesis_version=thesis.version if thesis else None, onboarding_state=item.onboarding_state)
        deactivate_onboarding(item)
        item.onboarding_state = desired
        save_readiness(item, value)
    else:
        if action in {"RESUME", "UPDATE_THESIS"} and item is None:
            return response(sel, "NOT_FOUND")
        if action in {"REGISTER", "RESUME"} and item is not None and item.monitoring_member:
            if not _listing_matches(sel,item,security):
                return response(sel,"BLOCKED",missing=["MONITORING_LISTING_MISMATCH"])
            return _receipt(sel,item,thesis,executed=False)
        research = _research(jobs, record)
        if research is not None:
            observed, research_proof = research
            if security is None:
                if session.exec(select(SecurityMaster).where(SecurityMaster.canonical_security_id == observed.canonical_security_id)).first():
                    return response(sel,"BLOCKED",missing=["OPERATING_IDENTITY_CONFLICT"])
                security = observed
                session.add(security)
                session.flush()
            elif not _reuse_verified_identity(security,observed):
                return response(sel,"BLOCKED",missing=["OPERATING_IDENTITY_CONFLICT"])
        else:
            research_proof = None
        if not _authorized_identity(sel, item, security, company):
            return response(sel,"BLOCKED",missing=["EXACT_OPERATING_IDENTITY_REQUIRED"])
        was_member = bool(item and item.monitoring_member)
        prior_value = readiness(item) if item else {}
        suspended = prior_value.get("monitoring_suspension") or {}
        if not isinstance(suspended,dict):
            raise ValueError("INVALID_SUSPENSION_RECORD")
        if suspended.get("security") and suspended["security"] != security_basis(security):
            raise ValueError("SUSPENDED_IDENTITY_CHANGED")
        # An older deactivation preserves the actual activation timestamp.
        # Recover membership only, never its former investment authority.
        legacy = bool(item and not suspended and not item.monitoring_requested and not item.active
            and item.onboarding_state in {"INACTIVE","PAUSED"} and item.activated_at is not None
            and item.activated_at.replace(tzinfo=item.activated_at.tzinfo or timezone.utc) <= now
            and thesis is not None and company is not None)
        previously_active = was_member or legacy or (
            suspended.get("active") is True and suspended.get("onboarding_state") == "ACTIVE")
        if action == "REGISTER" and item is not None and thesis is not None and (
                sel["monitoring_thesis"] and sel["monitoring_thesis"] != thesis.core_thesis
                or sel["triggers"] and sel["triggers"] != json.loads(thesis.validation_metrics)):
            return response(sel,"BLOCKED",missing=["RESUME_AND_UPDATE_THESIS_SEPARATELY"])
        if action != "UPDATE_THESIS" and not previously_active and research_proof is None and not prior_value.get(KEY):
            return response(sel,"NOT_READY",missing=["MATCHING_ACCEPTED_CANONICAL_RESEARCH_REQUIRED"])
        if action in {"REGISTER","RESUME"} and not was_member:
            # The regular reader already has a hard limit of 100 subjects per
            # market; do not admit a 101st and break the whole normal cycle.
            from app.services.market_session import market_scope_for_security
            members=session.exec(select(WatchlistItem).where(WatchlistItem.active==True,
                WatchlistItem.monitoring_requested==True,WatchlistItem.onboarding_state=="ACTIVE")).all()
            if sum(market_scope_for_security(row.ticker,row.exchange)==sel["market"].lower()
                   for row in members) >= 100:
                return response(sel,"BLOCKED",missing=["EXISTING_MONITORING_CAPACITY_LIMIT"])
        if thesis is None and not (sel["monitoring_thesis"] and sel["triggers"]):
            return response(sel,"MISSING_INPUT",missing=["MONITORING_THESIS_AND_TRIGGERS"])
        old_version = thesis.version if thesis else None
        prior_production = bool(was_member and item.production_eligible) or (
            suspended.get("production_eligible") is True and suspended.get("security")==security_basis(security)
            and suspended.get("thesis_version")==old_version)
        if item is None or thesis is None or action=="UPDATE_THESIS":
            payload = _payload(sel, security, thesis)
            register_monitoring_item(session, payload, managed_transaction=True,
                registration_security=security if item is None and thesis is None else None)
            item, security, company, thesis = _rows(session,ticker)
        if item is None or thesis is None or company is None:
            raise ValueError("MONITORING_WRITER_READBACK_MISSING")
        if action != "UPDATE_THESIS" or was_member:
            if company.exchange in (None,"KRX"):
                company.exchange = security.exchange
            if item.exchange in (None,"KRX"):
                item.exchange = security.exchange
        session.flush()
        now = datetime.now(timezone.utc)
        changed_thesis = thesis.version != old_version
        if action == "UPDATE_THESIS" and not changed_thesis:
            return _receipt(sel,item,thesis,executed=False)
        if action == "UPDATE_THESIS" and not was_member:
            # Editing an inactive thesis never restarts monitoring or restores
            # the old decision-ready flag at a later resume.
            value = readiness(item)
            if isinstance(value.get("monitoring_suspension"),dict):
                value["monitoring_suspension"]["production_eligible"] = False
            save_readiness(item,value)
        else:
            proof = prior_value.get(KEY)
            if research_proof is not None:
                proof = membership_proof(item, security, now=now, research=research_proof)
            elif proof is None and previously_active:
                proof = membership_proof(item, security, now=now, prior=True)
            # For an actual thesis change, a legacy decision is historical.
            # Membership allows the next common analysis, not reuse of that decision.
            production = bool(prior_production and not changed_thesis and previously_active and research_proof is None)
            if was_member and action == "UPDATE_THESIS":
                item.production_eligible = production
                value = readiness(item)
                value[KEY] = proof
                value["monitoring_ready"] = True
                # Prior active members may predate first_eligible_session.
                if item.first_eligible_session is None:
                    item.first_eligible_session = next_regular_session(sel["market"].lower(),now)
                save_readiness(item,value)
            else:
                _activate(item,security,now,proof=proof,production=production)
            if not item.production_eligible and not membership_valid(item,security,thesis,company,cutoff=now,
                    policy=POLICY,intake=evaluate_source_intake):
                raise ValueError("MONITORING_MEMBERSHIP_NOT_ELIGIBLE")
            eligibility=canonical_registration_eligibility(ticker=ticker,item=item,
                security=security,company=company,thesis=thesis,cutoff=now,monitoring_only=True)
            # A future first regular day is expected; all other gates must
            # already pass at the actual write time.
            denials=set(eligibility["excluded_reasons"])-{"FIRST_ELIGIBLE_SESSION_NOT_REACHED"}
            if denials:
                return response(sel,"BLOCKED",missing=sorted(denials))
    result = _receipt(sel,item,thesis)
    value = readiness(item)
    value["last_monitoring_change"] = dict(request_id=sel["request_id"], selection_sha256=digest(encoded(sel)), result=result)
    save_readiness(item,value)
    session.add(item)
    session.commit()
    session.refresh(item)
    if readiness(item).get("last_monitoring_change",{}).get("result") != result:
        raise ValueError("MONITORING_WRITE_READBACK_MISMATCH")
    return result


def _finish(jobs, record, result, session, data_dir):
    if result["status"] == "MONITORING_APPLIED" and record["selection"]["action"] in {"REGISTER","UPDATE_THESIS"}:
        try:
            from app.services.local_storage import export_thesis
            _,_,_,thesis = _rows(session,record["selection"]["ticker"])
            if thesis is None or data_dir is None or not plain_path(Path(data_dir)).is_dir():
                raise ValueError("existing_thesis_export_directory_required")
            export_thesis(thesis,data_dir=plain_path(Path(data_dir)))
            result = dict(result,thesis_export_status="EXPORTED")
        except (OSError,ValueError,TypeError,SQLAlchemyError):
            result = dict(result,thesis_export_status="UNAVAILABLE")
    return save_state(jobs,record,result)


def run_change(jobs, record, state, *, database, data_dir=None):
    sel = record["selection"]
    plan = record["monitoring_registration"]
    if plan["contract"] != CONTRACT or plan["selection"] != sel:
        return save_state(jobs,record,response(sel,"BLOCKED",missing=["MONITORING_REQUEST_CHANGED"]))
    try:
        if database_binding(database) != plan["database"]:
            raise ValueError("monitoring_database_binding_changed")
    except (ValueError,OSError,TypeError):
        return save_state(jobs,record,response(sel,"BLOCKED",missing=[
            "MONITORING_WRITE_OUTCOME_UNVERIFIED" if state["status"] == STARTED else "MONITORING_DATABASE_BINDING_CHANGED"]))
    try:
        with operating_session(database,plan["database"]) as session:
            if state["status"] == STARTED:
                item, _, _, _ = _rows(session,sel["ticker"])
                witness = (readiness(item).get("last_monitoring_change") or {}) if item else {}
                if witness.get("request_id") == sel["request_id"] and witness.get("selection_sha256") == digest(encoded(sel)):
                    return _finish(jobs,record,witness["result"],session,data_dir)
                # DB transaction is atomic; lack of a witness means no committed
                # owner write. Safe to repeat while still holding the same lease.
            else:
                save_state(jobs, record, response(sel,STARTED))
            result = apply_change(jobs,record,session)
            if result["status"] != "MONITORING_APPLIED":
                session.rollback()
            return _finish(jobs,record,result,session,data_dir)
    except (ValueError, OSError, LookupError, TypeError, AttributeError, SQLAlchemyError) as exc:
        if isinstance(exc, OperationalError) and (
                "database is locked" in str(exc.orig).lower() or "database is busy" in str(exc.orig).lower()):
            return None  # transient; same request only, no remote retry.
        # A committed result has a witness and must be read back, not labelled failed.
        try:
            with operating_session(database,plan["database"]) as session:
                item,_,_,_ = _rows(session,sel["ticker"])
                witness=(readiness(item).get("last_monitoring_change") or {}) if item else {}
                if witness.get("request_id") == sel["request_id"] and witness.get("selection_sha256") == digest(encoded(sel)):
                    return _finish(jobs,record,witness["result"],session,data_dir)
        except (ValueError,OSError,LookupError,TypeError,AttributeError,SQLAlchemyError) as read_error:
            if isinstance(read_error, OperationalError) and (
                    "database is locked" in str(read_error.orig).lower() or "database is busy" in str(read_error.orig).lower()):
                return None
            return save_state(jobs,record,response(sel,"BLOCKED",missing=["MONITORING_WRITE_OUTCOME_UNVERIFIED"]))
        missing = str(exc)
        if not re.fullmatch(r"[A-Za-z0-9_:-]{1,100}",missing):
            missing = "MONITORING_WRITE_REJECTED"
        return save_state(jobs,record,response(sel,"BLOCKED",missing=[missing]))
