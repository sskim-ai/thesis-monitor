"""Freeze one preopen briefing per session and destination before delivery."""

from __future__ import annotations

import fcntl
import re
from contextlib import contextmanager
from copy import copy
from datetime import date, datetime
from pathlib import Path

from app.services.analysis_report_service import telegram_render_parts
from app.services.market_session import preceding_exchange_session_date
from app.services.research_artifact_budget import plain_path
from app.services.production_delivery import (
    ProductionDelivery, destination_fingerprint, report_delivery_plan, telegram_receipt_fields,
)
from app.services.unified_run_artifacts import durable_json, load_json, sanitized
from app.services.unified_snapshot_contract import digest


def render_preopen_messages(messages):
    """Preserve the logical text and assign IDs to its Telegram parts in order."""
    rendered = []
    seen = set()
    for message in messages:
        message_id = message.get("message_id")
        text = message.get("text")
        if not isinstance(message_id, str) or not message_id.strip() or message_id in seen:
            raise ValueError("preopen_message_identity_invalid")
        if not isinstance(text, str) or not text:
            raise ValueError("preopen_message_text_missing")
        seen.add(message_id)
        parts = telegram_render_parts(text)
        rendered.append({
            **message,
            "message_sha256": digest(text),
            "telegram_parts": [
                {
                    "message_id": f"{message_id}:part:{index}",
                    "text": part,
                    "part_index": index,
                    "part_count": len(parts),
                    "content_sha256": digest(part),
                }
                for index, part in enumerate(parts, start=1)
            ],
        })
    if not rendered:
        raise ValueError("preopen_messages_missing")
    return rendered


def _session_path(root, market, opening_session, fingerprint, dry_run):
    market = market.lower()
    if (market not in {"kr", "us"} or type(opening_session) is not date
            or not isinstance(fingerprint, str) or not re.fullmatch("[0-9a-f]{64}", fingerprint)):
        raise ValueError("preopen_delivery_scope_invalid")
    scope = {
        "market": market,
        "opening_session": opening_session.isoformat(),
        "destination_fingerprint": fingerprint,
    }
    session_key = digest(scope)
    directory = Path(root) / ("no-send" if dry_run else "live") / session_key
    path = directory / ("preview.json" if dry_run else "manifest.json")
    return scope, session_key, path


def _report_items(root, scope, session_key, messages, metadata):
    if metadata.get('investor_report') is None:
        return None
    relative = Path('openings') / scope['market'] / scope['opening_session'] / 'investor-report'
    if metadata.get('investor_report_directory') != relative.as_posix():
        raise ValueError('preopen_report_directory_changed')
    return report_delivery_plan(bundle_root=Path(root) / relative, receipt=metadata['investor_report'],
        canonical_messages=messages, generation_id=session_key)


