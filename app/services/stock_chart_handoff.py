"""Offline ingress for dated external research references."""
from __future__ import annotations

import argparse
from datetime import date, datetime
import json
from pathlib import Path
import re
import stat
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select

from app.models.security import SecurityMaster
from app.services.research_artifact_budget import plain_path
from app.services.research_stock_transport_limits import (
    STOCK_EXPORT_BYTES, STOCK_RECEIPT_BYTES, validate_stock_receipt_size,
)
from app.services.security_identity_service import (
    TIER_A_AUTHORITATIVE, TIER_B_DETERMINISTIC_REFERENCE, identity_source_tier,
)
from app.services.unified_run_artifacts import durable_json, load_json, sha256_bytes
from app.services.unified_snapshot_contract import encoded

VERSION = "SS_TO_TM_TECHNICAL_V1"
PRICE_BASIS = "INPUT_DAILY_CLOSE_NOT_LIVE_QUOTE"
MAX_BYTES = 128 * 1024  # Existing inline MCP and HTTP request limit.
MAX_EXPORT_BYTES = STOCK_EXPORT_BYTES  # Bounded, losslessly assembled stored Export.
PERIODS = ("daily", "weekly", "monthly")
SCORES = ("technical_score", "entry_score", "risk_score", "liquidity_score",
          "supply_demand_score", "overheat_score")
UNVERIFIED = {"NOT_VERIFIED", "UNVERIFIED", "NOT_EXPOSED", None}

Text = Annotated[str, Field(min_length=1, max_length=200)]
Number = Annotated[float, Field(allow_inf_nan=False)]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Origin(Closed):
    kind: Literal["SCREENING_SNAPSHOT", "USER_SYMBOL_QUERY"]
    user_requested: bool


class Instrument(Closed):
    symbol: str
    name: Text | None
    market: Literal["KR", "US"]
    exchange: Text | None
    source_stable_id: Text | None
    thesis_security_id: Text | None
    currency: Literal["KRW", "USD"]


class Source(Closed):
    snapshot_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")] | None
    analysis_id: Annotated[str, Field(pattern=r"^symbol-r14-[a-f0-9]{32}$")] | None
    bar_as_of_label: str
    generated_at: str | None
    provider: Text | None
    source_kind: Text | None
    price_basis: Literal["INPUT_DAILY_CLOSE_NOT_LIVE_QUOTE"]
    tool_schema: Literal["SS_CHART_MCP_R13_V1", "SS_CHART_MCP_R14_V1"]


class Decision(Closed):
    status: Text
    grade: Literal["A", "B", "C", "D", "X"] | None
    rank: Annotated[float, Field(ge=1, multiple_of=1, allow_inf_nan=False)] | None
    rank_scope: Literal["SNAPSHOT_CHART_UNIVERSE"] | None
    setup: Text | None
    entry_state: Text | None
    entry_review_eligible: bool | None
    scores: dict[str, Number | None] | None
    policy_revision: Text | None
    decision_fingerprint: Text | None


class Evidence(Closed):
    evidence_id: Text
    kind: Literal["summary", "structure_facts", "price_window", "sensitivity"]
    symbol: str
    market: Literal["KR", "US"]
    bar_as_of_label: str
    timeframe: Literal["daily", "weekly", "monthly", "multiple"]
    currency: Literal["KRW", "USD"]
    source_reference: dict
    data: dict


class Interpretation(Closed):
    actor: Text
    text: str | None
    evidence_ids: list[Text]


class Quality(Closed):
    bar_completion: Literal["NOT_VERIFIED"]
    source_authenticity_status: Literal["NOT_CERTIFIED"]
    missing: list[Text]


class Close(Closed):
    value: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    bar_as_of_label: str
    currency: Literal["KRW", "USD"]
    timeframe: Literal["daily"]
    evidence_id: Text
    basis: Literal["INPUT_DAILY_CLOSE_NOT_LIVE_QUOTE"]


class Observations(Closed):
    reference_close: Close | None
    timeframes: dict[Literal["daily", "weekly", "monthly"], dict]
    flow: dict | None
    structure_events: list[dict]
    risk_reference: dict | None


class Handoff(Closed):
    contract_version: Literal["SS_TO_TM_TECHNICAL_V1"]
    origin: Origin
    instrument: Instrument
    source: Source
    observations: Observations
    code_decision: Decision
    analyst_interpretation: Interpretation
    evidence: Annotated[list[Evidence], Field(min_length=1)]
    quality: Quality


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _date(value):
    _require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), "invalid_bar_label")
    return date.fromisoformat(value)


