"""The large Stock envelope passes the real stdin boundary, entirely offline."""
from contextlib import nullcontext
from copy import deepcopy
import io
import json
from types import SimpleNamespace

import pytest

from app.jobs import exact_research as runtime
from app.services.research_stock_transport_limits import (
    STANDARD_DOCUMENT_BYTES, STOCK_EXPORT_BYTES, STOCK_RECEIPT_BYTES, COMMON_TRANSPORT_BYTES,
    decode_common_transport,
)
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded
from tests.stock_transport_fixture import stock_receipt
from tests.test_exact_research_runtime import transport


def large_frame():
    frame = transport(ticker="ZZFIX")
    stock = stock_receipt()
    stock["handoff"]["evidence"][0]["data"]["limitations"] = ["검증" * 400000]
    frame["stock_reference"] = stock
    frame["request_scope"]["stock_receipt_sha256"] = digest(stock)
    assert STANDARD_DOCUMENT_BYTES < len(encoded(frame)) < COMMON_TRANSPORT_BYTES
    return frame


def test_runtime_stdin_accepts_large_stock_without_expanding_policy_or_model_caps(tmp_path, monkeypatch):
    frame = large_frame()
    runtime.verify_transport(frame, configuration_sha256=frame["configuration_sha256"])
    path = tmp_path / "COMMON_TRANSPORT.json"
    durable_json(path, frame)
    with pytest.raises(ValueError, match="private_dispatch_file_required"):
        runtime._read_private(path)
    assert runtime._read_private(path, stock_transport=True) == frame
    policy_path = tmp_path / "policy.json"
    durable_json(policy_path, dict(schedule_lease={}, source=dict(settings_env_file="unused")))
    monkeypatch.setattr(runtime.sys, "argv", ["exact_research", "--output", str(tmp_path / "common"),
        "--policy", str(policy_path), "--policy-sha256", sha256_bytes(policy_path.read_bytes()), "--lease-fd", "123"])
    monkeypatch.setattr(runtime.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(encoded(frame))))
    monkeypatch.setattr(runtime, "inherited_schedule_lease", lambda *args: nullcontext())
    seen = []

    def verify(value, **kwargs):
        runtime.verify_transport(value, configuration_sha256=value["configuration_sha256"])
        seen.append(("verified", value))

    async def run(value, **kwargs):
        seen.append(("received", value))

    monkeypatch.setattr(runtime, "verify_operator_dispatch", verify)
    monkeypatch.setattr(runtime, "Settings", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(runtime, "run_exact_research", run)
    runtime.main()
    assert seen == [("verified", frame), ("received", frame)]
    assert runtime.MAX_REQUEST_BYTES == STANDARD_DOCUMENT_BYTES
    assert not (tmp_path / "common").exists()


def test_large_transport_keeps_original_digest_and_separate_control_caps():
    frame = large_frame()
    changed = deepcopy(frame)
    changed["stock_reference"]["handoff"]["evidence"][0]["data"]["limitations"].append("changed")
    with pytest.raises(ValueError, match="exact_research_original_stock_pin_changed"):
        runtime.verify_transport(changed, configuration_sha256=changed["configuration_sha256"])
    changed = dict(frame, holder_context="x" * STANDARD_DOCUMENT_BYTES)
    with pytest.raises(ValueError, match="research_control_document_too_large"):
        runtime.verify_transport(changed, configuration_sha256=changed["configuration_sha256"])
    changed = transport()
    changed["holder_context"] = "x" * STANDARD_DOCUMENT_BYTES
    with pytest.raises(ValueError, match="research_control_document_too_large"):
        decode_common_transport(encoded(changed))
    changed = large_frame()
    changed["stock_reference"]["handoff"]["evidence"][0]["data"]["limitations"] = ["x" * STOCK_EXPORT_BYTES]
    with pytest.raises(ValueError, match="research_stock_receipt_too_large"):
        runtime.verify_transport(changed, configuration_sha256=changed["configuration_sha256"])
    with pytest.raises(ValueError, match="research_common_transport_too_large"):
        decode_common_transport(b" " * (COMMON_TRANSPORT_BYTES + 1))
