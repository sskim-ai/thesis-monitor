"""Run the existing common Source and analysis owners for one approved request."""

import argparse
import asyncio
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from types import SimpleNamespace

from app.config import Settings
from app.jobs.unified_market_snapshot import (
    _local_model_binding, _local_model_runtime, _local_model_runtime_preflight, load_adapter,
)
from app.services.exact_research_admission import valid_provider_scope
from app.services.exact_research_lease import inherited_schedule_lease
from app.services.model_timeout_retry import (ALL_MODEL_STAGE_ONE_RETRY_V1, ALL_MODEL_STAGE_TWO_RETRY_V2,
    policy_for_plan, roster_model_ceiling)
from app.services.production_source_backend import runtime_code_identity
from app.services.production_source_configuration import ProtocolFile
from app.services.research_artifact_budget import ResearchArtifactBudget, plain_path
from app.services.research_no_send_run import (
    PARTIAL, RESEARCH_STAGES, TERMINAL, _first_failure, _persist_first_failure, run_prepared_research,
)
from app.services.research_request_storage import load_stage_request, load_stage_response
from app.services.research_stock_transport_limits import (
    COMMON_TRANSPORT_BYTES, decode_common_transport, validate_common_transport_size,
)
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest


REQUEST = 'tm-exact-research-request-v1'
RESULT = 'tm-exact-research-result-v1'
ENGINE = 'TM_CANONICAL_EXACT_RESEARCH_V1'
MAX_REQUEST_BYTES = 2 * 1024**2
_SHA = re.compile(r'[a-f0-9]{64}')
_SCOPE_KEYS = frozenset(('request_id', 'run_id', 'ticker', 'market', 'exchange', 'analysis_as_of',
    'execution_window', 'provider_caps', 'max_http', 'stock_receipt_sha256', 'context_sha256',
    'identity_discovery', 'max_model_attempts', 'kiwoom_lane_start_sequence'))
_INPUT_KEYS = frozenset(('contract', 'request_scope', 'approval_plan_sha256', 'request_sha256',
    'configuration_sha256', 'holder_context', 'stock_reference'))
_EXECUTION_KEYS = frozenset(('execution_profile', 'analysis_topology'))
RUNTIME_RUNS = 'unified-snapshot-runs'


def _scope_profile(scope):
    from app.services.vnext_execution_profile import exact_research_profile
    return exact_research_profile(scope['max_model_attempts'],
        execution_profile=scope.get('execution_profile'), analysis_topology=scope.get('analysis_topology'))


def _execution_fields(scope):
    return {key: scope[key] for key in _EXECUTION_KEYS if key in scope}


def _when(value):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError('research_aware_cutoff_required')
    return instant