def _exact(actual, expected, reason):
    # JSON comparison also distinguishes boolean claims from equivalent integers.
    _require(encoded(actual) == encoded(expected), reason)


def _same_instrument(payload: Handoff, summary: Evidence, *, snapshot):
    instrument, source, data = payload.instrument, payload.source, summary.data
    if snapshot:
        row = data["code_evidence"]
        _require((instrument.symbol, instrument.name) == (row["code"], row.get("name"))
                 and instrument.source_stable_id is None and instrument.exchange is None,
                 "snapshot_instrument_mismatch")
        _require(source.generated_at is None and source.provider is None, "snapshot_generated_at_or_provider_not_exposed")
        daily_basis = next((row for row in data["input_basis"] if row["kind"] == "daily"), {})
        _require(source.source_kind == daily_basis.get("source_kind")
                 and (not daily_basis or daily_basis.get("last_input_bar_label") == row["daily_as_of"]),
                 "snapshot_daily_source_mismatch")
        return row, row["daily_as_of"], row["close"]
    inst = data["instrument"]
    _require((instrument.symbol, instrument.market, instrument.name, instrument.exchange, instrument.source_stable_id)
             == (inst["symbol"], inst["market"], inst.get("name"), inst.get("exchange"), inst.get("stable_id"))
             and (source.provider, instrument.currency, source.generated_at)
             == (data["provider"], data["currency"], data["generated_at"]),
             "symbol_source_instrument_mismatch")
    _require(data["schema"] == "SS_SYMBOL_CHART_R14_V1", "unsupported_symbol_source")
    generated_at = datetime.fromisoformat(source.generated_at)
    _require(generated_at.utcoffset() is not None, "source_generation_time_requires_timezone")
    row = data["latest"]["daily"]
    _require(_date(row["date"]) <= generated_at.date(), "bar_after_source_generation")
    return data["code_decision"], row["date"], row["close"]


def _check_periods(payload, summary, *, snapshot, cutoff):
    obs, inst = payload.observations, payload.instrument
    basis = ({row["kind"]: row for row in summary.data["input_basis"]} if snapshot
             else summary.data["history"])
    dates = {}
    _require(set(obs.timeframes) == set(PERIODS), "timeframe_slots_required")
    for tf, value in obs.timeframes.items():
        period = basis.get(tf)
        bar = None if snapshot else summary.data["latest"].get(tf)
        if period is None and bar is None:
            _require(not value, "timeframe_source_missing")
            dates[tf] = None
            continue
        day = period["last_input_bar_label"] if snapshot else (bar or {}).get("date")
        dates[tf] = day
        _require(day is None or _date(day) <= cutoff, "timeframe_after_daily_reference")
        completion = (period or {}).get("bar_completion", "NOT_EXPOSED")
        _require(completion in UNVERIFIED and (value.get("timeframe"), value.get("bar_as_of_label"),
                value.get("currency"), value.get("bar_completion"), value.get("evidence_id"))
                 == (tf, day, inst.currency, completion, summary.evidence_id), "timeframe_evidence_mismatch")
        keys = {"timeframe", "bar_as_of_label", "currency", "bar_completion", "evidence_id"}
        units = {"price": "CURRENCY", "volume": "shares", "returns_and_distances": "percent",
                 "volume_ratio": "ratio", "RSI14": "index_points"}
        if bar is not None:
            keys |= {"bar", "units"}
            _exact(value.get("bar"), bar, "timeframe_bar_mismatch")
            _require(summary.data["volume_unit"] == "shares" and
                     summary.data["trading_value_unit"] == "PROVIDER_NORMALIZED_NOT_FX_CONVERTED",
                     "unsupported_symbol_chart_units")
            units.update(volume=summary.data["volume_unit"], trading_value=summary.data["trading_value_unit"])
            _exact(value.get("units"), units, "timeframe_units_mismatch")
        elif snapshot and tf == "daily":
            keys |= {"metrics", "units"}
            raw = summary.data["code_evidence"]
            _exact(value.get("metrics"), {k: raw.get(k) for k in
                   ("avg_trading_value_20d", "rsi14", "macd_osc_20_40_9", "volume_ratio_20")},
                   "timeframe_metrics_mismatch")
            units.update(volume="NOT_EXPOSED", trading_value="PROVIDER_NORMALIZED_NOT_CERTIFIED")
            _exact(value.get("units"), units, "timeframe_units_mismatch")
        _require(set(value) == keys, "unsupported_timeframe_fields")
    return dates