def _delivery_status(path, scope, session_key, *, dry_run, duplicate, failure_type=None):
    manifest = load_json(path)
    mode = "NO_SEND" if dry_run else "LIVE_AUTHORIZED"
    if (manifest["scope"] != scope or manifest["session_sha256"] != session_key
            or manifest["mode"] != mode):
        raise ValueError("preopen_prior_manifest_mismatch")
    messages = manifest.get("messages")
    if (not isinstance(messages, list) or not messages
            or any(not isinstance(message, dict) for message in messages)
            or ("messages_sha256" in manifest and manifest["messages_sha256"] != digest(messages))
            or render_preopen_messages(messages) != messages):
        raise ValueError("preopen_prior_manifest_content_mismatch")

    metadata = manifest.get('metadata') or {}
    report_items = _report_items(Path(path).parents[2], scope, session_key, messages, metadata)
    report_fields = {}
    if report_items is not None:
        if manifest.get('report_delivery_items') != report_items:
            raise ValueError('preopen_report_delivery_plan_changed')
        physical = report_items
        report_fields = dict(investor_report=metadata['investor_report'],
            investor_report_directory=metadata['investor_report_directory'],
            presentation_count=2, report_delivery_items=report_items)
    else:
        physical = [part for message in messages for part in message['telegram_parts']]
    expected = "DRY_RUN_NOT_SENT" if dry_run else "SENT"
    parts = []
    for part in physical:
        identity = {
            "run_id": session_key,
            "generation_id": session_key,
            "message_id": part["message_id"],
            "destination_fingerprint": scope["destination_fingerprint"],
            "content_sha256": part["content_sha256"],
        }
        key = digest(identity)
        base = path.parent / "parts" / key
        telegram = {}
        try:
            receipt = load_json(base.with_suffix(".result.json"))
        except FileNotFoundError:
            if base.with_suffix(".intent.json").exists():
                status = "DRY_RUN_INCOMPLETE" if dry_run else "OUTCOME_UNCERTAIN"
            else:
                status = "NOT_ATTEMPTED"
        else:
            telegram = telegram_receipt_fields(receipt, live_report=report_items is not None and not dry_run)
            if receipt != {**identity, "dedup_sha256": key, "status": expected, **telegram}:
                raise ValueError("preopen_prior_part_receipt_mismatch")
            status = expected
        parts.append({**identity, "dedup_sha256": key, "status": status, **telegram})

    completed = sum(part["status"] == expected for part in parts)
    uncertain = sum(part["status"] == "OUTCOME_UNCERTAIN" for part in parts)
    if completed == len(parts):
        status = "COMPLETE"
    elif completed:
        status = "PARTIAL"
    elif uncertain:
        status = "UNCERTAIN"
    else:
        status = "INCOMPLETE"
    return {
        "mode": mode,
        "status": status,
        "duplicate": duplicate,
        "session_sha256": session_key,
        "manifest_path": str(path),
        "preview_path": str(path) if dry_run else None,
        "normal_messages_sent": not dry_run and status == "COMPLETE",
        "logical_count": len(messages),
        "physical_count": len(parts),
        "completed_parts": completed,
        "uncertain_parts": uncertain,
        "receipts": parts,
        "failure_type": failure_type,
        **report_fields,
    }


def existing_preopen_preview(*, root, market, opening_session, recipient_fingerprint):
    """Reuse a frozen NO_SEND briefing before starting another source read."""
    scope, key, path = _session_path(root, market, opening_session, recipient_fingerprint, True)
    if path.is_file():
        return _delivery_status(path, scope, key, dry_run=True, duplicate=True)
    return None


class _TelegramPartTransport:
    def __init__(self, notifier, fingerprint):
        settings = notifier.settings
        if settings.notification_dry_run or fingerprint != destination_fingerprint(
            recipient=settings.telegram_chat_id, token=settings.telegram_bot_token
        ):
            raise ValueError("preopen_live_destination_mismatch")
        self.notifier = copy(notifier)
        self.notifier.settings = settings.model_copy(update={"telegram_retry_attempts": 1})

    async def send(self, payload):
        # TelegramNotifier.send() would split the already numbered part again.
        result = await self.notifier.send_chunk(payload["text"])
        return "sent" if result.message_id is not None else "uncertain"


