"""Opt-in shortened regular one-shot. No fresh authority or financial port.
The installed calendar observer is extracted from the previously reviewed resume
preflight (including its venv invocation fix); no retained-source reuse here.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

MAX_SECONDS = 16200
CLEANUP_SECONDS = 30


def validate_deadline(scheduled, requested):
    if scheduled.utcoffset() is None or requested.utcoffset() is None:
        raise ValueError('one_shot_aware_deadline_required')
    if not scheduled < requested <= scheduled + timedelta(seconds=MAX_SECONDS):
        raise ValueError('one_shot_deadline_may_only_shorten')
    return requested


def effective_window(*, scheduled, requested, observed, now, market, model_seconds):
    """Reserve only the collection budget and an initial model/cleanup tail.
    Existing per-call admission and overall expiry remain authoritative.
    This is not a promise that the whole cohort will fit.
    """
    validate_deadline(scheduled, requested)
    start = datetime.fromisoformat(observed['starts_at'])
    end = datetime.fromisoformat(observed['ends_at'])
    boundary = datetime.fromisoformat(observed['boundary'])
    if (any(x.utcoffset() is None for x in (start,end,boundary,now))
            or not start <= now or not start <= boundary <= end + timedelta(seconds=CLEANUP_SECONDS)
            or end != requested or market not in ('kr','us')
            or type(model_seconds) is not int or model_seconds <= 0):
        raise ValueError('one_shot_boundary_observation_mismatch')
    # The installed calendar is inspected through the cleanup tail. Its
    # no-reservation sentinel is requested + cleanup, so an earlier operator
    # deadline remains exact; a real reservation still retains its full gap.
    # If the calendar was already blocked, do not consume the slot.
    deadline = min(requested, boundary - timedelta(seconds=CLEANUP_SECONDS))
    initial_budget = (1800 if market == 'us' else 600) + model_seconds + 30 + 1200 + 15
    if (deadline-now).total_seconds() < initial_budget:
        raise ValueError('one_shot_initial_safe_window_unavailable')
    return deadline


def _path(path):
    value = Path(path)
    if not value.is_absolute():
        raise ValueError('one_shot_absolute_path_required')
    if '..' in value.parts or any(p.is_symlink() for p in (value, *value.parents)):
        raise ValueError('one_shot_nonsymlink_original_required')
    return value

def _raw(path):
    path = _path(path)
    before = path.stat()
    if not path.is_file():
        raise ValueError('one_shot_original_file_required')
    value = path.read_bytes()
    after = path.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError('one_shot_original_changed_during_read')
    return value

def _json(path):
    return json.loads(_raw(path))

def _pin(path):
    return sha256(_raw(path)).hexdigest()

def _require(ok, reason):
    if not ok:
        raise ValueError('one_shot_' + reason)

def _private_config(path):
    path = _path(path)
    info = path.stat()
    _require(info.st_uid == os.getuid() and info.st_mode & 0o077 == 0 and info.st_size < 65536,
             'private_operator_configuration_required')
    return _json(path)

def _schedule_python(value):
    """Interpreter-only exception: retain the installed venv invocation path.

    Original evidence, policy, configuration and output paths still use _path.
    A venv bin/python symlink must not be invoked via its resolved base binary:
    Python discovers pyvenv.cfg from the invocation path. Record the actual
    link, target and venv config so replacement during the check fails closed.
    """
    python = Path(value)
    _require(python.is_absolute() and '..' not in python.parts,
             'schedule_python_absolute_path_required')
    _path(python.parent)
    if not python.is_symlink():
        return _path(python), None
    _require(python.parent.name == 'bin', 'schedule_python_venv_link_required')
    root = python.parent.parent
    venv_cfg = _path(root/'pyvenv.cfg')
    try:
        before = python.lstat()
        link = os.readlink(python)
        target = python.resolve(strict=True)
        _require(stat.S_ISREG(target.stat().st_mode) and os.access(target, os.X_OK),
                 'schedule_python_executable_target_required')
        _require(venv_cfg.is_file(), 'schedule_python_venv_config_required')
        proof = dict(invoked_path=str(python), resolved_path=str(target),
            venv_root=str(root), link=link,
            link_identity=[before.st_dev, before.st_ino, before.st_mtime_ns],
            executable_sha256=_pin(target), pyvenv_cfg_sha256=_pin(venv_cfg))
        after = python.lstat()
        _require(stat.S_ISLNK(after.st_mode) and
                 proof['link_identity'] == [after.st_dev, after.st_ino, after.st_mtime_ns]
                 and os.readlink(python) == link and python.resolve(strict=True) == target,
                 'schedule_python_link_changed')
    except (OSError, RuntimeError) as error:
        raise ValueError('one_shot_schedule_python_unverified') from error
    return python, proof

def observe_boundary(config, starts, ends, *, shared_lease):
    """Call the already installed MCP read-only calendar under its pinned code.

    No ad-hoc caller calendar can replace the installed policy. The operator
    pins both installed configuration bytes and its actual source checkout.
    """
    import subprocess
    expected = {'source','commit','python','policy','policy_sha256','module_sha256',
                'consumer_observation','consumer_observation_sha256'}
    _require(isinstance(config,dict) and set(config) == expected,'installed_schedule_binding_required')
    source, policy = (_path(config[k]) for k in ('source','policy'))
    python, python_proof = _schedule_python(config['python'])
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
    script = """
