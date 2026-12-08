from copy import deepcopy
from datetime import date
from hashlib import sha256
import json

import pytest
from sqlalchemy import event
from sqlmodel import Session, create_engine

from app.models.security import SecurityMaster
from app.services.stock_chart_handoff import (
    accept_handoff, company_analysis_reference, prepare_company_analysis_input, security_master_lookup,
)
from app.services.unified_run_artifacts import load_json


@pytest.fixture
def payload():
    aid = "symbol-r14-" + "a" * 32
    evidence_id = f"{aid}/daily/summary"
    day = "2026-11-11"
    bar = dict(date=day, close=48.25)
    instrument = dict(symbol="ZZFIX", market="US", exchange="ND", name="Fixture", stable_id="US:ND:ZZFIX")
    code = dict(status="NOT_EVALUATED_FOR_MARKET", grade=None, rank=None)
    gen = "2026-11-12T00:00:00+00:00"
    basis = "INPUT_DAILY_CLOSE_NOT_LIVE_QUOTE"
    return dict(
        contract_version="SS_TO_TM_TECHNICAL_V1", origin=dict(kind="USER_SYMBOL_QUERY", user_requested=True),
        instrument=dict(symbol="ZZFIX", name="Fixture", market="US", exchange="ND",
                        source_stable_id=instrument["stable_id"], thesis_security_id=None, currency="USD"),
        source=dict(snapshot_id=None, analysis_id=aid, bar_as_of_label=day, generated_at=gen, provider="kiwoom",
                    source_kind="NORMALIZED_SYMBOL_CHART_RESULT", price_basis=basis, tool_schema="SS_CHART_MCP_R14_V1"),
        observations=dict(reference_close=dict(value=48.25, bar_as_of_label=day, currency="USD",
                         timeframe="daily", evidence_id=evidence_id, basis=basis), flow=None,
                         structure_events=[], risk_reference=None, timeframes=dict(
                         daily=dict(timeframe="daily", bar_as_of_label=day, currency="USD",
                                    bar_completion="NOT_VERIFIED", evidence_id=evidence_id, bar=bar,
                                    units=dict(price="CURRENCY", volume="shares", returns_and_distances="percent",
                                               volume_ratio="ratio", RSI14="index_points",
                                               trading_value="PROVIDER_NORMALIZED_NOT_FX_CONVERTED")),
                         weekly={}, monthly={})),
        code_decision=dict(**code, rank_scope=None, setup=None, entry_state=None, entry_review_eligible=None,
                           scores=None, policy_revision=None, decision_fingerprint=None),
        analyst_interpretation=dict(actor="NONE", text=None, evidence_ids=[]),
        evidence=[dict(evidence_id=evidence_id, kind="summary", symbol="ZZFIX", market="US",
                       bar_as_of_label=day, timeframe="daily", currency="USD",
                       source_reference=dict(analysis_id=aid, input_hash="f" * 64),
                       data=dict(schema="SS_SYMBOL_CHART_R14_V1", instrument=instrument,
                                 currency="USD", generated_at=gen, provider="kiwoom", code_decision=deepcopy(code),
                                 latest=dict(daily=bar), history=dict(daily=dict(bar_completion="NOT_VERIFIED")),
                                 supply_demand=dict(status="NOT_APPLICABLE"), volume_unit="shares", limitations=[],
                                 trading_value_unit="PROVIDER_NORMALIZED_NOT_FX_CONVERTED"))],
        quality=dict(bar_completion="NOT_VERIFIED", source_authenticity_status="NOT_CERTIFIED",
                     missing=["observations.flow:NOT_APPLICABLE"]),
    )


def test_research_readback_retry_and_different_dates(tmp_path, payload):
    first = accept_handoff(payload, artifact_dir=tmp_path)
    assert first["identity"]["status"] == "IDENTITY_PENDING"
    assert first["readback"] == "MATCHED"
    assert accept_handoff(payload, artifact_dir=tmp_path)["status"] == "ALREADY_STORED"
    first_record = load_json(tmp_path / first["artifact"])
    analysis = company_analysis_reference(first_record, ticker="ZZFIX", market="us", analysis_as_of="2026-11-12")
    assert analysis["external_technical_reference"]["current_authority"] is False
    assert analysis["external_technical_reference"]["handoff"] == payload
    with pytest.raises(ValueError, match="company_reference_after_analysis"):
        company_analysis_reference(first_record, ticker="ZZFIX", market="us", analysis_as_of="2026-11-10")

    different = deepcopy(payload)
    other_day = date(2026, 11, 10).isoformat()
    lane = different["observations"]["timeframes"]["daily"]
    for obj in (different["source"], different["evidence"][0], lane, different["observations"]["reference_close"]):
        obj["bar_as_of_label"] = other_day
    lane["bar"]["date"] = other_day
    second = accept_handoff(different, artifact_dir=tmp_path)
    assert first["artifact"] != second["artifact"]
    assert load_json(tmp_path / first["artifact"])["handoff"] == payload
    assert load_json(tmp_path / second["artifact"])["handoff"] == different
    different["analyst_interpretation"] = dict(actor="AI", text="An opinion",
                                               evidence_ids=[different["evidence"][0]["evidence_id"]])
    with pytest.raises(ValueError, match="stock_chart_handoff_conflict"):
        accept_handoff(different, artifact_dir=tmp_path)


