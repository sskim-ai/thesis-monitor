"""Prepare a new local 300-second binding from verified installed-runtime evidence.

No model, financial API, DB, schedule, process restart or configuration mutation.
Existing binding/qualification bytes stay immutable. Outputs contain local paths
and belong in the existing private operator configuration directory, never Git.
"""
from argparse import ArgumentParser
from dataclasses import asdict
import json
import os
from pathlib import Path
import stat

from app.services.codex_runtime_binding import (
    CurrentOfficialCodexBinding, _review, binding_from_json, freeze_current_binding,
)
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.vnext_execution_profile import SOL_HIGH_V2, profile_from_contract


def prepare(binding_path, *, expected_sha256, output):
    path, output = plain_path(binding_path), plain_path(output)
    raw = path.read_bytes()
    if sha256_bytes(raw) != expected_sha256:
        raise ValueError('model_policy_original_binding_hash_mismatch')
    previous = binding_from_json(json.loads(raw))
    if type(previous) is not CurrentOfficialCodexBinding:
        raise ValueError('model_policy_current_runtime_review_required')
    old_review = previous.qualification_path.read_bytes()
    recorded = json.loads(old_review)
    original_profile = profile_from_contract(recorded['profile_contract'])
    verified = _review(previous, original_profile)
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    if output.stat().st_uid != os.getuid() or stat.S_IMODE(output.stat().st_mode) != 0o700:
        raise ValueError('model_policy_private_output_required')
    qualification = output/'runtime-review-sol-high-v2.json'
    updated = freeze_current_binding(inspection_path=Path(verified['inspection_path']),
                                    qualification_path=qualification, profile=SOL_HIGH_V2)
    _review(updated, SOL_HIGH_V2)
    target = output/'model-binding-sol-high-v2.json'
    durable_json(target, json.loads(json.dumps(asdict(updated), default=str)), exclusive=True)
    if path.read_bytes() != raw or previous.qualification_path.read_bytes() != old_review:
        raise ValueError('model_policy_original_evidence_changed')
    result = dict(contract='model-policy-v2-preparation-v1', NO_SEND=True,
        execution_profile=SOL_HIGH_V2.contract, model=SOL_HIGH_V2.model, effort=SOL_HIGH_V2.effort,
        attempt_timeout_seconds=300, outer_timeout_retries=2, maximum_attempts_per_context=3,
        physical_wire_retries=0, minimum_inter_call_seconds=15,
        original_binding_sha256=expected_sha256, original_qualification_sha256=sha256_bytes(old_review),
        model_binding=dict(path=str(target), sha256=sha256_bytes(target.read_bytes())),
        new_qualification_sha256=sha256_bytes(qualification.read_bytes()),
        installed=False, actual_model_calls=0, financial_calls=0, database_accesses=0)
    durable_json(output/'MODEL_POLICY_V2_PREPARATION.json', result, exclusive=True)
    return result


def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('--binding', type=Path, required=True)
    parser.add_argument('--binding-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args=parser.parse_args()
    result=prepare(args.binding, expected_sha256=args.binding_sha256, output=args.output)
    print(json.dumps({key:result[key] for key in ('execution_profile','attempt_timeout_seconds',
        'outer_timeout_retries','minimum_inter_call_seconds','installed','actual_model_calls')}, sort_keys=True))


if __name__ == '__main__':
    main()
