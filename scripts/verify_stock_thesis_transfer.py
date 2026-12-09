#!/usr/bin/env python3
"""Offline round trip using the actual Stock codec and TM MCP handlers.

Uses synthetic stored chart data only. Never contacts either live MCP server,
collects finance, executes research, registers a ticker, or sends a message.
"""
import argparse
import asyncio
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stock-module", required=True, type=Path,
                        help="Verified candidate thesis_export_transport.py")
    parser.add_argument("--report", required=True, type=Path,
                        help="New report path outside the candidate repository")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    report = args.report.expanduser().resolve()
    if repo == report or repo in report.parents or report.exists():
        parser.error("report must be a new file outside the candidate repository")
    module = args.stock_module.expanduser().resolve(strict=True)
    if module.name != "thesis_export_transport.py":
        parser.error("expected the committed Stock transport module")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(repo))
    sys.path.insert(0, str(repo / "tests"))
    from mcp.types import CallToolRequestParams
    from app.services.stock_chart_handoff import load_handoff_receipt
    from app.services.research_personal_context import (
        parse_personal_context, bind_personal_context, private_context_envelope,
    )
    from app.stock_chart_research_mcp import ACCEPT_CHUNK, RESEARCH, create_server
    from test_stock_chart_handoff import payload
    from test_stock_chart_transfer import large_export

    spec = importlib.util.spec_from_file_location("verified_stock_transport", module)
    producer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(producer)

    def no_external(event, _args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "sqlite3.connect",
                     "subprocess.Popen", "os.system"}:
            raise RuntimeError("OFFLINE_TRANSFER_CHECK_EXTERNAL_OPERATION_FORBIDDEN")

    sys.addaudithook(no_external)
    _, handoff = large_export.__wrapped__(payload.__wrapped__())
    original = {"status": "OK", "handoff": handoff}
    raw = producer.export_bytes(original)
    manifest = producer.transfer_manifest(raw)
    assert 128 * 1024 < len(raw) <= 8 * 1024 * 1024
    result = {"status": "RUNNING", "scope": "SYNTHETIC_STORED_EXPORT_OFFLINE",
              "transport_version": producer.TRANSPORT_VERSION,
              "stock_module_sha256": sha256(module.read_bytes()).hexdigest(),
              "export_bytes": len(raw), "export_sha256": sha256(raw).hexdigest(),
              "chunk_count": manifest["chunk_count"],
              "financial_calls": 0, "model_calls": 0, "research_requests": 0,
              "monitoring_changes": 0, "NO_SEND": True}
    with tempfile.TemporaryDirectory(prefix="tm-stock-transfer-") as temporary:
        root = Path(temporary).resolve()
        server = create_server(root)
        handler = server.get_request_handler("tools/call").handler

        async def invoke(name, arguments):
            value = await handler(None, CallToolRequestParams(name=name, arguments=arguments))
            assert not value.is_error, value.structured_content
            return value.structured_content

        async def relay():
            for index in reversed(range(manifest["chunk_count"])):
                envelope = producer.export_chunk(raw, export_sha256=manifest["export_sha256"],
                                                 chunk_index=index)
                state = await invoke(ACCEPT_CHUNK, {"chunk_json": json.dumps(envelope)})
                if index:
                    assert state["accepted"] is False and "receipt_reference" not in state
            assert state["accepted"] is True and state["export_sha256"] == manifest["export_sha256"]
            prepared = await invoke(RESEARCH, {"receipt_reference": state["receipt_reference"],
                                               "analysis_as_of": "2026-11-15T03:00:00+09:00"})
            return state, prepared

        state, prepared = asyncio.run(relay())
        receipt = load_handoff_receipt(state["receipt_reference"], artifact_dir=root)
        wire = json.loads((root / ".wire" / state["receipt_reference"]).read_bytes())
        assert receipt["handoff"] == handoff and wire["export_json"].encode() == raw
        assert wire["sha256"] == manifest["export_sha256"]
        assert prepared["technical_evidence_ids"] == [item["evidence_id"] for item in handoff["evidence"]]
        context = private_context_envelope(parse_personal_context(json.dumps({
            "version": "TM_RESEARCH_CONTEXT_V1",
            "instrument": {"ticker": "ZZFIX", "market": "US", "exchange": "NASDAQ",
                           "currency": "USD", "share_basis": "TRADED_SECURITY"},
            "stock": {"receipt_reference": state["receipt_reference"],
                      "handoff_sha256": state["handoff_sha256"],
                      "evidence_ids": prepared["technical_evidence_ids"]},
            "user_inputs": {}, "current_choices": [], "future_scenarios": [],
            "independent_analysis": {"actor": "OFFLINE_FIXTURE", "version": "1",
                                     "summary": "별도 기술 해석 문맥 보존 시험",
                                     "positive_evidence": [], "counter_evidence": []},
        }, ensure_ascii=False)))
        context_before = json.dumps(context, ensure_ascii=False, sort_keys=True)
        bind_personal_context(context, receipt, ticker="ZZFIX", market="US", exchange="NASDAQ",
                              analysis_as_of="2026-11-15T03:00:00+09:00",
                              receipt_reference=state["receipt_reference"])
        assert json.dumps(context, ensure_ascii=False, sort_keys=True) == context_before
        assert receipt["handoff"]["analyst_interpretation"] == handoff["analyst_interpretation"]
        result.update(status="PASS", exact_export_wire_preserved=True, v1_handoff_unchanged=True,
                      prepared_evidence_ids_matched=True, independent_context_bound=True,
                      receipt_reference=state["receipt_reference"], handoff_sha256=state["handoff_sha256"])
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
