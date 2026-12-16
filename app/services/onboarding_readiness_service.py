from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from app.config import get_settings
from app.models.company import Company
from app.models.security import SecurityMaster
from app.models.thesis import InvestmentThesis, ThesisAssessment
from app.models.watchlist import WatchlistItem
from app.services.company_profile_service import read_profile_provenance
from app.services.market_session import market_scope_for_security
from app.services.onboarding_decision_service import (
    validate_onboarding_decision_readiness,
)
from app.services.onboarding_evidence_service import validate_initial_evidence
from app.services.security_master_service import SecurityMasterService
from app.utils.tickers import normalize_ticker


ONBOARDING_READINESS_CONTRACT = "monitoring-onboarding-readiness-v1"
PRODUCTION_UNIVERSE_CONTRACT = "production-packet-universe-v1"
_MONITOR_ACTIVATION_COLUMNS = frozenset({"active", "onboarding_state", "onboarding_ready_at",
    "activated_at", "first_eligible_session", "onboarding_readiness", "onboarding_failure_stage"})


class OnboardingState(StrEnum):
    PENDING_ONBOARDING = "PENDING_ONBOARDING"
    READY = "READY"
    ACTIVE = "ACTIVE"
    ONBOARDING_FAILED = "ONBOARDING_FAILED"
    INACTIVE = "INACTIVE"
    PAUSED = "PAUSED"


class OnboardingRequirement(StrEnum):
    IDENTITY = "IDENTITY"
    SECURITY_MASTER = "SECURITY_MASTER"
    COMPANY_PROFILE = "COMPANY_PROFILE"
    INVESTMENT_LOGIC = "INVESTMENT_LOGIC"
    INITIAL_EVIDENCE = "INITIAL_EVIDENCE"
    INITIAL_BASELINE_ASSESSMENT = "INITIAL_BASELINE_ASSESSMENT"
    DECISION_READINESS = "DECISION_READINESS"


@dataclass(frozen=True)
class OnboardingReadiness:
    contract: str
    ticker: str
    market: str
    onboarding_ready: bool
    blocking_requirements: tuple[str, ...]
    safe_unavailable_requirements: tuple[str, ...]
    completed_requirements: tuple[str, ...]
    failure_stage: str | None
    requirement_details: dict[str, dict[str, object]]
    as_of: str

    @property
    def monitoring_ready(self) -> bool:
        return self.onboarding_ready or (
            self.blocking_requirements == (OnboardingRequirement.DECISION_READINESS,)
            and self.requirement_details.get(OnboardingRequirement.DECISION_READINESS, {}).get(
                "independent_monitoring_prerequisites_verified") is True
        )

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "monitoring_ready": self.monitoring_ready}


@dataclass(frozen=True)
class ProductionUniverseSnapshot:
    market: str
    session: str
    cutoff: datetime
    eligible_items: tuple[WatchlistItem, ...]
    excluded_subjects: tuple[dict[str, object], ...]
    eligibility_audit: tuple[dict[str, object], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "contract": PRODUCTION_UNIVERSE_CONTRACT,
            "market": self.market,
            "session": self.session,
            "cutoff": self.cutoff.astimezone(UTC).isoformat(),
            "eligible_subjects": [item.ticker for item in self.eligible_items],
            "excluded_subjects": list(self.excluded_subjects),
            "eligibility_audit": list(self.eligibility_audit),
        }


