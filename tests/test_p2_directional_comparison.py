"""P2 safety: richer financial context must not silently mint direction authority.

The existing comparison owners and stored receipts remain unchanged. These tests
intentionally do not provision a new owner for ordinary net income, owners' income,
operating cash flow or margin comparison.
"""

from copy import deepcopy
from datetime import date
import json

import pytest

from app.services.cross_market_decision_engine_service import _compact
from app.services.financial_observation_quality_service import digest
from app.services.sec_bank_reported_comparison import attach
from app.services.bounded_financial_acquisition import sec_base
from app.services.sec_business_field_quality_service import reported_comparison_quality
from app.services.sec_financial_snapshot_service import _companyfacts_snapshots
from scripts import m12ds_r3_policy as policy
from scripts.m12dr_financial_source_authority import (
    FAMILY, CONTRACT as COMPARISON_CONTRACT, build_source_authority, source_quality, comparative_facts,
)

from test_financial_observation_quality import snapshots, evaluate, authority_inputs
from test_sec_bank_reported_comparison import fixture as bank_fixture


def comparable_income_source():
    basis = dict(period_type="QTD", currency="USD", unit="currency",
                 entity_scope="issuer", statement_basis="CFS")
    fields = dict(metric="operating_income", current_value=5, prior_comparable_value=10,
                  comparison_type="YOY",
                  current_period=dict(start="2026-04-01", end="2026-06-30", **basis),
                  prior_period=dict(start="2025-04-01", end="2025-06-30", **basis))
    rows = [dict(ref_id="source:business", category="earnings",
                 statement=json.dumps(fields), as_of="2026-06-30")]
    authority = {"authority_records": [dict(ref_id=rows[0]["ref_id"], authority_state="RESOLVED",
                                            allowed_uses=["OVERALL_DIRECTION", "CONTEXT"])]}
    return rows, authority


def test_dart_usable_net_income_does_not_change_legacy_comparison_receipt():
    formal, preliminary = snapshots()
    original = deepcopy((formal.model_dump(mode="json"), preliminary.model_dump(mode="json")))
    quality = evaluate(formal, preliminary)
    assert quality["status"] == "PASS"
    assert quality["fields"]["current.net_income"]["state"] in {"verified_usable", "caution_usable"}
    # Prior net income can be separately qualified without providing a comparison owner.
    assert quality["fields"]["comparison.net_income"]["state"] in {"verified_usable", "caution_usable"}
    assert {row["metric"] for row in quality["comparative_observations"]} == {
        "revenue", "operating_income",
    }
    assert all(not f["valuation_or_recurring_profit_eligible"] for f in quality["fields"].values()
               if "valuation_or_recurring_profit_eligible" in f)
    assert quality == evaluate(formal, preliminary)
    assert quality["receipt_sha256"] == digest({k: v for k, v in quality.items() if k != "receipt_sha256"})
    assert original == (formal.model_dump(mode="json"), preliminary.model_dump(mode="json"))
    inputs = authority_inputs()
    replayed_quality = source_quality(inputs["quality_bundles"]["FICTIVE"])
    assert replayed_quality == source_quality(inputs["quality_bundles"]["FICTIVE"])
    assert replayed_quality["receipt_sha256"] == digest({
        k: v for k, v in replayed_quality.items() if k != "receipt_sha256"})
    assert {fact["fields"]["metric"] for fact in comparative_facts(
        replayed_quality, ticker="FICTIVE", issuer_id="DART:12345678",
    )} == {"revenue", "operating_income"}
    records = build_source_authority(**inputs)["authority"]["authority_records"]
    assert len(records) == 2
    assert all("OVERALL_DIRECTION" in r["allowed_uses"] for r in records)
    assert all(not ({"VALUATION", "PASS_A_VALUATION_TIER", "ENTRY"} & set(r["allowed_uses"])) for r in records)


def test_sec_bank_owner_keeps_specific_metric_and_does_not_promote_net_income():
    plan, filing, _prior, payload, primary = bank_fixture()
    assert "NetIncomeLoss" in payload["facts"]["us-gaap"]
    rows = _companyfacts_snapshots(payload, plan["ticker"])
    attach(rows, payload, companyfacts_raw=json.dumps(payload).encode(),
           documents=[dict(filing=filing, raw=primary, url=sec_base(plan, filing) + filing["primaryDocument"])],
           plan=plan)
    current, previous = sorted(rows, key=lambda row: row.financial_period_end, reverse=True)[:2]
    before = deepcopy((current.model_dump(mode="json"), previous.model_dump(mode="json")))
    quality = reported_comparison_quality(
        formal=current, comparison=previous, ticker=plan["ticker"], cutoff=date(2026, 12, 23))
    assert quality["status"] == "PASS"
    assert {row["metric"] for row in quality["comparative_observations"]} == {"bank_net_revenue"}
    assert not any(row.get("metric") == "net_income" for row in quality["comparative_observations"])
    assert quality == reported_comparison_quality(
        formal=current, comparison=previous, ticker=plan["ticker"], cutoff=date(2026, 12, 23))
    assert before == (current.model_dump(mode="json"), previous.model_dump(mode="json"))


