"""Frozen plans and real timeout files, with no provider or model invocation."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from unittest.mock import Mock

import pytest

from app.services.analysis_execution_policy import (
    runtime_policy_for_profile, validate_runtime_policy, is_modern_sol_profile,
)
from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED
from app.services.canonical_monitoring_helpers import _batch_topology
from app.services.model_execution_plan import (
    ModelExecutionPlan, CORE_SINGLETON_RETRY_V2, compile_model_plan,
)
from app.services import model_timeout_retry as retry
from app.services.vnext_execution_profile import (
    SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1, ExecutionProfile, profile_from_contract,
)
from tests.test_core_singleton_plan import plan_for


def plan(n=8, market='kr', *, limits=(), profile=SOL_62_HIGH_V1):
    cohort = replace(plan_for(n, market).cohort, limitation_subjects=tuple(sorted(limits)))
    return compile_model_plan(cohort, topology=INTEGRATED, batch_local_dependencies=True,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, execution_profile=profile.contract)


def test_new_policy_is_single_versioned_declaration_without_fallback():
    policy = runtime_policy_for_profile(SOL_62_HIGH_V1)
    assert policy is runtime_policy_for_profile(SOL_62_HIGH_V1.contract)
    assert (policy.profile.model, policy.profile.effort, policy.business_batch_size,
        policy.decision_batch_size, policy.timeout_seconds, policy.timeout_retry_limit,
        policy.minimum_spacing_seconds, policy.worker_cleanup_seconds, policy.cli_retries
        ) == ('gpt-6.2-sol', 'high', 2, 1, 300, 2, 15, 30, 0)
    assert is_modern_sol_profile(SOL_62_HIGH_V1) and is_modern_sol_profile(SOL_HIGH_V2)
    assert not is_modern_sol_profile(SOL_HIGH_V1)
    for unknown in ('SOL_62_HIGH_EXECUTION_V2', ExecutionProfile('unknown', 'gpt-6.2-sol', 'high', 300, 0)):
        with pytest.raises(ValueError):
            runtime_policy_for_profile(unknown)
    with pytest.raises(ValueError):
        validate_runtime_policy(dict(policy.to_dict(), timeout_seconds=600), SOL_62_HIGH_V1.contract)
    assert profile_from_contract(SOL_62_HIGH_V1.contract) is SOL_62_HIGH_V1


@pytest.mark.parametrize(('n', 'initial', 'maximum'), [(1, 3, 9), (3, 6, 20), (8, 13, 47)])
def test_batch2_plan_covers_every_subject_once_and_binds_recovery_budget(n, initial, maximum):
    current = plan(n)
    binding = retry.b2_retry_binding(current, retry.ALL_MODEL_STAGE_TWO_RETRY_V2)
    business = [s for s in current.slots if s.stage == BUSINESS]
    assert len(current.slots) == initial
    assert [t for s in business for t in s.subjects] == list(current.cohort.market_subjects['kr'])
    assert all(1 <= len(s.subjects) <= 2 for s in business)
    assert [s.batch_id for s in business] == list(range(1, len(business) + 1))
    assert len(current.core_recovery_slots) == n
    assert len({s.batch_id for s in (*business, *current.core_recovery_slots)}) == len(business) + n
    assert binding['maximum'] == maximum == retry.roster_model_ceiling(range(n), topology=INTEGRATED,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, retry_policy=retry.ALL_MODEL_STAGE_TWO_RETRY_V2,
        execution_profile=SOL_62_HIGH_V1.contract)
    assert binding['execution_profile'] == SOL_62_HIGH_V1.contract
    assert retry.timeout_seconds_for_binding(binding) == 300
    assert all(retry.slot_attempt_limit(binding, s.slot_id) == 1 for s in business)
    assert all(retry.slot_attempt_limit(binding, s.slot_id) == 2 for s in current.core_recovery_slots)
    assert all(retry.slot_attempt_limit(binding, s.slot_id) == 3 for s in current.slots if s.stage == DECISION)
    for s in current.slots:
        if s.stage == DECISION:
            parent = current.slot(s.dependencies[0])
            assert parent.stage == BUSINESS and set(s.subjects) <= set(parent.subjects)
    assert ModelExecutionPlan.from_dict(current.to_dict()) == current


def test_us_limit_remains_in_business_and_has_no_normal_decision_slot():
    current = plan(14, 'us', limits=('fixture-013',))
    assert len(current.slots) == 21
    business = [s for s in current.slots if s.stage == BUSINESS]
    decisions = [s for s in current.slots if s.stage == DECISION]
    assert len(business) == 7 and len(decisions) == 13
    assert 'fixture-013' in {t for s in business for t in s.subjects}
    assert 'fixture-013' not in {t for s in decisions for t in s.subjects}
    assert retry.b2_retry_binding(current, retry.ALL_MODEL_STAGE_TWO_RETRY_V2)['maximum'] == 77
    assert retry.roster_model_ceiling(range(14), topology=INTEGRATED,
        retry_policy=retry.ALL_MODEL_STAGE_TWO_RETRY_V2, core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2,
        execution_profile=SOL_62_HIGH_V1.contract) == 80  # Pre-Source upper bound, before the limitation.


@pytest.mark.parametrize(('n', 'legacy_sha', 'v2_sha'), [
    (1, 'c5d47fea19549e686f70d5211e6a87472289e3d3ebe5e1d6c5b931171b959c82',
        '9cc3151a5b378911299dd7d1a9beec9e671e3f1925aa08941d3be512334921a4'),
    (8, '36e321c91c6ed441667f885f6372ef75d33029121561839359f7076b3e5b225c',
        '5e9046cf4829fca2435a887eee1dded2879622fb17158f36b8523627a74f5097'),
    (14, 'e846aa6aded2e082d3c8ff2bd15c35eb3beeb12721ee909c4c754b0e474e1355',
        '40f60073adbdbc9f03657bb685bc844cf67efbf6aac6a457f39a7a6ff7731aa7'),
])
def test_historical_plan_hashes_match_unmodified_public_baseline(n, legacy_sha, v2_sha):
    # Recorded by the old compiler, before this policy was added.
    for current, expected in ((plan_for(n, 'kr'), legacy_sha), (plan(n, profile=SOL_HIGH_V2), v2_sha)):
        assert current.sha256 == expected
        assert current.business_batch_size == 3
        assert 'runtime_policy' not in current.to_dict()
        assert 'execution_profile' not in retry.b2_retry_binding(current, retry.policy_for_plan(current))
        assert ModelExecutionPlan.from_dict(current.to_dict()).sha256 == expected


@pytest.mark.parametrize('change', ['width', 'policy_missing', 'unknown_model', 'slots', 'extra_policy'])
def test_new_plan_rejects_changed_declaration_or_slots(change):
    value = deepcopy(plan().to_dict())
    assert value['contract'] == 'dynamic-cohort-model-execution-plan-v3'
    if change == 'width':
        value['runtime_policy']['business_batch_size'] = 3
    elif change == 'policy_missing':
        value.pop('runtime_policy')
    elif change == 'unknown_model':
        value['execution_profile'] = 'SOL_62_MEDIUM_EXECUTION_V1'
    elif change == 'slots':
        value['slots'].pop()
    else:
        value['runtime_policy']['new_switch'] = True
    with pytest.raises(ValueError):
        ModelExecutionPlan.from_dict(value)


@pytest.mark.parametrize('size', [0, -1, True, 2.0])
def test_batch_topology_rejects_nonpositive_or_noninteger_size(size):
    with pytest.raises(ValueError):
        _batch_topology(cohort=plan_for(3).cohort, batch_size=size)


def timeout_files(tmp_path, monkeypatch, profile):
    folder = tmp_path/('trial-'+'a'*32)
    inputs = folder/'approved-input'
    inputs.mkdir(parents=True)
    prompt, schema = b'Preserved business evidence', b'{}'
    (inputs/'prompt.txt').write_bytes(prompt)
    (inputs/'provider-wire-schema.json').write_bytes(schema)
    (folder/'events.jsonl').write_text('{"type":"thread.started"}\n{"type":"turn.started"}\n')
    seconds = profile.timeout_seconds
    dispatch = dict(timeout_seconds=seconds, sandbox='read-only', model=profile.model,
                    effort=profile.effort, dispatched_at='2026-12-10T16:00:00+00:00')
    (folder/'market-cli-dispatch.json').write_text(json.dumps(dispatch))
    (folder/'market-cli-exit.json').write_text(json.dumps(dict(timed_out=True, process_started=True,
        event_scan_truncated=False, completed_turns=0, first_event='thread.started', last_event='turn.started',
        cli_returncode=-9, elapsed_seconds=seconds, ended_at=f'2026-12-10T16:{seconds//60:02}:00+00:00')))
    monkeypatch.setattr(retry.os, 'killpg', Mock(side_effect=ProcessLookupError))
    kwargs = dict(worker_pid=12345, worker_returncode=0,
        receipt=dict(status='FAIL', error_code='TRANSPORT_TIMEOUT', process_started=True, cli_returncode=-9),
        prompt_sha256=hashlib.sha256(prompt).hexdigest(), schema_sha256=hashlib.sha256(schema).hexdigest(),
        frozen_market='kr', timeout_seconds=seconds)
    return folder, kwargs


def test_confirmed_sol62_timeout_is_exact_model_bound_and_rejects_cross_profile(tmp_path, monkeypatch):
    folder, kwargs = timeout_files(tmp_path, monkeypatch, SOL_62_HIGH_V1)
    proof = retry.confirmed_timeout(folder, **kwargs, execution_profile=SOL_62_HIGH_V1)
    assert proof['execution_profile'] == SOL_62_HIGH_V1.contract and proof['model'] == 'gpt-6.2-sol'
    retry.validate_timeout(proof, expected_timeout_seconds=300, execution_profile=SOL_62_HIGH_V1.contract)
    assert retry.confirmed_timeout(folder, **kwargs) is None  # Historical callers cannot accept a new model.
    with pytest.raises(ValueError, match='execution_profile_mismatch'):
        retry.validate_timeout(proof, execution_profile=SOL_HIGH_V2)
    for key, wrong in (('model', 'gpt-6.1-sol'), ('effort', 'medium'), ('execution_profile', 'unknown')):
        with pytest.raises(ValueError):
            retry.validate_timeout(dict(proof, **{key: wrong}))
    stripped = {k: v for k, v in proof.items() if k not in ('model', 'effort', 'execution_profile')}
    with pytest.raises(ValueError, match='execution_profile_mismatch'):
        retry.validate_timeout(stripped, execution_profile=SOL_62_HIGH_V1)
    (folder/'raw-output.json').write_text('{}')
    assert retry.confirmed_timeout(folder, **kwargs, execution_profile=SOL_62_HIGH_V1) is None


@pytest.mark.parametrize('profile', [SOL_HIGH_V1, SOL_HIGH_V2])
def test_historical_timeout_proof_shape_stays_unchanged(tmp_path, monkeypatch, profile):
    folder, kwargs = timeout_files(tmp_path, monkeypatch, profile)
    old = retry.confirmed_timeout(folder, **kwargs)
    assert old and not {'execution_profile', 'model', 'effort'} & old.keys()
    assert old == retry.confirmed_timeout(folder, **kwargs, execution_profile=profile)
    retry.validate_timeout(old, execution_profile=profile)
    with pytest.raises(ValueError, match='execution_profile_mismatch'):
        retry.validate_timeout(old, execution_profile=SOL_62_HIGH_V1)
