"""Optional derived display for MCP. Only the official regular reader selects a base."""
import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re

from app.services.monitoring_regular_evidence import CONTRACT, binding, evidence, root_path
from app.services.preopen_backfill import _local_intent
from app.services.preopen_base import read_preopen_base, _regular_result, PreopenBase
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_json, load_json
from app.services.unified_snapshot_contract import digest


def _code(value):
    return value if isinstance(value, str) and re.fullmatch('[A-Za-z][A-Za-z0-9_]{0,95}', value) else None


def _failure(directory, intent, market, day):
    """Retain code-only diagnostics. Never expose a provider response or infer a ticker."""
    try:
        path = directory / 'failure-diagnostic.json'
        pin = load_json(plain_path(directory / 'failure-diagnostic-sha256.json'))
        if pin['file'] != path.name or binding(path) != pin['sha256']:
            return {}
        detail = load_json(path)
        if (detail['market'], detail['code_commit'], detail['source_generation']) != (
                market, intent['code_commit'], f'local-{market}-{day}-source'):
            return {}
        reason = dict(stage=_code(detail.get('stage')), code=_code(detail.get('stable_error_code')),
                      error_type=_code(detail.get('exception_class')))
        auth = plain_path(directory / 'source/kis/auth-receipt.json')
        if (detail.get('last_application_frame') or {}).get('function') == 'acquire_kis_worker' and auth.is_file():
            receipt = load_json(auth)
            http = receipt.get('http_status')
            if receipt.get('success') is False and isinstance(http, int) and 400 <= http < 600:
                reason.update(provider_event='KIS_AUTH', http_status=http)
        return reason
    except (ValueError, OSError, TypeError, KeyError, AttributeError):
        return {}


def _rows(base):
    messages = {m['message_id']: m for m in base.messages}
    roster = {r['ticker']: r.get('preopen', {}).get('security', {}) for r in base.query_rows()}
    output = {}
    for row in base.rows:
        ticker, status = row['ticker'], row['status']
        security = roster.get(ticker, {})
        entry = dict(status=status, security_id=security.get('canonical_security_id'),
                     country=security.get('country'), exchange=security.get('exchange'))
        message = messages.get(ticker, {})
        if status == 'COMPLETE':
            # Summary 'economic' is output.new_buyer. The economic assessment
            # itself is the separate, saved detail. Never substitute action_class.
            detail = message.get('report_detail') or {}
            entry['decision'] = dict(overall=_code(row.get('overall')),
                economic_attractiveness=_code(detail.get('valuation_state')),
                new_buyer=_code(row.get('economic')), holder=_code(row.get('holder')))
        elif status == 'UNKNOWN_LIMIT':
            limit = row.get('financial_limitation') or {}
            entry['limitation'] = {k: limit[k] for k in (
                'reason', 'selected_period', 'filing_date', 'age_days', 'cadence_days') if k in limit}
        output[ticker] = entry
    return output


def _capture(directory, market, subjects=None):
    path = plain_path(directory / 'registration-eligibility.json')
    if not path.exists():
        return None
    audit = load_json(path)
    if (audit.get('contract') != 'canonical-registration-eligibility-audit-v1'
            or market not in audit.get('markets', {})
            or subjects and not set(subjects) <= set(audit['markets'][market]['eligible'])):
        return None
    stamp = datetime.fromisoformat(audit['captured_at'])
    return stamp.isoformat() if stamp.utcoffset() is not None else None


def _selection(base):
    captured = _capture(base.consumer_dir.parents[2], base.terminal['child_binding']['market'], base.subjects)
    if captured and datetime.fromisoformat(captured) > base.cutoff:
        raise ValueError('registration_after_cutoff')
    return dict(roster_captured_at=captured, kind=base.selected_kind, status=base.selected_status, generation=base.generation_id,
                cutoff=base.cutoff.isoformat(), completed_at=base.completed_at.isoformat() if base.completed_at else None,
                messages_sha256=base.messages_sha256, rows=_rows(base))


def publish(run_root, market, session, *, as_of=None):
    root = root_path(run_root)
    if market not in ('kr', 'us') or type(session) is not date:
        raise ValueError('invalid_regular_session')
    directory = root / f'{market}-{session}'
    before = evidence(root, market, session)
    intent = {}
    if before['scheduled']['intent.json']:
        intent = load_json(directory / 'intent.json')
        _local_intent(intent, market, session)
        if 'one_shot_tag' in intent:
            raise ValueError('invalid_scheduled_intent')
    as_of = as_of or datetime.now(timezone.utc)
    base = read_preopen_base(root, market, session, allow_reference=False, as_of=as_of)
    if not base.is_current and base.status != 'FAILED':
        raise ValueError('no_finished_regular_or_verified_backfill')
    attempt = dict(status=base.status, roster_captured_at=_capture(directory, market),
                   cycle=f'local-{market}-{session}' if intent else None)
    if base.status == 'FAILED':
        attempt['failure'] = _failure(directory, intent, market, session)
    if base.status == 'PARTIAL' and base.selected_kind == 'REGULAR_BACKFILL':
        state, original = _regular_result(directory, market, session, as_of=as_of)
        if state != 'PARTIAL':
            raise ValueError('scheduled_partial_changed')
        attempt['original'] = _selection(PreopenBase(session, state, **original,
                                                     selected_kind='REGULAR', selected_status=state))
    payload = dict(contract=CONTRACT, market=market, session=str(session), attempt=attempt,
                   selected=_selection(base) if base.is_current else None, evidence=before)
    if before != evidence(root, market, session):
        raise ValueError('monitoring_evidence_changed')
    path = plain_path(root / f'monitoring-{market}-{session}.json')
    durable_json(path, dict(payload=payload, sha256=digest(payload)))
    return payload


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Refresh one derived view from a retained regular session.')
    parser.add_argument('--run-root', type=Path, required=True)
    parser.add_argument('--market', choices=('kr', 'us'), required=True)
    parser.add_argument('--session', type=date.fromisoformat, required=True)
    args = parser.parse_args()
    value = publish(args.run_root, args.market, args.session)
    print(json.dumps(dict(session=value['session'], attempt=value['attempt']['status'],
                          selected=(value['selected'] or {}).get('generation'))))
