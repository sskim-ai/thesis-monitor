"""Publisher consumes engine V3 receipts; it does not adopt the engine runner."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json

import pytest

from app.services import canonical_research_publication as publication
from app.services.research_b2_attempt_readback import NEW_AUTH, NEW_PROFILE, OLD_AUTH, OLD_PROFILE
from app.services.research_holder_context import bound_common_holder_context
from test_canonical_research_publication import make_common_archive, PINS, json_sha, seal
from test_research_holder_context import payload, research_case  # noqa: F401


def _case(root, research_case, *, ordinal=3, modern=True, nested_quality=False):
    stock, original = research_case
    projection = bound_common_holder_context(original, stock)
    scope = make_common_archive(root/'seed')['request_scope']
    scope = dict(scope, ticker=original['ticker'], analysis_as_of=original['analysis_as_of'],
        stock_receipt_sha256=original['stock_receipt_sha256'], context_sha256=projection['sha256'])
    accepted = make_common_archive(root/'common', dict(request_scope=scope, holder_context=projection, **PINS),
                                   model_adjudicated=True)
    generation = accepted['terminal']['child_binding']['run_id']
    folder = root/'common'/'unified-snapshot-runs'/generation/'b2'/scope['ticker']
    read = lambda name: json.loads((folder/name).read_bytes())
    request, result = read('request.json'), read('accepted.json')
    wire = request['provider_request']
    wire['prompt'] = 'Synthetic publisher fixture, not a model call.'
    wire['response_schema'] = wire.pop('schema')
    if nested_quality:
        wire['input'].update(source_quality_context=dict(contract='source-quality-presentation-v1',
            technical={'periods': [{'timeframe': 'daily', 'status': 'INVALID'}]}),
            economic_context=dict(observations=[dict(ref_id='synthetic', observation=dict(
                reported_per_share_context={'comparison_status': 'SAME_FILING_COMPARISON_AVAILABLE'}))]))
    request['request_sha256'] = json_sha(wire)
    request['receipt_sha256'] = json_sha({k: v for k, v in request.items() if k != 'receipt_sha256'})
    auth = dict(contract=NEW_AUTH if modern else OLD_AUTH, execution_profile=NEW_PROFILE if modern else OLD_PROFILE,
        execution_purpose='NO_SEND_RESEARCH', runtime_contract='unified-query-time-snapshot-v2',
        model='gpt-6.1-sol', effort='high', timeout_seconds=300 if modern else 600,
        transport_form_retries=0, semantic_retries=0, persistence_policy='IMMUTABLE_RUN_ARTIFACTS_ONLY',
        renderer_handoff='ACCEPTED_DETAILED_STOCK_V2', delivery_handoff='SEPARATE_EXPLICIT_DELIVERY_AUTHORIZATION',
        generation_id=generation, source_generation_id=generation+'-source', ticker=scope['ticker'], security_id='security',
        request_sha256=request['request_sha256'], prompt_sha256=json_sha(wire['prompt']),
        schema_sha256=json_sha(wire['response_schema']))
    raw = (folder/'attempt-1/response.raw').read_bytes()
    if ordinal > 1:
        (folder/'attempt-1/response.raw').unlink()
    from app.services.dated_research_model import digest
    attempts = []
    for number in range(1, ordinal+1):
        start = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)+timedelta(seconds=(number-1)*330)
        success = number == ordinal
        elapsed = 42.2 if success else 300.9
        observation = dict(stage='B2', panel=auth['ticker'], subjects=[auth['ticker']], attempt=number,
            base_generation_id=generation, request_sha256=auth['request_sha256'],
            prompt_sha256='1'*64, schema_sha256=auth['schema_sha256'], parent_limit_seconds=330,
            worker_dispatched=True, cli_started=True, worker_reaped=True, worker_group_reaped=True,
            worker_returncode=0, worker_group_cleanup_status='ALREADY_ABSENT', execution_integrity='CONFIRMED',
            remote_completion_and_billing='UNOBSERVED', invocation=generation+'-'+str(number)*32,
            parent_dispatched_at=start.isoformat(), cli_started_at=(start+timedelta(seconds=.6)).isoformat(),
            ended_at=(start+timedelta(seconds=elapsed)).isoformat(),
            worker_group_checked_at=(start+timedelta(seconds=elapsed+.1)).isoformat(), elapsed_seconds=elapsed,
            timeout_layer=None if success else 'CLI', cli_returncode=0 if success else -9,
            first_event='thread.started', last_event='turn.completed' if success else 'turn.started',
            completed_turns=1 if success else 0, raw_bytes=len(raw) if success else 0,
            raw_sha256=digest(raw) if success else digest(b''), cleanup_status='REMOVED')
        attempt = dict(ordinal=number, generation_id=generation, request_sha256=auth['request_sha256'],
            authorization_sha256=json_sha(auth), classification='ACCEPTED' if success else 'TRANSPORT_FAILURE',
            execution_observation=observation)
        if success:
            attempt['raw_sha256'] = digest(raw)
            (folder/f'attempt-{number}').mkdir(exist_ok=True)
            (folder/f'attempt-{number}'/'response.raw').write_bytes(raw)
        else:
            attempt['error_type'] = 'ModelTransportError'
        attempts.append(attempt)
    result.update(contract='production-b2-accepted-result-v1', generation_id=generation, ticker=auth['ticker'],
        security_id=auth['security_id'], status='PASS', semantic_retries=0, request_sha256=auth['request_sha256'],
        authorization_sha256=json_sha(auth), attempts=attempts)
    holder = deepcopy(accepted['holder']['finding'])
    holder['adjudication']['b2_request_sha256'] = json_sha(request)
    return dict(folder=folder, request=request, auth=auth, result=result, holder=holder)


def _persist(case):
    folder, request, auth, result = (case[k] for k in ('folder', 'request', 'auth', 'result'))
    result['authorization_sha256'] = json_sha(auth)
    for number, attempt in enumerate(result['attempts'], 1):
        attempt['authorization_sha256'] = json_sha(auth)
        binding = {k: attempt[k] for k in ('ordinal', 'generation_id', 'request_sha256', 'authorization_sha256')}
        seal(folder/f'attempt-{number}'/'intent.json', dict(binding, classification='INTENT'))
        seal(folder/f'attempt-{number}'/'receipt.json', attempt)
    case['holder']['canonical_b2_sha256'] = json_sha(result)
    for name, value in (('request.json', request), ('authorization.json', auth), ('accepted.json', result)):
        seal(folder/name, value)


def _verify(case):
    publication._check_holder_model_artifacts(case['folder'], case['holder'], case['result'],
                                             dict(authorization=case['auth']))


@pytest.mark.parametrize('ordinal', [1, 2, 3])
def test_modern_readback_accepts_only_contiguous_confirmed_timeout_recovery(tmp_path, research_case, ordinal):
    case = _case(tmp_path, research_case, ordinal=ordinal)
    _persist(case)
    _verify(case)


@pytest.mark.parametrize('ordinal', [1, 2])
def test_old_600_second_readback_is_preserved(tmp_path, research_case, ordinal):
    case = _case(tmp_path, research_case, ordinal=ordinal, modern=False)
    _persist(case)
    _verify(case)


@pytest.mark.parametrize('update', [
    {'contract': OLD_AUTH, 'execution_profile': OLD_PROFILE, 'timeout_seconds': 600},
    {'contract': 'production-b2-execution-authorization-v999'},
    {'execution_profile': 'UNRECOGNIZED_PROFILE'}, {'timeout_seconds': 600},
    {'transport_form_retries': 2}, {'semantic_retries': 1}, {'model': 'another-model'},
    {'execution_purpose': 'LIVE_SEND'},
])
def test_third_attempt_is_not_a_generic_retry_or_unknown_profile_permission(tmp_path, research_case, update):
    case = _case(tmp_path, research_case)
    case['auth'].update(update)
    _persist(case)
    with pytest.raises(ValueError, match='execution_profile|attempt_changed'):
        _verify(case)


@pytest.mark.parametrize('change', [
    'missing_prior', 'wrong_ordinal', 'semantic_reject', 'raw_present', 'parent_timeout',
    'unreaped_worker', 'unreaped_group', 'unknown_integrity', 'changed_request', 'short_timeout',
    'different_prompt', 'different_schema', 'completed_turn', 'clock_overlap', 'receipt_drift',
])
def test_resealed_invalid_prior_attempt_cannot_justify_third_attempt(tmp_path, research_case, change):
    case = _case(tmp_path, research_case)
    prior = case['result']['attempts'][0]
    obs = prior['execution_observation']
    if change == 'missing_prior':
        case['result']['attempts'].pop(0)
    elif change == 'wrong_ordinal':
        prior['ordinal'] = 2
    elif change == 'semantic_reject':
        prior['classification'] = 'SEMANTIC_REJECT'
    elif change == 'raw_present':
        (case['folder']/'attempt-1'/'response.raw').write_bytes(b'{}')
    elif change == 'parent_timeout':
        obs['timeout_layer'] = 'PARENT'
    elif change == 'unreaped_worker':
        obs['worker_reaped'] = False
    elif change == 'unreaped_group':
        obs['worker_group_reaped'] = False
    elif change == 'unknown_integrity':
        obs['execution_integrity'] = 'UNCONFIRMED'
    elif change == 'changed_request':
        obs['request_sha256'] = 'f'*64
    elif change == 'short_timeout':
        obs['elapsed_seconds'] = 299
    elif change == 'different_prompt':
        obs['prompt_sha256'] = '2'*64
    elif change == 'different_schema':
        obs['schema_sha256'] = '2'*64
    elif change == 'completed_turn':
        obs['completed_turns'] = 1
    elif change == 'clock_overlap':
        obs['worker_group_checked_at'] = '2026-12-05T12:30:00+00:00'
    _persist(case)
    if change == 'receipt_drift':
        seal(case['folder']/'attempt-1'/'receipt.json', dict(prior, error_type='OtherError'))
    with pytest.raises(ValueError, match='model_attempt|model_unconfirmed_timeout'):
        _verify(case)


def test_new_quality_context_is_opaque_and_hash_bound_not_a_mcp_model_contract(tmp_path, research_case):
    case = _case(tmp_path, research_case, nested_quality=True)
    _persist(case)
    _verify(case)
    case['request']['provider_request']['input']['source_quality_context']['technical']['periods'][0]['status'] = 'AVAILABLE'
    seal(case['folder']/'request.json', case['request'])
    with pytest.raises(ValueError, match='holder_model_artifact_changed'):
        _verify(case)