def _check_decision(raw, decision, *, snapshot):
    scores = {key: raw[key] for key in SCORES if key in raw}
    rank = raw.get("chart_rank") if snapshot else None
    expected = Decision.model_validate({
        "status": "STORED_CHART_CODE_EVALUATION" if snapshot else raw["status"],
        "grade": raw.get("technical_candidate_grade", raw.get("grade")),
        "rank": rank, "rank_scope": "SNAPSHOT_CHART_UNIVERSE" if rank is not None else None,
        "setup": raw.get("chart_setup"), "entry_state": raw.get("entry_state"),
        "entry_review_eligible": raw.get("entry_review_eligible"), "scores": scores or None,
        "policy_revision": raw.get("policy_revision"), "decision_fingerprint": raw.get("chart_decision_fingerprint"),
    })
    _require(decision == expected, "code_decision_differs_from_source")
    allowed_statuses = {"STORED_CHART_CODE_EVALUATION", "CANONICAL_KR_CHART_POLICY_SINGLE_SYMBOL",
                        "SINGLE_SYMBOL_STRUCTURE_REVIEW_NOT_BATCH_RANK", "NOT_EVALUATED_FOR_MARKET"}
    _require(decision.status in allowed_statuses, "unrecognized_chart_code_status")
    if snapshot or decision.grade is not None:
        _require(decision.policy_revision is not None and decision.decision_fingerprint is not None
                 and re.fullmatch(r"[a-f0-9]{64}", decision.decision_fingerprint),
                 "code_decision_provenance_required")
    if not snapshot:
        _require(raw.get("rank") is None, "user_query_cannot_carry_snapshot_rank")


def _snapshot_detail_axis(payload, summary, item, dates, period):
    """Bind the native sidecar shape to its existing bundle and input basis."""
    source = item.data["source"]
    facts_hash = item.data["facts_hash"]
    basis_hash = summary.data["input_basis_hash"]
    _require(isinstance(facts_hash, str) and re.fullmatch(r"[a-f0-9]{64}", facts_hash)
             and isinstance(basis_hash, str) and re.fullmatch(r"[a-f0-9]{64}", basis_hash)
             and source["input_basis_hash"] == basis_hash
             and all(other.data.get("facts_hash") == facts_hash for other in payload.evidence
                     if other.kind != "summary"), "snapshot_detail_bundle_mismatch")
    _require(period in PERIODS and dates.get(period) is not None, "snapshot_detail_axis_mismatch")
    axis = source["timeframe_status"][period]
    _require(axis["status"] == "OBSERVED" and axis["last_input_bar_label"] == dates[period]
             and axis["bar_completion"] in UNVERIFIED, "snapshot_detail_axis_mismatch")
    return axis


