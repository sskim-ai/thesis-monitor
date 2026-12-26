"""Durable intent before send; uncertain outcomes are never automatically resent."""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
from copy import copy
from pathlib import Path

from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest


def destination_fingerprint(*, recipient, token):
    if not recipient or not token:
        raise ValueError("delivery_destination_binding_missing")
    # A keyed identity avoids exporting either chat IDs or enumerable plain hashes.
    return hmac.new(token.encode(), recipient.encode(), hashlib.sha256).hexdigest()


def telegram_receipt_fields(row, *, live_report):
    """Older SENT report receipts still deduplicate without an invented ID."""
    if 'telegram_message_id' not in row:
        return {}
    message_id = row['telegram_message_id']
    if not live_report or type(message_id) is not int or message_id <= 0:
        raise ValueError('delivery_prior_telegram_message_id_invalid')
    return {'telegram_message_id': message_id}


def report_delivery_plan(*, bundle_root, receipt, canonical_messages, generation_id):
    """Resolve the two presentation items into their actual physical slots."""
    from app.services.analysis_report_service import telegram_render_parts
    from app.services.investor_report import verify_report_bundle
    from app.services.research_artifact_budget import plain_path

    root = plain_path(bundle_root)
    verify_report_bundle(root, receipt, canonical_messages)
    brief = receipt['files']['brief']
    html = receipt['files']['html']
    text = plain_path(root / brief['path']).read_text(encoding='utf-8')
    if hashlib.sha256(text.encode('utf-8')).hexdigest() != brief['sha256']:
        raise ValueError('report_delivery_brief_changed')
    items = [dict(message_id=f'REPORT_BRIEF:part:{index}', generation_id=generation_id,
                  kind='text', text=part, content_sha256=digest(part))
             for index, part in enumerate(telegram_render_parts(text), 1)]
    items.append(dict(message_id='REPORT_HTML', generation_id=generation_id, kind='document',
        filename=html['path'], mime_type='text/html', content_sha256=html['sha256']))
    return items


class ReportTelegramFailure(RuntimeError):
    """Only raised inside the live transport, after the physical intent exists."""
    def __init__(self, item, exc):
        super().__init__('report_telegram_transport_failure')
        code = getattr(exc, 'http_status', None)
        code = code if type(code) is int and 100 <= code <= 599 else None
        rejected = (code is not None and 400 <= code < 500 and getattr(exc, 'rejected', False) is True)
        self.detail = dict(status='REPORT_DELIVERY_FAILED_NO_AUTOMATIC_RETRY',
            normal_messages_sent=None, error_type=type(exc).__name__,
            failed_part=item['message_id'], http_status=code,
            transport_outcome='REJECTED' if rejected else 'UNCERTAIN')


def record_channel_status(directory, telegram, gmail):
    """Optional operational summary. Per-channel journals remain authoritative."""
    import logging
    try:
        record = dict(analysis='COMPLETE',
            telegram={k: telegram[k] for k in ('status', 'failed_part', 'http_status',
                'transport_outcome', 'completed_parts', 'uncertain_parts', 'error_type') if k in telegram},
            gmail={k: gmail[k] for k in ('status', 'error_type') if k in gmail})
        durable_json(directory/'report-delivery-status.json', record, exclusive=True)
    except FileExistsError:
        pass
    except (OSError, ValueError, TypeError) as exc:
        logging.getLogger(__name__).warning('report_channel_status_unavailable %s', type(exc).__name__)


