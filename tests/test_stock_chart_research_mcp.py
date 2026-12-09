"""Focused tests for the isolated stdio boundary, with one prior real snapshot."""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

pytest.importorskip("mcp")
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from app.stock_chart_research_mcp import ACCEPT, ACCEPT_CHUNK, RESEARCH, create_server
from app.services.stock_chart_handoff import MAX_BYTES
from app.services.unified_snapshot_contract import encoded
from test_stock_chart_handoff import payload

CUTOFF = "2026-11-15T03:00:00+09:00"
SOURCE_SHA = "48d02ad11afbc9b3072a04e822e31d285ae49d59dfa2264b06029cad9dfc1f63"
REPO = Path(__file__).resolve().parents[1]
CHILD_ENV = {"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"}


@asynccontextmanager
async def _session(directory):
    config = StdioServerParameters(
        command=sys.executable, cwd=REPO, env=CHILD_ENV,
        args=["-B", "-m", "app.stock_chart_research_mcp", "--artifact-dir", str(directory)],
    )
    async with stdio_client(config) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=12) as session:
            yield session, await session.initialize()


def test_stdio_actual_catalog_snapshot_roundtrip_and_independent_readback(tmp_path):
    source_path = os.environ.get("TM_PLUGIN_05_SAVED_EXPORT")
    if not source_path:
        pytest.skip("Set TM_PLUGIN_05_SAVED_EXPORT to the sealed Stock structuredContent JSON")
    source = Path(source_path).read_bytes()
    assert hashlib.sha256(source).hexdigest() == SOURCE_SHA
    original = json.loads(source)["handoff"]

    async def roundtrip():
        async with _session(tmp_path) as (session, initialized):
            tools = (await session.list_tools()).tools
            assert [tool.name for tool in tools] == [ACCEPT, RESEARCH, ACCEPT_CHUNK]
            assert tools[0].annotations.read_only_hint is False
            assert tools[1].annotations.read_only_hint is True
            assert all(tool.annotations.open_world_hint is False for tool in tools)
            assert tools[0].input_schema["required"] == ["export_json"]
            assert tools[1].input_schema["required"] == ["receipt_reference", "analysis_as_of"]
            saved = await session.call_tool(ACCEPT, {"export_json": source.decode("utf-8")})
            assert not saved.is_error, saved.structured_content
            intake = saved.structured_content
            assert intake == {
                "accepted": True, "intake_status": "STORED",
                "receipt_reference": "KR_086450_2026-11-11_nov11-evening.json",
                "identity_status": "IDENTITY_PENDING",
                "handoff_sha256": hashlib.sha256(encoded(original)).hexdigest(),
                "technical_context_status": "RESEARCH_REFERENCE_ONLY",
                "monitoring_registration": "UNCHANGED", "model_executed": False, "NO_SEND": True,
            }
            queried = await session.call_tool(RESEARCH, {
                "receipt_reference": intake["receipt_reference"], "analysis_as_of": CUTOFF,
            })
            assert not queried.is_error, queried.structured_content
            return initialized, tools, intake, queried.structured_content

    initialized, tools, intake, research = asyncio.run(roundtrip())
    assert research == {
        "receipt_reference": intake["receipt_reference"],
        "state": "COMPANY_EVIDENCE_UNAVAILABLE", "technical_context_status": "RESEARCH_REFERENCE_ONLY",
        "ticker": "086450", "market": "KR", "currency": "KRW",
        "chart_bar_as_of_label": "2026-11-11", "company_evidence_as_of": None, "analysis_as_of": CUTOFF,
        "identity_status": "IDENTITY_PENDING",
        "technical_evidence_ids": [row["evidence_id"] for row in original["evidence"]],
        "stock_code_decision": {"grade": "B", "setup": "PULLBACK"},
        "handoff_sha256": hashlib.sha256(encoded(original)).hexdigest(),
        "decision": None, "Strict_NATIVE_STAGE_READY": False, "monitoring_registration": "UNCHANGED",
        "NO_SEND": True, "model_executed": False,
    }
    assert len(research["technical_evidence_ids"]) == 4
    receipt_path = tmp_path / intake["receipt_reference"]
    assert set(tmp_path.iterdir()) == {receipt_path, tmp_path / '.wire'}
    wire = json.loads((tmp_path / '.wire' / receipt_path.name).read_bytes())
    assert wire['export_json'].encode() == source and wire['sha256'] == SOURCE_SHA
    before = receipt_path.read_bytes()
    permission_mode = receipt_path.stat().st_mode & 0o777
    assert permission_mode == 0o600
    verified = subprocess.run(
        [sys.executable, "-B", "-c", """
import json, sys
from pathlib import Path
def audit(event, args):
    if event in {'socket.connect', 'socket.getaddrinfo', 'socket.sendto', 'sqlite3.connect', 'subprocess.Popen'}:
        raise RuntimeError('unexpected operation')
sys.addaudithook(audit)
from app.services.stock_chart_handoff import load_handoff_receipt
print(json.dumps(load_handoff_receipt(sys.argv[1], artifact_dir=Path(sys.argv[2]))))
""", intake["receipt_reference"], str(tmp_path)],
        check=True, capture_output=True, cwd=REPO, env=CHILD_ENV, timeout=12,
    )
    independent = json.loads(verified.stdout)
    assert encoded(independent["handoff"]) == encoded(original)
    assert independent["identity"] == {"status": "IDENTITY_PENDING", "thesis_security_id": None}
    assert receipt_path.read_bytes() == before

    evidence = {
        "protocol_version": initialized.protocol_version, "server": initialized.server_info.name,
        "tools": [tool.model_dump(by_alias=True, exclude_none=True) for tool in tools],
        "source_body_sha256": SOURCE_SHA, "source_body_bytes": len(source),
        "stored_receipt_sha256": hashlib.sha256(before).hexdigest(),
        "stored_mode_octal": "0600", "intake": intake, "research": research,
        "independent_readback": "MATCHED", "original_handoff_canonical_equal": True,
    }
    print("TM05_LOCAL_EVIDENCE=" + json.dumps(evidence, ensure_ascii=False, sort_keys=True))


