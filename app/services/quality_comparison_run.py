"""Isolated, model-only comparisons of preserved Source with the common engine.

An inspection is evidence, not a dispatch grant. A live comparison requires a
new local configuration and the existing Mac model/lease/calendar/queue ports.
No operating registration, source collection, publication or delivery port is
provided. Original files are only opened for reading.
"""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest

CONTRACT = 'quality-comparison-execution-v1'
ROOT = Path(__file__).resolve().parents[2]
MODEL_STAGES = ('MARKET', 'CORE', 'A', 'B', 'B2')
MAX_SECONDS = 16200


def _require(ok, reason):
    if not ok:
        raise ValueError('quality_comparison_' + reason)


def _path(value):
    path = Path(value)
    _require(path.is_absolute() and '..' not in path.parts
             and not any(p.is_symlink() for p in (path, *path.parents)), 'plain_absolute_path_required')
    return path


def _pin(path):
    path = _path(path)
    before = path.stat()
    raw = path.read_bytes()
    after = path.stat()
    _require(stat.S_ISREG(before.st_mode) and
             (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) ==
             (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), 'file_changed_during_read')
    return sha256(raw).hexdigest()


def _json(path):
    return json.loads(_path(path).read_bytes())


def _private(path):
    path = _path(path)
    info = path.stat()
    _require(info.st_uid == os.getuid() and not info.st_mode & 0o077 and info.st_nlink == 1
             and stat.S_ISREG(info.st_mode) and info.st_size < 256 * 1024,
             'private_local_configuration_required')
    return _json(path)


def _git_identity(source=ROOT):
    source = _path(source)
    def git(*args):
        return subprocess.check_output(['/usr/bin/git', '-C', str(source), *args], text=True).strip()
    _require(not git('status', '--porcelain', '--untracked-files=normal', '--', 'app', 'scripts'),
             'candidate_code_must_be_committed')
    return dict(commit=git('rev-parse', 'HEAD'), tree=git('rev-parse', 'HEAD^{tree}'))


def _selection(proof, selected_subjects):
    original = proof['subjects']
    selected = list(original) if selected_subjects is None else list(selected_subjects)
    _require(bool(selected) and all(isinstance(t, str) for t in selected)
             and len(set(selected)) == len(selected) and set(selected) <= set(original),
             'selected_subjects_must_be_preserved_subset')
    missing = sorted(set(selected) & set(proof.get('missing_limitation_seeds', ())))
    _require(not missing, 'exact_limitation_seed_missing:' + ','.join(missing))
    return sorted(selected)


def _isolation(output, originals=(), protected=()):
    output = _path(output)
    _require(not output.exists(), 'output_already_consumed_no_automatic_replay')
    boundaries = [ROOT, *map(_path, originals), *map(_path, protected)]
    _require(all(output != p and not output.is_relative_to(p) and not p.is_relative_to(output)
                 for p in boundaries), 'output_must_be_separate_from_original_and_operating_paths')
    _require(not any((p / '.git').exists() for p in (output, *output.parents)), 'output_outside_git_required')
    return output


def _original_roots(original):
    paths = [_path(original[key]) for key in ('original_run', 'original_runtime')]
    paths.extend(_path(original[key]).parent for key in ('request_path','stock_receipt','common_transport')
                 if original.get(key) is not None)
    return tuple(paths)


def _window(begins, requested, observed, *, now, execution_profile='SOL_61_HIGH_EXECUTION_V2'):
    """Use the real protected boundary; do not require the whole retry ceiling."""
    _require(all(t.utcoffset() is not None for t in (begins, requested, now))
             and begins <= now < requested and 0 < (requested - begins).total_seconds() <= MAX_SECONDS,
             'fresh_execution_window_required')
    start, end, boundary = (datetime.fromisoformat(observed[k]) for k in ('starts_at', 'ends_at', 'boundary'))
    _require(start <= now and end == requested and start <= boundary <= end + timedelta(seconds=30),
             'actual_schedule_observation_required')
    deadline = min(requested, boundary - timedelta(seconds=30))
    from app.services.analysis_execution_policy import runtime_policy_for_profile
    from app.services.research_no_send_run import FINALIZATION_LOCAL_SECONDS, FINALIZATION_STAGES
    runtime = runtime_policy_for_profile(execution_profile)
    required = (runtime.timeout_seconds + runtime.worker_cleanup_seconds + runtime.minimum_spacing_seconds
                + FINALIZATION_LOCAL_SECONDS * len(FINALIZATION_STAGES))
    _require((deadline - now).total_seconds() >= required, 'initial_model_window_unavailable')
    return deadline


def _execution_choice(cfg, config):
    """Resolve one recorded choice. No default-model following or 6.1 fallback."""
    from app.jobs.unified_market_snapshot import _local_execution_profile
    from app.services.analysis_execution_policy import validate_runtime_policy, is_modern_sol_profile
    from app.services.production_source_configuration import ProtocolFile
    from app.services.vnext_execution_profile import SOL_62_HIGH_V1, profile_from_contract
    value = cfg.get('execution_override')
    if value is None:
        profile = profile_from_contract(_local_execution_profile(config).contract)
        _require(is_modern_sol_profile(profile), 'current_sol_high_policy_required')
        return profile, None
    _require(type(value) is dict and set(value) == {'execution_profile', 'runtime_policy', 'model_binding'}
             and cfg.get('analysis_topology') == 'INTEGRATED_ANALYSIS_V1', 'explicit_integrated_execution_override_required')
    profile = profile_from_contract(value['execution_profile'])
    _require(profile == SOL_62_HIGH_V1, 'supported_explicit_comparison_profile_required')
    validate_runtime_policy(value['runtime_policy'], profile)
    binding = ProtocolFile.model_validate(value['model_binding'])
    _require(binding.purpose == 'PROTOCOL_CONTROL', 'model_binding_control_required')
    binding.read()  # Existing private file/hash validation; not an inference call.
    return profile, binding


