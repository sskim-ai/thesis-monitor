"""Optional, independently journaled Gmail delivery of a sealed report."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import hmac
import smtplib
import ssl
import os
import stat
from email.message import EmailMessage
from pathlib import Path

from app.services.production_runtime_preflight import verify_production_delivery_authority
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_json, load_json
from app.services.unified_snapshot_contract import digest


def _send(address, password, message):
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30, context=ssl.create_default_context()) as smtp:
        smtp.login(address, password)
        refused = smtp.send_message(message, from_addr=address, to_addrs=[address])
        if refused:
            raise RuntimeError("gmail_delivery_outcome_uncertain")


def _private_settings(settings):
    path = settings.gmail_report_config_file
    if path is None:
        return settings
    from dotenv import dotenv_values
    from pydantic import SecretStr
    p = Path(path)
    if not p.is_absolute() or p.is_symlink() or p.resolve(strict=True) != p:
        raise ValueError("gmail_private_configuration_path_invalid")
    info = p.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 4096):
        raise ValueError("gmail_private_configuration_permissions_invalid")
    env = dotenv_values(p, interpolate=False)
    if set(env) != {"GMAIL_REPORT_ENABLED", "GMAIL_REPORT_ADDRESS", "GMAIL_REPORT_APP_PASSWORD"}:
        raise ValueError("gmail_private_configuration_shape_invalid")
    if env["GMAIL_REPORT_ENABLED"] not in ("true", "false"):
        raise ValueError("gmail_private_configuration_enabled_invalid")
    return settings.model_copy(update={"gmail_report_enabled":env["GMAIL_REPORT_ENABLED"]=="true",
        "gmail_report_address":env["GMAIL_REPORT_ADDRESS"],
        "gmail_report_app_password":SecretStr(env["GMAIL_REPORT_APP_PASSWORD"] or "")})


async def deliver_gmail_report(*, root, run_id, generation_id, bundle_root, receipt,
                               canonical_messages, settings, live_report):
    """Send once; existing intent without a result always blocks automatic retry."""
    if not live_report:
        return {"status": "NOT_ENABLED_OR_NO_SEND"}
    settings = _private_settings(settings)
    if not settings.gmail_report_enabled:
        return {"status": "NOT_ENABLED_OR_NO_SEND"}
    verify_production_delivery_authority(settings)
    from app.services.investor_report import verify_report_bundle
    address = (settings.gmail_report_address or "").strip()
    secret = settings.gmail_report_app_password
    password = secret.get_secret_value() if secret else ""
    if (not address or address != settings.gmail_report_address or "\n" in address or "\r" in address
            or address.count("@") != 1 or not password):
        raise ValueError("gmail_report_configuration_invalid")
    root, bundle_root = plain_path(Path(root)), plain_path(Path(bundle_root))
    verify_report_bundle(bundle_root, receipt, canonical_messages)
    brief, html = (receipt["files"][key] for key in ("brief", "html"))
    brief_path, html_path = (plain_path(bundle_root / row["path"]) for row in (brief, html))
    for path in (brief_path, html_path):
        if path.parent != bundle_root:
            raise ValueError("gmail_report_path_invalid")
    brief_body, html_body = brief_path.read_bytes(), html_path.read_bytes()
    if (hashlib.sha256(brief_body).hexdigest() != brief["sha256"]
            or hashlib.sha256(html_body).hexdigest() != html["sha256"]):
        raise ValueError("gmail_report_seal_changed")
    fingerprint = hmac.new(password.encode(), address.casefold().encode(), hashlib.sha256).hexdigest()
    identity = dict(run_id=run_id, generation_id=generation_id, brief_sha256=brief["sha256"],
                    html_sha256=html["sha256"], destination_fingerprint=fingerprint)
    key = digest(dict(channel="gmail", run_id=run_id, generation_id=generation_id))
    message = EmailMessage()
    message["Subject"] = f"Thesis Monitor | {generation_id}"
    message["From"] = message["To"] = address
    message["Message-ID"] = f"<{key}@thesis-monitor.local>"
    message.set_content(brief_body.decode("utf-8"))
    message.add_attachment(html_body, maintype="text", subtype="html", filename=html_path.name)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / (key + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("gmail_delivery_already_running") from exc
        intent, result = (root / (key + suffix) for suffix in (".intent.json", ".result.json"))
        if result.exists():
            row = load_json(result)
            if any(row.get(k) != v for k, v in identity.items()) or row.get("status") != "SENT":
                raise ValueError("gmail_prior_receipt_mismatch")
            return row
        if intent.exists():
            raise RuntimeError("gmail_delivery_outcome_uncertain_no_automatic_resend")
        durable_json(intent, {**identity, "status": "DELIVERY_ATTEMPT_STARTED", "dedup_sha256": key},
                     exclusive=True)
        await asyncio.to_thread(_send, address, password, message)
        row = {**identity, "status": "SENT", "dedup_sha256": key, "message_id": message["Message-ID"]}
        durable_json(result, row, exclusive=True)
        return row


async def optional_gmail_report(**kwargs):
    """A mail failure cannot replace a verified Telegram delivery result."""
    try:
        return await deliver_gmail_report(**kwargs)
    except Exception as exc:
        return {"status": "GMAIL_FAILED_OR_UNCERTAIN_NO_AUTOMATIC_RETRY", "error_type": type(exc).__name__}
