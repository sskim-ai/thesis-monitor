"""Observe direct or installed-wrapper Consumer bindings; grant no authority."""
from hashlib import sha256
import os
from pathlib import Path
import plistlib
import re
import stat


def _require(ok, reason):
    if not ok:
        raise ValueError('quality_comparison_' + reason)


def _flag(command, flag):
    return re.search(rb'(?:^|\s)' + re.escape(flag.encode()) + rb'(?=\s|$)', command) is not None


def _pair(command, flag, value):
    # macOS ps prints argv as text; retain spaces within known absolute paths.
    pattern = (rb'(?:^|\s)' + re.escape(flag.encode()) + rb' ' +
               re.escape(str(value).encode()) + rb'(?=\s--|\s*$)')
    return re.search(pattern, command) is not None


def _same_wrapper_command(command, argv):
    actual = command.strip()
    if actual == ' '.join(argv).encode():
        return True
    # The macOS framework shim can exec its app binary without changing argv[1:].
    try:
        interpreter = Path(argv[0]).resolve(strict=True)
        version = interpreter.parent.parent
        if (interpreter.parent.name != 'bin' or version.parent.name != 'Versions'
                or version.parent.parent.name != 'Python.framework'
                or interpreter.name != 'python' + version.name):
            return False
        launcher = version / 'Resources/Python.app/Contents/MacOS/Python'
        return launcher.is_file() and actual == ' '.join([str(launcher), *argv[1:]]).encode()
    except (OSError, RuntimeError):
        return False


def verify_consumer_binding(command, *, expected, source, python, wrapper, pin, plain_path):
    """Use real process args, or the existing operator's resolved wrapper readback.

    The wrapper readback must be derived from its actual installed queue resolver,
    not from trial configuration. It is local observation, not a dispatch grant.
    Recheck the same live process, installed definition and mapping dependencies.
    """
    common = {'--policy': expected['policy_path'], '--policy-sha256': expected['policy_sha256'],
              '--shared-lease': expected['shared_lease_path']}
    direct = {'--job-root': expected['job_root'], '--base-catalog': expected['base_catalog'],
              '--base-catalog-sha256': expected['base_catalog_sha256']}
    _require(bool(command.strip()) and sha256(command).hexdigest() == expected['command_sha256']
             and _flag(command, '--serve') and all(_pair(command, k, v) for k, v in common.items()),
             'consumer_actual_arguments_mismatch')
    if any(_flag(command, flag) for flag in direct):
        _require(all(_pair(command, k, v) for k, v in direct.items()),
                 'consumer_actual_arguments_mismatch')
        return None
    _require(isinstance(wrapper, dict), 'consumer_wrapper_readback_required')
    _require(wrapper.get('contract') == 'tm-consumer-runtime-observation-v1'
             and all(wrapper.get(k) == v for k, v in expected.items()),
             'consumer_wrapper_binding_mismatch')
    definition = wrapper.get('consumer_definition') or {}
    definition_path = plain_path(definition['path'])
    _require(pin(definition_path) == definition['sha256'], 'consumer_wrapper_definition_changed')
    spec = plistlib.loads(definition_path.read_bytes())
    _require(pin(definition_path) == definition['sha256'], 'consumer_wrapper_definition_changed')
    argv = spec.get('ProgramArguments')
    _require(isinstance(argv, list) and len(argv) >= 5 and all(isinstance(v, str) for v in argv)
             and spec.get('WorkingDirectory') == str(source)
             and definition_path.name == str(spec.get('Label')) + '.plist',
             'consumer_wrapper_definition_mismatch')
    # The installed Kiwoom check is a follower, not the Lane recovery owner.
    # Its execv replaces the prefix with the real Consumer argv. Observe the
    # exact pinned prefix and declaration without importing or executing it.
    guard = None
    if argv[3] == 'check':
        _require(len(argv) >= 12 and Path(argv[0]).is_absolute() and '..' not in Path(argv[0]).parts
                 and argv[1] == '-B' and argv[6] == '--'
                 and re.fullmatch(r'[0-9a-f]{64}', argv[5]) is not None,
                 'consumer_wrapper_guard_prefix_mismatch')
        guard = plain_path(argv[2])
        _require(guard.name == 'kiwoom_lane_host_startup.py', 'consumer_wrapper_guard_prefix_mismatch')
        declaration = plain_path(argv[4])
        info = declaration.stat()
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                 and not info.st_mode & 0o077 and info.st_nlink == 1
                 and pin(declaration) == argv[5], 'consumer_wrapper_guard_declaration_changed')
        argv = argv[7:]
    _require(len(argv) >= 5 and argv[:2] == [str(python), '-B'] and argv[3] == 'consumer',
             'consumer_wrapper_definition_mismatch')
    # Match the full installed Consumer tail, not just a script basename.
    _require(_same_wrapper_command(command, argv), 'consumer_wrapper_live_command_mismatch')
    _require(argv.count('--serve') == 1 and all(argv.count(k) == 1 and
             argv.index(k) + 1 < len(argv) and argv[argv.index(k) + 1] == str(v)
             for k, v in common.items()), 'consumer_wrapper_definition_mismatch')
    files = wrapper.get('wrapper_files')
    _require(isinstance(files, list) and bool(files), 'consumer_wrapper_files_required')
    paths = set()
    for item in files:
        path = plain_path(item['path'])
        _require(path not in paths and pin(path) == item['sha256'], 'consumer_wrapper_mapping_changed')
        paths.add(path)
    _require(plain_path(argv[2]) in paths, 'consumer_wrapper_entry_not_bound')
    if guard is not None:
        _require(guard in paths, 'consumer_wrapper_guard_not_bound')
    return wrapper