def inspect_to_file(*, output, **origin_arguments):
    from app.services.quality_comparison_origin import inspect_origin, origin_record
    origin = inspect_origin(**origin_arguments)
    row = origin_record(origin)
    path = _isolation(output, originals=_original_roots(origin_arguments))
    document = dict(contract=CONTRACT, mode='INSPECT', model_calls=0, financial_calls=0,
        original=dict(original_run=str(row['run_root']), original_runtime=str(row['runtime_root']),
            snapshot=str(row['snapshot_path']), **{key: str(value) for key, value in origin_arguments.items()
                if key in ('request_path', 'stock_receipt', 'common_transport') and value is not None}),
        origin=row['proof'], origin_sha256=row['proof_sha256'],
        critical_originals=row['critical'], model_dispatch_authority=False, NO_SEND=True)
    durable_json(path, document, exclusive=True)
    return document


def _origin(manifest):
    from app.services.quality_comparison_origin import inspect_origin, origin_record
    _require(manifest['contract'] == CONTRACT and manifest.get('model_dispatch_authority') is False,
             'inspection_is_not_dispatch_authority')
    origin = inspect_origin(**manifest['original'])
    row = origin_record(origin)
    _require(row['proof'] == manifest['origin'] and row['proof_sha256'] == manifest['origin_sha256']
             and row['critical'] == manifest['critical_originals'], 'inspected_original_changed')
    return origin


def capture_schedule(*, mcp_source, mcp_python, policy, consumer_pid, shared_lease,
                     job_root, base_catalog, observation_path, consumer_wrapper_observation=None):
    """Read the actual consumer's arguments; no launchctl or service mutation.

    This supports the already-running Terminal consumer as well as launchd.
    The existing observer later checks the same live process and policy again.
    """
    from app.services.one_shot_window import _schedule_python
    source, policy, root, catalog = map(_path, (mcp_source, policy, job_root, base_catalog))
    _schedule_python(mcp_python)
    _require(type(consumer_pid) is int and consumer_pid > 1, 'live_consumer_pid_required')
    command = subprocess.check_output(['/bin/ps', '-p', str(consumer_pid), '-o', 'command='])
    policy_pin, catalog_pin = _pin(policy), _pin(catalog)
    from app.services.quality_comparison_consumer import verify_consumer_binding
    expected = dict(pid=consumer_pid, command_sha256=sha256(command).hexdigest(),
        shared_lease_path=str(shared_lease), policy_path=str(policy), policy_sha256=policy_pin,
        job_root=str(root), base_catalog=str(catalog), base_catalog_sha256=catalog_pin)
    wrapper = (_private(consumer_wrapper_observation)
               if consumer_wrapper_observation is not None else None)
    resolved_wrapper = verify_consumer_binding(command, expected=expected, source=source,
        python=mcp_python, wrapper=wrapper, pin=_pin, plain_path=_path)
    identity = _git_identity(source)
    observation = dict(contract='tm-consumer-runtime-observation-v1', pid=consumer_pid,
        shared_lease_path=str(shared_lease), policy_path=str(policy), policy_sha256=policy_pin,
        command_sha256=sha256(command).hexdigest())
    if resolved_wrapper is not None:
        observation['wrapper_binding'] = resolved_wrapper
    observation_path = _path(observation_path)
    durable_json(observation_path, observation, exclusive=True)
    schedule = dict(source=str(source), commit=identity['commit'], python=str(mcp_python),
        policy=str(policy), policy_sha256=policy_pin,
        module_sha256=_pin(source/'app/services/research_schedule_priority.py'),
        consumer_observation=str(observation_path), consumer_observation_sha256=_pin(observation_path))
    queue = dict(job_root=str(root), base_catalog=str(catalog), base_catalog_sha256=catalog_pin,
        worker_sha256=_pin(source/'scripts/research_job_worker.py'),
        jobs_sha256=_pin(source/'app/services/research_jobs.py'))
    return schedule, queue