def test_wire_export_is_preserved_once_separately_from_existing_receipt(tmp_path, payload):
    earlier = accept_handoff(payload, artifact_dir=tmp_path)
    filename = earlier['artifact']
    canonical = (tmp_path / filename).read_bytes()
    export = json.dumps({'status': 'OK', 'handoff': payload}, indent=2) + '\n'
    assert accept_handoff(payload, artifact_dir=tmp_path, export_json=export)['status'] == 'ALREADY_STORED'
    wire = tmp_path / '.wire' / filename
    sealed = wire.read_bytes()
    assert load_json(wire) == {'export_json': export, 'sha256': sha256(export.encode()).hexdigest()}
    accept_handoff(payload, artifact_dir=tmp_path, export_json=json.dumps(payload))
    assert wire.read_bytes() == sealed and (tmp_path / filename).read_bytes() == canonical
    with pytest.raises(ValueError, match='stock_chart_export_receipt_mismatch'):
        accept_handoff(payload, artifact_dir=tmp_path, export_json='{}')


@pytest.mark.parametrize("section,updates,error", [
    ("evidence", {"evidence_id": "lost"}, "reference_close_evidence_mismatch"),
    ("evidence", {"symbol": "OTHER"}, "evidence_instrument_mismatch"),
    ("evidence", {"market": "KR"}, "evidence_instrument_mismatch"),
    ("evidence", {"bar_as_of_label": "2026-11-10"}, "symbol_evidence_date_mismatch"),
    ("instrument", {"currency": "KRW"}, "symbol_market_currency_mismatch"),
    ("quality", {"bar_completion": "FINAL"}, "bar_completion"),
    ("daily", {"bar_completion": "FINAL"}, "timeframe_evidence_mismatch"),
    ("daily", {"units": {"price": "KRW"}}, "timeframe_units_mismatch"),
    ("code_decision", {"grade": "A"}, "code_decision_differs_from_source"),
    ("code_decision", {"rank": 1, "rank_scope": "SNAPSHOT_CHART_UNIVERSE"}, "code_decision_differs_from_source"),
    ("observations", {"flow": {"amount": 0}}, "us_flow_or_grade_not_applicable"),
    ("analyst_interpretation", {"actor": "AI", "text": "Opinion", "evidence_ids": ["made-up"]},
     "interpretation_evidence_not_found"),
    ("analyst_interpretation", {"actor": "AI", "grade": "A"}, "extra_forbidden"),
])
def test_rejects_evidence_and_authority_drift(tmp_path, payload, section, updates, error):
    target = {"evidence": payload["evidence"][0], "daily": payload["observations"]["timeframes"]["daily"]}.get(section)
    (target if target is not None else payload[section]).update(updates)
    with pytest.raises(ValueError, match=error):
        accept_handoff(payload, artifact_dir=tmp_path)
    assert not list(tmp_path.iterdir())


def test_security_master_is_select_only_with_conflict(tmp_path, payload):
    engine = create_engine("sqlite://")
    SecurityMaster.__table__.create(engine)
    with Session(engine) as session:
        row = SecurityMaster(canonical_company_id="fixture-company", canonical_security_id="fixture-security",
                             ticker="ZZFIX", company_name="Fixture", exchange="NASDAQ", country="US",
                             identity_provider="official_exchange_identity")
        session.add(row)
        session.commit()
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(_conn, _cursor, statement, _params, _ctx, _many):
        statements.append(statement.split()[0])

    with Session(engine) as session:
        lookup = lambda symbol: security_master_lookup(session, symbol)
        out = accept_handoff(payload, artifact_dir=tmp_path, lookup=lookup)
        assert out["identity"] == {"status": "RESOLVED", "thesis_security_id": "fixture-security"}
        payload["instrument"]["thesis_security_id"] = "unrelated"
        with pytest.raises(ValueError, match="security_master_identity_conflict"):
            accept_handoff(payload, artifact_dir=tmp_path, lookup=lookup)
    assert statements == ["SELECT", "SELECT"]


def test_unverified_local_identity_cannot_be_promoted(tmp_path, payload):
    row = SecurityMaster(canonical_company_id="fixture-company", canonical_security_id="fixture-security",
                         ticker="ZZFIX", company_name="Fixture", exchange="NASDAQ", country="US")
    artifact = accept_handoff(payload, artifact_dir=tmp_path, lookup=lambda _: row)
    assert artifact["identity"]["status"] == "IDENTITY_PENDING"


def test_company_input_keeps_external_reference_out_of_decision_evidence(tmp_path, payload):
    from app.services.cross_market_decision_engine_service import build_decision_evidence_packet

    ack = accept_handoff(payload, artifact_dir=tmp_path)
    record = load_json(tmp_path / ack["artifact"])
    packet = {"packet_id": "fixture-company-packet", "market": "us", "assessment_date": "2026-11-12"}
    stock = {"ticker": "ZZFIX", "thesis": {"core_thesis": "Fixture company research"}}
    baseline = build_decision_evidence_packet(packet=packet, stock=stock)
    combined = prepare_company_analysis_input(packet=packet, stock=stock, record=record)
    assert combined["company_evidence"] == baseline
    assert combined["external_technical_reference"]["handoff"] == payload
    assert combined["external_technical_reference"]["current_authority"] is False