import json, sys
from datetime import datetime
from pathlib import Path
expected_root, expected_target = sys.argv[5:7]
runtime = None
if expected_root:
    root = Path(expected_root)
    if (Path(sys.prefix).resolve() != root or Path(sys.base_prefix).resolve() == root
            or Path(sys.executable).resolve() != Path(expected_target)):
        raise ValueError('one_shot_schedule_python_venv_mismatch')
    runtime = dict(prefix=str(Path(sys.prefix).resolve()),
                   base_prefix=str(Path(sys.base_prefix).resolve()),
                   executable_target=str(Path(sys.executable).resolve()))
sys.path.insert(0, sys.argv[1])
from app.services.research_schedule_priority import protected_boundary, with_us_listing_master_reservation
p = json.loads(Path(sys.argv[2]).read_bytes())
s = datetime.fromisoformat(sys.argv[3]); e = datetime.fromisoformat(sys.argv[4])
if with_us_listing_master_reservation(p) != p:
    raise ValueError('one_shot_installed_master_reservation_missing')
print(json.dumps(dict(boundary=protected_boundary(p, starts=s, ends=e).isoformat(), runtime=runtime)))
"""
    # Invoke the reviewed venv name, NOT the resolved base interpreter.
    # Preserve the installed policy, clean commit, live process and lock guards.
    root, target = ((python_proof['venv_root'], python_proof['resolved_path'])
                    if python_proof else ('', ''))
    # protected_boundary returns its query end when nothing is reserved.
    # Look through the existing cleanup tail to distinguish that sentinel
    # from an actual reservation at (or just after) the requested deadline.
    # This only widens the read-only observation, never the execution window.
    inspection_end = ends + timedelta(seconds=CLEANUP_SECONDS)
    result = subprocess.run([str(python),'-IB','-c',script,str(source),str(policy),
                             starts.isoformat(),inspection_end.isoformat(),root,target],
        capture_output=True,text=True,check=True,timeout=20,
        env={'PATH':'/usr/bin:/bin','HOME':str(Path.home())})
    observed = json.loads(result.stdout)
    if python_proof is not None:
        _require(_schedule_python(config['python']) == (python, python_proof),
                 'schedule_python_binding_changed')
        runtime = observed.get('runtime')
        _require(isinstance(runtime, dict) and runtime.get('prefix') == root
                 and isinstance(runtime.get('base_prefix'), str) and runtime['base_prefix'] != root
                 and runtime.get('executable_target') == target, 'schedule_python_venv_mismatch')
    _require(_pin(module) == config['module_sha256'] and _pin(policy) == config['policy_sha256']
             and _pin(observation_path) == config['consumer_observation_sha256'],
             'installed_schedule_changed_during_check')
    boundary = datetime.fromisoformat(observed['boundary'])
    _require(boundary.utcoffset() is not None and starts <= boundary <= inspection_end,'installed_schedule_window_blocked')
    receipt = dict(policy_sha256=config['policy_sha256'],module_sha256=config['module_sha256'],
        commit=head,consumer_observation_sha256=config['consumer_observation_sha256'],
        starts_at=starts.isoformat(),ends_at=ends.isoformat(),boundary=observed['boundary'])
    if python_proof is not None:
        receipt['schedule_python'] = dict(python_proof, runtime=runtime)
    return receipt