def _queue_idle(schedule, queue):
    """Call the installed queue's read-only helpers under its existing lock."""
    from app.services.one_shot_window import _schedule_python
    source, root = _path(schedule['source']), _path(queue['job_root'])
    _require(_pin(source/'scripts/research_job_worker.py') == queue['worker_sha256']
             and _pin(source/'app/services/research_jobs.py') == queue['jobs_sha256']
             and _pin(queue['base_catalog']) == queue['base_catalog_sha256'], 'installed_queue_code_changed')
    _schedule_python(schedule['python'])
    observation_path = _path(schedule['consumer_observation'])
    _require(_pin(observation_path) == schedule['consumer_observation_sha256'],
             'consumer_observation_pin_changed')
    observation = _private(observation_path)
    if 'wrapper_binding' in observation:
        from app.services.quality_comparison_consumer import verify_consumer_binding
        command = subprocess.check_output(['/bin/ps', '-p', str(observation['pid']), '-o', 'command='])
        expected = dict(pid=observation['pid'], command_sha256=observation['command_sha256'],
            shared_lease_path=observation['shared_lease_path'], policy_path=schedule['policy'],
            policy_sha256=schedule['policy_sha256'], job_root=str(root),
            base_catalog=queue['base_catalog'], base_catalog_sha256=queue['base_catalog_sha256'])
        _require(verify_consumer_binding(command, expected=expected, source=source,
            python=schedule['python'], wrapper=observation['wrapper_binding'],
            pin=_pin, plain_path=_path) is not None, 'consumer_wrapper_binding_changed')
    script = r'''
import fcntl,json,os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from app.services.research_jobs import ResearchJobs,private_file
from scripts.research_job_worker import _active_dispatch,_queued_jobs
root=Path(sys.argv[2])
for name in ('','requests','states','runs','publications'):
    p=root/name
    if not p.is_dir() or any(x.is_symlink() for x in (p,*p.parents)):
        raise ValueError('quality_existing_queue_directories_required')
fd=os.open(root/'worker.lock',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
try:
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    policy=json.loads(private_file(Path(sys.argv[3])))
    jobs=ResearchJobs(root,base_catalog={'path':sys.argv[4],'sha256':sys.argv[5]},policy=policy)
    active=_active_dispatch(jobs)
    rows=_queued_jobs(jobs)
    print(json.dumps(dict(active_dispatch=bool(active),queued=sum(r[0] for r in rows),
        running_or_unresolved=sum(not r[0] for r in rows),state='IDLE' if not active and not rows else 'BUSY')))
finally:
    os.close(fd)
'''
    result = subprocess.run([schedule['python'], '-IB', '-c', script, str(source), str(root),
        schedule['policy'], queue['base_catalog'], queue['base_catalog_sha256']],
        capture_output=True, text=True, check=True, timeout=20)
    observed = json.loads(result.stdout)
    _require(observed == dict(active_dispatch=False, queued=0, running_or_unresolved=0, state='IDLE'),
             'existing_research_queue_not_idle')
    return observed


def _regular_qc_topology(config, requested=None, *, experimental=False):
    """Use the installed regular topology, not the historical CLI default."""
    from app.jobs.unified_market_snapshot import _local_analysis_topology
    from app.services.analysis_topology import model_stages
    current = _local_analysis_topology(config)
    chosen = current if requested is None else requested
    model_stages(chosen)
    _require(chosen == current or experimental, 'regular_analysis_topology_mismatch')
    return chosen


def _validate_first_attempt_scope(cfg):
    value = cfg.get('first_attempt_cap')
    if value is not None:
        _require(type(value) is int and value > 0 and cfg['mode'] == 'STAGE'
                 and cfg['through_stage'] is not None and not cfg.get('quality_resume')
                 and not cfg.get('execution_override'), 'bounded_regular_stage_only')
    return value


def _first_attempt_prefix(cfg, plan):
    from app.services.analysis_topology import model_stages
    cap = _validate_first_attempt_scope(cfg)
    if cap is None:
        return None
    order = model_stages(plan.topology)
    prefix = order[:order.index(cfg['through_stage']) + 1]
    stages = [slot.stage for slot in plan.slots if slot.stage in prefix]
    _require(len(stages) == cap, 'approved_first_attempt_count_mismatch')
    return stages


def prepare_live(*, analysis_topology=None, manifest_path, configuration_path, regular_configuration, output_root,
                 test_id, not_before, deadline, mode='FULL', through_stage=None, selected_subjects=None,
                 mcp_source, mcp_python, policy, consumer_pid, job_root, base_catalog,
                 consumer_wrapper_observation=None, execution_profile=None,
                 model_binding=None, model_binding_sha256=None, resume_from=None, restart_stage=None, first_attempt_cap=None):
    """Prepare a concrete opt-in local plan. This never executes a model."""
    from app.jobs.unified_market_snapshot import read_local_configuration
    from app.services.analysis_topology import model_stages, INTEGRATED
    manifest_path = _path(manifest_path)
    manifest = _json(manifest_path)
    _require(manifest.get('contract') == CONTRACT and manifest.get('model_dispatch_authority') is False,
             'verified_inspection_required')
    market = manifest['origin']['market']
    config = read_local_configuration(regular_configuration, market)
    analysis_topology = _regular_qc_topology(config, analysis_topology,
        experimental=execution_profile is not None and first_attempt_cap is None)
    stages = model_stages(analysis_topology)
    _validate_first_attempt_scope(dict(first_attempt_cap=first_attempt_cap, mode=mode,
        through_stage=through_stage, quality_resume=resume_from is not None or restart_stage is not None,
        execution_override=any(v is not None for v in (execution_profile, model_binding, model_binding_sha256))))
    override = None
    if any(v is not None for v in (execution_profile, model_binding, model_binding_sha256)):
        from app.services.analysis_execution_policy import runtime_policy_for_profile
        _require(all(v is not None for v in (execution_profile, model_binding, model_binding_sha256)),
                 'new_profile_and_separate_binding_required')
        override = dict(execution_profile=execution_profile,
            runtime_policy=runtime_policy_for_profile(execution_profile).to_dict(),
            model_binding=dict(path=str(_path(model_binding)), sha256=model_binding_sha256, purpose='PROTOCOL_CONTROL'))
        _execution_choice(dict(execution_override=override, analysis_topology=analysis_topology), config)
    _require(mode in ('FULL', 'STAGE') and ((mode == 'STAGE' and through_stage in stages)
             or (mode == 'FULL' and through_stage is None)), 'mode_stage_mismatch')
    _require(re.fullmatch(r'qc-[A-Za-z0-9][A-Za-z0-9_.-]{0,100}', test_id) is not None,
             'new_qc_test_id_required')
    selected = _selection(manifest['origin'], selected_subjects)
    resume = None
    if resume_from is not None or restart_stage is not None:
        from app.services.quality_comparison_resume import inspect_parent
        _require(resume_from is not None and restart_stage is not None and mode == 'FULL'
                 and analysis_topology == INTEGRATED, 'resume_full_integrated_only')
        resume = inspect_parent(resume_from, restart_stage, origin=_origin(manifest), selected_subjects=selected).proof
    begins, ends = (datetime.fromisoformat(v) for v in (not_before, deadline))
    _require(begins.utcoffset() is not None and ends.utcoffset() is not None
             and 0 < (ends-begins).total_seconds() <= MAX_SECONDS, 'bounded_aware_execution_window_required')
    originals = (*_original_roots(manifest['original']), *((_path(resume_from),) if resume else ()))
    protected = (config.run_root, job_root)
    output = _isolation(output_root, originals=originals, protected=protected)
    path = _isolation(configuration_path, originals=originals, protected=(*protected,output))
    observation_path = _isolation(path.with_suffix('.consumer.json'), originals=originals,
                                 protected=(*protected,output))
    candidate = _git_identity()
    schedule, queue = capture_schedule(mcp_source=mcp_source, mcp_python=mcp_python, policy=policy,
        consumer_pid=consumer_pid, shared_lease=config.shared_lease_path, job_root=job_root,
        base_catalog=base_catalog, observation_path=observation_path,
        consumer_wrapper_observation=consumer_wrapper_observation)
    document = dict(contract=CONTRACT, enabled=True, mode=mode, through_stage=through_stage,
        manifest=str(manifest_path), manifest_sha256=_pin(manifest_path), test_id=test_id,
        regular_configuration=str(_path(regular_configuration)),
        regular_configuration_sha256=_pin(regular_configuration), candidate=candidate,
        output_root=str(output), not_before=not_before, deadline=deadline,
        selected_subjects=selected_subjects, schedule=schedule, queue=queue, NO_SEND=True)
    if analysis_topology == INTEGRATED:
        document['analysis_topology'] = analysis_topology
    if override is not None:
        document['execution_override'] = override
    if resume is not None:
        document['quality_resume'] = resume
    if first_attempt_cap is not None:
        document['first_attempt_cap'] = first_attempt_cap
    durable_json(path, document, exclusive=True)
    return dict(status='PREPARED_NOT_EXECUTED', configuration=str(path),
        configuration_sha256=_pin(path), mode=mode, through_stage=through_stage,
        candidate=candidate, model_calls=0, financial_calls=0, NO_SEND=True,
        analysis_topology=analysis_topology, first_attempt_cap=first_attempt_cap,
        **({'resume_from':resume['parent_run_id'], 'restart_stage':resume['restart_stage'],
            'retained_first_attempts':resume['retained_count'], 'new_first_attempts':resume['new_first_attempts']} if resume else {}))