def _check_details(payload, summary, dates, *, snapshot):
    source, inst = payload.source, payload.instrument
    observed, ids = [], set()
    for item in payload.evidence:
        ref, tf, kind = item.source_reference, item.timeframe, item.kind
        _require((item.symbol, item.market, item.currency) == (inst.symbol, inst.market, inst.currency),
                 "evidence_instrument_mismatch")
        _require(item.evidence_id not in ids and (kind != "summary" or item is summary), "duplicate_evidence_id_or_summary")
        ids.add(item.evidence_id)
        if snapshot:
            prefix = f"{source.snapshot_id}/{inst.symbol}"
            _require(item.evidence_id == ref.get("evidence_id") == f"{prefix}/{kind}"
                     and ref.get("snapshot_id") == source.snapshot_id
                     and tf == ("daily" if kind == "summary" else "multiple")
                     and all(ref.get(k) == summary.source_reference.get(k) for k in ("registry_hash", "file_sha256")),
                     "snapshot_evidence_reference_mismatch")
            _require(item.bar_as_of_label == source.bar_as_of_label, "snapshot_evidence_date_mismatch")
            if kind == "summary":
                _require(set(item.data) == {"code_evidence", "input_basis", "input_basis_hash", "integrity"},
                         "snapshot_summary_scope_invalid")
            else:
                _require(set(item.data) == {"facts_hash", "source", "decision_reference", kind}
                         and item.data["decision_reference"] == payload.code_decision.decision_fingerprint,
                         "snapshot_detail_decision_mismatch")
        else:
            locator = f"{source.analysis_id}/{tf}/{kind}"
            if kind == "price_window":
                _require(set(item.data) == {"offset", "total", "rows", "next_offset"}
                         and type(item.data["offset"]) is int and item.data["offset"] >= 0,
                         "symbol_price_window_scope_invalid")
                locator += f"/{item.data['offset']}"
            elif kind == "summary":
                fields = {"schema", "instrument", "generated_at", "provider", "currency", "volume_unit",
                          "trading_value_unit", "code_decision", "limitations", "latest", "history", "supply_demand"}
                accounting = {"request_id", "broker_HTTP_request_count"}
                _require(set(item.data) in (fields, fields | accounting), "symbol_summary_scope_invalid")
                if accounting <= item.data.keys():
                    request_id, calls = item.data["request_id"], item.data["broker_HTTP_request_count"]
                    _require(isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", request_id)
                             and type(calls) is int and calls >= 0, "symbol_summary_accounting_invalid")
            else:
                _require(set(item.data) == {kind}, "symbol_detail_scope_invalid")
            _require(tf in PERIODS and item.evidence_id == locator and ref == summary.source_reference
                     and ref.get("analysis_id") == source.analysis_id and isinstance(ref.get("input_hash"), str)
                     and re.fullmatch(r"[a-f0-9]{64}", ref["input_hash"]),
                     "symbol_evidence_reference_mismatch")
            _require(item.bar_as_of_label == dates[tf], "symbol_evidence_date_mismatch")
        if kind == "price_window":
            if snapshot:
                windows = {}
                for period, window in item.data[kind].items():
                    if isinstance(window, list):
                        # The native R13 sidecar keeps completion and row counts
                        # outside the price array. Do not rewrite the source.
                        axis = _snapshot_detail_axis(payload, summary, item, dates, period)
                        _require(bool(window) and type(axis["returned_price_rows"]) is int
                                 and len(window) == axis["returned_price_rows"]
                                 and window[-1]["date"] == dates[period], "snapshot_price_window_mismatch")
                        windows[period] = window
                    else:
                        _require(window["bar_completion"] in UNVERIFIED,
                                 "price_window_bar_completion_unverified")
                        windows[period] = window["rows"]
            else:
                windows = {tf: item.data["rows"]}
            for period, rows in windows.items():
                labels = [_date(row["date"]) for row in rows]
                _require(labels == sorted(set(labels)) and
                         (not labels or labels[-1] <= _date(dates[period])), "price_window_date_mismatch")
        if kind == "sensitivity" and snapshot:
            _require(item.data[kind]["actual_ohlc"]["date"] == dates["daily"], "sensitivity_date_mismatch")
        if kind == "structure_facts":
            for fact in item.data[kind]:
                period = fact["timeframe"] if snapshot else tf
                evidence_id = item.evidence_id
                if snapshot:
                    if "evidence_id" in fact:
                        evidence_id = fact["evidence_id"]
                        _require(isinstance(evidence_id, str) and evidence_id.startswith(f"{prefix}/{period}/")
                                 and evidence_id not in ids, "structure_source_id_mismatch")
                        ids.add(evidence_id)
                    else:
                        # Native facts have no per-row ID. The Stock V1 builder
                        # already references this exact, validated evidence item
                        # in structure_events. No generated child IDs or mutation.
                        _snapshot_detail_axis(payload, summary, item, dates, period)
                _require(fact.get("bar_completion") in UNVERIFIED, "structure_bar_completion_unverified")
                day = fact.get("current_bar_label")
                _require(day is None or day == dates[period], "structure_date_mismatch")
                for field in ("prior_above_label", "last_reclaim_label", "requested_anchor_label"):
                    label = fact.get(field)
                    _require(label is None or _date(label) <= _date(dates[period]), "structure_anchor_after_reference")
                _require(not (fact.get("continuous_support_observed") is True
                             and fact.get("intervening_below_observed") is True), "contradictory_support_observation")
                observed.append({**fact, "evidence_id": evidence_id, "timeframe": period,
                                 "currency": inst.currency, "distance_unit": "percent"})
    _exact(payload.observations.structure_events, observed, "structure_events_differ_from_source")
    return ids