def _read_private(path, *, stock_transport=False):
    limit = COMMON_TRANSPORT_BYTES if stock_transport else MAX_REQUEST_BYTES
    with os.fdopen(os.open(plain_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= limit):
            raise ValueError('exact_research_private_dispatch_file_required')
        raw = file.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('exact_research_private_dispatch_file_oversized')
        return decode_common_transport(raw) if stock_transport else json.loads(raw)


def verify_operator_dispatch(transport, *, policy, policy_path, policy_sha256, directory):
    verify_transport(transport, configuration_sha256=transport['configuration_sha256'])
    scope = transport['request_scope']
    request_id, run_id = scope['request_id'], scope['run_id']
    jobs = Path(policy['mcp_job_root'])
    run = jobs / 'runs' / run_id
    if not jobs.is_absolute() or plain_path(directory) != plain_path(run / 'common'):
        raise ValueError('exact_research_worker_dispatch_path_changed')
    state = _read_private(jobs / 'states' / (request_id+'.json'))
    record = _read_private(jobs / 'requests' / (request_id+'.json'))
    execution = record['execution']
    plan = _read_private(run / 'PLAN.json')
    active = _read_private(jobs / 'ACTIVE_RESEARCH_DISPATCH.json')
    plan_pin, request_pin = transport['approval_plan_sha256'], transport['request_sha256']
    configuration = execution['common_research']
    declared = _execution_fields(configuration.get('markets', {}).get(scope['market'], {}))
    if _execution_fields(scope) != _execution_fields(plan) or _execution_fields(scope) != declared:
        raise ValueError('exact_research_worker_execution_policy_changed')
    if (active != dict(request_id=request_id, run_id=run_id, admitted_plan_sha256=plan_pin)
            or state['status'] != 'RUNNING' or state['admitted_plan_sha256'] != plan_pin
            or state['research_reference'] != run_id or record['public']['research_reference'] != run_id
            or execution['engine_version'] != ENGINE or plan['engine_version'] != ENGINE
            or state['queue_approval']['contract'] != 'research-local-queue-approval-v1'
            or state['queue_approval']['request_sha256'] != request_pin
            or record['public']['approval_plan']['plan_sha256'] != plan_pin
            or digest(execution) != request_pin or digest(plan) != plan_pin
            or plan['request_sha256'] != request_pin or plan['NO_SEND'] is not True
            or digest(configuration) != transport['configuration_sha256']
            or configuration['engine_policy'] != dict(path=str(policy_path), sha256=policy_sha256)
            or _read_private(run / 'COMMON_TRANSPORT.json', stock_transport=True) != transport
            or tuple(scope[key] for key in ('request_id','run_id','ticker','market','exchange','analysis_as_of'))
               != tuple(execution[key] for key in ('request_id','run_id','ticker','market','exchange','analysis_as_of'))
            or scope['execution_window'] != plan['execution_window']
            or scope['provider_caps'] != plan['maximum_provider_physical_http']
            or (scope['max_http'] is None) != (plan.get('model_internal_usage') == 'AUTHENTICATED_MCP_RESEARCH')
            or scope['max_http'] is None and (
                state['queue_approval'].get('authority') != 'AUTHENTICATED_MCP_RESEARCH'
                or record.get('ingress_authority') != 'AUTHENTICATED_MCP_RESEARCH'
                or configuration['markets'][scope['market']]['providers'] != sorted(scope['provider_caps']))
            or scope['identity_discovery'] != plan['identity_discovery']
            or scope['context_sha256'] != plan['research_context_sha256']
            or scope['stock_receipt_sha256'] != plan['stock_receipt_sha256']
            or scope['max_model_attempts'] != plan['maximum_model_attempts']):
        raise ValueError('exact_research_worker_dispatch_authority_changed')
    checkout = Path(__file__).resolve().parents[2]
    if (configuration['root'] != str(checkout)
            or configuration['entry'] != dict(path=str(Path(__file__).resolve()), sha256=sha256_bytes(Path(__file__).read_bytes()))
            or configuration['commit'] != policy['source']['code_sha']):
        raise ValueError('exact_research_worker_source_code_pin_changed')
    pins = subprocess.check_output(['git','rev-parse','HEAD','HEAD^{tree}'], cwd=checkout, text=True).splitlines()
    if pins != [configuration['commit'], configuration['tree']]:
        raise ValueError('exact_research_worker_source_code_pin_changed')


def verify_transport(transport, *, configuration_sha256):
    validate_common_transport_size(transport)
    if (set(transport) != _INPUT_KEYS or transport['contract'] != REQUEST
            or transport['configuration_sha256'] != configuration_sha256
            or not all(_SHA.fullmatch(transport[key]) for key in ('configuration_sha256',
                'request_sha256', 'approval_plan_sha256'))):
        raise ValueError('exact_research_approved_transport_drift')
    scope = transport['request_scope']
    window = scope['execution_window']
    ticker, market = scope['ticker'], scope['market'].lower()
    if (set(scope) not in (_SCOPE_KEYS, _SCOPE_KEYS | _EXECUTION_KEYS)
            or set(window) != {'starts_at','ends_at','completed_session'}
            or market not in {'kr','us'} or ticker != ticker.upper()
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', scope['request_id'])
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,159}', scope['run_id'])
            or not _when(window['starts_at']) <= _when(scope['analysis_as_of']) < _when(window['ends_at'])
            or not valid_provider_scope(scope['provider_caps'], scope['max_http'])
            or type(scope['identity_discovery']) is not bool
            or type(scope['max_model_attempts']) is not int):
        raise ValueError('exact_research_unapproved_scope_or_budget')
    _scope_profile(scope)
    stock, projection = transport['stock_reference'], transport['holder_context']
    if (digest(stock) if stock is not None else None) != scope['stock_receipt_sha256']:
        raise ValueError('exact_research_original_stock_pin_changed')
    if projection is None:
        if scope['context_sha256'] is not None:
            raise ValueError('exact_research_context_projection_missing')
        return
    context = projection['context']
    instrument, stock_pin = context['instrument'], context['stock']
    if (projection['sha256'] != scope['context_sha256'] or digest(context) != scope['context_sha256']
            or context['version'] != 'TM_RESEARCH_CONTEXT_V1'
            or (stock_pin is None) != (stock is None)
            or stock_pin is not None and digest(stock['handoff']) != stock_pin['handoff_sha256']
            or projection['allowed_states'] != ['HOLD', 'ADD', 'REDUCE', 'REVIEW']
            or (instrument['ticker'], instrument['market'].lower(), instrument['exchange']) != (
                ticker, market, scope['exchange'])
            or instrument['currency'] != ('KRW' if market == 'kr' else 'USD')
            or context['analysis_as_of'] is not None and _when(context['analysis_as_of']) != _when(scope['analysis_as_of'])
            or any(entry and entry.get('provided_at') and _when(entry['provided_at']) > _when(scope['analysis_as_of'])
                   for entry in context['user_inputs'].values())):
        raise ValueError('exact_research_context_projection_drift')