def _read_live(configuration, expected_configuration_sha256):
    from app.jobs.unified_market_snapshot import read_local_configuration
    cfg = _private(configuration)
    keys = {'contract','enabled','mode','through_stage','manifest','manifest_sha256','test_id',
        'regular_configuration','regular_configuration_sha256','candidate','output_root','not_before',
        'deadline','selected_subjects','schedule','queue','NO_SEND'}
    from app.services.analysis_topology import model_stages, INTEGRATED
    stages = model_stages(cfg.get('analysis_topology', 'CANONICAL_PRODUCTION'))
    if 'analysis_topology' in cfg:
        _require(cfg['analysis_topology'] == INTEGRATED, 'explicit_integrated_topology_required')
        keys.add('analysis_topology')
    if 'execution_override' in cfg:
        keys.add('execution_override')
    if 'first_attempt_cap' in cfg:
        keys.add('first_attempt_cap')
        _require(cfg['first_attempt_cap'] is not None, 'bounded_regular_stage_only')
    if 'quality_resume' in cfg:
        keys.add('quality_resume')
        _require(cfg['mode']=='FULL' and cfg.get('analysis_topology')==INTEGRATED, 'resume_full_integrated_only')
    _require(set(cfg) == keys and cfg['contract'] == CONTRACT and cfg['enabled'] is True
             and cfg['NO_SEND'] is True and _pin(configuration) == expected_configuration_sha256,
             'explicit_current_execution_configuration_required')
    _require(cfg['mode'] in ('FULL','STAGE') and ((cfg['mode'] == 'STAGE' and cfg['through_stage'] in stages)
             or (cfg['mode'] == 'FULL' and cfg['through_stage'] is None)), 'mode_stage_mismatch')
    _require(re.fullmatch(r'qc-[A-Za-z0-9][A-Za-z0-9_.-]{0,100}', cfg['test_id']) is not None,
             'new_qc_test_id_required')
    _require(_pin(cfg['manifest']) == cfg['manifest_sha256'] and
             _pin(cfg['regular_configuration']) == cfg['regular_configuration_sha256'], 'configuration_pin_changed')
    _require(_git_identity() == cfg['candidate'], 'candidate_code_pin_changed')
    manifest = _json(cfg['manifest'])
    config = read_local_configuration(cfg['regular_configuration'], manifest['origin']['market'])
    _validate_first_attempt_scope(cfg)
    _regular_qc_topology(config, cfg.get('analysis_topology', 'CANONICAL_PRODUCTION'),
        experimental=bool(cfg.get('execution_override')) and cfg.get('first_attempt_cap') is None)
    # This is read-only provenance. The isolated adapter still never receives a
    # delivery port; its Settings force dry-run and disable live delivery.
    regular_mode = (config.mode == 'LIVE_NO_SEND' or (config.mode == 'LIVE_REPORT_SEND'
                    and config.analysis_topology == INTEGRATED and config.one_shot is None))
    _require(config.enabled and regular_mode and config.all_stage_timeout_retry
             and config.model_execution_policy == 'ALL_MODEL_STAGE_TWO_RETRY_V2'
             and config.core_timeout_retry_mode == 'SPLIT_SINGLETON_V2', 'current_local_model_policy_required')
    _execution_choice(cfg, config)
    # The operating config's code pin is provenance only. The trial checkout
    # deliberately has its own exact committed identity, and is not installed.
    _selection(manifest['origin'], cfg['selected_subjects'])
    _isolation(cfg['output_root'], originals=(*_original_roots(manifest['original']),
        *((_path(cfg['quality_resume']['parent_root']),) if 'quality_resume' in cfg else ())),
               protected=(config.run_root, cfg['queue']['job_root']))
    return cfg, config, manifest


