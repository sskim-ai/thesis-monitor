"""Separate stored Stock bytes from the existing research control-document cap.

These are transport/storage limits only. Model prompt limits and every V1
evidence, authority, digest, cutoff and execution check remain unchanged.
"""
import json

from app.services.unified_snapshot_contract import encoded


STANDARD_DOCUMENT_BYTES = 2 * 1024**2
STOCK_EXPORT_BYTES = 8 * 1024**2
STOCK_METADATA_BYTES = 4096
STOCK_RECEIPT_BYTES = STOCK_EXPORT_BYTES + STOCK_METADATA_BYTES
COMMON_TRANSPORT_BYTES = STANDARD_DOCUMENT_BYTES + STOCK_RECEIPT_BYTES


def validate_stock_receipt_size(stock):
    """Bound the original handoff and its small receipt metadata separately."""
    if stock is None:
        return 0
    if not isinstance(stock, dict) or "handoff" not in stock:
        raise ValueError("research_stock_receipt_size_scope_invalid")
    if (len(encoded(stock["handoff"])) > STOCK_EXPORT_BYTES
            or len(encoded({key: value for key, value in stock.items() if key != "handoff"}))
                > STOCK_METADATA_BYTES):
        raise ValueError("research_stock_receipt_too_large")
    size = len(encoded(stock))
    if size > STOCK_RECEIPT_BYTES:
        raise ValueError("research_stock_receipt_too_large")
    return size


def validate_common_transport_size(transport, *, raw=None):
    """Only Stock expands the envelope; all other fields keep the 2 MiB cap."""
    if not isinstance(transport, dict) or "stock_reference" not in transport:
        raise ValueError("research_stock_transport_size_scope_invalid")
    stock = transport["stock_reference"]
    stock_size = validate_stock_receipt_size(stock)
    ordinary = dict(transport, stock_reference=None)
    if len(encoded(ordinary)) > STANDARD_DOCUMENT_BYTES:
        raise ValueError("research_control_document_too_large")
    if raw is not None:
        # The worker emits canonical JSON. Count any extra wire formatting
        # against the ordinary allowance instead of granting it Stock's cap.
        overhead = len(raw) if stock is None else len(raw) - stock_size + len(b"null")
        if len(raw) > COMMON_TRANSPORT_BYTES or overhead > STANDARD_DOCUMENT_BYTES:
            raise ValueError("research_control_document_too_large")
    return transport


def decode_common_transport(raw):
    if len(raw) > COMMON_TRANSPORT_BYTES:
        raise ValueError("research_common_transport_too_large")
    value = json.loads(raw)
    return validate_common_transport_size(value, raw=raw)