def _validate(payload):
    try:
        handoff = Handoff.model_validate(payload)
        origin, inst, source, obs = handoff.origin, handoff.instrument, handoff.source, handoff.observations
        snapshot = origin.kind == "SCREENING_SNAPSHOT"
        cutoff = _date(source.bar_as_of_label)
        pattern = r"[0-9]{6}" if inst.market == "KR" else r"[A-Z][A-Z0-9]{0,9}(?:-[A-Z0-9]{1,3})?"
        _require(re.fullmatch(pattern, inst.symbol) and inst.currency == ("KRW" if inst.market == "KR" else "USD"),
                 "symbol_market_currency_mismatch")
        if snapshot:
            _require(not origin.user_requested and inst.market == "KR" and source.snapshot_id is not None
                     and source.analysis_id is None and source.tool_schema == "SS_CHART_MCP_R13_V1"
                     and source.source_kind in (None, "SAVED_NORMALIZED_INPUT_NOT_PROVIDER_RESPONSE", "NORMALIZER_OUTPUT"),
                     "invalid_snapshot_origin")
        else:
            _require(origin.user_requested and source.snapshot_id is None and source.analysis_id is not None
                     and source.tool_schema == "SS_CHART_MCP_R14_V1"
                     and source.source_kind == "NORMALIZED_SYMBOL_CHART_RESULT", "invalid_user_query_origin")
        summaries = [item for item in handoff.evidence if item.kind == "summary"]
        _require(len(summaries) == 1 and summaries[0].timeframe == "daily", "summary_evidence_required")
        summary = summaries[0]
        raw, day, value = _same_instrument(handoff, summary, snapshot=snapshot)
        _require(day == source.bar_as_of_label, "reference_date_differs_from_source")
        if value is None:
            _require(obs.reference_close is None, "reference_close_not_exposed")
        else:
            _require(type(value) in (int, float) and obs.reference_close is not None and obs.reference_close.value == value
                     and obs.reference_close.bar_as_of_label == day and obs.reference_close.currency == inst.currency
                     and obs.reference_close.evidence_id == summary.evidence_id, "reference_close_evidence_mismatch")
        _check_decision(raw, handoff.code_decision, snapshot=snapshot)
        if inst.market == "US":
            _require(obs.flow is None and handoff.code_decision.grade is None and handoff.code_decision.scores is None
                     and raw["status"] == "NOT_EVALUATED_FOR_MARKET"
                     and summary.data["supply_demand"]["status"] == "NOT_APPLICABLE", "us_flow_or_grade_not_applicable")
        else:
            fields = ("foreign_net_buy_qty_20", "institution_net_buy_qty_20", "individual_net_buy_qty_20",
                      "supply_demand_quality", "supply_demand_data_scope")
            flow = {k: raw.get(k) for k in fields} if snapshot else summary.data["supply_demand"]
            expected = None if all(v is None for v in flow.values()) else {
                "data": flow, "timeframe": "daily", "bar_as_of_label": day, "unit": "shares", "evidence_id": summary.evidence_id,
            }
            _exact(obs.flow, expected, "flow_evidence_mismatch")
        risk = raw.get("chart_review_context", {}).get("risk_distance_reference") if snapshot else None
        if risk is not None:
            risk = {**risk, "bar_as_of_label": day, "timeframe": "daily", "currency": inst.currency,
                    "distance_unit": "percent", "evidence_id": summary.evidence_id}
        _exact(obs.risk_reference, risk, "risk_reference_evidence_mismatch")
        dates = _check_periods(handoff, summary, snapshot=snapshot, cutoff=cutoff)
        ids = _check_details(handoff, summary, dates, snapshot=snapshot)
        interpretation = handoff.analyst_interpretation
        _require(set(interpretation.evidence_ids) <= ids, "interpretation_evidence_not_found")
        _require((interpretation.text is None and not interpretation.evidence_ids)
                 if interpretation.actor == "NONE" else bool(interpretation.text and interpretation.evidence_ids),
                 "interpretation_requires_separate_evidence")
        return handoff
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("required_stock_chart_evidence_missing_or_malformed") from exc


def security_master_lookup(session, symbol):
    """Exact lookup using a caller-provided offline or read-only session."""
    with session.no_autoflush:
        return session.exec(select(SecurityMaster).where(SecurityMaster.ticker == symbol)).one_or_none()


