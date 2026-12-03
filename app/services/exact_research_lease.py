"""Pass the approved existing schedule lease through exact-research descendants."""

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import os
from pathlib import Path
import stat


LEASE_ENV = 'THESIS_MONITOR_EXACT_RESEARCH_LEASE_FD'
_leased_fd = ContextVar('exact_research_schedule_lease', default=None)


@contextmanager
def inherited_schedule_lease(fd, path):
    path = Path(path)
    if (type(fd) is not int or fd < 3 or not path.is_absolute()
            or any(p.is_symlink() for p in (path, *path.parents))):
        raise ValueError('exact_research_existing_schedule_lease_required')
    expected, supplied = path.stat(), os.fstat(fd)
    if (not stat.S_ISREG(expected.st_mode) or expected.st_uid != os.getuid() or expected.st_nlink != 1
            or (expected.st_dev, expected.st_ino) != (supplied.st_dev, supplied.st_ino)):
        raise ValueError('exact_research_schedule_lease_identity_mismatch')
    probe = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # The same inherited open file description must be the lock owner.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            raise ValueError('exact_research_inherited_schedule_lease_unlocked')
    finally:
        os.close(probe)
    token = _leased_fd.set(fd)
    try:
        yield
    finally:
        _leased_fd.reset(token)


def exact_research_spawn_options(env=None):
    fd = _leased_fd.get()
    if fd is None:
        return {}
    if env is not None:
        env[LEASE_ENV] = str(fd)
    return {'pass_fds': (fd,)}


def native_model_lease_options():
    inherited = os.environ.get(LEASE_ENV)
    if inherited is None:
        return {}
    fd = int(inherited)
    declared = os.fstat(fd)
    if fd < 3 or not stat.S_ISREG(declared.st_mode) or declared.st_uid != os.getuid():
        raise ValueError('exact_research_worker_schedule_lease_invalid')
    return {'pass_fds': (fd,)}
