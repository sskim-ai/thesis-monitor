"""One presentation bundle from already accepted analysis; no collection or send.

The canonical logical messages remain the analysis record.  These files are
the delivery presentation (one brief plus one HTML document), derived without
another model, valuation, technical calculation, or acceptance operation.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from app.services.research_artifact_budget import artifact_role, plain_path
from app.services.unified_run_artifacts import durable_bytes
from app.services.unified_snapshot_contract import digest

REPORT_VERSION = "investor-report-v1"


def _json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _filename(document):
    market = document.get("market", "")
    kind = document.get("kind", "regular")
    if market not in {"kr", "us"} or kind not in {"regular", "research", "preopen"}:
        raise ValueError("investor_report_market_or_kind")
    day = document.get("opening_session") if kind == "preopen" else document.get("completed")
    day = re.sub(r"[^0-9]", "", str(day or ""))[:8] or "undated"
    return f"Thesis_Monitor_{market.upper()}_{kind}_{day}"


def prepare_report_bundle(messages, *, report_context=None):
    """Return a receipt and UTF-8 files for the caller's existing atomic writer."""
    from app.services.investor_report_data import build_report_document
    from app.services.investor_report_html import render_report_html
    from app.services.investor_report_brief import render_telegram_brief

    source_pin = digest(messages)
    document = build_report_document(messages, report_context=report_context)
    name = _filename(document)
    brief = render_telegram_brief(document)
    contents = {
        "html": (name + ".html", render_report_html(document).encode("utf-8"), "text/html"),
        "brief": (name + "_brief.txt", (brief.rstrip() + "\n").encode("utf-8"), "text/plain"),
        "data": (name + "_data.json", _json_bytes(document), "application/json"),
    }
    if digest(messages) != source_pin:
        raise ValueError("investor_report_original_messages_changed")
    receipt = {
        "version": REPORT_VERSION,
        "market": document["market"], "kind": document.get("kind", "regular"),
        "generation": document.get("generation"),
        "source_messages_sha256": source_pin,
        "files": {role: {"path": path, "sha256": _sha(body), "size_bytes": len(body),
                         "mime_type": mime}
                  for role, (path, body, mime) in contents.items()},
        "delivery_items": [
            {"kind": "text", "file_role": "brief"},
            {"kind": "document", "file_role": "html", "mime_type": "text/html"},
        ],
        "NO_SEND": True,
    }
    files = {path: body for path, body, _ in contents.values()}
    files["manifest.json"] = _json_bytes(receipt)
    return receipt, files


def write_report_bundle(output_root, messages, *, report_context=None):
    """Write new local display artifacts and return a portable relative receipt.

    Same-content reentry is harmless; different content never overwrites an
    existing report.  The caller's existing stage/terminal owns completion.
    """
    receipt, files = prepare_report_bundle(messages, report_context=report_context)
    root = plain_path(output_root)
    # Check all conflicts before writing any part. No source directory is edited.
    for name, body in files.items():
        path = plain_path(root / name)
        if path.exists() and path.read_bytes() != body:
            raise ValueError("investor_report_existing_content_differs:" + name)
    with artifact_role("result"):
        for name, body in files.items():
            path = plain_path(root / name)
            if not path.exists():
                durable_bytes(path, body, exclusive=True)
    return receipt


def verify_report_bundle(output_root, receipt, messages=None):
    """Read the new files at existing completion/readback boundaries only."""
    root = plain_path(output_root)
    if (receipt.get("version") != REPORT_VERSION or receipt.get("NO_SEND") is not True
            or set(receipt.get("files", {})) != {"html", "brief", "data"}):
        raise ValueError("investor_report_receipt_invalid")
    if messages is not None and receipt["source_messages_sha256"] != digest(messages):
        raise ValueError("investor_report_original_message_binding")
    if json.loads(plain_path(root / "manifest.json").read_bytes()) != receipt:
        raise ValueError("investor_report_manifest_changed")
    for row in receipt["files"].values():
        name = row["path"]
        if not isinstance(name, str) or Path(name).name != name or name in {".", ".."}:
            raise ValueError("investor_report_artifact_path")
        body = plain_path(root / name).read_bytes()
        if len(body) != row["size_bytes"] or _sha(body) != row["sha256"]:
            raise ValueError("investor_report_file_changed:" + name)
    return receipt