class ProductionDelivery:
    def __init__(self, *, root: Path, fingerprint: str, dry_run: bool, live_authorized: bool, notifier):
        if not fingerprint or not dry_run and not live_authorized:
            raise ValueError("production_delivery_not_authorized")
        self.root, self.fingerprint = root, fingerprint
        self.dry_run, self.notifier = dry_run, notifier

    async def deliver(self, *, run_id, generation_id, messages):
        if not messages or len({m["message_id"] for m in messages}) != len(messages):
            raise ValueError("delivery_message_identity_invalid")
        for message in messages:
            if not message["text"] or message["generation_id"] != generation_id:
                raise ValueError("delivery_generation_or_content_mismatch")
        async def send(message):
            return await self.notifier.send({"text": message["text"], "use_llm": False})
        return await self._deliver_items(run_id=run_id, generation_id=generation_id,
            items=[dict(m, content_sha256=digest(m['text'])) for m in messages], send=send)

    async def deliver_report(self, *, run_id, generation_id, bundle_root, receipt, canonical_messages,
                             single_brief=False, capture_transport_failure=False):
        """Use the existing journal for brief parts plus one HTML document.

        No caller's send authorization or NO_SEND policy is changed. Each
        physical slot has its own intent and success; uncertain slots stay locked.
        """
        from app.services.research_artifact_budget import plain_path

        items = report_delivery_plan(bundle_root=bundle_root, receipt=receipt,
            canonical_messages=canonical_messages, generation_id=generation_id)
        if single_brief and [item['kind'] for item in items] != ['text', 'document']:
            raise ValueError('report_delivery_requires_one_brief_and_one_document')
        notifier = None
        if not self.dry_run:
            notifier = copy(self.notifier)
            if notifier.settings.notification_dry_run:
                raise ValueError('production_delivery_not_authorized')
            notifier.settings = notifier.settings.model_copy(update={'telegram_retry_attempts': 1})
        async def send(item):
            if item['kind'] == 'document':
                body = plain_path(Path(bundle_root) / item['filename']).read_bytes()
                if hashlib.sha256(body).hexdigest() != item['content_sha256']:
                    raise ValueError('report_delivery_document_changed')
            # Scope the exception boundary to the actual transport. Never use a
            # journal, seal, configuration or authorization failure to enter mail.
            try:
                if item['kind'] == 'text':
                    result = await notifier.send_chunk(item['text'])
                else:
                    result = await notifier.send_document(filename=item['filename'], body=body,
                                                          mime_type=item['mime_type'])
                if capture_transport_failure and (type(result.message_id) is not int or result.message_id <= 0):
                    raise RuntimeError('telegram_receipt_missing')
                return result.message_id
            except Exception as exc:
                if not capture_transport_failure:
                    raise
                raise ReportTelegramFailure(item, exc) from None
        result = await self._deliver_items(run_id=run_id, generation_id=generation_id,
                                           items=items, send=send, report=True)
        return dict(result, presentation='investor-report-v1', logical_count=len(canonical_messages),
                    presentation_count=2, physical_count=len(items))

    async def _deliver_items(self, *, run_id, generation_id, items, send, report=False):
        receipts = []
        for message in items:
            identity = dict(run_id=run_id, generation_id=generation_id, message_id=message["message_id"],
                destination_fingerprint=self.fingerprint, content_sha256=message['content_sha256'])
            key = digest(identity)
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (self.root / (key + ".lock")).open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError("delivery_already_running") from exc
                intent, result = self.root / (key + ".intent.json"), self.root / (key + ".result.json")
                if result.exists():
                    row = json.loads(result.read_bytes())
                    expected = "DRY_RUN_NOT_SENT" if self.dry_run else "SENT"
                    if (any(row.get(k) != v for k, v in identity.items()) or row.get("status") != expected
                            or report and row.get("dedup_sha256") != key):
                        raise ValueError("delivery_prior_receipt_mismatch")
                    telegram_receipt_fields(row, live_report=report and not self.dry_run)
                    receipts.append(row)
                    continue
                if intent.exists():
                    raise RuntimeError("delivery_outcome_uncertain_no_automatic_resend")
                row = {**identity, "dedup_sha256": key, "status": "DELIVERY_ATTEMPT_STARTED"}
                durable_json(intent, row, exclusive=True)
                if self.dry_run:
                    row["status"] = "DRY_RUN_NOT_SENT"
                else:
                    outcome = await send(message)
                    if report and type(outcome) is int and outcome > 0:
                        row['telegram_message_id'] = outcome
                    elif report or outcome != "sent":
                        raise RuntimeError("delivery_outcome_uncertain_no_automatic_resend")
                    row["status"] = "SENT"
                durable_json(result, row, exclusive=True)
                receipts.append(row)
        return {"mode": "DRY_RUN" if self.dry_run else "LIVE_AUTHORIZED",
                "normal_messages_sent": not self.dry_run, "receipts": receipts}