async def deliver_preopen(
    *, root, market, opening_session, recipient_fingerprint, messages,
    dry_run=True, live_authorized=False, notifier=None, metadata=None,
):
    scope, key, path = _session_path(root, market, opening_session, recipient_fingerprint, dry_run)
    transport = None
    if not dry_run:
        if not live_authorized or notifier is None:
            raise ValueError("production_delivery_not_authorized")
        if (metadata or {}).get('investor_report') is not None:
            from app.services.production_runtime_preflight import verify_production_delivery_authority
            verify_production_delivery_authority(notifier.settings)
            root = plain_path(root)
            opening = root / 'openings' / scope['market'] / scope['opening_session']
            frozen, _, _ = _completed_manifest(root, opening, scope['market'], opening_session)
            report = metadata['investor_report']
            if (report.get('kind') != 'preopen' or report.get('market') != scope['market']
                    or frozen['scope']['destination_fingerprint'] != recipient_fingerprint
                    or frozen['metadata'] != sanitized(metadata)
                    or frozen['messages'] != render_preopen_messages(messages)):
                raise ValueError('preopen_live_completed_report_binding_required')
        transport = _TelegramPartTransport(notifier, recipient_fingerprint)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if path.is_file():
                return _delivery_status(path, scope, key, dry_run=dry_run, duplicate=True)
            return {"status": "ALREADY_RUNNING", "duplicate": True, "preview_path": None}
        if path.exists():
            return _delivery_status(path, scope, key, dry_run=dry_run, duplicate=True)
        rendered = render_preopen_messages(messages)
        report_items = _report_items(root, scope, key, rendered, metadata or {})
        durable_json(path, {
            "scope": scope,
            "session_sha256": key,
            "mode": "NO_SEND" if dry_run else "LIVE_AUTHORIZED",
            "metadata": sanitized(metadata or {}),
            "messages": rendered,
            "messages_sha256": digest(rendered),
            **({'report_delivery_items': report_items} if report_items is not None else {}),
        }, exclusive=True)
        delivery = ProductionDelivery(
            root=path.parent / "parts", fingerprint=recipient_fingerprint,
            dry_run=dry_run, live_authorized=live_authorized,
            notifier=transport.notifier if report_items is not None and transport else transport,
        )
        physical = [
            {**part, "generation_id": key}
            for message in rendered for part in message["telegram_parts"]
        ]
        from app.services.production_delivery import ReportTelegramFailure
        failure_type = transport_failure = None
        try:
            if report_items is not None:
                await delivery.deliver_report(run_id=key, generation_id=key,
                    bundle_root=Path(root) / metadata['investor_report_directory'],
                    receipt=metadata['investor_report'], canonical_messages=rendered, single_brief=not dry_run,
                    capture_transport_failure=not dry_run)
            else:
                await delivery.deliver(run_id=key, generation_id=key, messages=physical)
        except ReportTelegramFailure as exc:
            failure_type = exc.detail['error_type']
            transport_failure = exc.detail
        except Exception as exc:
            failure_type = type(exc).__name__
        state = _delivery_status(
            path, scope, key, dry_run=dry_run, duplicate=False, failure_type=failure_type,
        )
        if transport_failure:
            state['telegram_failure'] = transport_failure
        return state