def test_stdio_preserves_synthetic_wire_wrapper_and_canonical_reference(tmp_path, payload):
    export = json.dumps({'status': 'OK', 'handoff': payload}, indent=2) + '\n'

    async def receive():
        async with _session(tmp_path) as (session, _):
            first = await session.call_tool(ACCEPT, {'export_json': export})
            again = await session.call_tool(ACCEPT, {'export_json': json.dumps(payload)})
            assert not first.is_error and not again.is_error
            assert first.structured_content['intake_status'] == 'STORED'
            assert again.structured_content['intake_status'] == 'ALREADY_STORED'
            assert again.structured_content['receipt_reference'] == first.structured_content['receipt_reference']
            return first.structured_content

    accepted = asyncio.run(receive())
    path = tmp_path / accepted['receipt_reference']
    assert json.loads(path.read_bytes())['handoff'] == payload
    assert accepted['handoff_sha256'] == hashlib.sha256(encoded(payload)).hexdigest()
    sidecar = json.loads((tmp_path / '.wire' / path.name).read_bytes())
    assert sidecar == {'export_json': export, 'sha256': hashlib.sha256(export.encode()).hexdigest()}


def test_stdio_rejects_malformed_overlimit_and_unsafe_reference(tmp_path):
    async def rejects():
        async with _session(tmp_path) as (session, _):
            cases = [
                (ACCEPT, {"export_json": 1}, "INVALID_TOOL_ARGUMENTS"),
                (ACCEPT, {"export_json": '{"field":1,"field":2}'}, "RESEARCH_INPUT_REJECTED"),
                (ACCEPT, {"export_json": "값" * (MAX_BYTES // 3 + 1)}, "stock_chart_handoff_too_large"),
                (RESEARCH, {"receipt_reference": "../other.json", "analysis_as_of": CUTOFF},
                 "invalid_stock_chart_receipt_name"),
            ]
            for tool, arguments, code in cases:
                result = await session.call_tool(tool, arguments)
                assert result.is_error
                assert result.structured_content == {
                    "status": "ERROR", "error_code": code, "NO_SEND": True, "model_executed": False,
                }
                assert len(result.content) == 1 and result.content[0].text == code

    asyncio.run(rejects())
    assert list(tmp_path.iterdir()) == []


def test_startup_requires_private_real_directory_and_pinned_archive(tmp_path):
    open_directory = tmp_path / "shared"
    open_directory.mkdir(mode=0o755)
    with pytest.raises(ValueError, match="private_research_directory_required"):
        create_server(open_directory)
    symlink = tmp_path / "link"
    symlink.symlink_to(open_directory)
    with pytest.raises(ValueError, match="research_artifact_unsafe_path"):
        create_server(symlink)
    with pytest.raises(ValueError, match="pinned_company_archive_required"):
        create_server(tmp_path, archive=tmp_path / "company.zip")
