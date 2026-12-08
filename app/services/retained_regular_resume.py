"""Fail-closed US A-prefix continuation from immutable, unmasked local evidence.

A retained acceptance is a *new local revalidation*, never a new model call or a
rewrite of the failed campaign. This module has no source collection, database,
delivery, credential or HTTP client port. Live work uses the existing operator
configuration, current model binding and fresh bounded approval.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from weakref import WeakKeyDictionary

from app.services.unified_snapshot_contract import digest

CONTRACT = 'retained-regular-a-resume-v1'
LINEAGE = 'retained-model-revalidated-v1'
_HASH = re.compile(r'^[a-f0-9]{64}$')
_ORIGINS = WeakKeyDictionary()


class RetainedRegularOrigin:
    __slots__ = ('__weakref__',)

    def __init__(self):
        raise ValueError('retained_resume_verified_original_issuance_required')


def _path(path):
    value = Path(path)
    if not value.is_absolute():
        raise ValueError('retained_resume_absolute_path_required')
    if '..' in value.parts or any(p.is_symlink() for p in (value, *value.parents)):
        raise ValueError('retained_resume_nonsymlink_original_required')
    return value


def _raw(path):
    path = _path(path)
    before = path.stat()
    if not path.is_file():
        raise ValueError('retained_resume_original_file_required')
    value = path.read_bytes()
    after = path.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError('retained_resume_original_changed_during_read')
    return value


def _json(path):
    return json.loads(_raw(path))


def _pin(path):
    return sha256(_raw(path)).hexdigest()


def _require(ok, reason):
    if not ok:
        raise ValueError('retained_resume_' + reason)


def _chain(path):
    raw = _raw(path)
    _require(bool(raw) and raw.endswith(b'\n'), 'campaign_torn_write')
    rows, previous, identity = [], None, None
    for number, line in enumerate(raw.splitlines()):
        row = json.loads(line)
        pin = row.pop('sha256')
        identity = row['identity'] if identity is None else identity
        _require(row['identity'] == identity and row['sequence'] == number and row['previous'] == previous
                 and digest(row) == pin, 'campaign_chain_or_identity_changed')
        previous = pin
        rows.append(row)
    return identity, rows


def _one(rows, event):
    values = [row['value'] for row in rows if row['event'] == event]
    _require(len(values) == 1, 'single_original_' + event.lower() + '_required')
    return values[0]


def _record(origin):
    _require(type(origin) is RetainedRegularOrigin and origin in _ORIGINS, 'live_verified_original_required')
    row = _ORIGINS[origin]
    _require(row['pid'] == os.getpid() and digest(row['proof']) == row['proof_sha256'], 'verified_original_changed')
    # Critical original files are reread before every retained acceptance. The
    # complete sealed source corpus is reread before and after the campaign.
    for path, pin in row['critical'].items():
        _require(_pin(path) == pin, 'critical_original_bytes_changed')
    return row


def verify_retained_origin(origin, *, full_source=False):
    row = _record(origin)
    if full_source:
        from app.services.production_source_seal import verify_collection_seal
        verify_collection_seal(row['run_root']/'source', row['seal'], row['frozen'])
    return deepcopy(row['proof'])


def inspect_retained_regular(*, original_run, original_runtime):
    """Read original Mac artifacts. Redacted independent-review exports fail here."""
    from app.services.model_invocation_journal import read_invocation_journal
    from app.services.production_source_seal import verify_collection_seal
    run, runtime = _path(original_run), _path(original_runtime)
    _require(run.is_dir() and runtime.is_dir() and run != runtime, 'distinct_original_roots_required')
    intent, terminal = _json(run/'intent.json'), _json(run/'terminal.json')
    binding = terminal['child_binding']
    _require(intent['market'] == binding['market'] == 'us'
             and intent['basis'] == 'LOCAL_OPERATOR_SCHEDULED_NO_SEND'
             and intent['model_execution_policy'] == 'ALL_MODEL_STAGE_TWO_RETRY_V2'
             and intent['core_timeout_retry_mode'] == 'SPLIT_SINGLETON_V2'
             and terminal['status'] == 'FAILED_NO_SEND'
             and terminal['first_failure']['stage'] == 'A'
             and terminal['first_failure']['type'] == 'SemanticReject'
             and terminal['normal_messages_sent'] is False, 'only_closed_us_a_semantic_failure_supported')
    consumer = run/'results/unified-snapshot-runs'/binding['run_id']
    child_intent, child_terminal = _json(consumer/'intent.json'), _json(consumer/'terminal.json')
    _require(child_intent['child_binding'] == child_terminal['child_binding'] == binding
             and child_terminal['status'] == 'FAILED_NO_SEND'
             and child_terminal['normal_messages_sent'] is False, 'original_child_binding_changed')
    snapshots = list((consumer/'snapshots').glob('*.json'))
    _require(len(snapshots) == 1, 'single_consumed_snapshot_required')
    snapshot = _json(snapshots[0])
    source = snapshot['collection']['monitoring_input']
    _require(snapshot['child_binding'] == binding and digest(source) == binding['consumed_source_sha256']
             and source['source_generation_id'] == binding['source_generation'],
             'unmasked_consumed_source_hash_required')
    seal, frozen = _json(run/'source-seal.json'), _json(run/'source/production-frozen-source-plan.json')
    verify_collection_seal(run/'source', seal, frozen)
    _require(seal['generation_id'] == binding['source_generation']
             and seal['model_calls_before_seal'] == 0 and seal['recollection_after_seal_allowed'] is False,
             'sealed_source_generation_required')
    identity, campaign = _chain(run/'campaign.jsonl')
    source_event, model_plan = _one(campaign, 'SOURCE'), _one(campaign, 'MODEL_PLAN')
    original_plan, capture = _one(campaign, 'PLAN'), _one(campaign, 'CAPTURE')
    _require(identity['send'] is False and source_event['market'] == capture['market'] == 'us'
             and model_plan['market'] == 'us' and model_plan['sha256'] == binding['plan_sha256']
             and _one(campaign, 'REGISTERED_SUBJECTS')['subjects'] == sorted(source['stocks'])
             and source_event['sha256'] and model_plan['slots'] == 30,
             'source_admission_and_frozen_plan_required')
    # Every physical collection dispatch must have a terminal receipt. Old
    # campaign STOP is preserved and is not interpreted as reusable authority.
    physical = [row['value']['attempt_id'] for row in campaign if row['event'] == 'PHYSICAL_INTENT']
    finished = [row['value']['attempt_id'] for row in campaign if row['event'] == 'PHYSICAL_RESULT']
    _require(bool(physical) and len(set(physical)) == len(physical) and sorted(physical) == sorted(finished),
             'unresolved_original_financial_transmission')
    journal_path = runtime/'invocation-ledger'/binding['run_id']/'events.jsonl'
    journal_raw = _raw(journal_path)
    state = read_invocation_journal(journal_raw)
    journal_identity = json.loads(journal_raw.splitlines()[0])['identity']
    journal_policy = journal_identity.get('b2_retry_policy',{})
    _require(journal_identity['plan_sha256'] == binding['plan_sha256']
             and journal_identity['maximum'] == model_plan['b2_retry_binding']['maximum']
             and journal_policy == model_plan['b2_retry_binding']
             and journal_policy['policy'] == intent['model_execution_policy']
             and journal_policy['core_timeout_retry_mode'] == intent['core_timeout_retry_mode'],
             'original_invocation_plan_policy_mismatch')
    _require(state['stopped'] and state['physical_calls'] == len(state['used']) == 7
             and len(state['accepted']) == 6 and not state['timeouts'] and not state['inherited']
             and not state['semantic_rejected'] and not state['format_rejected'], 'exact_seven_closed_original_calls_required')
    stages = [state['bound'][slot]['stage'] for slot in state['used']]
    _require(stages.count('MARKET') == 1 and stages.count('CORE') == 5 and stages.count('A') == 1,
             'market_core_a_prefix_required')
    rejected = state['used'] - state['accepted'].keys()
    rejected_slot, = rejected
    _require(state['bound'][rejected_slot]['stage'] == 'A'
             and state['bound'][rejected_slot]['batch_id'] == 1, 'only_first_a_response_revalidation_supported')
    models, model_files, rejected_a = [], {}, None
    ordered = sorted(state['used'], key=lambda sid: (('MARKET','CORE','A').index(state['bound'][sid]['stage']),
                                                    state['bound'][sid]['batch_id'] or 0))
    for slot in ordered:
        scope = state['bound'][slot]
        attempts = state['attempts'][slot]
        _require(len(attempts) == 1, 'one_original_attempt_required')
        attempt = attempts[0]
        directory = runtime/attempt['attempt_id']
        auth, transport, exited = (_json(directory/name) for name in (
            'production-authorization.json', 'transport-receipt.json', 'parent-exit.json'))
        output = _raw(directory/'raw-output.json')
        output_hash = sha256(output).hexdigest()
        request_stage = {'MARKET':'market', 'CORE':'core', 'A':'pass-a'}[scope['stage']]
        batch = scope['batch_id'] or 1
        request_path = consumer/scope['stage'].lower()/'canonical/sealed/requests'/request_stage/'us'/f'batch-{batch:02d}'/'request-receipt.json'
        request = _json(request_path)
        _require(digest(request['payload']) == request['payload_sha256'] == scope['payload_sha256']
                 and digest(request) == scope['build_receipt_sha256']
                 and request['source_generation_id'] == binding['source_generation']
                 and request['execution_generation_id'] == binding['run_id']
                 and request['subjects'] == scope['subjects'], 'original_request_payload_or_scope_changed')
        tr = transport['transport']
        _require(transport['status'] == 'PASS' and tr['model_plan_scope'] == scope
                 and tr['transport_attempts'] == 1 and tr['execution_policy']['retries'] == 0
                 and tr['execution_policy']['timeout_seconds'] == 300
                 and all(tr[key] == attempt[key] for key in ('prompt_sha256','schema_sha256'))
                 and auth['slot_scope'] == scope and auth['attempt'] == attempt
                 and exited['status'] == 'WORKER_EXITED' and exited['returncode'] == 0
                 and exited['child_reaped'] is True and exited['worker_group_reaped'] is True
                 and exited['raw_sha256'] == output_hash and exited['raw_bytes'] == len(output),
                 'original_model_transport_not_conclusively_completed')
        _require(slot == rejected_slot or state['accepted'][slot] == output_hash, 'original_accepted_output_changed')
        prompt_path, schema_path = directory/'approved-input/prompt.txt', directory/'approved-input/provider-wire-schema.json'
        _require(_pin(prompt_path) == attempt['prompt_sha256'] and _pin(schema_path) == attempt['schema_sha256'],
                 'original_approved_prompt_or_schema_changed')
        entry = dict(stage=scope['stage'], batch_id=scope['batch_id'], subjects=scope['subjects'],
            security_ids=scope['security_ids'], original_slot_id=slot, original_attempt_id=attempt['attempt_id'],
            original_payload_sha256=scope['payload_sha256'], output_sha256=output_hash,
            original_prompt_sha256=attempt['prompt_sha256'], original_schema_sha256=attempt['schema_sha256'],
            original_status='LOCAL_OUTPUT_REJECTED' if slot == rejected_slot else 'ACCEPTED',
            source_generation=scope['source_generation'])
        if scope['stage'] == 'A':
            rejected_a = entry
        else:
            models.append(entry)
        model_files[slot] = dict(request=request, output_path=directory/'raw-output.json', request_path=request_path)
    # The failed A response must have passed structural semantics. A different
    # schema/identity/financial fault is not a lexical-resume case.
    semantic_path = consumer/'a/canonical/sealed/validated/A/1/semantic.json'
    leakage_path = consumer/'a/canonical/sealed/validated/A/1/leakage.json'
    semantic, leakage = _json(semantic_path), _json(leakage_path)
    _require(semantic.get('status') == 'PASS' and leakage.get('status') == 'FAIL', 'a_failure_not_lexical_only')
    proof = dict(contract=CONTRACT, market='us', original_run_id=binding['run_id'],
        source_generation=binding['source_generation'], original_child_binding=binding,
        target_session=intent['session'], original_code_commit=intent['code_commit'],
        original_source_sha256=binding['consumed_source_sha256'],
        original_source_admission_sha256=source_event['sha256'], request_plan_sha256=original_plan['sha256'],
        registration_sha256=frozen['registration_receipt_sha256'],
        registration_capture_sha256=_one(campaign,'REGISTRATION')['sha256'],
        source_seal_sha256=seal['receipt_sha256'], original_plan_sha256=model_plan['sha256'],
        original_journal_sha256=_pin(journal_path), original_terminal_sha256=_pin(run/'terminal.json'),
        original_snapshot_sha256=_pin(snapshots[0]), models=models, original_rejected_a=rejected_a,
        original_a_semantic_sha256=_pin(semantic_path),original_a_leakage_sha256=_pin(leakage_path),
        retained_model_responses=6, original_model_accepted=6, original_model_responses_verified=7,
        restart_stage='A', reissue_original_a=True,
        remaining_first_attempts=24, remaining_timeout_attempt_ceiling=72,
        source_recollection_allowed=False, database_access_allowed=False, NO_SEND=True)
    critical_paths = [run/'intent.json',run/'terminal.json',run/'campaign.jsonl',run/'source-seal.json',
        run/'source/production-frozen-source-plan.json',consumer/'intent.json',consumer/'terminal.json',
        snapshots[0],journal_path,semantic_path,leakage_path]
    for model in [*models,rejected_a]:
        directory = runtime/model['original_attempt_id']
        critical_paths.extend(directory/name for name in ('production-authorization.json','transport-receipt.json',
            'parent-exit.json','raw-output.json','approved-input/prompt.txt','approved-input/provider-wire-schema.json'))
        critical_paths.append(model_files[model['original_slot_id']]['request_path'])
    handle = object.__new__(RetainedRegularOrigin)
    _ORIGINS[handle] = dict(pid=os.getpid(),run_root=run,runtime_root=runtime,consumer=consumer,
        source=source,source_binding=binding,seal=seal,frozen=frozen,models=model_files,
        proof=proof,proof_sha256=digest(proof),critical={str(p):_pin(p) for p in critical_paths})
    return handle


def _valid_model_binding(value):
    keys = {'stage','batch_id','subjects','security_ids','original_slot_id','original_attempt_id',
            'original_payload_sha256','output_sha256','original_prompt_sha256','original_schema_sha256',
            'original_status','source_generation'}
    _require(isinstance(value,dict) and set(value) == keys and value['stage'] in ('MARKET','CORE')
             and value['original_status'] == 'ACCEPTED'
             and isinstance(value['subjects'],list) and (bool(value['subjects']) or value['stage'] == 'MARKET')
             and len(set(value['subjects'])) == len(value['subjects'])
             and len(value['security_ids']) == len(value['subjects'])
             and all(_HASH.fullmatch(value[k] or '') for k in ('original_slot_id','original_payload_sha256',
                 'output_sha256','original_prompt_sha256','original_schema_sha256')), 'retained_slot_binding_invalid')


def validate_retained_slots(slots):
    _require(isinstance(slots,dict) and bool(slots), 'retained_slots_required')
    for slot, value in slots.items():
        _require(bool(_HASH.fullmatch(slot)), 'retained_slot_id_invalid')
        _valid_model_binding(value)


def map_retained_bindings(plan, models):
    result = {}
    for model in models:
        _valid_model_binding(model)
        matches = [slot for slot in plan.slots if slot.stage == model['stage']
                   and slot.batch_id == model['batch_id'] and list(slot.subjects) == model['subjects']
                   and list(slot.security_ids) == model['security_ids']
                   and slot.source_generation == model['source_generation']]
        _require(len(matches) == 1, 'new_plan_retained_scope_changed')
        _require(matches[0].slot_id not in result, 'duplicate_retained_slot')
        result[matches[0].slot_id] = deepcopy(model)
    validate_retained_slots(result)
    return result


def retained_campaign_binding(origin, *, approval, master_id, children):
    from app.services.prospective_class_c_owner import _approval
    row = _record(origin)
    proof, decision = row['proof'], _approval(approval)
    child = children.get('us', {})
    subjects = sorted(row['source']['stocks'])
    _require(set(children) == {'us'} and child.get('generation') == proof['source_generation']
             and child.get('execution_generation') not in (proof['original_run_id'],proof['source_generation'],master_id)
             and child.get('subjects') == subjects and sorted(decision.subjects) == subjects
             and decision.event_id == master_id and decision.routine_us_no_send_source_seconds is None
             and decision.manual_no_send_source_seconds is None, 'fresh_model_only_approval_scope_required')
    return dict(origin_sha256=row['proof_sha256'], market='us', original_run_id=proof['original_run_id'],
        request_plan_sha256=proof['request_plan_sha256'], models=deepcopy(proof['models']))


def retained_slot_bindings(origin, plan, ledger):
    row = _record(origin)
    _require(ledger.identity.get('retained_source',{}).get('origin_sha256') == row['proof_sha256']
             and ledger.state()['models'].get('us',{}).get('sha256') == plan.sha256,
             'plan_not_bound_to_new_model_only_campaign')
    result = map_retained_bindings(plan,row['proof']['models'])
    _require(ledger.state()['models']['us']['retained_slots'] == result, 'journal_campaign_retained_scope_mismatch')
    return result


def validate_retained_lineage(lineage, binding, scope):
    _valid_model_binding(binding)
    expected = dict(contract=LINEAGE, original_slot_id=binding['original_slot_id'],
        original_attempt_id=binding['original_attempt_id'],original_status=binding['original_status'],
        payload_sha256=binding['original_payload_sha256'],output_sha256=binding['output_sha256'],
        source_generation=binding['source_generation'],new_model_invocations=0,
        current_validation='PASS', new_execution_generation=lineage.get('new_execution_generation'))
    _require(lineage == expected and bool(expected['new_execution_generation'])
             and scope.get('stage') == binding['stage'] and scope.get('subjects') == binding['subjects']
             and scope.get('security_ids') == binding['security_ids']
             and scope.get('source_generation') == binding['source_generation']
             and scope.get('payload_sha256') == binding['original_payload_sha256'], 'retained_lineage_drift')


def replay_retained_response(origin, *, session, stage, request, scope, binding, directory=None):
    row = _record(origin)
    item = row['models'][binding['original_slot_id']]
    _require(stage == binding['stage'] and digest(request['payload']) == binding['original_payload_sha256']
             and request['payload'] == item['request']['payload']
             and request['source_generation_id'] == binding['source_generation']
             and request['execution_generation_id'] != row['proof']['original_run_id'],
             'rebuilt_prompt_drift_no_retained_replay')
    raw = _raw(item['output_path'])
    _require(sha256(raw).hexdigest() == binding['output_sha256'], 'retained_response_bytes_changed')
    output = json.loads(raw)
    session.verify_model_build(stage,request)
    # Strict normal accept, not partial acceptance: MARKET and every retained
    # CORE subject must pass before any new A or later model call may begin.
    # A embeds its execution generation in the model input. The failed A raw
    # remains diagnostic evidence and is never rebound or replayed as accepted.
    session.accept(stage,request,output)
    lineage = dict(contract=LINEAGE,original_slot_id=binding['original_slot_id'],
        original_attempt_id=binding['original_attempt_id'],original_status=binding['original_status'],
        payload_sha256=binding['original_payload_sha256'],output_sha256=binding['output_sha256'],
        source_generation=binding['source_generation'],new_model_invocations=0,
        current_validation='PASS',new_execution_generation=request['execution_generation_id'])
    validate_retained_lineage(lineage,binding,scope)
    receipt = dict(status='RETAINED_REVALIDATED',lineage=lineage,lineage_sha256=digest(lineage),
        raw_sha256=binding['output_sha256'],new_model_invocations=0)
    if directory is not None:
        from app.services.unified_run_artifacts import durable_json, durable_bytes
        directory = _path(directory)
        _require(not directory.is_relative_to(row['run_root']) and not directory.is_relative_to(row['runtime_root']),
                 'replay_output_inside_original_root')
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        durable_bytes(directory/'retained-response.raw',raw,exclusive=True)
        durable_json(directory/'retained-revalidation.json',receipt,exclusive=True)
    result = dict(batch=request['batch'],subjects=list(request['subjects']),output=output,
        payload_sha256=digest(request['payload']),raw_sha256=binding['output_sha256'])
    if 'wire_projection_sha256' in request:
        result['wire_projection_sha256'] = request['wire_projection_sha256']
    # Attribution is a separate durable receipt, not an output-schema mutation.
    return result,lineage


def prepare_manifest(*, original_run, original_runtime, output):
    """Make a reviewable, hash-pinned plan. No capability or network is opened."""
    from app.services.unified_run_artifacts import durable_json
    origin = inspect_retained_regular(original_run=original_run,original_runtime=original_runtime)
    row = _record(origin)
    output = _path(output)
    _require(not output.is_relative_to(row['run_root']) and not output.is_relative_to(row['runtime_root']),
             'manifest_must_not_modify_original')
    value = dict(contract=CONTRACT, original_run=str(row['run_root']),original_runtime=str(row['runtime_root']),
        origin=deepcopy(row['proof']),origin_sha256=row['proof_sha256'],
        critical_originals=deepcopy(row['critical']), source_file_count=len(row['seal']['files']),
        next_step='REVALIDATE_MARKET_CORE_THEN_FRESH_MODEL_ONLY_A_ONWARD',
        new_financial_calls=0,new_model_calls=0,NO_SEND=True)
    durable_json(output,value,exclusive=True)
    return value


def _private_config(path):
    path = _path(path)
    info = path.stat()
    _require(info.st_uid == os.getuid() and info.st_mode & 0o077 == 0 and info.st_size < 65536,
             'private_operator_configuration_required')
    return _json(path)


def _check_schedule(config, starts, ends, *, shared_lease):
    """Call the already installed MCP read-only calendar under its pinned code.

    No ad-hoc caller calendar can replace the installed policy. The operator
    pins both installed configuration bytes and its actual source checkout.
    """
    import subprocess
    expected = {'source','commit','python','policy','policy_sha256','module_sha256',
                'consumer_observation','consumer_observation_sha256'}
    _require(isinstance(config,dict) and set(config) == expected,'installed_schedule_binding_required')
    source, python, policy = (_path(config[k]) for k in ('source','python','policy'))
    module = source/'app/services/research_schedule_priority.py'
    _require(_pin(module) == config['module_sha256'] and _pin(policy) == config['policy_sha256'],
             'installed_schedule_file_pin_changed')
    head = subprocess.check_output(['/usr/bin/git','-C',str(source),'rev-parse','HEAD'],text=True).strip()
    dirty = subprocess.check_output(['/usr/bin/git','-C',str(source),'status','--porcelain','--','app'],text=True)
    _require(head == config['commit'] and not dirty,'installed_schedule_clean_commit_required')
    observation_path = _path(config['consumer_observation'])
    _require(_pin(observation_path) == config['consumer_observation_sha256'],'consumer_observation_pin_changed')
    observation = _private_config(observation_path)
    _require(observation.get('contract') == 'tm-consumer-runtime-observation-v1'
             and type(observation.get('pid')) is int and observation['pid'] > 1
             and observation.get('shared_lease_path') == str(shared_lease)
             and observation.get('policy_path') == str(policy)
             and observation.get('policy_sha256') == config['policy_sha256'], 'consumer_actual_lease_or_policy_mismatch')
    command = subprocess.check_output(['/bin/ps','-p',str(observation['pid']),'-o','command='])
    _require(bool(command.strip()) and sha256(command).hexdigest() == observation.get('command_sha256'),
             'consumer_process_changed_since_observation')
    script = (
        "import json,sys;from datetime import datetime;from pathlib import Path;"
        "sys.path.insert(0,sys.argv[1]);"
        "from app.services.research_schedule_priority import protected_boundary;"
        "p=json.loads(Path(sys.argv[2]).read_bytes());"
        "s=datetime.fromisoformat(sys.argv[3]);e=datetime.fromisoformat(sys.argv[4]);"
        "assert isinstance(p.get('protected_calendar'),list) and p['protected_calendar'];"
        "print(json.dumps({'boundary':protected_boundary(p,starts=s,ends=e).isoformat()}))"
    )
    result = subprocess.run([str(python),'-IB','-c',script,str(source),str(policy),starts.isoformat(),ends.isoformat()],
        capture_output=True,text=True,check=True,timeout=20,
        env={'PATH':'/usr/bin:/bin','HOME':str(Path.home())})
    observed = json.loads(result.stdout)
    boundary = datetime.fromisoformat(observed['boundary'])
    _require(boundary.utcoffset() is not None and boundary >= ends,'installed_schedule_window_blocked')
    return dict(policy_sha256=config['policy_sha256'],module_sha256=config['module_sha256'],
        commit=head,consumer_observation_sha256=config['consumer_observation_sha256'],
        starts_at=starts.isoformat(),ends_at=ends.isoformat(),boundary=observed['boundary'])


async def execute_retained_regular(configuration, *, expected_configuration_sha256):
    """One opt-in continuation under existing Mac ports; never a force-run path."""
    from app.jobs.unified_market_snapshot import (read_local_configuration,_verify_local_code_pin,
        _local_lock,_local_model_binding,_local_model_runtime,_local_execution_profile)
    from app.config import Settings
    from app.services.prospective_class_c_owner import ApprovalDecision,record_backend_approval,revoke_approval
    from app.services.model_execution_plan import compile_model_plan
    from app.services.model_timeout_retry import roster_model_ceiling
    from app.services.research_no_send_run import (MarketResearchChild,build_research_no_send_adapter,
        run_prepared_research,TERMINAL,PARTIAL)
    from app.services.scoped_monitoring_research import readmit_retained_regular_source
    from app.services.selected_run_lifecycle import SelectedRunLedger
    from app.services.unified_run_artifacts import durable_json
    from app.services.research_artifact_budget import ResearchArtifactBudget
    from app.services.unified_market_run import Clock
    cfg = _private_config(configuration)
    keys = {'contract','enabled','regular_configuration','regular_configuration_sha256','manifest',
        'manifest_sha256','new_master_id','new_execution_id','output_root','not_before','deadline','schedule'}
    _require(set(cfg) == keys and cfg['contract'] == CONTRACT and cfg['enabled'] is True
             and _pin(configuration) == expected_configuration_sha256,'explicit_resume_configuration_required')
    config = read_local_configuration(cfg['regular_configuration'],'us')
    _require(_pin(cfg['regular_configuration']) == cfg['regular_configuration_sha256']
             and config.enabled and config.all_stage_timeout_retry and config.mode == 'LIVE_NO_SEND'
             and config.model_execution_policy == 'ALL_MODEL_STAGE_TWO_RETRY_V2'
             and config.core_timeout_retry_mode == 'SPLIT_SINGLETON_V2','current_local_model_policy_required')
    _verify_local_code_pin(config)
    manifest_path = _path(cfg['manifest'])
    _require(_pin(manifest_path) == cfg['manifest_sha256'],'prepared_manifest_bytes_changed')
    manifest = _json(manifest_path)
    _require(manifest['contract'] == CONTRACT and manifest['NO_SEND'] is True,'prepared_manifest_contract')
    origin = inspect_retained_regular(original_run=manifest['original_run'],original_runtime=manifest['original_runtime'])
    origin_row = _record(origin)
    _require(origin_row['proof'] == manifest['origin'] and origin_row['proof_sha256'] == manifest['origin_sha256']
             and origin_row['critical'] == manifest['critical_originals'],'prepared_original_identity_changed')
    master, execution = cfg['new_master_id'], cfg['new_execution_id']
    _require(all(isinstance(v,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,120}',v)
                 for v in (master,execution)) and master != execution
             and not {master,execution} & {origin_row['proof']['original_run_id'],origin_row['proof']['source_generation']},
             'new_campaign_and_execution_identity_required')
    output = _path(cfg['output_root'])
    _require(not output.is_relative_to(origin_row['run_root']) and not output.is_relative_to(origin_row['runtime_root'])
             and not output.exists(),'separate_unconsumed_output_root_required')
    begins, deadline = (datetime.fromisoformat(cfg[k]) for k in ('not_before','deadline'))
    now = datetime.now(timezone.utc)
    _require(begins.utcoffset() is not None and deadline.utcoffset() is not None
             and begins <= now < deadline and deadline-begins <= timedelta(hours=4,minutes=30),
             'fresh_bounded_execution_window_required')
    # Deadline may cover fewer retries than the logical ceiling; it never grows.
    _require((deadline-now).total_seconds() >= 24*345+1200,'remaining_first_attempt_window_insufficient')
    approval = ledger = owner = None
    with _local_lock(config.shared_lease_path,existing=True):
        now = datetime.now(timezone.utc)
        _require((deadline-now).total_seconds() >= 24*345+1200,'remaining_first_attempt_window_insufficient')
        schedule = _check_schedule(cfg['schedule'],now,deadline,shared_lease=config.shared_lease_path)
        output.mkdir(mode=0o700)
        durable_json(output/'intent.json',dict(contract=CONTRACT,status='STARTED',NO_SEND=True,
            normal_messages_sent=False,source_recollection_allowed=False,database_access_allowed=False,
            origin_sha256=origin_row['proof_sha256'],origin=origin_row['proof']['original_run_id'],
            original_completed_session=origin_row['proof']['target_session'],source_cutoff=origin_row['source_binding']['cutoff'],
            new_master_id=master,new_execution_id=execution,configuration_sha256=expected_configuration_sha256,
            schedule=schedule),exclusive=True)
        try:
            approval = record_backend_approval(ApprovalDecision(event_id=master,approved=True,
                user_message_sha256=expected_configuration_sha256,effective_at=datetime.now(timezone.utc),
                expires_at=deadline,subjects=tuple(sorted(origin_row['source']['stocks']))))
            source,owner,cohort = readmit_retained_regular_source(origin=origin,approval=approval,
                execution_generation=execution,enabled=True)
            plan = compile_model_plan(cohort,topology='CANONICAL_PRODUCTION',batch_local_dependencies=True,
                core_timeout_retry_mode=config.core_timeout_retry_mode,execution_profile=_local_execution_profile(config).contract)
            child = MarketResearchChild(plan,owner,include_summary=True,summary_presentation_version='regular-action-summary-v2')
            max_models = roster_model_ceiling(cohort.market_subjects['us'],core_timeout_retry_mode=config.core_timeout_retry_mode,
                retry_policy=config.model_execution_policy)
            children = {'us':dict(generation=cohort.source_generation,execution_generation=execution,
                subjects=list(cohort.market_subjects['us']))}
            endpoints = json.loads(config.endpoint_rules.read())
            ledger = SelectedRunLedger(path=output/'campaign.jsonl',approval=approval,master_id=master,
                children=children,provider_caps={},max_http=0,max_models=max_models,database_identity=None,
                staged_markets=True,wallclock_seconds_max=16200,timeout_retry_cap=0,timeout_retry_market='us',
                b2_retry_policy=config.model_execution_policy,core_timeout_retry_mode=config.core_timeout_retry_mode,
                runtime_cap=dict(endpoints=endpoints,market_subjects={'us':[],'kr':[]},stop_on_first_external_failure=True),
                retained_origin=origin)
            ledger.admit_retained_source(child)
            ledger.bind_model_plan(child)
            runtime = _local_model_runtime(execution)
            settings = Settings(_env_file=config.settings_env_file,notification_dry_run=True,
                unified_snapshot_enabled=True,unified_snapshot_adapter_version='production-v1',
                unified_snapshot_runtime_contract='unified-query-time-snapshot-v2',
                unified_snapshot_live_delivery_authorized=False,data_dir=str(output/'results'),
                us_price_structure_v3_enabled=True,kr_price_structure_v3_enabled=True)
            artifacts = ResearchArtifactBudget(roots={output:'result',runtime:'scratch'})
            model_binding = _local_model_binding(config)
            bridge = build_research_no_send_adapter(enabled=True,child=child,settings=settings,binding=model_binding,
                runtime_root=runtime,journal_path=runtime/'invocation-ledger'/execution/'events.jsonl',
                approved_max_invocations=max_models,approved_plan_sha256=plan.sha256,
                clock=Clock(),run_ledger=ledger,
                artifact_budget=artifacts,timeout_retry_cap=0,b2_retry_policy=config.model_execution_policy,
                retained_origin=origin)
            durable_json(output/'resume-plan.json',dict(child_binding=child.binding(),model_plan=plan.to_dict(),
                retained_slots=bridge.model.call_budget.retained_slots,model_runtime=str(runtime),
                remaining_first_attempts=24,maximum_new_attempts=72,new_financial_calls=0),exclusive=True)
            _verify_local_code_pin(config)
            _require(_pin(configuration) == expected_configuration_sha256
                     and _pin(cfg['regular_configuration']) == cfg['regular_configuration_sha256'],
                     'operator_configuration_changed_before_model_work')
            result = await run_prepared_research(bridge,root=output/'results/unified-snapshot-runs',enabled=True,
                split_model_timing=True,local_output_rejection=False)
            if result['status'] in (TERMINAL,PARTIAL):
                ledger.rendered_market(child,result)
            else:
                ledger.stop('RETAINED_RESUME_FAILED_NO_REPLAY')
            verify_retained_origin(origin,full_source=True)
            state = ledger.state()
            _require(state['http_total'] == state['db_connection_attempts'] == 0,'model_only_boundary_violated')
            result = dict(result,retained_resume=dict(origin_sha256=origin_row['proof_sha256'],
                original_status='FAILED_NO_SEND',retained_responses=len(state['retained_models']),
                new_model_calls=state['model_total'],new_financial_calls=0,operating_db_accesses=0,
                original_bytes_unchanged=True))
            durable_json(output/'terminal.json',result,exclusive=True)
            return result
        except BaseException as error:
            if ledger is not None:
                ledger.stop('RETAINED_RESUME_FAILED_NO_REPLAY')
            if not (output/'terminal.json').exists():
                durable_json(output/'terminal.json',dict(status='FAILED_NO_SEND',NO_SEND=True,
                    normal_messages_sent=False,error_type=type(error).__name__,
                    error=str(error),origin_sha256=origin_row['proof_sha256']),exclusive=True)
            raise
        finally:
            if owner is not None:
                owner.close()
            if approval is not None:
                revoke_approval(approval)
