"""Large valid V1 custody across the actual local research transport/readback."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from app.services.research_jobs import private_file
from app.services.research_stock_transport_limits import (
    STANDARD_DOCUMENT_BYTES, STOCK_EXPORT_BYTES, STOCK_METADATA_BYTES,
    STOCK_RECEIPT_BYTES, COMMON_TRANSPORT_BYTES,
    decode_common_transport, validate_common_transport_size, validate_stock_receipt_size,
)
from app.services.stock_chart_handoff import accept_handoff
from app.services.stock_chart_saved_research import _load_stock, read_pinned
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import encoded
from scripts import common_research_execution as common
from scripts.on_demand_research_execution import compile_plan
from test_common_research_bridge import job_factory  # noqa: F401
from test_stock_chart_handoff import payload  # noqa: F401


def test_large_valid_v1_preserves_common_transport_and_repeated_publication(tmp_path, payload, job_factory, monkeypatch):
    # Large dated source text exercises bytes, not model prompt eligibility.
    payload["evidence"][0]["data"]["limitations"] = ["검증" * 400000]
    assert STANDARD_DOCUMENT_BYTES < len(encoded(payload)) < STOCK_EXPORT_BYTES
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    export = json.dumps({"status": "OK", "handoff": payload}, ensure_ascii=False)
    accepted = accept_handoff(payload, artifact_dir=receipts, export_json=export)
    path = receipts / accepted["artifact"]
    descriptor = dict(path=str(path), sha256=sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="research_pinned_file_required"):
        read_pinned(descriptor)  # catalog, policy and other ordinary pins stay 2 MiB
    stock = _load_stock(descriptor)
    assert stock["handoff"] == payload
    jobs = job_factory()
    jobs.receipt_dir = receipts
    planned = jobs.request(dict(ticker="ZZFIX", market="US", exchange="NASDAQ", request_id="large-v1",
                                stock_receipt_reference=accepted["artifact"]))
    assert planned["status"] == "APPROVAL_REQUIRED"
    request = jobs.request_record("large-v1")["execution"]
    plan = compile_plan(request, output=jobs.runs)
    transport = common.common_transport(request, plan, sha256(encoded(plan)).hexdigest(), 1)
    raw = encoded(transport)
    assert len(raw) > STANDARD_DOCUMENT_BYTES
    assert decode_common_transport(raw) == transport
    assert transport["stock_reference"] == stock
    assert transport["holder_context"] is None

    root = jobs.runs / request["run_id"]
    durable_json(root / "COMMON_TRANSPORT.json", transport)
    durable_json(root / "common" / "RESULT.json", {})
    with pytest.raises(ValueError, match="invalid_private_research_file"):
        private_file(root / "COMMON_TRANSPORT.json")
    monkeypatch.setattr(common, "_materialize_result", lambda req, plan, root, observed: observed)
    assert common.recover_completed_common_research(request, plan=plan, root=root) == transport

    publication = root / accepted["artifact"]
    with pytest.raises(ValueError, match="publication_artifact_too_large"):
        common._pin(publication, encoded(stock))
    first = common._pin(publication, encoded(stock), max_bytes=STOCK_RECEIPT_BYTES)
    assert common._pin(publication, encoded(stock), max_bytes=STOCK_RECEIPT_BYTES) == first
    assert _load_stock(first) == stock
    preserved = json.loads((receipts / ".wire" / path.name).read_bytes())
    assert preserved["export_json"] == export


def test_stock_and_control_caps_are_independent_and_bounded():
    frame = dict(stock_reference=dict(handoff=dict(text="x" * STANDARD_DOCUMENT_BYTES), identity={}),
                 holder_context=None, request_scope={})
    assert validate_common_transport_size(frame) == frame
    too_much_control = dict(frame, holder_context="x" * STANDARD_DOCUMENT_BYTES)
    with pytest.raises(ValueError, match="research_control_document_too_large"):
        validate_common_transport_size(too_much_control)
    no_stock = dict(frame, stock_reference=None, holder_context="x" * STANDARD_DOCUMENT_BYTES)
    with pytest.raises(ValueError, match="research_control_document_too_large"):
        decode_common_transport(encoded(no_stock))
    with pytest.raises(ValueError, match="research_control_document_too_large"):
        decode_common_transport(b" " * STANDARD_DOCUMENT_BYTES + b'{"stock_reference":null}')
    too_much_stock = dict(handoff=dict(text="x" * STOCK_EXPORT_BYTES), identity={})
    with pytest.raises(ValueError, match="research_stock_receipt_too_large"):
        validate_stock_receipt_size(too_much_stock)
    with pytest.raises(ValueError, match="research_stock_receipt_too_large"):
        validate_stock_receipt_size(dict(handoff={}, identity=dict(text="x" * STOCK_METADATA_BYTES)))
    with pytest.raises(ValueError, match="research_common_transport_too_large"):
        decode_common_transport(b" " * (COMMON_TRANSPORT_BYTES + 1))


def test_large_stock_does_not_relax_hash_or_v1_validation(tmp_path, payload):
    payload["evidence"][0]["data"]["limitations"] = ["검증" * 400000]
    accepted = accept_handoff(payload, artifact_dir=tmp_path)
    path = tmp_path / accepted["artifact"]
    with pytest.raises(ValueError, match="research_artifact_integrity_mismatch"):
        _load_stock(dict(path=str(path), sha256="0" * 64))
    altered = deepcopy(payload)
    altered["instrument"]["currency"] = "KRW"
    with pytest.raises(ValueError, match="symbol_market_currency_mismatch"):
        accept_handoff(altered, artifact_dir=tmp_path)