async def execute(configuration, *, expected_configuration_sha256, preflight_only=False):
    from app.jobs.unified_market_snapshot import (_local_lock, _local_model_binding,
        _local_model_runtime_preflight, _local_execution_profile)
    from app.services.exact_research_lease import inherited_schedule_lease
    from app.services.one_shot_window import observe_boundary
    from app.services.quality_comparison_origin import origin_record
    cfg, config, manifest = _read_live(configuration, expected_configuration_sha256)
    profile, selected_binding = _execution_choice(cfg, config)
    origin = _origin(manifest)
    row = origin_record(origin)
    begins, requested = (datetime.fromisoformat(cfg[k]) for k in ('not_before','deadline'))
    # The lock and calendar calls below use the already configured Mac paths.
    # No copied private-runtime parent may invent a separate pacing ledger.
    base, disk = _local_model_runtime_preflight(existing=True)
    spacing_root = _path(base/'model-call-pacing')
    _require(spacing_root.is_dir(), 'existing_shared_model_pacing_required')
    with _local_lock(config.shared_lease_path, existing=True) as fd, inherited_schedule_lease(fd, config.shared_lease_path):
        observed = observe_boundary(cfg['schedule'], datetime.now(timezone.utc), requested,
                                    shared_lease=config.shared_lease_path)
        deadline = _window(begins, requested, observed, now=datetime.now(timezone.utc), execution_profile=profile.contract)
        queue = _queue_idle(cfg['schedule'], cfg['queue'])
        binding = (_local_model_binding(config) if selected_binding is None else
                   _local_model_binding(config, execution_profile=profile, model_binding=selected_binding))
        guards = dict(schedule=observed, queue=queue, shared_lease=str(config.shared_lease_path),
            spacing_root=str(spacing_root), effective_deadline=deadline.isoformat(),
            requested_deadline=requested.isoformat(), operating_code_commit=config.code_commit,
            candidate=cfg['candidate'], source_cutoff=row['proof']['cutoff'], disk=disk,
            finance_allowed=False, publication_allowed=False, NO_SEND=True)
        if selected_binding is not None:
            guards['runtime_policy'] = cfg['execution_override']['runtime_policy']
        resume = None
        if 'quality_resume' in cfg:
            from app.services.quality_comparison_resume import inspect_parent
            expected = cfg['quality_resume']
            resume = inspect_parent(expected['parent_root'], expected['restart_stage'], origin=origin,
                                    selected_subjects=_selection(row['proof'], cfg['selected_subjects']))
            _require(resume.proof == expected and resume.proof['execution_profile']==profile.contract, 'resume_parent_changed')
        if preflight_only:
            source_read = _source_preflight(cfg, config, origin, deadline, expected_configuration_sha256)
            return dict(status='PREFLIGHT_PASS_NOT_EXECUTED', guards=guards, origin=row['proof'],
                source_read=source_read, model_calls=0, financial_calls=0, NO_SEND=True,
                **({'quality_resume':resume.proof} if resume else {}))
        outcome = await _execute_prepared(cfg, config, origin, binding, spacing_root, deadline, guards,
            configuration, expected_configuration_sha256, resume=resume)
    # All workers have returned to the official transport before this point.
    # Its unconfirmed-worker state is preserved, never treated as a cleanup PASS.
    # Local rehashing/diff generation must not extend the protected model lease.
    return _finish_comparison(cfg, origin, outcome)


@contextmanager
def _prepared_source(cfg, config, origin, deadline, configuration_sha256):
    from app.services.prospective_class_c_owner import ApprovalDecision, record_backend_approval, revoke_approval
    from app.services.quality_comparison_owned_read import archived_owned_read
    from app.services.quality_comparison_origin import origin_record
    from app.services.scoped_monitoring_research import admit_quality_comparison_source
    from app.services.model_execution_plan import compile_model_plan
    row = origin_record(origin)
    profile, _ = _execution_choice(cfg, config)
    selected = _selection(row['proof'], cfg['selected_subjects'])
    execution = cfg['test_id'] + '-consumer'
    _require(not {cfg['test_id'],execution} & {row['proof']['original_run_id'],row['proof']['source_generation']},
             'new_test_execution_identity_required')
    approval = owner = None
    try:
        approval = record_backend_approval(ApprovalDecision(event_id=cfg['test_id'], approved=True,
            user_message_sha256=configuration_sha256,effective_at=datetime.now(timezone.utc),
            expires_at=deadline,subjects=tuple(selected)))
        with archived_owned_read(origin, subjects=selected, approval=approval, execution_generation=execution):
            source, owner, cohort = admit_quality_comparison_source(origin=origin,approval=approval,
                execution_generation=execution,selected_subjects=cfg['selected_subjects'],enabled=True)
            plan = compile_model_plan(cohort,topology=cfg.get('analysis_topology','CANONICAL_PRODUCTION'),batch_local_dependencies=True,
                core_timeout_retry_mode=config.core_timeout_retry_mode,execution_profile=profile.contract)
            _first_attempt_prefix(cfg, plan)
            yield source, owner, cohort, plan, approval
    finally:
        if owner is not None:
            owner.close()
        if approval is not None:
            revoke_approval(approval)


