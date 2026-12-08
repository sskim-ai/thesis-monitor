from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import signal
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import ValidationError

from app.config import get_settings
from app.services.accepted_decision_v2_runtime_service import (
    RECEIPT_CONTRACT,
    REASONING_EFFORT,
    REASONING_MODEL,
    AcceptedV2ProductionBatchOutputV2,
    AcceptedV2ProductionContext,
    AcceptedV2FundamentalCoreBatch,
    AcceptedV2FundamentalCoreCandidate,
    accepted_v2_fundamental_core_prompt,
    accepted_v2_fundamental_core_output_schema,
    accepted_v2_fundamental_core_ref_catalog_manifest,
    accepted_v2_production_batch_schema_repair_prompt,
    accepted_v2_production_paths,
    accepted_v2_production_prompt,
    accepted_v2_production_repair_prompt,
    accepted_v2_stage2_output_schema,
    accepted_v2_stage2_ref_catalog_manifest,
    build_accepted_v2_production_context,
    load_accepted_v2_production_artifact,
    materialize_accepted_v2_stage2_output,
    parse_accepted_v2_production_batch_output,
    validate_accepted_v2_stage2_candidate,
    validate_accepted_v2_fundamental_core,
    validate_accepted_v2_fundamental_core_batch_scope,
    v2_accepted_production_armed,
    validate_accepted_v2_production_output,
)
from app.services.cross_market_decision_engine_service import (
    DecisionEvidencePacket,
    build_decision_evidence_packet,
)
from app.services.ai_review_service import renew_ai_review_claim
from app.services.codex_runtime_state_service import (
    RUNTIME_STATE_NOT_READY,
    CodexRuntimeStateError,
    prepare_codex_runtime_state,
)
from app.services.codex_network_transport_service import (
    NETWORK_READINESS_CONTRACT,
    CodexTransportError,
    CodexTransportFailureType,
    codex_tls_environment,
    classify_codex_transport_failure,
    diagnose_codex_transport_failure,
    probe_codex_network_readiness,
    retryable_codex_transport_failure,
)
from app.services.packet_owned_technical_context_service import (
    PacketOwnedTechnicalContext,
    packet_owned_context_for_stock,
)
V2_REASONING_BATCH_SIZE = 3
V2_BATCH_SCHEMA_REPAIR_LIMIT = 1
V2_TRANSPORT_ATTEMPT_LIMIT = 2
V2_TRANSPORT_BACKOFF_SECONDS = 2.0

logger = logging.getLogger(__name__)
V2_STAGE_RECEIPT_CONTRACT = "accepted-v2-generation-stage-v1"


class V2InterruptionReason(StrEnum):
    COMMAND_TIMEOUT = "COMMAND_TIMEOUT"
    AUTHORIZED_CANCEL = "AUTHORIZED_CANCEL"
    PRODUCTION_DEADLINE = "PRODUCTION_DEADLINE"
    CLAIM_OWNERSHIP_LOST = "CLAIM_OWNERSHIP_LOST"
    PROCESS_SHUTDOWN = "PROCESS_SHUTDOWN"
    OTHER_INTERRUPTION = "OTHER_INTERRUPTION"


class V2GenerationInterrupted(RuntimeError):
    def __init__(self, reason: V2InterruptionReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True)
class V2CommandDeadline:
    started_at: float
    timeout_seconds: int

    @classmethod
    def start(cls, timeout_seconds: int) -> "V2CommandDeadline":
        if timeout_seconds < 1:
            raise ValueError("v2_command_timeout_must_be_positive")
        return cls(started_at=time.monotonic(), timeout_seconds=timeout_seconds)

    def remaining_seconds(self, *, now: float | None = None) -> int:
        current = time.monotonic() if now is None else now
        return max(0, math.ceil(self.started_at + self.timeout_seconds - current))

    def require_remaining_seconds(self) -> int:
        remaining = self.remaining_seconds()
        if remaining < 1:
            raise CodexTransportError(
                CodexTransportFailureType.MODEL_TIMEOUT,
                attempts=0,
            )
        return remaining


_INTERRUPTION_LOCK = threading.Lock()
_INTERRUPTION_REASON: V2InterruptionReason | None = None


def _requested_interruption() -> V2InterruptionReason | None:
    with _INTERRUPTION_LOCK:
        return _INTERRUPTION_REASON


@contextmanager
def v2_interruption_signal_context():
    """Translate process signals into a claim-bound terminal V2 outcome."""

    if threading.current_thread() is not threading.main_thread():
        yield
        return

    global _INTERRUPTION_REASON
    previous: dict[int, object] = {}

    def request_interruption(signum: int, _frame: object) -> None:
        global _INTERRUPTION_REASON
        reason = (
            V2InterruptionReason.AUTHORIZED_CANCEL
            if signum == signal.SIGINT
            else V2InterruptionReason.PROCESS_SHUTDOWN
        )
        with _INTERRUPTION_LOCK:
            _INTERRUPTION_REASON = reason

    with _INTERRUPTION_LOCK:
        _INTERRUPTION_REASON = None
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.getsignal(signum)
        signal.signal(signum, request_interruption)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        with _INTERRUPTION_LOCK:
            _INTERRUPTION_REASON = None


class V2CLIPathPreconditionError(ValueError):
    """Raised before Codex starts when a local invocation path is invalid."""


class _ClaimLeaseHeartbeat:
    def __init__(
        self,
        *,
        packet_id: str,
        claim_id: str,
        owner: str,
        fencing_token: str,
        interval_seconds: float,
    ) -> None:
        self.packet_id = packet_id
        self.claim_id = claim_id
        self.owner = owner
        self.fencing_token = fencing_token
        self.interval_seconds = interval_seconds
        self.renewal_count = 0
        self.ownership_lost = False
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"claim-heartbeat-{claim_id[:8]}",
            daemon=True,
        )

    def _renew(self) -> None:
        result = renew_ai_review_claim(
            self.packet_id,
            self.claim_id,
            owner=self.owner,
            fencing_token=self.fencing_token,
        )
        if result.status != "renewed":
            self.ownership_lost = True
            self._stop.set()
            return
        self.renewal_count = result.heartbeat_count

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self._renew()

    def __enter__(self) -> "_ClaimLeaseHeartbeat":
        self._renew()
        if self.ownership_lost:
            raise ValueError("v2_production_stale_claim")
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join(timeout=max(1.0, self.interval_seconds * 2))


