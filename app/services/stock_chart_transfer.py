"""Lossless, bounded transport of a stored Stock Export into isolated receipts.

Transport metadata is kept outside SS_TO_TM_TECHNICAL_V1.  An incomplete
transfer is never a receipt, and completing a transfer cannot execute research.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
from pathlib import Path
import re
import stat

from app.services.research_artifact_budget import plain_path
from app.services.stock_chart_handoff import (
    MAX_EXPORT_BYTES, accept_handoff, decode_stock_chart_export,
)
from app.services.unified_run_artifacts import durable_bytes, durable_json, sha256_bytes
from app.services.unified_snapshot_contract import encoded


TRANSPORT_VERSION = "SS_TO_TM_EXPORT_CHUNK_V1"
CHUNK_BYTES = 48 * 1024
CHUNK_JSON_MAX_BYTES = 72 * 1024
TRANSFER_ERRORS = {
    "stock_export_chunk_invalid",
    "stock_export_chunk_too_large",
    "stock_export_chunk_hash_mismatch",
    "stock_export_transfer_conflict",
    "stock_export_transfer_hash_mismatch",
    "stock_export_transfer_storage_invalid",
    "stock_export_transfer_utf8_required",
}
_FIELDS = {
    "transport_version", "export_sha256", "export_bytes", "chunk_index",
    "chunk_count", "chunk_bytes", "chunk_sha256", "chunk_base64",
}
_HASH = re.compile(r"^[a-f0-9]{64}$")


def _require(condition, reason="stock_export_chunk_invalid"):
    if not condition:
        raise ValueError(reason)


def decode_export_chunk(chunk_json):
    """Decode one unchanged Stock chunk envelope, rejecting duplicate keys."""
    _require(isinstance(chunk_json, str))
    _require(len(chunk_json.encode("utf-8")) <= CHUNK_JSON_MAX_BYTES,
             "stock_export_chunk_too_large")

    def unique_pairs(pairs):
        result = dict(pairs)
        _require(len(result) == len(pairs))
        return result

    try:
        envelope = json.loads(chunk_json, object_pairs_hook=unique_pairs)
    except (ValueError, RecursionError):
        raise ValueError("stock_export_chunk_invalid") from None
    _parse_chunk(envelope)
    return envelope


def _parse_chunk(envelope):
    if isinstance(envelope, str):
        envelope = decode_export_chunk(envelope)
    _require(isinstance(envelope, dict) and set(envelope) == _FIELDS)
    _require(envelope["transport_version"] == TRANSPORT_VERSION)
    for key in ("export_sha256", "chunk_sha256"):
        _require(isinstance(envelope[key], str) and _HASH.fullmatch(envelope[key]))
    for key in ("export_bytes", "chunk_index", "chunk_count", "chunk_bytes"):
        _require(type(envelope[key]) is int)
    total, index = envelope["export_bytes"], envelope["chunk_index"]
    _require(0 < total <= MAX_EXPORT_BYTES)
    count = (total + CHUNK_BYTES - 1) // CHUNK_BYTES
    _require(envelope["chunk_count"] == count and 0 <= index < count)
    size = min(CHUNK_BYTES, total - index * CHUNK_BYTES)
    _require(envelope["chunk_bytes"] == size)
    value = envelope["chunk_base64"]
    _require(isinstance(value, str) and len(value) == 4 * ((size + 2) // 3))
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("stock_export_chunk_invalid") from None
    _require(len(raw) == size and base64.b64encode(raw).decode("ascii") == value)
    _require(sha256_bytes(raw) == envelope["chunk_sha256"],
             "stock_export_chunk_hash_mismatch")
    metadata = {key: envelope[key] for key in (
        "transport_version", "export_sha256", "export_bytes", "chunk_count",
    )}
    return metadata, index, raw


def _private_directory(path):
    path = plain_path(path)
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
             and not info.st_mode & 0o077, "stock_export_transfer_storage_invalid")
    return path


def _read_private(path, limit):
    path = plain_path(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        info = os.fstat(handle.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                 and info.st_nlink == 1 and not info.st_mode & 0o077
                 and 0 < info.st_size <= limit, "stock_export_transfer_storage_invalid")
        raw = handle.read(limit + 1)
    _require(len(raw) <= limit, "stock_export_transfer_storage_invalid")
    return raw


def _store_once(path, raw):
    try:
        durable_bytes(plain_path(path), raw, exclusive=True)
    except FileExistsError:
        pass
    _require(_read_private(path, len(raw)) == raw, "stock_export_transfer_conflict")


def accept_export_chunk(envelope, *, artifact_dir):
    """Accept one exact transport chunk; publish only a fully verified V1 Export.

    The digest-bound private directory and exclusive durable writes make replay
    and out-of-order/concurrent chunk delivery safe without a research lock.
    """
    metadata, index, raw = _parse_chunk(envelope)
    root = _private_directory(artifact_dir)
    staging = _private_directory(_private_directory(root / ".transfer") / metadata["export_sha256"])
    _store_once(staging / "manifest.json", encoded(metadata) + b"\n")
    _store_once(staging / f"{index:04d}.part", raw)
    chunks = []
    received = 0
    for position in range(metadata["chunk_count"]):
        try:
            part = _read_private(staging / f"{position:04d}.part", CHUNK_BYTES)
        except FileNotFoundError:
            chunks.append(None)
            continue
        expected = min(CHUNK_BYTES, metadata["export_bytes"] - position * CHUNK_BYTES)
        _require(len(part) == expected, "stock_export_transfer_storage_invalid")
        chunks.append(part)
        received += 1
    common = {
        **metadata, "received_chunks": received, "complete": received == metadata["chunk_count"],
        "NO_SEND": True, "model_executed": False, "monitoring_registration": "UNCHANGED",
    }
    if not common["complete"]:
        return {**common, "status": "CHUNK_STORED", "accepted": False}

    export = b"".join(chunks)
    _require(len(export) == metadata["export_bytes"]
             and sha256_bytes(export) == metadata["export_sha256"],
             "stock_export_transfer_hash_mismatch")
    try:
        export_json = export.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("stock_export_transfer_utf8_required") from None
    payload = decode_stock_chart_export(export, max_bytes=MAX_EXPORT_BYTES)
    accepted = accept_handoff(payload, artifact_dir=root, export_json=export_json)
    result = {
        **common, "status": "TRANSFER_ACCEPTED", "accepted": True,
        "intake_status": accepted["status"], "receipt_reference": accepted["artifact"],
        "handoff_sha256": sha256_bytes(encoded(payload)),
        "identity_status": accepted["identity"]["status"],
        "technical_context_status": "RESEARCH_REFERENCE_ONLY",
    }
    # Retain a small completion marker for operational inspection; the receipt
    # and preserved exact Export remain the source of truth on repeated calls.
    try:
        durable_json(plain_path(staging / "complete.json"), {
            "export_sha256": metadata["export_sha256"], "export_bytes": metadata["export_bytes"],
            "receipt_reference": result["receipt_reference"], "handoff_sha256": result["handoff_sha256"],
        }, exclusive=True)
    except FileExistsError:
        pass
    return result