def _resolve_identity(instrument, lookup):
    row = lookup(instrument.symbol) if lookup else None
    if row is not None and identity_source_tier(row.identity_provider, row.identity_quality) in {
        TIER_A_AUTHORITATIVE, TIER_B_DETERMINISTIC_REFERENCE,
    }:
        venue = {"ND": "NASDAQ", "NY": "NYSE", "NA": "AMEX"}
        incoming = venue.get(instrument.exchange, instrument.exchange)
        known = venue.get(row.exchange, row.exchange)
        _require(row.ticker == instrument.symbol and
                 (known not in {"KRX", "KOSPI", "KOSDAQ", "KONEX"} or instrument.market == "KR") and
                 (known not in {"NYSE", "NASDAQ", "AMEX"} or instrument.market == "US") and
                 (not incoming or not known or incoming == known or
                  (instrument.market == "KR" and "KRX" in {incoming, known}
                   and {incoming, known} <= {"KRX", "KOSPI", "KOSDAQ", "KONEX"})) and
                 instrument.thesis_security_id in (None, row.canonical_security_id),
                 "security_master_identity_conflict")
        if known in {"KRX", "KOSPI", "KOSDAQ", "KONEX", "NYSE", "NASDAQ", "AMEX"}:
            return {"status": "RESOLVED", "thesis_security_id": row.canonical_security_id}
    _require(instrument.thesis_security_id is None, "unverified_thesis_security_id")
    return {"status": "IDENTITY_PENDING", "thesis_security_id": None}


def _receipt_name(handoff):
    source, instrument = handoff.source, handoff.instrument
    source_id = (source.snapshot_id or source.analysis_id).replace(":", "~")
    return f"{instrument.market}_{instrument.symbol}_{source.bar_as_of_label}_{source_id}.json"


def _preserve_export_text(export_json, *, artifact_dir, filename, handoff):
    # The original wire text and its hash are kept beside the unchanged V1 receipt.
    path = plain_path(Path(artifact_dir) / '.wire' / filename)
    captured = {'export_json': export_json, 'sha256': sha256_bytes(export_json.encode('utf-8'))}
    try:
        durable_json(path, captured, exclusive=True)
    except FileExistsError:
        pass
    info = path.stat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_EXPORT_BYTES * 6 + 256,
             'invalid_stock_chart_export_file')
    prior = load_json(path)
    _require(isinstance(prior, dict) and set(prior) == {'export_json', 'sha256'}
             and isinstance(prior['export_json'], str), 'invalid_stock_chart_export_storage')
    raw = prior['export_json'].encode('utf-8')
    _require(sha256_bytes(raw) == prior['sha256'], 'stock_chart_export_hash_drift')
    _exact(decode_stock_chart_export(raw, max_bytes=MAX_EXPORT_BYTES), handoff,
           'stock_chart_export_receipt_mismatch')


def accept_handoff(payload, *, artifact_dir, lookup=None, export_json=None):
    """Validate and preserve once in a caller-owned isolated research directory."""
    _require(len(encoded(payload)) <= MAX_EXPORT_BYTES, "stock_chart_handoff_too_large")
    if export_json is not None:
        _exact(decode_stock_chart_export(export_json.encode('utf-8'), max_bytes=MAX_EXPORT_BYTES),
               payload, 'stock_chart_export_receipt_mismatch')
    handoff = _validate(payload)
    identity = _resolve_identity(handoff.instrument, lookup)
    filename = _receipt_name(handoff)
    path = plain_path(Path(artifact_dir) / filename)
    record = {"handoff": payload, "identity": identity}
    validate_stock_receipt_size(record)
    try:
        durable_json(path, record, exclusive=True)
        outcome = "STORED"
    except FileExistsError:
        outcome = "ALREADY_STORED"
    stored = load_handoff_receipt(filename, artifact_dir=artifact_dir)
    _exact(stored["handoff"], payload, "stock_chart_handoff_conflict")
    if lookup is not None and stored["identity"]["status"] == "RESOLVED":
        _require(stored["identity"] == identity, "security_master_receipt_conflict")
    if export_json is not None:
        _preserve_export_text(export_json, artifact_dir=artifact_dir, filename=filename, handoff=stored['handoff'])
    return {"status": outcome, "artifact": filename, "identity": stored["identity"],
            "persistence": "ISOLATED_ARTIFACT", "readback": "MATCHED"}