@contextmanager
def opening_guard(*, root, market, opening_session):
    """Serialize all recipients of this opening, from preflight through freeze."""
    if market not in {"kr", "us"} or type(opening_session) is not date:
        raise ValueError("preopen_opening_scope_invalid")
    opening = plain_path(Path(root) / "openings" / market / opening_session.isoformat())
    opening.mkdir(parents=True, exist_ok=True, mode=0o700)
    with plain_path(opening / "preparation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield opening


def _scope_mismatch():
    return {"status": "OPENING_ALREADY_FROZEN", "reason": "DESTINATION_MISMATCH",
            "duplicate": True, "preview_path": None, "normal_messages_sent": False}


def _save_pointer(opening, manifest, path, root):
    pointer = dict(scope=manifest["scope"], preview=path.relative_to(root).as_posix(),
                   manifest_sha256=digest(manifest))
    target = plain_path(opening / "completed.json")
    if target.exists():
        if load_json(target) != pointer:
            raise ValueError("preopen_frozen_pointer_drift")
    else:
        durable_json(target, pointer, exclusive=True)


def _completed_manifest(root, opening, market, opening_session):
    pointer = load_json(plain_path(opening / 'completed.json'))
    stored = pointer['scope']
    scope, key, path = _session_path(root, market, opening_session, stored['destination_fingerprint'], True)
    manifest = load_json(plain_path(path))
    if (stored != scope or stored != manifest['scope'] or manifest['mode'] != 'NO_SEND'
            or manifest['session_sha256'] != key or pointer['preview'] != path.relative_to(root).as_posix()
            or pointer['manifest_sha256'] != digest(manifest)):
        raise ValueError('preopen_frozen_pointer_drift')
    return manifest, key, path


def read_prior_news_coverage(*, root, market, opening_session, recipient_fingerprint, before):
    """Read a bounded set of already frozen openings for scheduling hints only."""
    calendar = {'kr': 'XKRX', 'us': 'XNYS'}[market]
    root = Path(root)
    session = opening_session
    coverage = []
    for _ in range(8):
        session = preceding_exchange_session_date(calendar, session)
        if session is None:
            break
        opening = root / 'openings' / market / session.isoformat()
        try:
            manifest, _, _ = _completed_manifest(root, opening, market, session)
            if manifest['scope']['destination_fingerprint'] != recipient_fingerprint:
                continue
            metadata = manifest['metadata']
            generated = datetime.fromisoformat(metadata['generated_at'])
            if generated.utcoffset() is None or generated >= before:
                continue
            cohort = set(metadata['query_subjects'])
            coverage.append(tuple(row for row in metadata['source_coverage'] if isinstance(row, dict)
                and row.get('topic') == 'news' and row.get('ticker') in cohort))
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return tuple(coverage)


async def reconcile_opening(*, opening, root, market, opening_session, recipient_fingerprint):
    """Read or finish a prepared freeze without collecting or rebuilding a briefing."""
    root = plain_path(root)
    scope, key, path = _session_path(root, market, opening_session, recipient_fingerprint, True)
    completed = plain_path(opening / "completed.json")
    prepared = plain_path(opening / "freeze-intent.json")
    if completed.exists():
        manifest, old_key, old_path = _completed_manifest(root, opening, market, opening_session)
        if manifest['scope'] != scope:
            return _scope_mismatch()
        return _delivery_status(old_path, scope, old_key, dry_run=True, duplicate=True)
    if prepared.exists():
        intent = load_json(prepared)
        frozen = intent["manifest"]
        stored = frozen["scope"]
        old_scope, old_key, old_path = _session_path(root, market, opening_session,
                                                    stored["destination_fingerprint"], True)
        if (stored != old_scope or frozen["mode"] != "NO_SEND" or frozen["session_sha256"] != old_key
                or intent["preview"] != old_path.relative_to(root).as_posix()
                or intent["manifest_sha256"] != digest(frozen)
                or frozen["messages_sha256"] != digest(frozen["messages"])
                or render_preopen_messages(frozen["messages"]) != frozen["messages"]):
            raise ValueError("preopen_freeze_intent_drift")
        if stored != scope:
            return _scope_mismatch()
        if path.exists() and load_json(plain_path(path)) != frozen:
            raise ValueError("preopen_frozen_manifest_conflict")
        result = await deliver_preopen(root=root, market=market, opening_session=opening_session,
                                       recipient_fingerprint=recipient_fingerprint, messages=frozen["messages"],
                                       metadata=frozen["metadata"])
        if result.get("preview_path"):
            if load_json(plain_path(path)) != frozen:
                raise ValueError("preopen_frozen_manifest_conflict")
            _save_pointer(opening, frozen, path, root)
        return result
    # A prior-version preview predates opening pointers. Respect its recipient too.
    prior_paths = [path] if path.exists() else (root / "no-send").glob("*/preview.json")
    for old_path in prior_paths:
        try:
            prior = load_json(plain_path(old_path))
            stored = prior["scope"]
            if (stored["market"], stored["opening_session"]) != (market, opening_session.isoformat()):
                if old_path == path:
                    raise ValueError("preopen_legacy_preview_scope_mismatch")
                continue
        except (OSError, ValueError, TypeError, KeyError):
            if old_path == path:
                raise
            continue
        old_scope, old_key, expected = _session_path(root, market, opening_session,
                                                    stored["destination_fingerprint"], True)
        if old_path != expected:
            raise ValueError("preopen_legacy_preview_path_mismatch")
        status = _delivery_status(old_path, old_scope, old_key, dry_run=True, duplicate=True)
        _save_pointer(opening, prior, old_path, root)
        return status if stored == scope else _scope_mismatch()
    return None


async def freeze_opening(*, opening, root, market, opening_session, recipient_fingerprint, messages, metadata):
    root = plain_path(root)
    scope, key, path = _session_path(root, market, opening_session, recipient_fingerprint, True)
    messages = render_preopen_messages(messages)
    manifest = dict(scope=scope, session_sha256=key, mode="NO_SEND", metadata=sanitized(metadata),
                    messages=messages, messages_sha256=digest(messages))
    report_items = _report_items(root, scope, key, messages, metadata)
    if report_items is not None:
        manifest['report_delivery_items'] = report_items
    intent = dict(preview=path.relative_to(root).as_posix(), manifest=manifest, manifest_sha256=digest(manifest))
    durable_json(plain_path(opening / "freeze-intent.json"), intent, exclusive=True)
    return await reconcile_opening(opening=opening, root=root, market=market, opening_session=opening_session,
                                   recipient_fingerprint=recipient_fingerprint)