def _source_preflight(cfg, config, origin, deadline, configuration_sha256):
    from app.services.research_no_send_run import MarketResearchChild
    with _prepared_source(cfg, config, origin, deadline, configuration_sha256) as (_,owner,cohort,plan,_):
        child = MarketResearchChild(plan, owner)
        child.verify()
        result = dict(status='PRESERVED_SOURCE_READ_AND_NEW_PLAN_VERIFIED', subjects=[s.ticker for s in cohort.subjects],
            source_generation=cohort.source_generation, execution_generation=cohort.run_id,
            model_plan_sha256=plan.sha256, first_attempt_slots=len(plan.slots),
            old_authority_reused=False, model_calls=0, financial_calls=0)
        if cfg.get('first_attempt_cap') is not None:
            result.update(first_attempt_cap=cfg['first_attempt_cap'], first_attempt_stages=_first_attempt_prefix(cfg, plan),
                          analysis_topology=plan.topology, execution_profile=plan.execution_profile)
    return result


def _cleanup_observation(ledger, bridge):
    """Observe accounting without inventing zero calls after an unobserved error."""
    state = None
    observation = dict(ledger_observation='NOT_CREATED', model_total=0 if ledger is None else None,
        http_total=0 if ledger is None else None, db_connection_attempts=0 if ledger is None else None,
        pending=None, runtime_pending=None, ledger_state=None)
    if ledger is not None:
        try:
            state = ledger.state()
            observation.update(ledger_observation='OBSERVED', model_total=state['model_total'],
                http_total=state['http_total'],db_connection_attempts=state['db_connection_attempts'],
                pending=state['pending'],runtime_pending=(state.get('runtime') or {}).get('pending'),
                ledger_state=state['state'])
            if getattr(ledger, 'identity', {}).get('quality_resume'):
                observation['retained_model_acceptances'] = len(state.get('retained_models', {}))
            if state.get('local_model_failures'):
                observation['local_model_failures'] = deepcopy(state['local_model_failures'])
        except (OSError,ValueError,KeyError,TypeError) as error:
            observation.update(ledger_observation='UNOBSERVED',error_type=type(error).__name__)
    model = getattr(bridge, 'model', None)
    stop = getattr(model, '_worker_group_stop', None)
    recorded = dict(getattr(model, 'worker_observations', {}) or {})
    for panel, current in (getattr(model, 'observations', {}) or {}).items():
        recorded[current.get('invocation', ('current', panel))] = current
    observations = list(recorded.values())
    dispatched = [r for r in observations if r.get('worker_dispatched') is not False]
    if model is None or (observation['model_total'] == 0 and not dispatched):
        worker = 'NO_WORKER_DISPATCHED'
    elif stop is False and dispatched and all(r.get('worker_group_reaped') is True for r in dispatched):
        worker = 'CONFIRMED_REAPED'
    else:
        worker = 'UNCONFIRMED'
    observation.update(worker_cleanup=worker,worker_group_stop=stop,
        observed_worker_records=len(observations), NO_SEND=True)
    return observation


