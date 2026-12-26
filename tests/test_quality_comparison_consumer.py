"""Exact wrapper shape from prior Mac definition; no real processes or calls."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import plistlib

import pytest

from app.services.quality_comparison_consumer import verify_consumer_binding


def pin(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def path(value):
    p = Path(value)
    if not p.is_absolute() or any(x.is_symlink() for x in (p, *p.parents)):
        raise ValueError('unsafe path')
    return p


def fixture(tmp_path, direct=False):
    source = tmp_path / 'MCP source'
    source.mkdir()
    python = str(tmp_path / 'MCP python/bin/python')
    script = tmp_path / 'cutover integrated.py'
    script.write_text('# wrapper\n')
    resolver = tmp_path / 'existing resolver.py'
    resolver.write_text('# mapping\n')
    plist = tmp_path / 'local.consumer.plist'
    policy, lease = str(tmp_path / 'Host Policy.json'), str(tmp_path / 'pair.lease')
    root, catalog = str(tmp_path / 'job root'), str(tmp_path / 'Base Catalog.json')
    argv = [python, '-B', str(script), 'consumer', '--serve', '--shared-lease', lease,
            '--policy', policy, '--policy-sha256', 'a'*64]
    if direct:
        argv += ['--job-root', root, '--base-catalog', catalog, '--base-catalog-sha256', 'b'*64]
    command = (' '.join(argv) + '\n').encode()
    plist.write_bytes(plistlib.dumps(dict(Label='local.consumer', WorkingDirectory=str(source), ProgramArguments=argv)))
    expected = dict(pid=46309, command_sha256=sha256(command).hexdigest(), shared_lease_path=lease,
                    policy_path=policy, policy_sha256='a'*64, job_root=root, base_catalog=catalog,
                    base_catalog_sha256='b'*64)
    wrapper = dict(contract='tm-consumer-runtime-observation-v1', **expected,
                   consumer_definition=dict(path=str(plist), sha256=pin(plist)),
                   wrapper_files=[dict(path=str(p), sha256=pin(p)) for p in (script,resolver)])
    args = dict(expected=expected, source=source, python=python, wrapper=None if direct else wrapper,
                pin=pin, plain_path=path)
    return command, args, script, resolver, plist


def test_direct_route_unchanged(tmp_path):
    command, args, *_ = fixture(tmp_path, direct=True)
    assert verify_consumer_binding(command, **args) is None


def test_wrapper_route(tmp_path):
    command, args, *_ = fixture(tmp_path)
    assert verify_consumer_binding(command, **args) == args['wrapper']


@pytest.mark.parametrize('drift', [None, 'foreign_launcher', 'extra_argument'])
def test_framework_launcher_requires_same_version_and_exact_tail(tmp_path, drift):
    command, args, *_ = fixture(tmp_path)
    version = tmp_path / 'Python.framework/Versions/3.11'
    target = version / 'bin/python3.11'
    target.parent.mkdir(parents=True)
    target.touch()
    python = Path(args['python'])
    python.parent.mkdir(parents=True)
    python.symlink_to(target)
    launcher = version / 'Resources/Python.app/Contents/MacOS/Python'
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    if drift == 'foreign_launcher':
        launcher = tmp_path / 'Python.framework/Versions/3.12' / launcher.relative_to(version)
        launcher.parent.mkdir(parents=True)
        launcher.touch()
    command = str(launcher).encode() + command[len(str(python)):]
    if drift == 'extra_argument':
        command = command.rstrip() + b' --unobserved\n'
    args['expected']['command_sha256'] = sha256(command).hexdigest()
    args['wrapper']['command_sha256'] = args['expected']['command_sha256']
    if drift is None:
        assert verify_consumer_binding(command, **args) == args['wrapper']
    else:
        with pytest.raises(ValueError, match='consumer_wrapper_live_command_mismatch'):
            verify_consumer_binding(command, **args)


@pytest.mark.parametrize('field', ['pid', 'command_sha256', 'shared_lease_path', 'policy_path',
                                    'policy_sha256', 'job_root', 'base_catalog', 'base_catalog_sha256'])
def test_wrong_wrapper_binding_denied(tmp_path, field):
    command, args, *_ = fixture(tmp_path)
    args['wrapper'][field] = 'different'
    with pytest.raises(ValueError, match='consumer_wrapper_binding_mismatch'):
        verify_consumer_binding(command, **args)


def test_missing_readback_denied(tmp_path):
    command, args, *_ = fixture(tmp_path)
    args['wrapper'] = None
    with pytest.raises(ValueError, match='consumer_wrapper_readback_required'):
        verify_consumer_binding(command, **args)


def test_changed_wrapper_dependency_denied(tmp_path):
    command, args, _, resolver, _ = fixture(tmp_path)
    resolver.write_text('# changed\n')
    with pytest.raises(ValueError, match='consumer_wrapper_mapping_changed'):
        verify_consumer_binding(command, **args)


def test_unbound_wrapper_entry_denied(tmp_path):
    command, args, *_ = fixture(tmp_path)
    args['wrapper']['wrapper_files'].pop(0)
    with pytest.raises(ValueError, match='consumer_wrapper_entry_not_bound'):
        verify_consumer_binding(command, **args)


def test_changed_definition_denied(tmp_path):
    command, args, _, _, plist = fixture(tmp_path)
    data = plistlib.loads(plist.read_bytes())
    data['WorkingDirectory'] = '/other'
    plist.write_bytes(plistlib.dumps(data))
    with pytest.raises(ValueError, match='consumer_wrapper_definition_changed'):
        verify_consumer_binding(command, **args)


def test_live_wrapper_command_drift_denied(tmp_path):
    command, args, *_ = fixture(tmp_path)
    command = command.replace(b'cutover integrated.py', b'other.py')
    args['expected']['command_sha256'] = sha256(command).hexdigest()
    args['wrapper']['command_sha256'] = args['expected']['command_sha256']
    with pytest.raises(ValueError, match='consumer_wrapper_live_command_mismatch'):
        verify_consumer_binding(command, **args)


def test_wrong_direct_args_cannot_fall_back_to_wrapper(tmp_path):
    command, args, *_ = fixture(tmp_path, direct=True)
    command = command.replace(b'job root', b'wrong root')
    args['expected']['command_sha256'] = sha256(command).hexdigest()
    with pytest.raises(ValueError, match='consumer_actual_arguments_mismatch'):
        verify_consumer_binding(command, **args)


def test_wrong_common_args_denied(tmp_path):
    command, args, *_ = fixture(tmp_path)
    command = command.replace(b'pair.lease', b'wrong.lease')
    args['expected']['command_sha256'] = sha256(command).hexdigest()
    with pytest.raises(ValueError, match='consumer_actual_arguments_mismatch'):
        verify_consumer_binding(command, **args)


def guarded_fixture(tmp_path):
    """Model the observed launchd check <scope> <sha> -- Consumer shape."""
    command, args, script, resolver, plist = fixture(tmp_path)
    guard = tmp_path / 'guard checkout' / 'scripts' / 'kiwoom_lane_host_startup.py'
    guard.parent.mkdir(parents=True)
    guard.write_text('# synthetic pinned startup guard; must never execute\n')
    declaration = tmp_path / 'private scope.json'
    declaration.write_text('{"contract":"synthetic-private-scope"}\n')
    declaration.chmod(0o600)
    spec = plistlib.loads(plist.read_bytes())
    # Prefix may have its own interpreter; the tail must still match MCP python.
    prefix = [str(tmp_path / 'guard python/bin/python'), '-B', str(guard), 'check',
              str(declaration), pin(declaration), '--']
    spec['ProgramArguments'] = prefix + spec['ProgramArguments']
    plist.write_bytes(plistlib.dumps(spec))
    args['wrapper']['consumer_definition']['sha256'] = pin(plist)
    args['wrapper']['wrapper_files'].append(dict(path=str(guard), sha256=pin(guard)))
    return command, args, plist, guard, declaration


def repin_definition(plist, args, mutate):
    spec = plistlib.loads(plist.read_bytes())
    mutate(spec['ProgramArguments'])
    plist.write_bytes(plistlib.dumps(spec))
    args['wrapper']['consumer_definition']['sha256'] = pin(plist)


def test_guarded_wrapper_matches_exact_tail_and_rechecks(tmp_path):
    command, args, *_ = guarded_fixture(tmp_path)
    assert verify_consumer_binding(command, **args) == args['wrapper']
    # The same verifier is called again in _queue_idle under existing lease.
    assert verify_consumer_binding(command, **args) == args['wrapper']


@pytest.mark.parametrize('which', ['role', 'script', 'separator', 'pin', 'python_flag', 'relative_python'])
def test_guarded_wrapper_rejects_noncanonical_prefix_even_if_plist_repinned(tmp_path, which):
    command, args, plist, *_ = guarded_fixture(tmp_path)
    index, value = {'role':(3,'owner'), 'script':(2,str(tmp_path/'other_guard.py')),
                    'separator':(6,'---'), 'pin':(5,'a'*63), 'python_flag':(1,'-I'),
                    'relative_python':(0,'python')}[which]
    repin_definition(plist, args, lambda argv: argv.__setitem__(index,value))
    with pytest.raises(ValueError, match='consumer_wrapper_(guard_prefix|definition)_mismatch'):
        verify_consumer_binding(command, **args)


@pytest.mark.parametrize('drift', ['guard_bytes', 'guard_unbound', 'scope_bytes', 'scope_mode',
                                  'scope_symlink', 'scope_hardlink', 'scope_pin', 'plist_bytes',
                                  'tail_entry', 'tail_python', 'tail_extra_flag', 'tail_policy'])
def test_guarded_wrapper_rejects_changed_pin_or_live_tail(tmp_path, drift):
    command, args, plist, guard, declaration = guarded_fixture(tmp_path)
    if drift == 'guard_bytes':
        guard.write_text('# changed\n')
        reason = 'consumer_wrapper_mapping_changed'
    elif drift == 'guard_unbound':
        args['wrapper']['wrapper_files'].pop()
        reason = 'consumer_wrapper_guard_not_bound'
    elif drift == 'scope_bytes':
        declaration.write_text('# changed\n')
        reason = 'consumer_wrapper_guard_declaration_changed'
    elif drift == 'scope_mode':
        declaration.chmod(0o644)
        reason = 'consumer_wrapper_guard_declaration_changed'
    elif drift == 'scope_symlink':
        other = tmp_path/'other scope.json'
        declaration.rename(other)
        declaration.symlink_to(other)
        reason = 'unsafe path'
    elif drift == 'scope_hardlink':
        (tmp_path/'other scope.json').hardlink_to(declaration)
        reason = 'consumer_wrapper_guard_declaration_changed'
    elif drift == 'scope_pin':
        repin_definition(plist,args,lambda argv: argv.__setitem__(5,'f'*64))
        reason = 'consumer_wrapper_guard_declaration_changed'
    elif drift == 'plist_bytes':
        plist.write_bytes(plist.read_bytes()+b'\n')
        reason = 'consumer_wrapper_definition_changed'
    elif drift == 'tail_entry':
        repin_definition(plist,args,lambda argv: argv.__setitem__(9,str(tmp_path/'other consumer.py')))
        reason = 'consumer_wrapper_live_command_mismatch'
    elif drift == 'tail_python':
        repin_definition(plist,args,lambda argv: argv.__setitem__(7,str(tmp_path/'other python')))
        reason = 'consumer_wrapper_definition_mismatch'
    elif drift == 'tail_extra_flag':
        repin_definition(plist,args,lambda argv: argv.append('--other'))
        reason = 'consumer_wrapper_live_command_mismatch'
    else:
        repin_definition(plist,args,lambda argv: argv.__setitem__(argv.index('--policy')+1,str(tmp_path/'other policy')))
        reason = 'consumer_wrapper_live_command_mismatch'
    with pytest.raises(ValueError, match=reason):
        verify_consumer_binding(command, **args)


def test_guarded_framework_tail_preserves_existing_shim_rule(tmp_path):
    command, args, *_ = guarded_fixture(tmp_path)
    version = tmp_path / 'Python.framework/Versions/3.11'
    target = version / 'bin/python3.11'
    target.parent.mkdir(parents=True)
    target.touch()
    python = Path(args['python'])
    python.parent.mkdir(parents=True)
    python.symlink_to(target)
    launcher = version / 'Resources/Python.app/Contents/MacOS/Python'
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    command = str(launcher).encode() + command[len(str(python)):]
    args['expected']['command_sha256'] = sha256(command).hexdigest()
    args['wrapper']['command_sha256'] = args['expected']['command_sha256']
    assert verify_consumer_binding(command, **args) == args['wrapper']