def _read_json(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected_json_object:{path}")
    return value


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(value.rstrip() + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _repository_path(path: Path) -> Path:
    if path.is_absolute():
        return path.resolve()
    return (_repository_root() / path).resolve()


def _root() -> Path:
    return _repository_path(Path(get_settings().data_dir)) / "ai_review"


def _runtime_state_root() -> Path:
    return _root().parent / "codex_runtime_state" / "v2"


def _signed_in_codex_bin() -> str:
    candidates = (
        os.environ.get("CODEX_CLI_BIN"),
        "/Applications/ChatGPT.app/Contents/Resources/codex",
        shutil.which("codex"),
        "/Users/LOCAL_OPERATOR/Applications/Codex.app/Contents/Resources/codex",
    )
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise ValueError("signed_in_codex_cli_missing")


def _invoke_signed_in_codex(
    *,
    codex_bin: str,
    prompt: Path,
    output: Path,
    log: Path,
    schema: Path,
    cwd: Path,
    timeout: int,
    state_namespace: str,
    official_shadow=None,
) -> dict[str, object]:
    if official_shadow is not None:
        from app.services.official_codex_shadow_transport_service import (
            OfficialShadowError,
            OfficialShadowRequest,
            invoke_official_shadow,
        )

        if isinstance(official_shadow, OfficialShadowRequest):
            from app.services.official_transport_input_preflight import preflight_official_input

            preflight_official_input(prompt=prompt, schema=schema, cwd=cwd, request=official_shadow)
            return invoke_official_shadow(
                codex_bin=codex_bin,
                prompt=prompt,
                output=output,
                log=log,
                schema=schema,
                cwd=cwd,
                timeout=timeout,
                state_namespace=state_namespace,
                request=official_shadow,
            )
    from app.services.fixture_context_authority import reject_test_only_production
    checked_prompt, checked_schema = _repository_path(prompt), _repository_path(schema)
    if checked_prompt.is_file() and checked_schema.is_file():
        reject_test_only_production({"prompt": checked_prompt.read_text(), "response_schema": _read_json(checked_schema)})
    if official_shadow is not None:
        raise OfficialShadowError("REQUEST_CONTRACT_INVALID")
    invocation_paths = {
        "cwd": _repository_path(cwd),
        "prompt": _repository_path(prompt),
        "output": _repository_path(output),
        "log": _repository_path(log),
        "schema": _repository_path(schema),
    }
    invocation_paths["output"].parent.mkdir(parents=True, exist_ok=True)
    invocation_paths["log"].parent.mkdir(parents=True, exist_ok=True)
    checks = {
        "cwd_is_absolute": invocation_paths["cwd"].is_absolute(),
        "cwd_exists": invocation_paths["cwd"].is_dir(),
        "schema_is_absolute": invocation_paths["schema"].is_absolute(),
        "schema_exists": invocation_paths["schema"].is_file(),
        "prompt_exists": invocation_paths["prompt"].is_file(),
        "output_parent_exists": invocation_paths["output"].parent.is_dir(),
        "log_parent_exists": invocation_paths["log"].parent.is_dir(),
    }
    logger.info(
        "v2_codex_cli_path_preflight %s",
        " ".join(f"{key}={str(value).lower()}" for key, value in checks.items()),
    )
    if not all(checks.values()):
        failed = ",".join(key for key, value in checks.items() if not value)
        raise V2CLIPathPreconditionError(f"v2_cli_path_precondition_failed:{failed}")

    runtime_state = prepare_codex_runtime_state(
        _runtime_state_root(),
        namespace=state_namespace,
    )
    logger.info(
        "v2_codex_runtime_state_preflight contract=%s namespace_hash=%s "
        "ownership=%s mode=%s sqlite_wal_probe=%s auth_reference=%s",
        runtime_state.contract,
        runtime_state.namespace_hash,
        runtime_state.ownership,
        runtime_state.mode,
        runtime_state.sqlite_wal_probe,
        runtime_state.signed_in_auth_reference,
    )
    tls_configuration = codex_tls_environment(runtime_state.environment())
    logger.info(
        "v2_codex_tls_preflight trust_source=%s ca_bundle_path=%s verification=enabled",
        tls_configuration.trust_source,
        tls_configuration.ca_bundle_path or "codex-built-in",
    )

    command = [
        codex_bin,
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "-m",
        REASONING_MODEL,
        "-c",
        f'model_reasoning_effort="{REASONING_EFFORT}"',
        "--output-schema",
        str(invocation_paths["schema"]),
        "-o",
        str(invocation_paths["output"]),
        "-",
    ]
    invocation_paths["log"].unlink(missing_ok=True)
    deadline = V2CommandDeadline.start(timeout)
    total_network_probe_attempts = 0
    for transport_attempt in range(1, V2_TRANSPORT_ATTEMPT_LIMIT + 1):
        readiness = probe_codex_network_readiness()
        total_network_probe_attempts += readiness.attempts
        logger.info(
            "v2_codex_network_preflight contract=%s ready=%s attempts=%s "
            "resolved_address_count=%s failure_type=%s",
            readiness.contract,
            str(readiness.ready).lower(),
            readiness.attempts,
            readiness.resolved_address_count,
            readiness.failure_type.value if readiness.failure_type else "none",
        )
        if not readiness.ready:
            assert readiness.failure_type is not None
            raise CodexTransportError(
                readiness.failure_type,
                attempts=total_network_probe_attempts,
            )

        remaining_timeout = deadline.require_remaining_seconds()
        invocation_paths["output"].unlink(missing_ok=True)
        attempt_log = invocation_paths["log"].with_name(
            f"{invocation_paths['log'].name}.attempt-{transport_attempt:02d}.tmp"
        )
        timed_out = False
        try:
            with (
                invocation_paths["prompt"].open(encoding="utf-8") as stdin,
                attempt_log.open("w", encoding="utf-8") as stdout,
            ):
                process = subprocess.run(
                    command,
                    cwd=invocation_paths["cwd"],
                    env=tls_configuration.environment,
                    stdin=stdin,
                    stdout=stdout,
                    stderr=subprocess.STDOUT,
                    timeout=remaining_timeout,
                    check=False,
                    text=True,
                )
        except subprocess.TimeoutExpired:
            timed_out = True
            process = None

        try:
            log_text = attempt_log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
        with invocation_paths["log"].open("a", encoding="utf-8") as combined_log:
            combined_log.write(
                f"\n--- codex transport attempt {transport_attempt}/"
                f"{V2_TRANSPORT_ATTEMPT_LIMIT} ---\n"
            )
            combined_log.write(log_text)
        attempt_log.unlink(missing_ok=True)

        requested_interruption = _requested_interruption()
        signal_returncodes = {
            -signal.SIGINT,
            -signal.SIGTERM,
            128 + signal.SIGINT,
            128 + signal.SIGTERM,
        }
        if requested_interruption is not None:
            raise V2GenerationInterrupted(requested_interruption)
        if process is not None and process.returncode in signal_returncodes:
            reason = (
                V2InterruptionReason.AUTHORIZED_CANCEL
                if abs(process.returncode) in {signal.SIGINT, 128 + signal.SIGINT}
                else V2InterruptionReason.PROCESS_SHUTDOWN
            )
            raise V2GenerationInterrupted(reason)

        if (
            not timed_out
            and process is not None
            and process.returncode == 0
            and invocation_paths["output"].exists()
            and invocation_paths["output"].stat().st_size
        ):
            return {
                "contract": NETWORK_READINESS_CONTRACT,
                "network_probe_attempts": total_network_probe_attempts,
                "transport_attempts": transport_attempt,
                "retry_recovered": transport_attempt > 1,
            }

        if any(
            marker in log_text.casefold()
            for marker in (
                "readonly database",
                "failed to open state db",
                "failed to initialize in-process app-server client",
            )
        ):
            raise CodexRuntimeStateError(
                f"{RUNTIME_STATE_NOT_READY}:codex_app_server_initialization_failed"
            )

        diagnostic = diagnose_codex_transport_failure(
            log_text,
            timed_out=timed_out,
        )
        failure_type = diagnostic.failure_type
        can_retry = (
            retryable_codex_transport_failure(failure_type)
            and transport_attempt < V2_TRANSPORT_ATTEMPT_LIMIT
            and deadline.remaining_seconds() > V2_TRANSPORT_BACKOFF_SECONDS + 1
        )
        if can_retry:
            logger.warning(
                "v2_codex_transport_retry failure_type=%s attempt=%s max_attempts=%s",
                failure_type.value,
                transport_attempt,
                V2_TRANSPORT_ATTEMPT_LIMIT,
            )
            time.sleep(V2_TRANSPORT_BACKOFF_SECONDS)
            continue
        raise CodexTransportError(
            failure_type,
            attempts=transport_attempt,
            raw_diagnostic_token=diagnostic.raw_diagnostic_token,
        )

    raise CodexTransportError(
        classify_codex_transport_failure(""),
        attempts=V2_TRANSPORT_ATTEMPT_LIMIT,
    )


def _claim(packet_id: str, claim_id: str) -> dict[str, object]:
    value = _read_json(_root() / "claims" / f"{packet_id}.json")
    if value.get("packet_id") != packet_id or value.get("claim_id") != claim_id:
        raise ValueError("v2_production_stale_claim")
    return value


def _paths(claim: Mapping[str, object], claim_id: str) -> dict[str, Path]:
    final_review = Path(str(claim.get("final_output_path") or ""))
    if not final_review.name:
        raise ValueError("v2_production_final_review_path_missing")
    return accepted_v2_production_paths(
        _repository_path(final_review),
        claim_id=claim_id,
    )


def _stage_receipt_path(paths: Mapping[str, Path]) -> Path:
    return paths["receipt"].with_name(
        paths["receipt"].name.replace(".decision-v2-receipt.json", ".decision-v2-stage.json")
    )


def _generation_identity(
    packet_id: str,
    claim_id: str,
    claim: Mapping[str, object],
) -> dict[str, object]:
    if (
        str(claim.get("packet_id") or "") != packet_id
        or str(claim.get("claim_id") or "") != claim_id
    ):
        raise ValueError("v2_generation_claim_identity_mismatch")
    packet: dict[str, object] = {}
    packet_path = Path(str(claim.get("packet_path") or ""))
    if packet_path.name:
        try:
            packet = _read_json(_repository_path(packet_path))
        except (FileNotFoundError, ValueError, json.JSONDecodeError):
            packet = {}
    claim_generation = int(claim.get("claim_generation") or 0)
    return {
        "generation_id": f"{packet_id}:{claim_id}:{claim_generation}",
        "market": str(claim.get("market") or packet.get("market") or ""),
        "business_date": str(packet.get("assessment_date") or ""),
        "run_id": str(packet.get("source_monitor_run_id") or ""),
        "claim_owner": str(claim.get("owner") or ""),
        "fencing_token": str(claim.get("fencing_token") or claim_id),
        "claim_generation": claim_generation,
    }


def _record_stage(
    packet_id: str,
    claim_id: str,
    *,
    stage: str,
    batch_number: int | None = None,
    subject_count: int | None = None,
    reason: str | None = None,
    terminal_state: str | None = None,
    claim_snapshot: Mapping[str, object] | None = None,
) -> None:
    try:
        claim = dict(claim_snapshot) if claim_snapshot is not None else _claim(packet_id, claim_id)
        paths = _paths(claim, claim_id)
        path = _stage_receipt_path(paths)
        identity = _generation_identity(packet_id, claim_id, claim)
        receipt = _read_json(path) if path.exists() else {
            "contract": V2_STAGE_RECEIPT_CONTRACT,
            "packet_id": packet_id,
            "claim_id": claim_id,
            **identity,
            "terminal_state": "ACTIVE",
            "stages": [],
        }
        if (
            receipt.get("generation_id") is not None
            and any(receipt.get(key) != identity[key] for key in identity)
        ):
            return
        receipt.update(identity)
        recorded_at = datetime.now(UTC).isoformat()
        stages = receipt.setdefault("stages", [])
        if isinstance(stages, list):
            stages.append(
                {
                    "stage": stage,
                    "generation_id": identity["generation_id"],
                    "fencing_token": identity["fencing_token"],
                    "batch_number": batch_number,
                    "subject_count": subject_count,
                    "reason": reason,
                    "recorded_at": recorded_at,
                }
            )
        receipt["latest_stage"] = stage
        receipt["updated_at"] = recorded_at
        if terminal_state is not None:
            receipt["terminal_state"] = terminal_state
            receipt["completed_at"] = recorded_at
        _atomic_json(path, receipt)
    except (FileNotFoundError, ValueError, json.JSONDecodeError):
        return


def _schema_validation_errors(exc: ValidationError) -> tuple[str, ...]:
    return tuple(
        ":".join(
            (
                ".".join(str(part) for part in error["loc"]),
                str(error["type"]),
                str(error["msg"]),
            )
        )
        for error in exc.errors()
    )


async def prepare_context(packet_id: str, claim_id: str) -> dict[str, object]:
    if not v2_accepted_production_armed():
        return {"status": "NOT_ACTIVE", "packet_id": packet_id}
    claim = _claim(packet_id, claim_id)
    packet = _read_json(_repository_path(Path(str(claim.get("packet_path") or ""))))
    stocks = [row for row in packet.get("stocks") or () if isinstance(row, Mapping)]
    if not stocks:
        raise ValueError("v2_production_packet_stocks_missing")
    evidence_packets: list[DecisionEvidencePacket] = []
    technical_contexts: list[PacketOwnedTechnicalContext] = []
    for stock in stocks:
        technical_context = packet_owned_context_for_stock(packet=packet, stock=stock)
        technical_contexts.append(technical_context)
        evidence_packets.append(
            build_decision_evidence_packet(
                packet=packet,
                stock=stock,
                technical_context=technical_context,
            )
        )
    context = build_accepted_v2_production_context(
        packet=packet,
        claim_id=claim_id,
        evidence_packets=evidence_packets,
    )
    from app.services.legacy_context_authority import verify_legacy_context
    verify_legacy_context(context)
    paths = _paths(claim, claim_id)
    _atomic_json(paths["context"], context.model_dump(mode="json"))
    _atomic_json(
        paths["core_schema"],
        accepted_v2_fundamental_core_output_schema(context),
    )
    _atomic_json(
        paths["schema"],
        accepted_v2_stage2_output_schema(context),
    )
    _atomic_text(paths["core_prompt"], accepted_v2_fundamental_core_prompt(context))
    _record_stage(
        packet_id,
        claim_id,
        stage="context_ready",
        subject_count=len(context.selected_subjects),
    )
    return {
        "status": "CONTEXT_READY",
        "packet_id": packet_id,
        "claim_id": claim_id,
        "market": context.market,
        "subjects": list(context.selected_subjects),
        "technical_context_counts": {
            status: sum(row.status == status for row in technical_contexts)
            for status in ("FULL", "PARTIAL_SAFE", "UNAVAILABLE", "INVALID")
        },
        "context_path": str(paths["context"]),
        "core_prompt_path": str(paths["core_prompt"]),
        "core_schema_path": str(paths["core_schema"]),
        "core_temp_output_path": str(paths["core_temp"]),
        "prompt_path": str(paths["prompt"]),
        "schema_path": str(paths["schema"]),
        "temp_output_path": str(paths["temp"]),
        "final_output_path": str(paths["final"]),
    }


def validate_output(packet_id: str, claim_id: str) -> dict[str, object]:
    claim = _claim(packet_id, claim_id)
    paths = _paths(claim, claim_id)
    identity = _generation_identity(packet_id, claim_id, claim)
    context = AcceptedV2ProductionContext.model_validate(_read_json(paths["context"]))
    trusted_core_batch = AcceptedV2FundamentalCoreBatch.model_validate(
        _read_json(paths["core_temp"])
    )
    output = parse_accepted_v2_production_batch_output(_read_json(paths["temp"]))
    artifact = validate_accepted_v2_production_output(
        context,
        output,
        trusted_fundamental_core_batch=trusted_core_batch,
    )
    _atomic_json(paths["final"], artifact.model_dump(mode="json"))
    packet = _read_json(_repository_path(Path(str(claim.get("packet_path") or ""))))
    load_accepted_v2_production_artifact(
        paths["final"],
        packet=packet,
        claim_id=claim_id,
        trusted_fundamental_core_batch=trusted_core_batch,
    )
    receipt = {
        "contract": RECEIPT_CONTRACT,
        "status": artifact.status,
        "packet_id": packet_id,
        "claim_id": claim_id,
        **identity,
        "terminal_state": "ACCEPTED",
        "accepted": True,
        "delivery_eligible": True,
        "compatibility_fallback_eligible": False,
        "subjects": list(artifact.selected_subjects),
        "ready_count": artifact.ready_count,
        "not_ready_count": artifact.not_ready_count,
        "reasoning_model": artifact.reasoning_model,
        "reasoning_effort": artifact.reasoning_effort,
        "message_quality": artifact.message_quality,
        "raw_candidate_visible": 0,
        "production_send": 0,
        "validated_at": artifact.validated_at,
    }
    _atomic_json(paths["receipt"], receipt)
    return receipt


def _safe_suppression_receipt(
    packet_id: str,
    claim_id: str,
    *,
    reason: str,
    transport_failure_type: str | None = None,
    transport_diagnostic_token: str | None = None,
    terminal_state: str = "SUPPRESSED",
    interruption_reason: V2InterruptionReason | None = None,
    claim_snapshot: Mapping[str, object] | None = None,
) -> dict[str, object]:
    claim: dict[str, object] | None = None
    paths: dict[str, Path] | None = None
    identity: dict[str, object] = {}
    try:
        claim = dict(claim_snapshot) if claim_snapshot is not None else _claim(packet_id, claim_id)
        paths = _paths(claim, claim_id)
        identity = _generation_identity(packet_id, claim_id, claim)
        if paths["receipt"].exists():
            existing = _read_json(paths["receipt"])
            if (
                existing.get("status") in {"PASS", "PARTIAL_SAFE"}
                and existing.get("packet_id") == packet_id
                and existing.get("claim_id") == claim_id
            ):
                return existing
        if paths["final"].exists():
            accepted_artifact = _read_json(paths["final"])
            if (
                accepted_artifact.get("status") in {"PASS", "PARTIAL_SAFE"}
                and accepted_artifact.get("packet_id") == packet_id
                and accepted_artifact.get("claim_id") == claim_id
            ):
                preserved = {
                    "contract": RECEIPT_CONTRACT,
                    "status": accepted_artifact["status"],
                    "packet_id": packet_id,
                    "claim_id": claim_id,
                    **identity,
                    "terminal_state": "ACCEPTED",
                    "accepted": True,
                    "delivery_eligible": True,
                    "compatibility_fallback_eligible": False,
                    "accepted_artifact_preserved": True,
                    "recorded_at": datetime.now(UTC).isoformat(),
                }
                _atomic_json(paths["receipt"], preserved)
                return preserved
    except (FileNotFoundError, ValueError, json.JSONDecodeError):
        claim = None
        paths = None
        identity = {}

    candidate_persisted = False
    if paths is not None:
        candidate_persisted = paths["temp"].exists() or any(
            paths["temp"].parent.glob(f"{paths['temp'].stem}.batch-*.json")
        )
    completed_at = datetime.now(UTC).isoformat()
    receipt = {
        "contract": RECEIPT_CONTRACT,
        "status": "V2_DECISION_SUPPRESSED_SAFE",
        "packet_id": packet_id,
        "claim_id": claim_id,
        **identity,
        "reason": reason,
        "terminal_state": terminal_state,
        "interruption_reason": interruption_reason.value if interruption_reason else None,
        "candidate_persisted": candidate_persisted,
        "accepted": False,
        "delivery_eligible": False,
        "compatibility_fallback_eligible": True,
        "fallback_eligibility_preserved": True,
        "raw_candidate_visible": 0,
        "rejected_decision_sent": 0,
        "completed_at": completed_at,
        "recorded_at": completed_at,
    }
    if transport_failure_type:
        receipt["transport_failure_type"] = transport_failure_type
    if transport_diagnostic_token:
        receipt["transport_diagnostic_token"] = transport_diagnostic_token
    try:
        if paths is None:
            raise FileNotFoundError
        _atomic_json(paths["receipt"], receipt)
    except (FileNotFoundError, ValueError, json.JSONDecodeError):
        pass
    return receipt


def _terminal_suppression_receipt(
    packet_id: str,
    claim_id: str,
    *,
    claim: Mapping[str, object],
    reason: str,
    terminal_state: str,
    interruption_reason: V2InterruptionReason | None = None,
    transport_failure_type: str | None = None,
    transport_diagnostic_token: str | None = None,
) -> dict[str, object]:
    receipt = _safe_suppression_receipt(
        packet_id,
        claim_id,
        reason=reason,
        terminal_state=terminal_state,
        interruption_reason=interruption_reason,
        transport_failure_type=transport_failure_type,
        transport_diagnostic_token=transport_diagnostic_token,
        claim_snapshot=claim,
    )
    if receipt.get("status") in {"PASS", "PARTIAL_SAFE"}:
        return receipt
    stage = {
        "INTERRUPTED": "interrupted",
        "TIMED_OUT": "timed_out",
        "FAILED": "failed",
    }.get(terminal_state, "suppressed_safe")
    _record_stage(
        packet_id,
        claim_id,
        stage=stage,
        reason=reason,
        terminal_state=terminal_state,
        claim_snapshot=claim,
    )
    return receipt


def record_unexpected_terminal_failure(
    packet_id: str,
    claim_id: str,
    *,
    reason: str,
) -> dict[str, object]:
    """Persist a terminal failure before allowing an unexpected defect to surface."""

    try:
        claim = _claim(packet_id, claim_id)
    except (FileNotFoundError, ValueError, json.JSONDecodeError):
        return _safe_suppression_receipt(
            packet_id,
            claim_id,
            reason=reason,
            terminal_state="FAILED",
        )
    return _terminal_suppression_receipt(
        packet_id,
        claim_id,
        claim=claim,
        reason=reason,
        terminal_state="FAILED",
    )


async def _generate_claim_owned(
    packet_id: str,
    claim_id: str,
    *,
    timeout: int,
) -> dict[str, object]:
    prepared = await prepare_context(packet_id, claim_id)
    if prepared.get("status") != "CONTEXT_READY":
        return prepared
    codex_bin = _signed_in_codex_bin()
    _record_stage(packet_id, claim_id, stage="model_path_ready")
    claim = _claim(packet_id, claim_id)
    paths = _paths(claim, claim_id)
    context = AcceptedV2ProductionContext.model_validate(_read_json(paths["context"]))
    ownership = {row.ticker: row for row in context.evidence_ownership}
    fundamental_cores: list[AcceptedV2FundamentalCoreCandidate] = []
    candidates = []
    adjudications = []
    batch_schema_repair_count = 0
    candidate_repair_count = 0
    transport_telemetry: list[dict[str, object]] = []
    for index in range(0, len(context.selected_subjects), V2_REASONING_BATCH_SIZE):
        subjects = context.selected_subjects[index : index + V2_REASONING_BATCH_SIZE]
        batch_number = index // V2_REASONING_BATCH_SIZE + 1
        core_prompt = paths["core_prompt"].with_name(
            f"{paths['core_prompt'].stem}.batch-{batch_number:02d}.txt"
        )
        core_output = paths["core_temp"].with_name(
            f"{paths['core_temp'].stem}.batch-{batch_number:02d}.json"
        )
        core_log = paths["core_log"].with_name(
            f"{paths['core_log'].stem}.batch-{batch_number:02d}.log"
        )
        core_schema = paths["core_schema"].with_name(
            f"{paths['core_schema'].stem}.batch-{batch_number:02d}.json"
        )
        core_ref_catalog = paths["core_schema"].with_name(
            f"{paths['core_schema'].stem}.batch-{batch_number:02d}.ref-catalog.json"
        )
        _atomic_text(
            core_prompt,
            accepted_v2_fundamental_core_prompt(context, subjects=subjects),
        )
        _atomic_json(
            core_schema,
            accepted_v2_fundamental_core_output_schema(context, subjects=subjects),
        )
        _atomic_json(
            core_ref_catalog,
            accepted_v2_fundamental_core_ref_catalog_manifest(
                context,
                subjects=subjects,
            ),
        )
        _record_stage(
            packet_id,
            claim_id,
            stage="fundamental_core_invoking",
            batch_number=batch_number,
            subject_count=len(subjects),
        )
        transport_telemetry.append(
            _invoke_signed_in_codex(
                codex_bin=codex_bin,
                prompt=core_prompt,
                output=core_output,
                log=core_log,
                schema=core_schema,
                cwd=paths["core_prompt"].parent,
                timeout=timeout,
                state_namespace=claim_id,
            )
        )
        core_batch = AcceptedV2FundamentalCoreBatch.model_validate(
            _read_json(core_output)
        )
        scope_errors = validate_accepted_v2_fundamental_core_batch_scope(
            core_batch,
            context,
            subjects=subjects,
        )
        if scope_errors:
            raise ValueError("v2_production_fundamental_core_scope_mismatch")
        batch_cores = {row.ticker: row for row in core_batch.cores}
        for ticker in subjects:
            errors = validate_accepted_v2_fundamental_core(
                batch_cores[ticker], ownership[ticker]
            )
            if errors:
                raise ValueError(
                    "v2_production_fundamental_core_invalid:"
                    + ticker
                    + ":"
                    + ",".join(errors)
                )
            fundamental_cores.append(batch_cores[ticker])
    _atomic_json(
        paths["core_temp"],
        AcceptedV2FundamentalCoreBatch(
            packet_id=context.packet_id,
            claim_id=context.claim_id,
            market=context.market,
            assessment_date=context.assessment_date,
            cores=tuple(fundamental_cores),
        ).model_dump(mode="json"),
    )
    cores_by_ticker = {row.ticker: row for row in fundamental_cores}
    for index in range(0, len(context.selected_subjects), V2_REASONING_BATCH_SIZE):
        subjects = context.selected_subjects[index : index + V2_REASONING_BATCH_SIZE]
        batch_number = index // V2_REASONING_BATCH_SIZE + 1
        batch_prompt = paths["prompt"].with_name(
            f"{paths['prompt'].stem}.batch-{batch_number:02d}.txt"
        )
        batch_output = paths["temp"].with_name(
            f"{paths['temp'].stem}.batch-{batch_number:02d}.json"
        )
        batch_log = paths["log"].with_name(f"{paths['log'].stem}.batch-{batch_number:02d}.log")
        batch_schema = paths["schema"].with_name(
            f"{paths['schema'].stem}.batch-{batch_number:02d}.json"
        )
        batch_ref_catalog = paths["schema"].with_name(
            f"{paths['schema'].stem}.batch-{batch_number:02d}.ref-catalog.json"
        )
        _atomic_json(
            batch_schema,
            accepted_v2_stage2_output_schema(
                context,
                subjects=subjects,
                fundamental_cores=tuple(
                    cores_by_ticker[ticker] for ticker in subjects
                ),
            ),
        )
        _atomic_json(
            batch_ref_catalog,
            accepted_v2_stage2_ref_catalog_manifest(
                context,
                subjects=subjects,
                fundamental_cores=tuple(
                    cores_by_ticker[ticker] for ticker in subjects
                ),
            ),
        )
        _atomic_text(
            batch_prompt,
            accepted_v2_production_prompt(
                context,
                fundamental_cores=tuple(cores_by_ticker[ticker] for ticker in subjects),
                subjects=subjects,
            ),
        )
        _record_stage(
            packet_id,
            claim_id,
            stage="model_invoking",
            batch_number=batch_number,
            subject_count=len(subjects),
        )
        transport_telemetry.append(
            _invoke_signed_in_codex(
                codex_bin=codex_bin,
                prompt=batch_prompt,
                output=batch_output,
                log=batch_log,
                schema=batch_schema,
                cwd=paths["prompt"].parent,
                timeout=timeout,
                state_namespace=claim_id,
            )
        )
        raw_batch = _read_json(batch_output)
        _record_stage(
            packet_id,
            claim_id,
            stage="candidate_batch_created",
            batch_number=batch_number,
            subject_count=len(subjects),
        )
        try:
            batch = materialize_accepted_v2_stage2_output(
                context,
                raw_batch,
                fundamental_cores=tuple(
                    cores_by_ticker[ticker] for ticker in subjects
                ),
                subjects=subjects,
            )
        except ValidationError as exc:
            if V2_BATCH_SCHEMA_REPAIR_LIMIT != 1:
                raise
            schema_repair_prompt = paths["prompt"].with_name(
                f"{paths['prompt'].stem}.batch-{batch_number:02d}.schema-repair.txt"
            )
            schema_repair_output = paths["temp"].with_name(
                f"{paths['temp'].stem}.batch-{batch_number:02d}.schema-repair.json"
            )
            schema_repair_log = paths["log"].with_name(
                f"{paths['log'].stem}.batch-{batch_number:02d}.schema-repair.log"
            )
            _atomic_text(
                schema_repair_prompt,
                accepted_v2_production_batch_schema_repair_prompt(
                    context,
                    fundamental_cores=tuple(
                        cores_by_ticker[ticker] for ticker in subjects
                    ),
                    subjects=subjects,
                    rejected_output=raw_batch,
                    validation_errors=_schema_validation_errors(exc),
                ),
            )
            transport_telemetry.append(
                _invoke_signed_in_codex(
                    codex_bin=codex_bin,
                    prompt=schema_repair_prompt,
                    output=schema_repair_output,
                    log=schema_repair_log,
                    schema=batch_schema,
                    cwd=paths["prompt"].parent,
                    timeout=timeout,
                    state_namespace=claim_id,
                )
            )
            batch = materialize_accepted_v2_stage2_output(
                context,
                _read_json(schema_repair_output),
                fundamental_cores=tuple(
                    cores_by_ticker[ticker] for ticker in subjects
                ),
                subjects=subjects,
            )
            batch_schema_repair_count += 1
        if (
            batch.packet_id != context.packet_id
            or batch.claim_id != context.claim_id
            or batch.market != context.market
            or batch.assessment_date != context.assessment_date
            or {row.ticker for row in batch.candidates} != set(subjects)
            or tuple(batch.fundamental_cores)
            != tuple(cores_by_ticker[ticker] for ticker in subjects)
        ):
            raise ValueError("v2_production_batch_identity_or_scope_mismatch")
        batch_candidates = {row.ticker: row for row in batch.candidates}
        batch_adjudications = {row.ticker: row for row in batch.adjudications}
        if len(batch_adjudications) != len(batch.adjudications):
            raise ValueError("v2_production_duplicate_batch_adjudication")
        packets = {row.ticker: row for row in context.evidence_packets}
        for ticker in subjects:
            validation = validate_accepted_v2_stage2_candidate(
                packets[ticker],
                batch_candidates[ticker],
                cores_by_ticker[ticker],
                ownership[ticker],
            )
            combined_errors = validation.errors
            if not combined_errors:
                continue
            repair_prompt = paths["prompt"].with_name(
                f"{paths['prompt'].stem}.batch-{batch_number:02d}.{ticker}.repair.txt"
            )
            repair_output = paths["temp"].with_name(
                f"{paths['temp'].stem}.batch-{batch_number:02d}.{ticker}.repair.json"
            )
            repair_log = paths["log"].with_name(
                f"{paths['log'].stem}.batch-{batch_number:02d}.{ticker}.repair.log"
            )
            repair_schema = paths["schema"].with_name(
                f"{paths['schema'].stem}.batch-{batch_number:02d}.{ticker}.repair.json"
            )
            repair_ref_catalog = paths["schema"].with_name(
                f"{paths['schema'].stem}.batch-{batch_number:02d}.{ticker}.repair.ref-catalog.json"
            )
            _atomic_json(
                repair_schema,
                accepted_v2_stage2_output_schema(
                    context,
                    subjects=(ticker,),
                    fundamental_cores=(cores_by_ticker[ticker],),
                ),
            )
            _atomic_json(
                repair_ref_catalog,
                accepted_v2_stage2_ref_catalog_manifest(
                    context,
                    subjects=(ticker,),
                    fundamental_cores=(cores_by_ticker[ticker],),
                ),
            )
            _atomic_text(
                repair_prompt,
                accepted_v2_production_repair_prompt(
                    context,
                    fundamental_core=cores_by_ticker[ticker],
                    ticker=ticker,
                    rejected_candidate=batch_candidates[ticker],
                    validation_errors=combined_errors,
                ),
            )
            transport_telemetry.append(
                _invoke_signed_in_codex(
                    codex_bin=codex_bin,
                    prompt=repair_prompt,
                    output=repair_output,
                    log=repair_log,
                    schema=repair_schema,
                    cwd=paths["prompt"].parent,
                    timeout=timeout,
                    state_namespace=claim_id,
                )
            )
            repaired = materialize_accepted_v2_stage2_output(
                context,
                _read_json(repair_output),
                fundamental_cores=(cores_by_ticker[ticker],),
                subjects=(ticker,),
            )
            if (
                repaired.packet_id != context.packet_id
                or repaired.claim_id != context.claim_id
                or repaired.market != context.market
                or repaired.assessment_date != context.assessment_date
                or len(repaired.candidates) != 1
                or repaired.candidates[0].ticker != ticker
                or any(row.ticker != ticker for row in repaired.adjudications)
                or tuple(repaired.fundamental_cores) != (cores_by_ticker[ticker],)
            ):
                raise ValueError("v2_production_repair_identity_or_scope_mismatch")
            repaired_validation = validate_accepted_v2_stage2_candidate(
                packets[ticker],
                repaired.candidates[0],
                cores_by_ticker[ticker],
                ownership[ticker],
            )
            if not repaired_validation.valid:
                raise ValueError(
                    "v2_production_bounded_repair_failed:"
                    + ticker
                    + ":"
                    + ",".join(repaired_validation.errors)
                )
            batch_candidates[ticker] = repaired.candidates[0]
            candidate_repair_count += 1
            batch_adjudications.pop(ticker, None)
            batch_adjudications.update({row.ticker: row for row in repaired.adjudications})
        candidates.extend(batch_candidates[ticker] for ticker in subjects)
        adjudications.extend(
            batch_adjudications[ticker] for ticker in subjects if ticker in batch_adjudications
        )
    output_path = Path(str(prepared["temp_output_path"]))
    _atomic_json(
        output_path,
        AcceptedV2ProductionBatchOutputV2(
            packet_id=context.packet_id,
            claim_id=context.claim_id,
            market=context.market,
            assessment_date=context.assessment_date,
            fundamental_cores=tuple(fundamental_cores),
            candidates=tuple(candidates),
            adjudications=tuple(adjudications),
        ).model_dump(mode="json"),
    )
    _record_stage(
        packet_id,
        claim_id,
        stage="validating",
        subject_count=len(context.selected_subjects),
    )
    receipt = validate_output(packet_id, claim_id)
    _record_stage(
        packet_id,
        claim_id,
        stage="accepted_artifact_created",
        subject_count=len(context.selected_subjects),
        terminal_state="ACCEPTED",
    )
    receipt["batch_schema_repair_count"] = batch_schema_repair_count
    receipt["candidate_repair_count"] = candidate_repair_count
    receipt["network_readiness_contract"] = NETWORK_READINESS_CONTRACT
    receipt["network_probe_attempts"] = sum(
        int(row["network_probe_attempts"]) for row in transport_telemetry
    )
    receipt["codex_transport_attempts"] = sum(
        int(row["transport_attempts"]) for row in transport_telemetry
    )
    receipt["transport_retry_recovered_count"] = sum(
        bool(row["retry_recovered"]) for row in transport_telemetry
    )
    _atomic_json(paths["receipt"], receipt)
    return receipt


async def generate(packet_id: str, claim_id: str, *, timeout: int) -> dict[str, object]:
    claim = _claim(packet_id, claim_id)
    owner = str(claim.get("owner") or "")
    fencing_token = str(claim.get("fencing_token") or claim_id)
    if not owner or not fencing_token:
        raise ValueError("v2_production_claim_ownership_missing")
    heartbeat = _ClaimLeaseHeartbeat(
        packet_id=packet_id,
        claim_id=claim_id,
        owner=owner,
        fencing_token=fencing_token,
        interval_seconds=float(get_settings().ai_review_claim_heartbeat_seconds),
    )
    _record_stage(
        packet_id,
        claim_id,
        stage="started",
        claim_snapshot=claim,
    )
    try:
        with heartbeat:
            receipt = await _generate_claim_owned(packet_id, claim_id, timeout=timeout)
    except V2GenerationInterrupted as exc:
        receipt = _terminal_suppression_receipt(
            packet_id,
            claim_id,
            claim=claim,
            reason=exc.reason.value,
            terminal_state="INTERRUPTED",
            interruption_reason=exc.reason,
        )
    except asyncio.CancelledError:
        receipt = _terminal_suppression_receipt(
            packet_id,
            claim_id,
            claim=claim,
            reason=V2InterruptionReason.AUTHORIZED_CANCEL.value,
            terminal_state="INTERRUPTED",
            interruption_reason=V2InterruptionReason.AUTHORIZED_CANCEL,
        )
    except CodexTransportError as exc:
        command_timed_out = exc.failure_type == CodexTransportFailureType.MODEL_TIMEOUT
        interruption_reason = (
            V2InterruptionReason.COMMAND_TIMEOUT if command_timed_out else None
        )
        receipt = _terminal_suppression_receipt(
            packet_id,
            claim_id,
            claim=claim,
            reason=(
                V2InterruptionReason.COMMAND_TIMEOUT.value
                if command_timed_out
                else str(exc)
            ),
            terminal_state="TIMED_OUT" if command_timed_out else "SUPPRESSED",
            interruption_reason=interruption_reason,
            transport_failure_type=exc.failure_type.value,
            transport_diagnostic_token=exc.raw_diagnostic_token,
        )
    except (
        CodexRuntimeStateError,
        FileNotFoundError,
        ValueError,
        json.JSONDecodeError,
        subprocess.TimeoutExpired,
    ) as exc:
        reason = str(exc) if isinstance(exc, CodexRuntimeStateError) else type(exc).__name__
        terminal_state = (
            "INTERRUPTED"
            if reason == "v2_production_stale_claim"
            else "FAILED"
        )
        interruption_reason = (
            V2InterruptionReason.CLAIM_OWNERSHIP_LOST
            if terminal_state == "INTERRUPTED"
            else None
        )
        receipt = _terminal_suppression_receipt(
            packet_id,
            claim_id,
            claim=claim,
            reason=reason,
            terminal_state=terminal_state,
            interruption_reason=interruption_reason,
        )
    if heartbeat.ownership_lost:
        receipt = _terminal_suppression_receipt(
            packet_id,
            claim_id,
            claim=claim,
            reason=V2InterruptionReason.CLAIM_OWNERSHIP_LOST.value,
            terminal_state="INTERRUPTED",
            interruption_reason=V2InterruptionReason.CLAIM_OWNERSHIP_LOST,
        )
    receipt["claim_lease_renewal_count"] = heartbeat.renewal_count
    receipt["claim_fencing_token_preserved"] = True
    claim_paths = _paths(claim, claim_id)
    _atomic_json(claim_paths["receipt"], receipt)
    return receipt


async def _run(args: argparse.Namespace) -> None:
    try:
        if args.command == "prepare":
            result = await prepare_context(args.packet_id, args.claim_id)
        elif args.command == "validate":
            result = validate_output(args.packet_id, args.claim_id)
        else:
            result = await generate(args.packet_id, args.claim_id, timeout=args.timeout)
    except (
        CodexRuntimeStateError,
        FileNotFoundError,
        ValueError,
        json.JSONDecodeError,
        subprocess.TimeoutExpired,
    ) as exc:
        reason = (
            str(exc)
            if isinstance(exc, (CodexRuntimeStateError, CodexTransportError))
            else type(exc).__name__
        )
        result = _safe_suppression_receipt(
            args.packet_id,
            args.claim_id,
            reason=reason,
            transport_failure_type=(
                exc.failure_type.value if isinstance(exc, CodexTransportError) else None
            ),
            transport_diagnostic_token=(
                exc.raw_diagnostic_token if isinstance(exc, CodexTransportError) else None
            ),
        )
        _record_stage(
            args.packet_id,
            args.claim_id,
            stage="suppressed_safe",
            reason=reason,
        )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "validate", "generate"))
    parser.add_argument("--packet-id", required=True)
    parser.add_argument("--claim-id", required=True)
    parser.add_argument(
        "--timeout",
        type=int,
        default=1800,
        help="Authoritative timeout for each signed-in model invocation",
    )
    with v2_interruption_signal_context():
        asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    main()