@pytest.mark.parametrize("metric", ["net_income", "owners_parent_net_income", "operating_cash_flow",
                                    "operating_margin_pct"])
@pytest.mark.parametrize("grant_generic", [False, True])
def test_contextual_deterioration_does_not_create_directional_entitlement(metric, grant_generic):
    rows, authority = comparable_income_source()
    context = deepcopy(rows[0])
    context["ref_id"] = "source:context:" + metric
    fields = json.loads(context["statement"])
    fields["metric"] = metric
    fields["current_value"] = -15
    fields["prior_comparable_value"] = 20
    context["statement"] = json.dumps(fields)
    record = dict(ref_id=context["ref_id"], authority_state="RESOLVED",
                  allowed_uses=["CONTEXT", "OVERALL_DIRECTION"] if grant_generic else ["CONTEXT"],
                  prohibited_uses=[] if grant_generic else ["OVERALL_DIRECTION"],
                  financial_direction_eligibility={"direction_eligible": grant_generic})
    baseline = policy.observations(rows, authority)
    assert len(baseline) == 1
    extended_rows = [*rows, context]
    extended_authority = {"authority_records": [*authority["authority_records"], record]}
    assert policy.observations(extended_rows, extended_authority) == baseline
    # A genuinely adverse contextual fact is not a source-owned directional
    # proposition, even if the caller accidentally sets a generic permission.
    invented = {"effect": policy.Effect.DETERIORATION, "text": "Cash conversion weakened.",
                "materiality": "ACTIVE_MATERIAL_RISK", "evidence_refs": [context["ref_id"]],
                "observation_ids": ["observed-proposition:unowned"]}
    with pytest.raises(ValueError, match="severity_observation_mismatch"):
        policy.materialize_core("FICTIONAL", {"claims": [invented]}, extended_rows, extended_authority)
    # Nor may the model borrow a valid observation id from a different metric.
    borrowed = {**invented, "observation_ids": list(baseline)}
    with pytest.raises(ValueError, match="direction_exact_observation_parent_mismatch"):
        policy.materialize_core("FICTIONAL", {"claims": [borrowed]}, extended_rows, extended_authority)


def test_p14_bank_comparison_stays_exact_and_no_automatic_impairment():
    fields = dict(metric="bank_net_revenue", current_value=90, prior_comparable_value=120,
                  period_type="single_quarter", period_end="2026-09-30")
    ref = "canonical:earnings_comparison:BANKFIX:bank"
    rows = [dict(ref_id=ref, category="earnings", label="earnings_comparison",
                 statement=_compact(fields), as_of="2026-09-30")]
    bindings = {ref: dict(fields=fields, fact_sha256="a" * 64)}
    record = dict(ref_id=ref, source_family=FAMILY, authority_basis=COMPARISON_CONTRACT,
                  source_scope="exact_comparative_issuer_business_no_valuation", authority_state="RESOLVED",
                  allowed_uses=["OVERALL_DIRECTION", "CONTEXT"], prohibited_uses=[])
    authority = {"authority_records": [record]}
    obs, = policy.observations(rows, authority, bindings).values()
    assert obs["effect"] == policy.Effect.DETERIORATION
    assert obs["metric"] == "bank_net_revenue"
    assert not obs["persistence_verified"] and not obs["impairment_realized"]
    # Source-only comparison grants neither impairment nor recurring earnings use.
    raw = {"claims": [{"effect": policy.Effect.DETERIORATION, "text": "Bank revenue contracted.",
                       "evidence_refs": [ref], "observation_ids": [obs["observation_id"]],
                       "materiality": "PERSISTENT_OR_IMPAIRED"}]}
    with pytest.raises(ValueError, match="unverified_persistent_or_impaired_claim"):
        policy.materialize_core("BANKFIX", raw, rows, authority, bindings)
    for broken in (
        {**record, "authority_basis": "unverified"},
        {**record, "prohibited_uses": ["OVERALL_DIRECTION"]},
        {**record, "source_scope": "ordinary_context"},
    ):
        assert not policy.observations(rows, {"authority_records": [broken]}, bindings)
    assert not policy.observations(rows, authority)
