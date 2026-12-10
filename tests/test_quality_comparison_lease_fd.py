"""Exercise the actual lease handoff, not a mocked fd or a new lock."""
from pathlib import Path
import fcntl
import os
import subprocess
import sys

import pytest

from app.jobs.unified_market_snapshot import _local_lock
from app.services.exact_research_lease import (
    LEASE_ENV, exact_research_spawn_options, inherited_schedule_lease,
)


def assert_busy(path):
    with pytest.raises(BlockingIOError):
        with _local_lock(path, existing=True):
            pytest.fail('second acquisition succeeded')


def test_same_real_fd_reaches_inherited_scope(tmp_path):
    path = tmp_path.resolve() / 'pair.lease'
    path.touch(mode=0o600)
    original = path.stat()
    with _local_lock(path, existing=True) as fd:
        assert type(fd) is int and fd >= 3
        assert (os.fstat(fd).st_dev, os.fstat(fd).st_ino) == (original.st_dev, original.st_ino)
        with inherited_schedule_lease(fd, path):
            env = {}
            assert exact_research_spawn_options(env) == {'pass_fds': (fd,)}
            assert env[LEASE_ENV] == str(fd)
            assert_busy(path)
        assert exact_research_spawn_options() == {}
        assert_busy(path)
    with _local_lock(path, existing=True) as fd:
        assert type(fd) is int
    assert path.stat().st_ino == original.st_ino


def test_existing_only_does_not_create_lease(tmp_path):
    path = tmp_path.resolve() / 'missing.lease'
    with pytest.raises(FileNotFoundError):
        with _local_lock(path, existing=True):
            pytest.fail('missing lease acquired')
    assert not path.exists()


def test_real_lease_released_on_preflight_failure(tmp_path):
    path = tmp_path.resolve() / 'pair.lease'
    path.touch(mode=0o600)
    with pytest.raises(RuntimeError, match='synthetic source denial'):
        with _local_lock(path, existing=True) as fd, inherited_schedule_lease(fd, path):
            assert_busy(path)
            raise RuntimeError('synthetic source denial')
    assert exact_research_spawn_options() == {}
    with _local_lock(path, existing=True) as fd:
        assert type(fd) is int


def test_wrong_inode_cannot_be_inherited(tmp_path):
    path = tmp_path.resolve() / 'pair.lease'
    other = path.with_name('other.lease')
    for p in (path, other):
        p.touch(mode=0o600)
    with _local_lock(other, existing=True) as fd:
        with pytest.raises(ValueError, match='exact_research_schedule_lease_identity_mismatch'):
            with inherited_schedule_lease(fd, path):
                pytest.fail('wrong inode accepted')


def test_worker_inherits_same_open_description_until_exit(tmp_path):
    path = tmp_path.resolve() / 'pair.lease'
    path.touch(mode=0o600)
    child = None
    code = ('import fcntl, os, sys; fd=int(sys.argv[1]); '
            'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); '
            'sys.stdin.buffer.read(1)')
    try:
        with _local_lock(path, existing=True) as fd, inherited_schedule_lease(fd, path):
            child = subprocess.Popen([sys.executable, '-I', '-c', code, str(fd)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                **exact_research_spawn_options())
            assert_busy(path)
        # The parent closed its descriptor, but the child still owns the same
        # open file description. Do not explicitly unlock it in the parent.
        assert_busy(path)
        _, stderr = child.communicate(b'x', timeout=10)
        assert child.returncode == 0, stderr.decode(errors='replace')
        with _local_lock(path, existing=True) as fd:
            assert type(fd) is int
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.communicate(timeout=10)
