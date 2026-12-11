"""Own one official CLI process; transport authorization is not model input."""
import json
import os
from pathlib import Path
import sys

from app.services.official_codex_shadow_transport_service import OfficialShadowError
from app.services.official_codex_production_executor import invoke_official_bound
from app.services.official_transport_input_preflight import PREFLIGHT_REJECT_EXIT, preflight_official_input
from app.services.production_model_transport import CONTRACT_V3, SAVED_B2_CONTRACT, request_from_frame
from app.services.unified_run_artifacts import durable_bytes, sha256_bytes
from app.services.unified_snapshot_contract import encoded


def _reject_before_cli(frame, boundary, exc):
    if frame.get('contract') != CONTRACT_V3:
        return PREFLIGHT_REJECT_EXIT
    from app.services.quality_comparison_failure import worker_pre_cli_receipt

    receipt = worker_pre_cli_receipt(frame, boundary, exc)
    if receipt is not None:
        path = Path(frame["directory"])
        durable_bytes(path / "transport-receipt.json", encoded(receipt) + b'\n', exclusive=True)
    return PREFLIGHT_REJECT_EXIT


def main():
    frame = json.loads(sys.stdin.buffer.read())
    try:
        request = request_from_frame(frame)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if frame.get('contract') != CONTRACT_V3:
            raise
        return _reject_before_cli(frame, 'WORKER_AUTHORIZATION', exc)
    path = Path(frame["directory"])
    binding = request.binding
    try:
        preflight_official_input(prompt=path / "approved-input/prompt.txt",
            schema=path / "approved-input/provider-wire-schema.json", cwd=path / "approved-input", request=request)
    except (OfficialShadowError, ValueError) as exc:
        return _reject_before_cli(frame, 'INPUT_PREFLIGHT', exc)
    try:
        receipt = invoke_official_bound(codex_bin=str(binding.executable), prompt=path / "approved-input/prompt.txt",
            schema=path / "approved-input/provider-wire-schema.json", output=path / "raw-output.json",
            log=path / "events.jsonl", cwd=path / "approved-input", timeout=request.execution_policy.timeout_seconds,
            state_namespace=request.request_id, request=request, receipt_contract=frame['contract'])
    except OfficialShadowError as exc:
        receipt = dict(status="FAIL", error_code=exc.code, process_started=exc.process_started)
        if hasattr(exc,'cli_returncode'):receipt['cli_returncode']=exc.cli_returncode
        if hasattr(exc,'diagnosis'):receipt['diagnosis']=exc.diagnosis
        if exc.code == 'FINAL_OUTPUT_MALFORMED' and hasattr(exc, 'transport_receipt'):
            receipt['transport'] = exc.transport_receipt
    except Exception as exc:
        receipt = dict(status="FAIL", error_code="PRODUCTION_WIRE_INTERNAL_FAILURE", error_type=type(exc).__name__)
    else:
        if frame["contract"] == SAVED_B2_CONTRACT:
            # Bind the completed wire bytes even if the preopen parent exits before its own receipt.
            raw_path = path / "raw-output.json"
            if raw_path.is_file() and not raw_path.is_symlink() and 0 < raw_path.stat().st_size <= 128 * 1024:
                raw = raw_path.read_bytes()
                receipt.update(raw_sha256=sha256_bytes(raw), raw_bytes=len(raw))
        receipt = dict(status="PASS", transport=receipt)
    if request.observe_timeout:
        try:
            end = json.loads((path / 'market-cli-exit.json').read_bytes())
            receipt['execution_observation'] = {k:end.get(k) for k in ('process_started','cli_started_at',
                'ended_at','elapsed_seconds','timed_out','first_event','last_event','completed_turns',
                'first_stdout_seconds','first_stderr_seconds','observation_resolution_seconds','cli_returncode')}
        except (OSError, ValueError, TypeError):
            pass
    content = encoded(receipt) + b'\n'
    # The parent reserved this bounded receipt before spending a model intent.
    if os.environ.get('THESIS_MONITOR_BOUNDED_RESEARCH_RECEIPT') == '1' and len(content) > 128 * 1024:
        content = encoded(dict(status='FAIL',error_code='RESEARCH_TRANSPORT_RECEIPT_RESERVATION_EXCEEDED')) + b'\n'
    durable_bytes(path / "transport-receipt.json", content, exclusive=True)


if __name__ == "__main__":
    raise SystemExit(main())