def _proofs(root, terminal):
    cycle = root / RUNTIME_RUNS / terminal['child_binding']['run_id']
    terminal_file = cycle / 'terminal.json'
    if json.loads(terminal_file.read_bytes()) != terminal:
        raise ValueError('exact_research_saved_terminal_drift')
    values, stage_proofs = {}, {}
    snapshot_sha = None
    from app.services.analysis_topology import LEGACY, research_stages
    stages = research_stages(terminal['child_binding'].get('analysis_topology', LEGACY))
    for expected, receipt in zip(stages, terminal['stage_receipts'], strict=True):
        if receipt['stage'] != expected or receipt['status'] != 'PASS':
            raise ValueError('exact_research_stage_not_accepted')
        base = cycle / expected.lower()
        req, res = base / 'request.json', base / 'response.json'
        request = load_stage_request(req, expected_logical_sha256=receipt['logical_request_sha256'],
                                     expected_storage_sha256=receipt['storage_record_sha256'])
        value = load_stage_response(res, request)
        if (request['inputs'] != values or request['snapshot']['child_binding'] != terminal['child_binding']
                or snapshot_sha not in (None, request['snapshot_sha256']) or digest(value) != receipt['response_sha256']):
            raise ValueError('exact_research_stage_readback_changed')
        snapshot_sha = request['snapshot_sha256']
        values[expected] = value
        stage_proofs[expected] = dict(
            response_sha256=receipt['response_sha256'], logical_request_sha256=receipt['logical_request_sha256'],
            storage_record_sha256=receipt['storage_record_sha256'], response_file_sha256=sha256_bytes(res.read_bytes()),
            request_ref=str(req.relative_to(root)), response_ref=str(res.relative_to(root)))
    messages, accepted = values['RENDER']['output']['messages'], values['VALIDATE']['output']
    if (messages != terminal['messages'] or digest(messages) != terminal['messages_sha256']
            or digest(messages) != accepted['content_sha256'] or accepted['message_count'] != len(messages)):
        raise ValueError('exact_research_render_readback_changed')
    return stage_proofs, dict(messages=messages, messages_sha256=digest(messages)), dict(
        path=str(terminal_file.relative_to(root)), sha256=sha256_bytes(terminal_file.read_bytes()))