def _finish_comparison(cfg, origin, outcome):
    """Post-processing runs after the parent lease is released, even on failure."""
    from app.services.quality_comparison_origin import origin_record, verify_origin
    from app.services.quality_comparison_report import write_comparison_report
    from app.services.research_no_send_run import TERMINAL, PARTIAL
    row, output = origin_record(origin), _path(cfg['output_root'])
    result, error, accounting = outcome['result'], outcome['error'], outcome['accounting']
    unchanged = False
    try:
        if outcome.get('resume') is not None:
            outcome['resume'].verify()
        verify_origin(origin, full_source=True)
        unchanged = True
        _require(_git_identity() == cfg['candidate'], 'candidate_code_changed_during_execution')
    except BaseException as observed_error:
        if error is None:
            error = observed_error
    engine_status = result.get('status') if result is not None else None
    status = ('QUALITY_STAGE_COMPLETE_NO_SEND' if engine_status == 'QUALITY_STAGE_COMPLETE_NO_SEND' else
              'QUALITY_FULL_COMPLETE_NO_SEND' if engine_status == TERMINAL else
              'QUALITY_FULL_PARTIAL_NO_SEND' if engine_status == PARTIAL else 'QUALITY_TEST_FAILED_NO_SEND')
    if error is not None:
        status = 'QUALITY_TEST_FAILED_NO_SEND'
    quality = dict(contract=CONTRACT,mode=cfg['mode'],through_stage=cfg['through_stage'],
        test_id=cfg['test_id'],operational_result=False,origin_sha256=row['proof_sha256'],
        source_cutoff=row['proof']['cutoff'],new_model_calls=accounting['model_total'],
        new_financial_calls=accounting['http_total'],operating_database_connections=accounting['db_connection_attempts'],
        original_bytes_unchanged=unchanged,candidate=cfg['candidate'],quality_status='HUMAN_REVIEW_PENDING',
        parent_shared_lease_released=True,accounting=accounting)
    if outcome.get('resume') is not None:
        quality['resume'] = outcome['resume'].proof
    terminal = dict(result or {},status=status,engine_status=engine_status,quality_comparison=quality,NO_SEND=True)
    if error is not None:
        terminal.update(error_type=type(error).__name__,error=str(error)[:2000],automatic_retry=False)
    elif failures := accounting.get('local_model_failures'):
        terminal.update(error_type='ModelTransportError',
            error=next(reversed(failures.values()))['classification'], automatic_retry=False)
    for failure in accounting.get('local_model_failures', {}).values():
        if 'boundary' in failure and 'reason' in failure:
            terminal['first_worker_rejection'] = {
                k: failure[k] for k in ('boundary', 'reason', 'slot_id', 'attempt_id')}
            break
    candidate_root = output/'results/unified-snapshot-runs'/(cfg['test_id']+'-consumer')
    if candidate_root.is_dir():
        try:
            write_comparison_report(baseline_root=row['consumer'],candidate_root=candidate_root,
                baseline_model_runtime_root=row['runtime_root'], candidate_model_runtime_root=output/'model-runtime',
                output_root=output/'comparison',metadata=dict(mode=cfg['mode'],execution_kind='LIVE_MODEL',
                    through_stage=cfg['through_stage'],baseline_code=row['proof'].get('original_code_commit'),
                    candidate_code=cfg['candidate'],baseline_model='PRESERVED_PER_CALL_RECEIPTS',
                    candidate_model=outcome['execution_profile'],selected_subjects=outcome['selected_subjects'],
                    original_subjects=row['proof']['subjects'],excluded_subjects=sorted(
                        set(row['proof']['subjects'])-set(outcome['selected_subjects'])),
                    new_model_calls=accounting['model_total'],new_financial_calls=accounting['http_total'],
                    original_source_sha256=row['proof']['source_sha256'],source_cutoff=row['proof']['cutoff'],
                    original_bytes_unchanged=unchanged,execution_failed=status=='QUALITY_TEST_FAILED_NO_SEND'))
        except (OSError,ValueError,KeyError,TypeError) as report_error:
            terminal['comparison_report_error'] = dict(error_type=type(report_error).__name__,reason=str(report_error)[:1000])
            if error is None:
                error = report_error
                terminal['status'] = 'QUALITY_COMPARISON_REPORT_FAILED_NO_SEND'
    durable_json(output/'terminal.json',terminal,exclusive=True)
    if error is not None:
        raise error
    return dict(status=terminal['status'],engine_status=engine_status,test_id=cfg['test_id'],output_root=str(output),
        model_calls=accounting['model_total'],financial_calls=accounting['http_total'],
        worker_cleanup=accounting['worker_cleanup'],quality_status='HUMAN_REVIEW_PENDING',NO_SEND=True)