def _receipt_identity(record, handoff):
    identity = record["identity"]
    _require(isinstance(identity, dict) and set(identity) == {"status", "thesis_security_id"} and
             ((identity["status"] == "IDENTITY_PENDING" and identity["thesis_security_id"] is None
               and handoff.instrument.thesis_security_id is None)
              or (identity["status"] == "RESOLVED" and isinstance(identity["thesis_security_id"], str)
                  and identity["thesis_security_id"]
                  and handoff.instrument.thesis_security_id in (None, identity["thesis_security_id"]))),
             "invalid_stock_chart_receipt_identity")
    return identity


def load_handoff_receipt(artifact, *, artifact_dir):
    """Read and revalidate one recorded handoff from the same private directory."""
    _require(isinstance(artifact, str) and len(artifact) <= 160 and
             re.fullmatch(r"[A-Za-z0-9_.~-]+\.json", artifact) and not artifact.startswith("."),
             "invalid_stock_chart_receipt_name")
    path = plain_path(Path(artifact_dir) / artifact)
    info = path.stat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= STOCK_RECEIPT_BYTES,
             "invalid_stock_chart_receipt_file")
    record = load_json(path)
    _require(isinstance(record, dict) and set(record) == {"handoff", "identity"}, "invalid_stock_chart_receipt")
    validate_stock_receipt_size(record)
    _require(len(encoded(record["handoff"])) <= MAX_EXPORT_BYTES, "stock_chart_handoff_too_large")
    handoff = _validate(record["handoff"])
    _require(artifact == _receipt_name(handoff), "stock_chart_receipt_location_mismatch")
    _receipt_identity(record, handoff)
    return record


def company_analysis_reference(record, *, ticker, market, analysis_as_of, lookup=None):
    """Prepare the external reference slot for an offline company-analysis input."""
    handoff = _validate(record["handoff"])
    identity = _receipt_identity(record, handoff)
    _require((ticker, market.upper()) == (handoff.instrument.symbol, handoff.instrument.market),
             "company_reference_instrument_mismatch")
    _require(_date(handoff.source.bar_as_of_label) <= _date(analysis_as_of), "company_reference_after_analysis")
    if lookup is not None:
        known = _resolve_identity(handoff.instrument, lookup)
        _require(identity["status"] != "RESOLVED" or identity == known, "security_master_receipt_conflict")
    return {"external_technical_reference": {
        "role": "RESEARCH_REFERENCE_ONLY", "current_authority": False,
        "identity": identity, "handoff": record["handoff"],
    }}


def prepare_company_analysis_input(*, packet, stock, record, technical_context=None, lookup=None):
    """Build the existing evidence packet and attach a separate offline reference."""
    from app.services.cross_market_decision_engine_service import build_decision_evidence_packet

    company_evidence = build_decision_evidence_packet(
        packet=packet, stock=stock, technical_context=technical_context,
    )
    reference = company_analysis_reference(
        record, ticker=company_evidence.ticker, market=company_evidence.market,
        analysis_as_of=company_evidence.assessment_date, lookup=lookup,
    )
    return {"company_evidence": company_evidence, **reference}


def decode_stock_chart_export(raw, *, max_bytes=MAX_BYTES):
    """Read exact wire JSON; inline callers retain their existing 128 KiB limit."""
    _require(type(max_bytes) is int and 0 < max_bytes <= MAX_EXPORT_BYTES
             and len(raw) <= max_bytes, "stock_chart_handoff_too_large")

    def unique_pairs(pairs):
        result = dict(pairs)
        _require(len(result) == len(pairs), "duplicate_json_key")
        return result

    payload = json.loads(raw, object_pairs_hook=unique_pairs)
    if isinstance(payload, dict) and set(payload) == {"status", "handoff"} and payload["status"] == "OK":
        return payload["handoff"]
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="Stock export JSON file, or stored receipt basename with --readback")
    parser.add_argument("--artifact-dir", type=Path, required=True, help="Isolated research output directory")
    parser.add_argument("--readback", action="store_true", help="Read and revalidate a saved receipt")
    args = parser.parse_args()
    if args.readback:
        record = load_handoff_receipt(args.input, artifact_dir=args.artifact_dir)
        print(json.dumps(record, ensure_ascii=False))
        return

    with Path(args.input).open("rb") as handle:
        payload = decode_stock_chart_export(handle.read(MAX_BYTES + 1))
    print(json.dumps(accept_handoff(payload, artifact_dir=args.artifact_dir), ensure_ascii=False))


if __name__ == "__main__":
    main()