def _accounting(ledger):
    from app.services.exact_research_source import source_accounting

    state = ledger.state()
    source = source_accounting(ledger)
    return dict(financial_http=source['physical_http'], model_invocations=state['model_total'],
                providers=source['provider_http'])


def _record_exact_failure(directory, error, stage):
    failure = _first_failure(error, stage)
    state = dict(first_failure=failure)
    _persist_first_failure(directory, state)
    return failure


def _close_source(directory, child, cleanup):
    from app.services.research_failure_diagnostic import exception_diagnostic
    errors = []
    for phase, close in (('SOURCE_OWNER_CLOSE', child.owner.close), ('SOURCE_AUTHORITY_CLEANUP', cleanup)):
        try:
            close()
        except Exception as exc:
            errors.append((phase, exc))
    if errors:
        durable_json(directory/'cleanup-failure.json', dict(NO_SEND=True,
            failures=[dict(phase=phase, diagnostic=exception_diagnostic(exc)) for phase, exc in errors]),
            exclusive=True)
        raise errors[0][1]


def _pre_source_runtime_preflight(policy, directory, maximum_model_attempts=10, *,
                                   execution_profile=None, analysis_topology=None):
    # No generation, provider request or model invocation is created here. The
    # original runtime still rechecks free space immediately before use.
    _, disk = _local_model_runtime_preflight()
    model_binding = ProtocolFile.model_validate({**policy['model_binding'], 'purpose':'PROTOCOL_CONTROL'})
    from app.services.vnext_execution_profile import exact_research_profile
    from app.services.analysis_execution_policy import runtime_policy_for_profile
    profile = exact_research_profile(maximum_model_attempts, execution_profile=execution_profile,
                                     analysis_topology=analysis_topology)
    runtime = runtime_policy_for_profile(profile)
    _local_model_binding(SimpleNamespace(model_binding=model_binding,
        execution_profile=execution_profile, analysis_topology=analysis_topology,
        model_execution_policy=(ALL_MODEL_STAGE_TWO_RETRY_V2 if runtime.timeout_retry_limit == 2 else ALL_MODEL_STAGE_ONE_RETRY_V1)))
    from app.services.exact_research_holder_review import schema_validator
    schema_validator()
    durable_json(directory/'runtime-admission.json', dict(
        contract='tm-exact-research-runtime-admission-v1', before_financial_http=True,
        model_binding_sha256=model_binding.sha256, disk=disk, NO_SEND=True), exclusive=True)


def _settled_before_model(ledger):
    state = ledger.state()
    return (state['model_total'] == 0 and not state['pending']
            and not (state['runtime'] or {}).get('pending'))


def _adapter(*, settings, child, policy, artifact_root, ledger):
    model_binding = ProtocolFile.model_validate({**policy['model_binding'], 'purpose':'PROTOCOL_CONTROL'})
    binding = _local_model_binding(SimpleNamespace(model_binding=model_binding,
        execution_profile=(child.plan.execution_profile if child.plan.topology != 'CANONICAL_PRODUCTION' else None),
        analysis_topology=(child.plan.topology if child.plan.topology != 'CANONICAL_PRODUCTION' else None),
        model_execution_policy=policy_for_plan(child.plan)))
    runtime = _local_model_runtime(child.plan.cohort.run_id)
    journal = runtime/'invocation-ledger'/child.plan.cohort.run_id/'events.jsonl'
    durable_json(artifact_root/'model-runtime-preflight.json', dict(
        runtime_root=str(runtime), invocation_journal=str(journal), plan_sha256=child.plan.sha256,
        NO_SEND=True), exclusive=True)
    artifacts = ResearchArtifactBudget(roots={artifact_root/RUNTIME_RUNS:'result', runtime:'scratch',
                                             artifact_root/'source':'source', ledger.path:'result'})
    return load_adapter(settings, child=child, binding=binding, runtime_root=runtime,
        journal_path=journal,
        run_ledger=ledger, approved_max_invocations=roster_model_ceiling(
            [subject.ticker for subject in child.plan.cohort.subjects],
            core_timeout_retry_mode=child.plan.core_timeout_retry_mode, retry_policy=policy_for_plan(child.plan),
            topology=child.plan.topology, execution_profile=child.plan.execution_profile),
        approved_plan_sha256=child.plan.sha256, b2_retry_policy=policy_for_plan(child.plan),
        artifact_budget=artifacts)


