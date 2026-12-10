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
