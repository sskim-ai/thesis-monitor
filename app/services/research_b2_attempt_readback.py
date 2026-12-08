"""Narrow publisher compatibility with the engine's 300-second B2 receipts.

This module never authorizes or runs a model. The old MCP execution profile stays
unchanged; only a sealed V3 result can prove a third, timeout-recovery attempt.
"""
from datetime import datetime
import math
import re

from app.services.dated_research_model import digest, encoded
from app.services.research_artifact_budget import plain_path

NEW_AUTH = 'production-b2-execution-authorization-v3-sol-high'
NEW_PROFILE = 'SOL_61_HIGH_EXECUTION_V2'
OLD_AUTH = 'production-b2-execution-authorization-v2-sol-high'
OLD_PROFILE = 'SOL_61_HIGH_EXECUTION_V1'
SHA = re.compile(r'[a-f0-9]{64}')
EMPTY_RAW_SHA = digest(b'')


def _clock(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError('canonical_research_holder_model_attempt_clock')
    return stamp


def _new_profile(auth, request):
    contract, profile = auth.get('contract'), auth.get('execution_profile')
    if contract == NEW_AUTH or profile == NEW_PROFILE:
        expected = dict(contract=NEW_AUTH, execution_profile=NEW_PROFILE,
            model='gpt-6.1-sol', effort='high', timeout_seconds=300,
            transport_form_retries=0, semantic_retries=0, execution_purpose='NO_SEND_RESEARCH',
            runtime_contract='unified-query-time-snapshot-v2',
            persistence_policy='IMMUTABLE_RUN_ARTIFACTS_ONLY', renderer_handoff='ACCEPTED_DETAILED_STOCK_V2',
            delivery_handoff='SEPARATE_EXPLICIT_DELIVERY_AUTHORIZATION')
        if any(type(auth.get(key)) is not type(value) or auth[key] != value for key, value in expected.items()):
            raise ValueError('canonical_research_holder_model_execution_profile')
        payload = request['provider_request']
        if (auth.get('request_sha256') != digest(encoded(payload))
                or auth.get('prompt_sha256') != digest(encoded(payload.get('prompt')))
                or auth.get('schema_sha256') != digest(encoded(payload.get('response_schema')))
                or not all(isinstance(auth.get(k), str) and bool(auth[k])
                           for k in ('ticker', 'security_id', 'generation_id', 'source_generation_id'))):
            raise ValueError('canonical_research_holder_model_execution_profile')
        return True
    # Do not reinterpret unknown future contracts as the old 600-second policy.
    if (profile not in (None, OLD_PROFILE)
            or contract not in (None, 'production-b2-execution-authorization-v1', OLD_AUTH)
            or (profile == OLD_PROFILE and contract != OLD_AUTH)
            or (contract == OLD_AUTH and profile != OLD_PROFILE)):
        raise ValueError('canonical_research_holder_model_execution_profile')
    return False


def accepted_attempt(directory, accepted, auth, request, *, read):
    """Readback of contiguous, request-bound engine attempts; no retry permission."""
    modern = _new_profile(auth, request)
    attempts = accepted.get('attempts')
    if not isinstance(attempts, list) or not attempts or not isinstance(attempts[-1], dict):
        raise ValueError('canonical_research_holder_model_attempt_changed')
    last = attempts[-1]
    ordinal = last.get('ordinal')
    if type(ordinal) is not int or ordinal not in ((1, 2, 3) if modern else (1, 2)):
        raise ValueError('canonical_research_holder_model_attempt_changed')
    if not modern:
        # Original 600-second artifacts retain their previous readback contract.
        return last
    if (len(attempts) != ordinal or accepted.get('generation_id') != auth['generation_id']
            or accepted.get('ticker') != auth['ticker'] or accepted.get('security_id') != auth['security_id']
            or accepted.get('status') != 'PASS' or accepted.get('semantic_retries') != 0):
        raise ValueError('canonical_research_holder_model_attempt_sequence')
    prior_end, prompt_sha, invocations = None, None, set()
    for number, attempt in enumerate(attempts, 1):
        scope = dict(ordinal=number, request_sha256=auth['request_sha256'],
            authorization_sha256=digest(encoded(auth)), generation_id=auth['generation_id'])
        prefix = f'attempt-{number}'
        if (not isinstance(attempt, dict) or any(attempt.get(k) != v for k, v in scope.items())
                or type(attempt.get('ordinal')) is not int
                or read(prefix + '/intent.json') != dict(scope, classification='INTENT')
                or read(prefix + '/receipt.json') != attempt):
            raise ValueError('canonical_research_holder_model_attempt_sequence')
        observation = attempt.get('execution_observation') or {}
        invocation = observation.get('invocation')
        if (observation.get('attempt') != number or type(observation.get('attempt')) is not int
                or observation.get('stage') != 'B2' or observation.get('panel') != auth['ticker']
                or observation.get('subjects') != [auth['ticker']]
                or observation.get('request_sha256') != auth['request_sha256']
                or observation.get('base_generation_id') != auth['generation_id']
                or observation.get('schema_sha256') != auth['schema_sha256']
                or observation.get('parent_limit_seconds') != 330
                or observation.get('worker_dispatched') is not True or observation.get('cli_started') is not True
                or observation.get('worker_reaped') is not True or observation.get('worker_group_reaped') is not True
                or type(observation.get('worker_returncode')) is not int or observation['worker_returncode'] != 0
                or observation.get('execution_integrity') != 'CONFIRMED'
                or observation.get('worker_group_cleanup_status') not in ('REAPED', 'ALREADY_ABSENT')
                or observation.get('remote_completion_and_billing') != 'UNOBSERVED'
                or not isinstance(invocation, str)
                or re.fullmatch(re.escape(auth['generation_id']) + '-[a-f0-9]{32}', invocation) is None
                or invocation in invocations
                or not isinstance(observation.get('prompt_sha256'), str)
                or SHA.fullmatch(observation['prompt_sha256']) is None):
            raise ValueError('canonical_research_holder_model_attempt_observation')
        invocations.add(invocation)
        if prompt_sha is not None and observation['prompt_sha256'] != prompt_sha:
            raise ValueError('canonical_research_holder_model_attempt_observation')
        prompt_sha = observation['prompt_sha256']
        try:
            started, cli, ended, checked = [_clock(observation[k]) for k in
                ('parent_dispatched_at', 'cli_started_at', 'ended_at', 'worker_group_checked_at')]
        except (KeyError, TypeError, ValueError):
            raise ValueError('canonical_research_holder_model_attempt_clock') from None
        if not started <= cli <= ended <= checked or prior_end is not None and started < prior_end:
            raise ValueError('canonical_research_holder_model_attempt_clock')
        prior_end = checked
        if number < ordinal:
            elapsed = observation.get('elapsed_seconds')
            if (attempt.get('classification') != 'TRANSPORT_FAILURE' or attempt.get('error_type') != 'ModelTransportError'
                    or 'raw_sha256' in attempt or plain_path(directory / prefix / 'response.raw').exists()
                    or observation.get('timeout_layer') != 'CLI' or observation.get('cli_returncode') != -9
                    or observation.get('first_event') != 'thread.started' or observation.get('last_event') != 'turn.started'
                    or observation.get('completed_turns') != 0 or observation.get('raw_bytes') != 0
                    or observation.get('raw_sha256') != EMPTY_RAW_SHA
                    or type(elapsed) not in (float, int) or not math.isfinite(elapsed) or not 300 <= elapsed <= 330):
                raise ValueError('canonical_research_holder_model_unconfirmed_timeout')
        else:
            raw = plain_path(directory / prefix / 'response.raw').read_bytes()
            if (attempt.get('classification') != 'ACCEPTED' or observation.get('timeout_layer') is not None
                    or observation.get('cli_returncode') != 0 or observation.get('completed_turns') != 1
                    or observation.get('last_event') != 'turn.completed'
                    or observation.get('raw_bytes') != len(raw) or observation.get('raw_sha256') != digest(raw)):
                raise ValueError('canonical_research_holder_model_attempt_observation')
    return last
