#!/usr/bin/env python3
"""Read preserved B2 requests/results without dispatch, recovery or re-rendering.

Pass the exact old run/result directories, not the whole runtime history. The
existing archived verifier checks original wire, authorization, raw and accepted
proofs. Missing accepted results remain missing. Only a new report is written.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import new_buyer_request_owner as owner
from app.services import production_b2_execution as execution
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2


def hashes(directory):
    return {str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in directory.rglob('*') if path.is_file()}


def check(directory):
    before = hashes(directory)
    row = dict(directory=str(directory), ticker=directory.name, status='FAIL')
    try:
        request = json.loads((directory / 'request.json').read_bytes())
        record = json.loads((directory / 'authorization.json').read_bytes())
        semantic = owner.semantic_input(request)
        payload = owner.provider_payload(request, expected_request_sha256=request['request_sha256'])
        row['exact_provider_payload'] = payload == request['provider_request']
        if not row['exact_provider_payload']:
            raise ValueError('preserved_provider_payload_changed')
        profile = {SOL_HIGH_V1.contract: SOL_HIGH_V1, SOL_HIGH_V2.contract: SOL_HIGH_V2}.get(
            record.get('execution_profile'))
        authorization = execution.parse_authorization(record, execution_profile=profile)
        scope = authorization.model_dump(include={
            'generation_id', 'source_generation_id', 'source_envelope_sha256',
            'owner_sha256', 'core_sha256', 'pass_a_sha256', 'pass_b_sha256',
        })
        execution.verify_authorization(request, authorization, **scope, archived=True)
        row['archived_authorization'] = 'PASS'
        # This checks authorization only; it never calls an execution function.
        current_pin = digest(execution._validator_components(request, semantic))
        try:
            execution.verify_authorization(request, authorization, **scope)
        except ValueError:
            row['fresh_dispatch_authorization'] = 'REJECTED'
        else:
            if authorization.validator_sha256 != current_pin:
                raise ValueError('archived_pin_gained_fresh_dispatch_authority')
            row['fresh_dispatch_authorization'] = 'CURRENT_COMPONENTS_MATCH'
        accepted_path = directory / 'accepted.json'
        if accepted_path.exists():
            result = json.loads(accepted_path.read_bytes())
            verified = execution.verify_accepted_artifact(directory, result, record, archived=True)
            if verified != request:
                raise ValueError('preserved_request_changed')
            row['accepted_artifact'] = 'PASS'
        else:
            row['accepted_artifact'] = 'ABSENT_PRESERVED'
        row['status'] = 'PASS'
    except (OSError, ValueError, KeyError, TypeError) as exc:
        row['error'] = type(exc).__name__ + ': ' + str(exc)
    finally:
        row['original_bytes_unchanged'] = hashes(directory) == before
        if not row['original_bytes_unchanged']:
            row.update(status='FAIL', error='preserved_artifact_bytes_changed')
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact-root', type=Path, action='append', required=True)
    parser.add_argument('--report-dir', type=Path, required=True)
    args = parser.parse_args()
    # Existing verifier forbids '..' and symlinks; normalize ordinary relative
    # command-line paths, then retain its normal file-by-file path checks.
    roots = [path.expanduser().resolve(strict=True) for path in args.artifact_root]
    report_dir = args.report_dir.expanduser().resolve()
    if report_dir == ROOT or ROOT in report_dir.parents:
        parser.error('--report-dir must be outside the repository')
    if any(report_dir == path or path in report_dir.parents for path in roots):
        parser.error('--report-dir must be outside the preserved artifact roots')
    directories = sorted({path.parent for root in roots
                          for path in root.glob('**/b2/*/request.json')})
    rows = [check(path) for path in directories]
    report = dict(scope='OFFLINE_READ_ONLY_NO_DISPATCH_NO_RECOVERY_NO_RERENDER',
        checked_at=datetime.now(timezone.utc).isoformat(), roots=[str(path) for path in roots],
        requests=len(rows), accepted_artifacts=sum(row.get('accepted_artifact') == 'PASS' for row in rows),
        absent_accepted_preserved=sum(row.get('accepted_artifact') == 'ABSENT_PRESERVED' for row in rows),
        passed=sum(row['status'] == 'PASS' for row in rows), rows=rows,
        status='PASS' if rows and all(row['status'] == 'PASS' for row in rows) else 'FAIL')
    report_dir.mkdir(parents=True, exist_ok=True)
    output = report_dir / ('preserved-readback-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.json')
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({key: report[key] for key in ('status', 'requests', 'accepted_artifacts',
          'absent_accepted_preserved', 'passed')} | {'report': str(output)}))
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
