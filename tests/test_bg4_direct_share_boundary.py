"""Synthetic direct-share boundary cases; no archived authority is reissued."""

from copy import deepcopy
from dataclasses import replace
import json

import pytest

from app.services.official_security_identity_service import OfficialSecurityIdentityEvidence
from app.services.provider_native_valuation_snapshot import (
    derive_forward_snapshot,
    derive_provider_snapshots,
)
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded
from tests.rev28_native_fixtures import native_input, security


RUN = "fictional-snapshot"


def direct_input(*, exchange="NYSE", cover=False, **changes):
    sec = dict(
        security("XYZ"),
        exchange=exchange,
        canonical_security_id=exchange + ":XYZ",
        canonical_company_id="CIK:0000001234",
        security_type="ordinary_shares",
        issuer_type="foreign_us_reporting",
        adr_ratio=None,
    ) | changes
    inputs = native_input(sec)
    identity = inputs["identity_inputs"]
    if cover:
        evidence = OfficialSecurityIdentityEvidence.from_payload(identity["official_identity"])
        evidence = replace(evidence, security_title="Registered Shares, $0.01 par value per share",
                           security_type="ordinary_shares", issuer_type="foreign_us_reporting")
        set_cover(inputs, evidence)
    else:
        identity.update(official_identity={}, official_identity_sha256=None)
    return sec, inputs


def set_cover(inputs, evidence):
    payload = evidence.to_payload()
    inputs["identity_inputs"].update(official_identity=payload, official_identity_sha256=digest(payload))


def set_observed_body(part, **changes):
    """Produce a different internally bound fictional observation, not tampering."""
    body = json.loads(part["raw"])
    body.update(changes)
    part["raw"] = encoded(body)
    part["receipt"]["source_sha256"] = sha256_bytes(part["raw"])


def snapshots(sec, inputs):
    return derive_provider_snapshots(inputs, security=sec, run_id=RUN) + (
        derive_forward_snapshot(inputs, security=sec, run_id=RUN),
    )


@pytest.mark.parametrize("exchange,observed", [
    ("NYSE", "NEW YORK STOCK EXCHANGE, INC."),
    ("NASDAQ", "NASDAQ GLOBAL SELECT MARKET"),
])
@pytest.mark.parametrize("cover", [False, True], ids=["admitted-only", "supporting-cover"])
def test_direct_share_exchange_alias_and_cover_optional(exchange, observed, cover):
    sec, inputs = direct_input(exchange=exchange, cover=cover)
    set_observed_body(inputs["identity_inputs"]["profile"], exchange=observed)
    rows = snapshots(sec, inputs)
    assert [(r.metric, r.value) for r in rows] == [("PER", 12.3), ("PBR", 1.5), ("FORWARD_PE", 7)]
    assert all(r.display_eligible and r.security_identity_receipt["status"] == "QUALIFIED_EXACT_SECURITY"
               for r in rows)
    assert all(r.underlying_denominator_period is None and not r.same_session_recomputation for r in rows)
    assert all(r.security_identity_receipt["official_identity_present"] is cover for r in rows)


@pytest.mark.parametrize("ratio", [0, 0.0, False, "", 1.0], ids=["zero-int", "zero-float", "false", "empty", "positive"])
def test_present_conversion_ratio_is_not_absence(ratio):
    sec, inputs = direct_input(adr_ratio=ratio)
    assert all(not row.display_eligible and row.value is None for row in snapshots(sec, inputs))


@pytest.mark.parametrize("derive", [derive_provider_snapshots, derive_forward_snapshot], ids=["per-pbr", "forward"])
def test_different_valid_cik_cannot_reuse_original_security_receipts(derive):
    sec, inputs = direct_input()
    original = deepcopy(inputs)
    different = dict(sec, cik="0000005678", canonical_company_id="CIK:0000005678")
    with pytest.raises(ValueError, match="^native_snapshot_source_receipt_mismatch$"):
        derive(inputs, security=different, run_id=RUN)
    assert inputs == original
    assert inputs["receipt"]["security_sha256"] == digest(sec)


@pytest.mark.parametrize("changes", [
    {"cik": "0000005678"},
    {"share_class": "Class B"},
    {"issuer_type": "foreign_private_issuer"},
    {"security_title": "Certificates for Registered Shares"},
    {"ticker": "OTHER"},
    {"exchange": "NASDAQ"},
    {"adr_ratio": 0.0},
], ids=["cik", "class", "issuer", "certificate-title", "ticker", "exchange", "zero-ratio"])
def test_conflicting_supporting_cover_never_overrides_admitted_direct_share(changes):
    sec, inputs = direct_input(cover=True)
    evidence = OfficialSecurityIdentityEvidence.from_payload(inputs["identity_inputs"]["official_identity"])
    set_cover(inputs, replace(evidence, **changes))
    for row in snapshots(sec, inputs):
        assert not row.display_eligible and row.value is None
        assert "UNAVAILABLE_SECURITY_IDENTITY" in row.security_identity_receipt["reasons"]


@pytest.mark.parametrize("part,changes", [
    ("profile", {"ticker": "OTHER"}),
    ("profile", {"currency": "CHF"}),
    ("profile", {"exchange": "NASDAQ"}),
    ("metric", {"symbol": "OTHER"}),
], ids=["profile-ticker", "profile-currency", "profile-exchange", "metric-symbol"])
def test_admitted_sec_identity_does_not_override_conflicting_provider_observation(part, changes):
    sec, inputs = direct_input()
    set_observed_body(inputs if part == "metric" else inputs["identity_inputs"]["profile"], **changes)
    assert all(not row.display_eligible and row.value is None for row in snapshots(sec, inputs))