def _json_dict(value: str | None) -> dict[str, object]:
    try:
        parsed = json.loads(value or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_list(value: str | None) -> list[object]:
    try:
        parsed = json.loads(value or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _latest_thesis(session: Session, ticker: str) -> InvestmentThesis | None:
    return session.exec(
        select(InvestmentThesis)
        .where(InvestmentThesis.ticker == ticker, InvestmentThesis.status == "active")
        .order_by(InvestmentThesis.version.desc())
    ).first()


def _latest_assessment(session: Session, ticker: str) -> ThesisAssessment | None:
    return session.exec(
        select(ThesisAssessment)
        .where(ThesisAssessment.ticker == ticker)
        .order_by(ThesisAssessment.assessment_date.desc())
    ).first()


def _baseline_assessment(
    session: Session,
    ticker: str,
    thesis_version: int | None,
    *,
    bounded: bool = False,
) -> ThesisAssessment | None:
    query = select(ThesisAssessment).where(ThesisAssessment.ticker == ticker)
    if thesis_version is not None:
        query = query.where(ThesisAssessment.thesis_version == thesis_version)
    if bounded:
        if thesis_version is None:
            return None
        query = query.limit(65)
    rows = session.exec(query.order_by(ThesisAssessment.assessment_date)).all()
    if bounded and len(rows) == 65:
        return None
    for row in rows:
        snapshot = _json_dict(row.thesis_snapshot)
        if snapshot.get("assessment_mode") == "initial_baseline":
            return row
    # Legacy subjects can begin with an intraday provisional assessment. Their first
    # final assessment is the earliest activation-safe baseline.
    for row in rows:
        if row.assessment_state == "final":
            return row
    return rows[0] if rows else None


def _profile_readiness(
    company: Company | None,
    item: WatchlistItem,
    data_dir: str | Path,
) -> tuple[bool, dict[str, object]]:
    provenance = read_profile_provenance(item.ticker, data_dir)
    quality = str((provenance or {}).get("quality") or "missing")
    structured_fields = {
        "industry": bool(company and company.industry),
        "sector": bool(company and company.sector),
        "business_units": bool(company and _json_list(company.business_units)),
        "revenue_sources": bool(company and _json_list(company.revenue_sources)),
    }
    has_structured_identity = any(structured_fields.values())
    ready = bool(
        provenance
        and quality in {"verified", "partial", "ambiguous"}
        and has_structured_identity
    )
    return ready, {
        "quality": quality,
        "has_structured_identity": has_structured_identity,
        "structured_fields": structured_fields,
        "source": (provenance or {}).get("source"),
        "reason": (provenance or {}).get("reason"),
    }


def _security_readiness(
    item: WatchlistItem,
    security: SecurityMaster | None,
    market: str,
) -> tuple[bool, list[str], dict[str, object]]:
    if security is None:
        return False, [], {"reason": "security_master_missing"}
    security_type = str(security.security_type or "").strip()
    issuer_type = str(security.issuer_type or "").strip()
    required = {
        "canonical_ticker": security.ticker == item.ticker,
        "canonical_company_id": bool(security.canonical_company_id),
        "canonical_security_id": bool(security.canonical_security_id),
        "exchange": bool(security.exchange or item.exchange),
        "market_country": market in {"kr", "us"} and bool(security.country),
        "security_type": bool(security_type),
        "issuer_type": bool(issuer_type and issuer_type != "unknown"),
        "company_linkage": bool(security.company_name),
    }
    safe_unavailable: list[str] = []
    depositary = issuer_type in {"adr", "foreign_private_issuer"} or any(
        marker in security_type.lower() for marker in ("adr", "ads", "depositary")
    )
    if depositary and not (security.adr_ratio and security.ordinary_share_identifier):
        safe_unavailable.append("SECURITY_MASTER:per_share_depositary_basis")
    return all(required.values()), safe_unavailable, {
        "required_fields": required,
        "identity_quality": security.identity_quality,
        "depositary_security": depositary,
        "per_share_basis_ready": not depositary
        or bool(security.adr_ratio and security.ordinary_share_identifier),
        "per_share_metrics_policy": "blocked_when_basis_unavailable",
    }


def evaluate_identity_discovery(item: WatchlistItem, security: SecurityMaster | None,
                                company: Company | None, thesis: InvestmentThesis | None,
                                *, cutoff: datetime, policy) -> dict[str, object]:
    """Authenticate registration intent, not an as-yet unverified provider fact.

    Per-share classification and economic rights are outputs of discovery; they
    must not be prerequisites for reading official issuer/listing evidence.
    """
    if cutoff.utcoffset() is None:
        raise ValueError('identity_discovery_aware_cutoff_required')
    denials = []
    market = market_scope_for_security(item.ticker, item.exchange)
    if (not item.monitoring_requested or item.onboarding_state in {OnboardingState.INACTIVE, OnboardingState.PAUSED}
            or item.registration_requested_at is None
            or item.registration_requested_at.replace(
                tzinfo=item.registration_requested_at.tzinfo or UTC) > cutoff):
        denials.append('identity_discovery_current_registration_intent_required')
    if item.ticker != normalize_ticker(item.ticker) or market not in {'kr', 'us'}:
        denials.append('identity_discovery_normalized_market_required')
    if (security is None or company is None or thesis is None
            or any(row.ticker != item.ticker for row in (security, company, thesis) if row is not None)
            or security.exchange != item.exchange or company.exchange != item.exchange
            or not security.canonical_security_id or not security.canonical_company_id):
        denials.append('identity_discovery_registration_identity_conflict')
    if thesis is None or thesis.status != 'active' or not thesis.core_thesis.strip():
        denials.append('identity_discovery_active_user_thesis_required')
    if not policy.permits('canonical_local'):
        denials.append('identity_discovery_local_registration_policy_required')
    return dict(contract='registered-identity-discovery-v1', ticker=item.ticker, market=market,
        identity_discovery_eligible=not denials, denials=sorted(set(denials)),
        permitted_role='IDENTITY_DISCOVERY_ONLY', source_use=False, financial_use=False,
        research_analysis_eligible=False, current_production_ready=False, send=False,
        database_modified=False)


def evaluate_source_intake(item: WatchlistItem, security: SecurityMaster | None,
                           company: Company | None, thesis: InvestmentThesis | None,
                           *, cutoff: datetime, policy) -> dict[str, object]:
    """Registration intent permits a source attempt, never activation or data use.

    The existing onboarding reconciler already acquires initial evidence while
    pending. Reuse its identity checks without requiring its completed baseline.
    The caller must authenticate these rows through the four-table capture Owner.
    """
    if cutoff.utcoffset() is None:
        raise ValueError('source_intake_aware_cutoff_required')
    denials = []
    if not item.monitoring_requested or item.onboarding_state in {OnboardingState.INACTIVE, OnboardingState.PAUSED}:
        denials.append('source_intake_user_disabled')
    requested = item.registration_requested_at
    if requested is None or requested.replace(tzinfo=requested.tzinfo or UTC) > cutoff:
        denials.append('source_intake_current_registration_intent_required')
    market = market_scope_for_security(item.ticker, item.exchange)
    if item.ticker != normalize_ticker(item.ticker) or market not in {'kr', 'us'}:
        denials.append('source_intake_normalized_market_identity_required')
    ready, safe, _ = _security_readiness(item, security, market)
    if not ready:
        denials.append('source_intake_original_security_requirements')
    if (security is None or company is None or thesis is None
            or any(row.ticker != item.ticker for row in (security, company, thesis) if row is not None)
            or company.exchange != item.exchange or security.exchange != item.exchange):
        denials.append('source_intake_registration_identity_conflict')
    if security is not None:
        from app.services.unified_source_policy import prohibited_provider
        # This is authenticated local registration intent, not approval of the
        # named upstream provider or of any financial fact it may have supplied.
        if not policy.permits('canonical_local'):
            denials.append('POLICY_CANONICAL_LOCAL_NOT_PERMITTED')
        if security.identity_quality not in {'verified', 'partial'}:
            denials.append('IDENTITY_QUALITY_UNVERIFIED')
        if not security.identity_provider or not security.identity_provider.strip():
            denials.append('IDENTITY_PROVIDER_MISSING')
        elif prohibited_provider(security.identity_provider):
            denials.append('IDENTITY_PROVIDER_PROHIBITED')
        updated = security.updated_at
        if updated is None or updated.replace(tzinfo=updated.tzinfo or UTC) > cutoff:
            denials.append('source_intake_identity_after_cutoff')
        if security.country not in {'KR', 'US'} and security.issuer_type not in {'adr','foreign_private_issuer'}:
            denials.append('source_intake_issuer_market_unresolved')
        for key in ('issuer_type', 'ordinary_share_identifier', 'adr_ratio'):
            watch_value, security_value = getattr(item, key), getattr(security, key)
            if watch_value is not None and security_value is not None and watch_value != security_value:
                # An issuer's FPI classification is not a listing or share-basis assertion.
                # Require an independently verified ADS on this exact listing.
                if (key == 'issuer_type' and watch_value == 'foreign_private_issuer'
                        and security_value == 'adr' and security.security_type == 'ads'
                        and security.identity_quality == 'verified'
                        and security.identity_provider == 'sec_official_identity'
                        and market == 'us' and security.adr_identifier == item.ticker
                        and security.exchange == item.exchange and security.exchange):
                    continue
                denials.append('source_intake_issuer_basis_conflict')
    if thesis is None or thesis.status != 'active' or not thesis.core_thesis.strip():
        denials.append('source_intake_active_user_thesis_required')
    probe_only = bool(denials) and set(denials) <= {'IDENTITY_PROVIDER_MISSING', 'IDENTITY_QUALITY_UNVERIFIED'} and not safe
    return dict(contract='source-intake-eligibility-v2', ticker=item.ticker, market=market,
        registered_source_intake_eligible=not denials, denials=sorted(set(denials)),
        identity_probe_eligible=probe_only,
        restricted_uses=safe, research_analysis_eligible=False,
        current_production_ready=False, delivery_eligible=False,
        authority='REGISTRATION_INTENT_ONLY_NOT_SOURCE_OR_ECONOMIC_USE',
        source_collection_requires_separate_provider_authority=True,
        send=False, database_modified=False)


def evaluate_onboarding_readiness(
    session: Session,
    item: WatchlistItem,
    *,
    data_dir: str | Path | None = None,
    as_of: datetime | None = None,
    activation_only: bool = False,
) -> OnboardingReadiness:
    current = (as_of or datetime.now(UTC)).astimezone(UTC)
    root = Path(data_dir or get_settings().data_dir)
    security = session.exec(
        select(SecurityMaster).where(SecurityMaster.ticker == item.ticker)
    ).first()
    thesis = _latest_thesis(session, item.ticker)
    baseline = _baseline_assessment(
        session,
        item.ticker,
        thesis.version if thesis is not None else None,
        bounded=activation_only,
    )
    company = session.exec(select(Company).where(Company.ticker == item.ticker)).first()
    return _readiness_from_rows(item, security, company, thesis, baseline, data_dir=root, as_of=current)


def _readiness_from_rows(item, security, company, thesis, baseline, *, data_dir, as_of, diagnosis=None):
    """Use already-read rows from the same bounded activation transaction."""
    current = as_of.astimezone(UTC)
    exchange = item.exchange or (security.exchange if security else None)
    market = market_scope_for_security(item.ticker, exchange)
    legacy_active = bool(
        item.active
        and item.production_eligible
        and item.onboarding_state == OnboardingState.ACTIVE
    )

    details: dict[str, dict[str, object]] = {}
    identity_ready = bool(
        item.ticker == normalize_ticker(item.ticker)
        and item.company_name.strip()
        and exchange
        and market in {"kr", "us"}
    )
    details[OnboardingRequirement.IDENTITY] = {
        "ready": identity_ready,
        "normalized_ticker": item.ticker == normalize_ticker(item.ticker),
        "exchange_present": bool(exchange),
        "market": market,
    }

    security_ready, security_safe, security_details = _security_readiness(
        item, security, market
    )
    details[OnboardingRequirement.SECURITY_MASTER] = {
        "ready": security_ready,
        **security_details,
    }

    profile_ready, profile_details = _profile_readiness(company, item, data_dir)
    details[OnboardingRequirement.COMPANY_PROFILE] = {
        "ready": profile_ready,
        **profile_details,
    }

    logic_fields = {
        "core_thesis": bool(thesis and thesis.core_thesis.strip()),
        "thesis_drivers": bool(thesis and _json_list(thesis.thesis_drivers)),
        "validation_metrics": bool(thesis and _json_list(thesis.validation_metrics)),
        "strengthen_signals": bool(thesis and _json_list(thesis.strengthen_signals)),
        "weaken_signals": bool(thesis and _json_list(thesis.weaken_signals)),
        "invalidation_signals": bool(thesis and _json_list(thesis.invalidation_signals)),
        "market_expectations": bool(thesis and _json_dict(thesis.market_expectations)),
        "valuation_framework": bool(thesis and _json_dict(thesis.valuation_framework)),
    }
    logic_ready = all(logic_fields.values())
    details[OnboardingRequirement.INVESTMENT_LOGIC] = {
        "ready": logic_ready,
        "required_fields": logic_fields,
        "thesis_version": thesis.version if thesis else None,
    }

    explicit_evidence = _json_dict(item.onboarding_initial_evidence)
    explicit_evidence_ready, evidence_reason = validate_initial_evidence(
        explicit_evidence,
        ticker=item.ticker,
        thesis_version=thesis.version if thesis else 0,
    )
    evidence_ready = explicit_evidence_ready or legacy_active
    details[OnboardingRequirement.INITIAL_EVIDENCE] = {
        "ready": evidence_ready,
        "contract": explicit_evidence.get("contract"),
        "fingerprint": explicit_evidence.get("fingerprint"),
        "reason": None if explicit_evidence_ready else evidence_reason,
        "legacy_active_preserved": legacy_active and not explicit_evidence_ready,
    }

    baseline_snapshot = _json_dict(baseline.thesis_snapshot) if baseline else {}
    baseline_ready = bool(
        baseline
        and baseline_snapshot
        and baseline.thesis_version == (thesis.version if thesis else None)
    )
    details[OnboardingRequirement.INITIAL_BASELINE_ASSESSMENT] = {
        "ready": baseline_ready,
        "assessment_date": baseline.assessment_date.isoformat() if baseline else None,
        "assessment_mode": baseline_snapshot.get("assessment_mode") or "legacy_baseline",
        "thesis_version": baseline.thesis_version if baseline else None,
    }

    decision_payload = _json_dict(item.onboarding_decision_readiness)
    decision_ready_explicit, decision_reason = validate_onboarding_decision_readiness(
        decision_payload,
        ticker=item.ticker,
        initial_evidence_fingerprint=str(explicit_evidence.get("fingerprint") or ""),
    )
    decision_ready = decision_ready_explicit or legacy_active
    details[OnboardingRequirement.DECISION_READINESS] = {
        "ready": decision_ready,
        "accepted_decision_required_for_activation": False,
        "accepted_decision_required_for_production_eligibility": not legacy_active,
        "accepted_decision": decision_payload.get("accepted_decision"),
        "accepted_decision_id": decision_payload.get("accepted_decision_id"),
        "reason": None if decision_ready_explicit else decision_reason,
        "legacy_active_preserved": legacy_active and not decision_ready_explicit,
        "raw_candidate_grants_ready": False,
    }
    if not decision_ready and all(d["ready"] for r, d in details.items()
                                  if r != OnboardingRequirement.DECISION_READINESS):
        from app.services.production_source_context import POLICY
        from app.services.security_identity_service import IDENTITY_CONFLICT, resolve_security_identity

        intake = evaluate_source_intake(item, security, company, thesis, cutoff=current, policy=POLICY)
        try:
            observed = datetime.fromisoformat(str(explicit_evidence.get("as_of")))
            evidence_time_ok = observed.utcoffset() is not None and observed <= current
        except ValueError:
            evidence_time_ok = False
        checks = dict(source_intake=intake["registered_source_intake_eligible"],
            identity_provider_policy=POLICY.permits(security.identity_provider),
            identity_nonconflicting=resolve_security_identity(company_name=item.company_name, watchlist_item=item,
                security_master=security)["identity_state"] != IDENTITY_CONFLICT,
            evidence_at_or_before_cutoff=evidence_time_ok,
            evidence_market_matches=explicit_evidence.get("market") == market,
            baseline_final_and_dated=baseline.assessment_state == "final" and baseline.assessment_date <= current.date(),
            registration_rows_at_or_before_cutoff=all(r.created_at is not None
                and r.created_at.replace(tzinfo=r.created_at.tzinfo or UTC) <= current for r in (item, company, thesis)))
        details[OnboardingRequirement.DECISION_READINESS].update(
            independent_monitoring_prerequisites_verified=all(checks.values()))
        if diagnosis is not None:
            diagnosis.update(monitoring_checks=checks, source_intake_denials=intake["denials"])

    completed = tuple(
        requirement.value
        for requirement in OnboardingRequirement
        if details[requirement].get("ready") is True
    )
    blocked = tuple(
        requirement.value
        for requirement in OnboardingRequirement
        if details[requirement].get("ready") is not True
    )
    return OnboardingReadiness(
        contract=ONBOARDING_READINESS_CONTRACT,
        ticker=item.ticker,
        market=market,
        onboarding_ready=not blocked,
        blocking_requirements=blocked,
        safe_unavailable_requirements=tuple(security_safe),
        completed_requirements=completed,
        failure_stage=blocked[0] if blocked else None,
        requirement_details=details,
        as_of=current.isoformat(),
    )


def begin_onboarding(
    item: WatchlistItem,
    *,
    requested_at: datetime | None = None,
) -> None:
    current = (requested_at or datetime.now(UTC)).astimezone(UTC)
    renew_request = (
        not item.monitoring_requested
        or item.onboarding_state
        in {OnboardingState.ACTIVE, OnboardingState.ONBOARDING_FAILED, OnboardingState.INACTIVE, OnboardingState.PAUSED}
    )
    item.monitoring_requested = True
    item.active = False
    item.production_eligible = False
    item.onboarding_state = OnboardingState.PENDING_ONBOARDING
    item.onboarding_readiness = "{}"
    item.onboarding_failure_stage = None
    if renew_request:
        item.onboarding_initial_evidence = "{}"
        item.onboarding_evidence_fingerprint = None
        item.onboarding_decision_readiness = "{}"
        item.onboarding_retry_class = "NONE"
        item.onboarding_attempt_count = 0
        item.onboarding_last_attempt_at = None
        item.onboarding_next_retry_at = None
        item.onboarding_last_error = None
        item.onboarding_last_attempt_origin = None
        item.onboarding_market_packet_cutoff = None
    if renew_request:
        item.registration_requested_at = current
    item.onboarding_ready_at = None
    item.activated_at = None
    item.first_eligible_session = None


def reconcile_onboarding(
    session: Session,
    item: WatchlistItem,
    *,
    data_dir: str | Path | None = None,
    as_of: datetime | None = None,
    activate: bool = True,
    first_eligible_session: date | None = None,
    activation_only: bool = False,
) -> OnboardingReadiness:
    current = (as_of or datetime.now(UTC)).astimezone(UTC)
    readiness = evaluate_onboarding_readiness(
        session,
        item,
        data_dir=data_dir,
        as_of=current,
        activation_only=activation_only,
    )
    if not activation_only and (readiness.onboarding_ready or not readiness.monitoring_ready):
        SecurityMasterService().ensure(session, item.ticker)
        readiness = evaluate_onboarding_readiness(session, item, data_dir=data_dir, as_of=current)
    # A scoped activation never repairs identity, restarts onboarding or writes
    # anything when the existing subject is not eligible for this transition.
    if activation_only and (item.id is None or item.active or item.production_eligible is not False
            or item.activated_at is not None or item.first_eligible_session is not None
            or not activate or not item.monitoring_requested
            or item.onboarding_state not in {OnboardingState.PENDING_ONBOARDING, OnboardingState.ONBOARDING_FAILED}
            or readiness.blocking_requirements != (OnboardingRequirement.DECISION_READINESS,)
            or not readiness.monitoring_ready):
        return readiness
    if readiness.monitoring_ready and not readiness.onboarding_ready and item.monitoring_requested and activate:
        from app.services.onboarding_reconciler_service import _next_monitoring_cycle_date
        earliest = _next_monitoring_cycle_date(readiness.market, current)
        if item.activated_at is None:
            if first_eligible_session is not None and first_eligible_session < earliest:
                if activation_only:
                    raise ValueError("monitoring_first_session_before_next_eligible_cycle")
                first_eligible_session = earliest
            first_eligible_session = first_eligible_session or earliest
            item.first_eligible_session = max(first_eligible_session, item.first_eligible_session or earliest)
    item.onboarding_readiness = json.dumps(
        readiness.to_dict(), ensure_ascii=False, sort_keys=True
    )
    item.onboarding_failure_stage = readiness.failure_stage
    if readiness.monitoring_ready:
        item.onboarding_state = OnboardingState.READY
        item.onboarding_ready_at = item.onboarding_ready_at or current
        if activate and item.monitoring_requested:
            item.onboarding_state = OnboardingState.ACTIVE
            item.active = True
            item.production_eligible = readiness.onboarding_ready
            item.activated_at = item.activated_at or current
            item.first_eligible_session = (
                item.first_eligible_session or first_eligible_session
            )
        else:
            item.active = False
            item.production_eligible = False
    else:
        item.onboarding_state = OnboardingState.PENDING_ONBOARDING
        item.active = False
        item.production_eligible = False
        item.onboarding_ready_at = None
        item.activated_at = None
        item.first_eligible_session = None
    if activation_only:
        from sqlalchemy import inspect
        changed = {attr.key for attr in inspect(item).attrs if attr.history.has_changes()}
        if not changed <= _MONITOR_ACTIVATION_COLUMNS:
            raise ValueError("existing_monitoring_activation_write_scope")
    session.add(item)
    session.flush()
    return readiness


def activate_existing_monitoring_subjects(session: Session, *, subjects, data_dir: str | Path,
                                         as_of: datetime) -> dict[str, object]:
    """Use the normal Watchlist writer in one caller-owned activation transaction."""
    subjects = tuple(subjects)
    if (not 1 <= len(subjects) <= 4 or len(set(subjects)) != len(subjects)
            or any(t != normalize_ticker(t) or not t for t in subjects)
            or as_of.utcoffset() is None or session.new or session.dirty or session.deleted):
        raise ValueError("existing_monitoring_activation_scope_invalid")
    # No identity refresh, enrollment, or unrelated writes are permitted here.
    report = {}
    with session.no_autoflush:
        items = {i.ticker:i for i in session.exec(
            select(WatchlistItem).where(WatchlistItem.ticker.in_(subjects))).all()}
    for ticker in subjects:
        item = items.get(ticker)
        if item is None:
            report[ticker] = {"status": "MISSING"}
            continue
        if item.active or item.production_eligible:
            report[ticker] = {"status": "EXISTING_STATE_PRESERVED", "active": bool(item.active)}
            continue
        result = reconcile_onboarding(session, item, data_dir=data_dir, as_of=as_of,
            activation_only=True)
        if not item.active:
            report[ticker] = {"status": "NOT_ELIGIBLE", "blockers": list(result.blocking_requirements),
                "monitoring_prerequisites_verified": result.monitoring_ready}
            continue
        # Refresh the four allowed rows only, and compare after the original flush.
        expected = {name:getattr(item,name) for name in _MONITOR_ACTIVATION_COLUMNS}
        session.refresh(item)
        actual = {name:getattr(item,name) for name in _MONITOR_ACTIVATION_COLUMNS}
        for name in ("activated_at","onboarding_ready_at"):
            for cells in (expected,actual):
                value = cells[name]
                if value is not None and value.tzinfo is None:
                    cells[name] = value.replace(tzinfo=UTC)
        if actual != expected or item.production_eligible:
            raise ValueError("existing_monitoring_activation_readback_mismatch")
        report[ticker] = {"status": "ACTIVE_MONITORING_ONLY",
            "first_eligible_session": item.first_eligible_session.isoformat(),
            "activated_at": actual["activated_at"].isoformat(), "decision_ready": False,
            "production_eligible": False}
    return report


def deactivate_onboarding(item: WatchlistItem) -> None:
    item.monitoring_requested = False
    item.active = False
    item.production_eligible = False
    item.onboarding_state = OnboardingState.INACTIVE


def canonical_registration_eligibility(*, ticker, item, security, thesis, company, cutoff,
                                     execution=None, regular_assignment=None, monitoring_only=False):
    """One monitoring predicate, independent of cohort size and delivery mode.

    This is the union of the existing universe, local identity/Thesis and
    prospective activation checks. Source/provider and economic grants remain
    separate downstream checks; no database or network access occurs here.
    """
    from app.services.market_session import US_EXCHANGES, KR_EXCHANGES
    from app.services.security_identity_service import resolve_security_identity, IDENTITY_CONFLICT
    from app.services.unified_snapshot_contract import digest
    if cutoff.utcoffset() is None:
        raise ValueError('canonical_registration_aware_cutoff_required')
    def available(value):
        return value is not None and value.replace(tzinfo=value.tzinfo or UTC) <= cutoff
    present=dict(watchlist=item is not None,securitymaster=security is not None,
        active_investmentthesis=thesis is not None and thesis.status=='active',company=company is not None)
    market=market_scope_for_security(ticker,item.exchange or (security.exchange if security else None)) if item else None
    flags={}; reasons=[]
    def check(name, ok, reason):
        flags[name]=bool(ok)
        if not ok:reasons.append(reason)
    check('watchlist_present',present['watchlist'],'MISSING_WATCHLIST')
    if item:
        check('monitoring_requested',item.monitoring_requested is True,'MONITORING_NOT_REQUESTED')
        check('active',item.active is True,'INACTIVE_MONITORING')
        check('onboarding_active',item.onboarding_state==OnboardingState.ACTIVE,'ONBOARDING_NOT_ACTIVE')
        if item.production_eligible is True or monitoring_only is not True:
            check('production_eligible',item.production_eligible is True,'PRODUCTION_NOT_ELIGIBLE')
        else:
            readiness = _json_dict(item.onboarding_readiness)
            monitor_pass = (readiness.get('monitoring_ready') is True
                and readiness.get('ticker') == ticker and readiness.get('market') == market
                and readiness.get('blocking_requirements') == [OnboardingRequirement.DECISION_READINESS]
                and readiness.get('completed_requirements') ==
                    [r.value for r in OnboardingRequirement if r != OnboardingRequirement.DECISION_READINESS])
            if monitor_pass:
                from app.services.production_source_context import POLICY
                monitor_pass = bool(evaluate_source_intake(item, security, company, thesis,
                    cutoff=cutoff, policy=POLICY)['registered_source_intake_eligible'])
                explicit = _json_dict(item.onboarding_initial_evidence)
                try:
                    evidence_at = datetime.fromisoformat(str(explicit.get('as_of')))
                except ValueError:
                    evidence_at = None
                monitor_pass = bool(monitor_pass and explicit.get('market') == market
                    and available(evidence_at) and evidence_at.utcoffset() is not None
                    and item.first_eligible_session is not None
                    and validate_initial_evidence(explicit, ticker=ticker,
                        thesis_version=thesis.version if thesis else 0)[0])
            if not monitor_pass:
                # A validated canonical research or existing active membership can
                # establish SOURCE membership without fabricating a legacy decision.
                from app.services.monitoring_membership import membership_valid
                from app.services.production_source_context import POLICY
                monitor_pass = membership_valid(item, security, thesis, company, cutoff=cutoff,
                    policy=POLICY, intake=evaluate_source_intake)
            check('monitoring_eligible',monitor_pass,'MONITORING_EVIDENCE_NOT_ELIGIBLE')
        check('activation_present',item.activated_at is not None,'MISSING_ACTIVATION_TIME')
        check('activation_available',item.activated_at is None or available(item.activated_at),'ACTIVATED_AFTER_CUTOFF')
        check('registration_available',available(item.created_at),'REGISTRATION_AFTER_CUTOFF')
        first_reached = item.first_eligible_session is None or item.first_eligible_session<=cutoff.astimezone(ZoneInfo('Asia/Seoul')).date()
        if not first_reached and execution is not None and item.production_eligible is True:
            from app.services.vnext_one_shot_schedule import validate_manual_timing
            from app.services.onboarding_reconciler_service import _next_cycle_date
            validate_manual_timing(execution, cutoff=cutoff)
            proof=regular_assignment or {}
            activation=(item.activated_at.replace(tzinfo=UTC) if item.activated_at is not None
                and item.activated_at.tzinfo is None else item.activated_at)
            hashes={r.__tablename__:digest(r.model_dump(mode='json')) for r in (item,security,thesis,company) if r}
            first_reached=bool(activation and proof.get('assignment_kind')=='REGULAR_BATCH'
                and proof.get('record_hashes')==hashes
                and proof.get('writer')=='resume_onboarding_subject'
                and proof.get('explicit_first_session') is None
                and proof.get('writer_result',{}).get('active') is True
                and proof.get('writer_result',{}).get('production_eligible') is True
                and proof.get('writer_result',{}).get('first_eligible_session')==str(item.first_eligible_session)
                and item.first_eligible_session==_next_cycle_date(market,activation))
        check('first_session_reached',first_reached,'FIRST_ELIGIBLE_SESSION_NOT_REACHED')
    check('security_present',present['securitymaster'],'MISSING_SECURITY_IDENTITY')
    if item and security:
        ready,_,_= _security_readiness(item,security,market)
        check('security_required_fields',ready,'INVALID_SECURITY_IDENTITY')
        aliases={'NYSEARCA':'NYSE ARCA','ARCA':'NYSE ARCA'}
        exchanges=[' '.join(str(v or '').upper().replace('_',' ').split()) for v in (item.exchange,security.exchange)]
        venues=US_EXCHANGES if market=='us' else KR_EXCHANGES if market=='kr' else ()
        canonical={aliases.get(v,v) for v in exchanges}
        check('market_agrees',all(v in venues for v in exchanges) and
            (len(canonical)==1 or market=='kr' and 'KRX' in canonical),'MARKET_CLASSIFICATION_MISMATCH')
        check('identity_nonconflicting',resolve_security_identity(company_name=item.company_name,
            watchlist_item=item if monitoring_only is True and not item.production_eligible else None,
            security_master=security)['identity_state']!=IDENTITY_CONFLICT,'SECURITY_IDENTITY_CONFLICT')
        check('identity_available',available(security.updated_at),'SECURITY_IDENTITY_AFTER_CUTOFF')
    check('active_thesis_present',present['active_investmentthesis'],'MISSING_ACTIVE_THESIS')
    if thesis:
        check('thesis_nonempty',bool(thesis.core_thesis.strip()),'EMPTY_ACTIVE_THESIS')
        check('thesis_available',available(thesis.created_at),'THESIS_AFTER_CUTOFF')
        check('thesis_subject_agrees',thesis.ticker==ticker,'THESIS_SUBJECT_MISMATCH')
    if company:
        check('company_available',available(company.created_at),'BUSINESS_METADATA_AFTER_CUTOFF')
    rows={'watchlistitem':item,'securitymaster':security,'investmentthesis':thesis,'company':company}
    return dict(contract='canonical-monitoring-registration-v1',ticker=ticker,detected_market=market,
        row_present=present,flags=flags,canonical_eligible=not reasons,excluded_reasons=sorted(set(reasons)),
        cutoff=cutoff.astimezone(UTC).isoformat(),
        activated_at=item.activated_at.isoformat() if item and item.activated_at else None,
        first_eligible_session=str(item.first_eligible_session) if item and item.first_eligible_session else None,
        original_record_hashes={n:digest(r.model_dump(mode='json')) if r else None for n,r in rows.items()})


def production_universe_snapshot(
    session: Session,
    market: Literal["kr", "us", "all"],
    *,
    cutoff: datetime,
    session_key: str,
    execution=None,
    regular_assignments=None,
    monitoring_only: bool = False,
) -> ProductionUniverseSnapshot:
    cutoff_utc = (
        cutoff.replace(tzinfo=UTC) if cutoff.tzinfo is None else cutoff.astimezone(UTC)
    )
    items = list(session.exec(select(WatchlistItem).order_by(WatchlistItem.ticker)).all())
    eligible: list[WatchlistItem] = []
    excluded: list[dict[str, object]] = []
    audits = []
    for item in items:
        security = session.exec(
            select(SecurityMaster).where(SecurityMaster.ticker == item.ticker)
        ).first()
        item_market = market_scope_for_security(
            item.ticker,
            item.exchange or (security.exchange if security else None),
        )
        if market != "all" and item_market != market:
            continue
        result=canonical_registration_eligibility(ticker=item.ticker,item=item,security=security,
            thesis=_latest_thesis(session,item.ticker),company=session.exec(select(Company).where(
                Company.ticker==item.ticker)).first(),cutoff=cutoff_utc,
            execution=execution,regular_assignment=(regular_assignments or {}).get(item.ticker),
            monitoring_only=monitoring_only)
        audits.append(result)
        legacy={'INACTIVE_MONITORING':'monitoring_not_active','ONBOARDING_NOT_ACTIVE':'onboarding_not_active',
            'PRODUCTION_NOT_ELIGIBLE':'production_not_eligible','MONITORING_NOT_REQUESTED':'monitoring_not_requested',
            'ACTIVATED_AFTER_CUTOFF':'activated_after_packet_cutoff','FIRST_ELIGIBLE_SESSION_NOT_REACHED':'first_eligible_session_not_reached'}
        reasons=[legacy.get(r,r) for r in result['excluded_reasons']]
        if reasons:
            excluded.append(
                {
                    "ticker": item.ticker,
                    "market": item_market,
                    "onboarding_state": item.onboarding_state,
                    "reasons": reasons,
                }
            )
        else:
            eligible.append(item)
    return ProductionUniverseSnapshot(
        market=market,
        session=session_key,
        cutoff=cutoff_utc,
        eligible_items=tuple(eligible),
        excluded_subjects=tuple(excluded),
        eligibility_audit=tuple(audits),
    )
