"""Offline transport checks. All market data here is a generated test fixture."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, timedelta
import base64
from hashlib import sha256
import json
from pathlib import Path

import pytest

from app.services.stock_chart_handoff import (
    MAX_BYTES, MAX_EXPORT_BYTES, decode_stock_chart_export, load_handoff_receipt,
)
from app.services.stock_chart_transfer import (
    CHUNK_BYTES, CHUNK_JSON_MAX_BYTES, TRANSPORT_VERSION,
    accept_export_chunk, decode_export_chunk,
)
from test_stock_chart_handoff import payload  # noqa: F401


def envelopes(export):
    chunks = [export[index:index + CHUNK_BYTES] for index in range(0, len(export), CHUNK_BYTES)]
    return [{
        "transport_version": TRANSPORT_VERSION, "export_sha256": sha256(export).hexdigest(),
        "export_bytes": len(export), "chunk_index": index, "chunk_count": len(chunks),
        "chunk_bytes": len(raw), "chunk_sha256": sha256(raw).hexdigest(),
        "chunk_base64": base64.b64encode(raw).decode("ascii"),
    } for index, raw in enumerate(chunks)]


@pytest.fixture
def large_export(payload):
    # A long daily price window with already-produced indicator columns. The
    # transport does not calculate these synthetic values or project fields.
    source = payload["evidence"][0]
    payload["instrument"]["name"] = source["data"]["instrument"]["name"] = "검증기업 µ"
    rows = []
    for number in range(650):
        row = {"date": (date(2024, 1, 1) + timedelta(days=number)).isoformat(),
               "open": 47.0, "high": 49.0, "low": 46.0, "close": 48.25, "volume": 1000}
        row.update({f"fixture_native_{column}": column + number / 100 for column in range(38)})
        rows.append(row)
    aid = payload["source"]["analysis_id"]
    payload["evidence"].append({
        "evidence_id": f"{aid}/daily/price_window/0", "kind": "price_window", "symbol": "ZZFIX",
        "market": "US", "bar_as_of_label": payload["source"]["bar_as_of_label"],
        "timeframe": "daily", "currency": "USD", "source_reference": deepcopy(source["source_reference"]),
        "data": {"offset": 0, "total": len(rows), "rows": rows, "next_offset": None},
    })
    # Keep formatting and non-ASCII byte sequences to test literal wire custody.
    export = (json.dumps({"status": "OK", "handoff": payload}, ensure_ascii=False, indent=1) + "\n").encode()
    assert MAX_BYTES < len(export) < MAX_EXPORT_BYTES
    return export, payload


def test_complete_large_export_keeps_exact_wrapper_and_v1(tmp_path, large_export):
    export, payload = large_export
    chunks = envelopes(export)
    with pytest.raises(ValueError, match="stock_chart_handoff_too_large"):
        decode_stock_chart_export(export)  # existing inline boundary is unchanged
    for chunk in reversed(chunks[1:]):
        result = accept_export_chunk(json.dumps(chunk), artifact_dir=tmp_path)
        assert result["status"] == "CHUNK_STORED" and not result["accepted"]
        assert not result["complete"] and "receipt_reference" not in result
    assert not list(tmp_path.glob("*.json"))
    result = accept_export_chunk(chunks[0], artifact_dir=tmp_path)
    assert result["accepted"] and result["complete"]
    assert result["export_bytes"] == len(export)
    assert result["export_sha256"] == sha256(export).hexdigest()
    assert result["NO_SEND"] and not result["model_executed"]
    assert result["monitoring_registration"] == "UNCHANGED"
    receipt = result["receipt_reference"]
    assert load_handoff_receipt(receipt, artifact_dir=tmp_path)["handoff"] == payload
    wire = json.loads((tmp_path / ".wire" / receipt).read_bytes())
    assert wire["export_json"].encode("utf-8") == export
    assert wire["sha256"] == sha256(export).hexdigest()
    before = (tmp_path / receipt).read_bytes(), (tmp_path / ".wire" / receipt).read_bytes()
    repeated = accept_export_chunk(chunks[0], artifact_dir=tmp_path)
    assert repeated["intake_status"] == "ALREADY_STORED"
    assert before == ((tmp_path / receipt).read_bytes(), (tmp_path / ".wire" / receipt).read_bytes())


def test_concurrent_replay_publishes_one_receipt(tmp_path, large_export):
    export, _ = large_export
    chunks = envelopes(export)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda row: accept_export_chunk(row, artifact_dir=tmp_path),
                                list(reversed(chunks)) + chunks))
    assert any(row["accepted"] for row in results)
    receipts = list(tmp_path.glob("*.json"))
    assert len(receipts) == 1
    wire = json.loads((tmp_path / ".wire" / receipts[0].name).read_bytes())
    assert wire["export_json"].encode() == export


@pytest.mark.parametrize("change", [
    {"chunk_index": -1}, {"chunk_count": 2}, {"chunk_bytes": True},
    {"export_bytes": MAX_EXPORT_BYTES + 1}, {"export_sha256": "../bad"},
    {"transport_version": "SS_TO_TM_TECHNICAL_V1"}, {"new_field": 1},
    {"chunk_base64": "@@@"},
])
def test_invalid_envelopes_do_not_write(tmp_path, payload, change):
    row = envelopes(json.dumps(payload).encode())[0]
    row.update(change)
    with pytest.raises(ValueError, match="stock_export_chunk_invalid"):
        accept_export_chunk(row, artifact_dir=tmp_path)
    assert not list(tmp_path.iterdir())


def test_bad_chunk_digest_and_mixed_export_fail_without_receipt(tmp_path, large_export):
    export, _ = large_export
    chunks = envelopes(export)
    corrupted = dict(chunks[0], chunk_sha256="0" * 64)
    with pytest.raises(ValueError, match="stock_export_chunk_hash_mismatch"):
        accept_export_chunk(corrupted, artifact_dir=tmp_path)
    assert not list(tmp_path.iterdir())
    accept_export_chunk(chunks[0], artifact_dir=tmp_path)
    changed = dict(chunks[1], export_bytes=len(export) - 1)
    with pytest.raises(ValueError, match="stock_export_transfer_conflict"):
        accept_export_chunk(changed, artifact_dir=tmp_path)
    assert not list(tmp_path.glob("*.json"))


def test_whole_export_digest_is_required_even_when_all_chunk_hashes_match(tmp_path, payload):
    export = json.dumps(payload).encode()
    row = dict(envelopes(export)[0], export_sha256="1" * 64)
    with pytest.raises(ValueError, match="stock_export_transfer_hash_mismatch"):
        accept_export_chunk(row, artifact_dir=tmp_path)
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.parametrize("raw", [b'{"same":1,"same":2}', b'{"not":"a V1 handoff"}', b'\xff'])
def test_complete_transfer_still_requires_original_v1_validator(tmp_path, raw):
    with pytest.raises(ValueError):
        accept_export_chunk(envelopes(raw)[0], artifact_dir=tmp_path)
    assert not list(tmp_path.glob("*.json"))


def test_chunk_json_limits_and_duplicate_keys(tmp_path, payload):
    row = envelopes(json.dumps(payload).encode())[0]
    text = json.dumps(row)
    assert decode_export_chunk(text) == row
    with pytest.raises(ValueError, match="stock_export_chunk_invalid"):
        decode_export_chunk('{"chunk_index":0,' + text[1:])
    with pytest.raises(ValueError, match="stock_export_chunk_too_large"):
        decode_export_chunk(" " * (CHUNK_JSON_MAX_BYTES + 1))
    assert not list(tmp_path.iterdir())


def test_transfer_storage_rejects_symlinks_and_public_directories(tmp_path, payload):
    export = json.dumps(payload).encode()
    row = envelopes(export)[0]
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    (root / ".transfer").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="research_artifact_unsafe_path"):
        accept_export_chunk(row, artifact_dir=root)
    assert not list(outside.iterdir())
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    with pytest.raises(ValueError, match="stock_export_transfer_storage_invalid"):
        accept_export_chunk(row, artifact_dir=public)