async def _execute_prepared(cfg, config, origin, binding, spacing_root, deadline, guards,
                            configuration, configuration_sha256, resume=None):
    from app.config import Settings
    from app.services.model_timeout_retry import roster_model_ceiling, b2_retry_binding, b2_retry_budget_bounds
    from app.services.research_no_send_run import (MarketResearchChild, build_research_no_send_adapter,
        run_prepared_research, TERMINAL, PARTIAL)
    from app.services.selected_run_lifecycle import SelectedRunLedger
    from app.services.quality_comparison_origin import origin_record
    from app.services.research_artifact_budget import ResearchArtifactBudget
    from app.services.unified_market_run import Clock
    row, output = origin_record(origin), _path(cfg['output_root'])
    market, master = row['proof']['market'], cfg['test_id']
    execution = master + '-consumer'
    selected = _selection(row['proof'], cfg['selected_subjects'])
    _isolation(output, originals=(*_original_roots(_json(cfg['manifest'])['original']),
        *((_path(resume.proof['parent_root']),) if resume else ())),
               protected=(config.run_root,cfg['queue']['job_root']))
    output.mkdir(parents=True, mode=0o700)
    durable_json(output/'intent.json',dict(contract=CONTRACT,status='QUALITY_TEST_STARTED',
        NO_SEND=True,mode=cfg['mode'],through_stage=cfg['through_stage'],configuration_sha256=configuration_sha256,
        guards=guards,origin=row['proof'],candidate=cfg['candidate'],new_master_id=master,new_execution_id=execution,
        original_subjects=row['proof']['subjects'], selected_subjects=selected,
        excluded_subjects=sorted(set(row['proof']['subjects'])-set(selected)),
        source_recollection_allowed=False, original_authority_reused=False, normal_messages_sent=False),exclusive=True)
    ledger = bridge = result = error = None
    selected_profile, _ = _execution_choice(cfg, config)
    profile = selected_profile.contract
    try:
        with _prepared_source(cfg, config, origin, deadline, configuration_sha256) as (_,owner,cohort,plan,approval):
            research = bool(row['proof'].get('exact_research_scope_sha256'))
            child = MarketResearchChild(plan,owner,include_summary=not research,
                summary_presentation_version='regular-action-summary-v7' if not research else None)
            campaign_maximum = roster_model_ceiling(selected,core_timeout_retry_mode=config.core_timeout_retry_mode,
                retry_policy=config.model_execution_policy,topology=plan.topology,
                execution_profile=profile)
            _, maximum = b2_retry_budget_bounds(b2_retry_binding(plan, config.model_execution_policy),
                                                retry_cap=0, retry_market=market)
            _require(maximum <= campaign_maximum, 'frozen_plan_exceeds_roster_ceiling')
            ledger = SelectedRunLedger(path=output/'campaign.jsonl',approval=approval,master_id=master,
                children={market:dict(generation=cohort.source_generation,execution_generation=execution,subjects=selected)},
                provider_caps={},max_http=0,max_models=campaign_maximum,database_identity=None,staged_markets=True,
                wallclock_seconds_max=MAX_SECONDS,timeout_retry_cap=0,timeout_retry_market=market,
                b2_retry_policy=config.model_execution_policy,core_timeout_retry_mode=config.core_timeout_retry_mode,
                runtime_cap=dict(endpoints=json.loads(config.endpoint_rules.read()),market_subjects={'us':[],'kr':[]},
                                 stop_on_first_external_failure=True),quality_origin=origin,
                quality_selected_subjects=cfg['selected_subjects'],quality_through_stage=cfg['through_stage'],
                analysis_topology=plan.topology, quality_resume=resume, execution_profile=profile,
                quality_first_attempt_cap=cfg.get('first_attempt_cap'))
            ledger.admit_quality_source(child)
            ledger.bind_model_plan(child)
            runtime = output/'model-runtime'
            runtime.mkdir(mode=0o700)
            settings = Settings(_env_file=config.settings_env_file,notification_dry_run=True,
                unified_snapshot_enabled=True,unified_snapshot_adapter_version='production-v1',
                unified_snapshot_runtime_contract='unified-query-time-snapshot-v2',
                unified_snapshot_live_delivery_authorized=False,data_dir=str(output/'results'),
                us_price_structure_v3_enabled=True,kr_price_structure_v3_enabled=True)
            artifacts = ResearchArtifactBudget(roots={output:'result',runtime:'scratch'})
            bridge = build_research_no_send_adapter(enabled=True,child=child,settings=settings,binding=binding,
                runtime_root=runtime,journal_path=runtime/'invocation-ledger'/execution/'events.jsonl',
                spacing_root=spacing_root,approved_max_invocations=maximum,approved_plan_sha256=plan.sha256,
                clock=Clock(),run_ledger=ledger,artifact_budget=artifacts,timeout_retry_cap=0,
                b2_retry_policy=config.model_execution_policy, retained_origin=resume)
            if resume is not None:
                bridge.quality_resume = resume.proof
            if research:
                bridge.exact_research_compact = True
                bridge.model.exact_research_model_window = True
                if row.get('holder_context') is not None:
                    bridge.exact_research_holder = (deepcopy(row['holder_context']),deepcopy(row['stock_reference']))
                    bridge.exact_research_scope = deepcopy(row['exact_research_scope'])
            plan_receipt = dict(contract=CONTRACT,mode=cfg['mode'],through_stage=cfg['through_stage'],
                child_binding=child.binding(),model_plan=plan.to_dict(),model_runtime=str(runtime),
                max_model_calls=maximum,campaign_max_model_calls=campaign_maximum,
                first_attempt_slots=len(plan.slots),source_cutoff=row['proof']['cutoff'],
                new_financial_calls=0,operating_database_connections=0,old_model_acceptances_inherited=0,
                original_model_plan_sha256=row['proof']['original_plan_sha256'],
                execution_profile=plan.execution_profile,candidate=cfg['candidate'],NO_SEND=True)
            if cfg.get('first_attempt_cap') is not None:
                plan_receipt.update(approved_first_attempt_cap=cfg['first_attempt_cap'],
                    first_attempt_stages=_first_attempt_prefix(cfg, plan), retry_allowed=False)
            if resume is not None:
                plan_receipt['quality_resume'] = resume.proof
                plan_receipt['planned_retained_model_acceptances'] = resume.proof['retained_count']
                plan_receipt['new_first_attempt_slots'] = len(plan.slots)-resume.proof['retained_count']
            durable_json(output/'comparison-plan.json',plan_receipt,exclusive=True)
            _require(_git_identity() == cfg['candidate'] and _pin(configuration) == configuration_sha256
                     and _pin(cfg['regular_configuration']) == cfg['regular_configuration_sha256'],
                     'configuration_changed_before_dispatch')
            result = await run_prepared_research(bridge,root=output/'results/unified-snapshot-runs',enabled=True,
                split_model_timing=True,local_output_rejection=False,stop_after_stage=cfg['through_stage'])
            if result['status'] in (TERMINAL,PARTIAL):
                ledger.rendered_market(child,result)
            elif result['status'] != 'QUALITY_STAGE_COMPLETE_NO_SEND':
                ledger.stop('QUALITY_COMPARISON_FAILED_NO_AUTOMATIC_REPLAY')
            _require(_git_identity() == cfg['candidate'], 'candidate_code_changed_during_execution')
            state = ledger.state()
            _require(state['http_total'] == state['db_connection_attempts'] == 0, 'model_only_boundary_violated')
            if cfg.get('first_attempt_cap') is not None and result['status'] == 'QUALITY_STAGE_COMPLETE_NO_SEND':
                _require(state['model_total'] == cfg['first_attempt_cap'], 'bounded_comparison_incomplete')
    except BaseException as observed_error:
        error = observed_error
        if ledger is not None:
            try:
                ledger.stop('QUALITY_COMPARISON_FAILED_NO_AUTOMATIC_REPLAY')
            except (OSError,ValueError,KeyError,TypeError):
                pass  # The original exception and accounting UNOBSERVED remain visible.
    accounting = _cleanup_observation(ledger,bridge)
    if error is None and (accounting['ledger_observation'] != 'OBSERVED'
            or accounting['pending'] is not None or accounting['runtime_pending'] is not None
            or accounting['worker_cleanup'] == 'UNCONFIRMED'):
        error = ValueError('quality_comparison_cleanup_or_accounting_unconfirmed')
    durable_json(output/'runtime-finish.json',dict(contract=CONTRACT,accounting=accounting,
        engine_status=result.get('status') if result is not None else None,
        error_type=type(error).__name__ if error is not None else None,
        error=str(error)[:2000] if error is not None else None,NO_SEND=True),exclusive=True)
    return dict(result=result,error=error,accounting=accounting,selected_subjects=selected,
                execution_profile=profile,resume=resume)