async def run_exact_research(transport, *, policy, configuration_sha256, directory, settings,
                             source_factory=None, adapter_factory=None):
    """The injections are test-only boundaries and cannot be selected by the CLI."""
    from app.services.exact_research_source import ExactResearchSourceRefusal, prepare_exact_research

    verify_transport(transport, configuration_sha256=configuration_sha256)
    directory = plain_path(directory)
    directory.mkdir(mode=0o700)
    if stat.S_IMODE(directory.stat().st_mode) != 0o700:
        raise ValueError('exact_research_private_artifact_mode_required')
    scope = transport['request_scope']
    result = dict(contract=RESULT, NO_SEND=True, request_scope=scope,
        **{key: transport[key] for key in ('request_sha256','approval_plan_sha256','configuration_sha256')})
    if transport['holder_context'] is not None:
        from app.services.exact_research_holder_review import schema_validator
        try:
            schema_validator()
        except ImportError:
            result.update(status='PARTIAL', missing=['EXACT_RESEARCH_HOLDER_VALIDATOR_UNAVAILABLE'],
                          accounting=dict(financial_http=0, model_invocations=0, providers={}))
            durable_json(directory/'RESULT.json', result, exclusive=True)
            return result
    settings = settings.model_copy(update={'data_dir':str(directory)})
    begin_code = runtime_code_identity()
    if adapter_factory is None:
        try:
            _pre_source_runtime_preflight(policy, directory, scope['max_model_attempts'], **_execution_fields(scope))
        except Exception as exc:
            failure = _record_exact_failure(directory, exc, 'RUNTIME_PREFLIGHT')
            result.update(status='PARTIAL', missing=['EXACT_RESEARCH_RUNTIME_PREFLIGHT_FAILED'],
                          accounting=dict(financial_http=0, model_invocations=0, providers={}),
                          first_failure=failure)
            durable_json(directory/'RESULT.json', result, exclusive=True)
            return result
    source_transport = {key: value for key, value in transport.items() if key not in {'holder_context','stock_reference'}}
    try:
        child, proof, ledger, cleanup = await (source_factory or prepare_exact_research)(
            transport=source_transport, policy=policy, directory=directory, settings=settings)
    except ExactResearchSourceRefusal as exc:
        result.update(status='PARTIAL', missing=[exc.code], accounting=dict(
            financial_http=exc.accounting['physical_http'], model_invocations=0, providers=exc.accounting['provider_http']))
        durable_json(directory/'RESULT.json', result, exclusive=True)
        return result
    except Exception as exc:
        # Unknown source failures may still contain pending physical work. Keep
        # the diagnostic, but do not synthesize a closed accounting result.
        _record_exact_failure(directory, exc, 'SOURCE')
        raise
    stage = 'SOURCE_ADMISSION'
    try:
        child.verify()
        identity = proof['identity']
        child_binding = child.binding()
        source_admission = proof['research_scope']
        approved = source_admission['scope']
        stock = child.owner.source(child.market)['stocks'][scope['ticker']]
        time_domains = stock['packet']['source_time_domains']['business_window']
        cutoff, captured_through = _when(scope['analysis_as_of']), _when(child_binding['cutoff'])
        if (child.plan.cohort.market_subjects != {scope['market'].lower(): (scope['ticker'],)}
                or child.include_summary or child.plan.cohort.subjects[0].security_id != identity['canonical_security_id']
                or cutoff != _when(source_admission['cutoff'])
                or cutoff != _when(time_domains['source_query_cutoff'])
                or captured_through != _when(time_domains['business_availability_cutoff'])
                or not cutoff <= captured_through < _when(scope['execution_window']['ends_at'])
                or source_admission['calendar']['target'] != scope['execution_window']['completed_session']
                or any(approved[key] != scope[key] for key in ('request_id','ticker','market','exchange','provider_caps',
                    'max_http','max_model_attempts','stock_receipt_sha256','context_sha256','identity_discovery',
                    'kiwoom_lane_start_sequence'))
                or any(approved[key] != transport[key] for key in (
                    'request_sha256','approval_plan_sha256','configuration_sha256'))
                or _execution_fields(approved) != _execution_fields(scope)
                or child.plan.execution_profile != _scope_profile(scope).contract
                or child.plan.topology != scope.get('analysis_topology', 'CANONICAL_PRODUCTION')
                or roster_model_ceiling([scope['ticker']],
                    core_timeout_retry_mode=child.plan.core_timeout_retry_mode, retry_policy=policy_for_plan(child.plan),
                    topology=child.plan.topology, execution_profile=child.plan.execution_profile) > scope['max_model_attempts']
                or runtime_code_identity() != begin_code):
            raise ValueError('exact_research_common_model_admission_drift')
        ledger.bind_model_plan(child)
        from app.services.exact_research_window import source_window
        model_window = source_window(scope['execution_window']['ends_at'], scope['market'].lower(),
                                     maximum_model_attempts=scope['max_model_attempts'], **_execution_fields(scope))
        durable_json(directory/'model-window.json', model_window, exclusive=True)
        if model_window['remaining_seconds'] < model_window['minimum_model_start_seconds']:
            result.update(status='PARTIAL', missing=['EXACT_RESEARCH_MODEL_WINDOW_INSUFFICIENT'],
                          accounting=_accounting(ledger))
            durable_json(directory/'RESULT.json', result, exclusive=True)
            return result
        stage = 'MODEL_PREFLIGHT'
        adapter = (adapter_factory or _adapter)(settings=settings, child=child, policy=policy,
                                               artifact_root=directory, ledger=ledger)
        adapter.model.exact_research_model_window = True
        adapter.exact_research_compact = True
        adapter.exact_research_scope = deepcopy(scope)
        if transport['holder_context'] is not None:
            adapter.exact_research_holder = (deepcopy(transport['holder_context']),
                                            deepcopy(transport['stock_reference']))
        # The regular launcher selects a scheduled session before this same
        # runner. An independent request has its own Source-admitted session.
        stage = 'MODEL_EXECUTION'
        terminal = await run_prepared_research(adapter, root=directory/RUNTIME_RUNS, enabled=True,
                                               split_model_timing=True)
        state = ledger.state()
        if (getattr(adapter.model, '_worker_group_stop', False)
                or (state['runtime'] or {}).get('pending') or runtime_code_identity() != begin_code):
            raise ValueError('EXECUTION_OUTCOME_UNVERIFIED')
        if state['pending']:
            if child.plan.topology != 'CANONICAL_PRODUCTION':
                raise ValueError('EXECUTION_OUTCOME_UNVERIFIED')
            from app.services.exact_research_settled_failure import prove_local_b2_failure
            try:
                settled = prove_local_b2_failure(directory, terminal, scope)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise ValueError('EXECUTION_OUTCOME_UNVERIFIED') from exc
            if settled['accounting'] != _accounting(ledger):
                raise ValueError('EXECUTION_OUTCOME_UNVERIFIED')
            result.update(status='PARTIAL', missing=['EXACT_RESEARCH_LOCAL_B2_VALIDATOR_FAILED'],
                          accounting=settled['accounting'], settled_local_failure=settled)
            durable_json(directory/'RESULT.json', result, exclusive=True)
            return result
        if terminal['status'] in (TERMINAL, PARTIAL):
            ledger.rendered_market(child, terminal)
            stages, rendered, terminal_file = _proofs(directory, terminal)
        elif terminal.get('status') == 'FAILED_NO_SEND':
            result.update(status='PARTIAL', missing=[terminal['first_failure']['code']],
                          accounting=_accounting(ledger))
            durable_json(directory/'RESULT.json', result, exclusive=True)
            return result
        else:
            raise ValueError('EXECUTION_OUTCOME_UNVERIFIED')

        source_proof = dict(child_binding=child_binding, security=proof['security'],
                            research_scope=proof['research_scope'], acceptance=child.owner.acceptance(),
                            time_domains=time_domains)
        result.update(identity=identity, source_sha256=digest(source_proof), source_proof=source_proof,
                      model_plan_sha256=child.plan.sha256, stage_proofs=stages, terminal=terminal,
                      terminal_file=terminal_file, rendered=rendered, accounting=_accounting(ledger))
        if terminal['status'] == PARTIAL or child.plan.cohort.limitation_subjects:
            missing = [item['status'] for item in terminal.get('unissued', {}).values()]
            result.update(status='PARTIAL', missing=sorted(set(missing or ['CANONICAL_EVIDENCE_LIMITATION'])))
        else:
            stock_message = next(row for row in rendered['messages'] if row['message_id'] == scope['ticker'])
            finding = stock_message.get('personal_holder')
            if (finding is None) != (transport['holder_context'] is None):
                raise ValueError('exact_research_holder_render_coverage')
            holder = (dict(disposition='CONSUMED', context_sha256=finding['context_sha256'],
                           projection_sha256=finding['projection_sha256'], finding=finding) if finding else None)
            result.update(status='ACCEPTED_RESEARCH', holder=holder)
    except Exception as exc:
        failure = _record_exact_failure(directory, exc, stage)
        # Only the known pre-model phase can close this way. Once any model or
        # physical work is pending, preserve reconciliation instead of guessing.
        if stage != 'MODEL_PREFLIGHT' or not _settled_before_model(ledger):
            raise
        result.update(status='PARTIAL', missing=['EXACT_RESEARCH_MODEL_PREFLIGHT_FAILED'],
                      accounting=_accounting(ledger), first_failure=failure)
    finally:
        _close_source(directory, child, cleanup)
    durable_json(directory/'RESULT.json', result, exclusive=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--policy', required=True, type=Path)
    parser.add_argument('--policy-sha256', required=True)
    parser.add_argument('--lease-fd', required=True, type=int)
    args = parser.parse_args()
    if not args.output.is_absolute() or not args.policy.is_absolute():
        parser.error('absolute policy and output paths are required')
    raw = plain_path(args.policy).read_bytes()
    if sha256_bytes(raw) != args.policy_sha256 or len(raw) > MAX_REQUEST_BYTES:
        raise ValueError('exact_research_worker_configuration_pin_changed')
    policy = json.loads(raw)
    encoded_request = sys.stdin.buffer.read(COMMON_TRANSPORT_BYTES + 1)
    transport = decode_common_transport(encoded_request)
    with inherited_schedule_lease(args.lease_fd, policy['schedule_lease']):
        verify_operator_dispatch(transport, policy=policy, policy_path=args.policy,
                                 policy_sha256=args.policy_sha256, directory=args.output)
        settings = Settings(_env_file=policy['source']['settings_env_file'], data_dir=str(args.output),
            notification_dry_run=True, unified_snapshot_enabled=True, unified_snapshot_adapter_version='production-v1',
            unified_snapshot_runtime_contract='unified-query-time-snapshot-v2',
            unified_snapshot_live_delivery_authorized=False,
            us_price_structure_v3_enabled=True, kr_price_structure_v3_enabled=True)
        asyncio.run(run_exact_research(transport, policy=policy, configuration_sha256=transport['configuration_sha256'],
                                       directory=args.output, settings=settings))


if __name__ == '__main__':
    main()
