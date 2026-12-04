"""A real local Python child only; no financial, model, DB or network activity."""

from datetime import datetime, timezone
import os
import sys

import pytest

from app.services.dated_research_model import digest, encoded
from app.services.unified_run_artifacts import durable_bytes, durable_json
from scripts import common_research_execution as common
from scripts.research_process_capture import STDERR_LIMIT, capture_process


@pytest.mark.parametrize('size', [0, 10, 30000, STDERR_LIMIT, STDERR_LIMIT+10000])
def test_stderr_capture_is_bounded_and_hashes_the_complete_stream(tmp_path, size):
    source = "import sys; assert sys.stdin.buffer.read()==b'fixture'; sys.stderr.buffer.write(b'x'*int(sys.argv[1]))"
    stderr, receipt = capture_process([sys.executable, '-c', source, str(size)],
        input_bytes=b'fixture', cwd=tmp_path, pass_fds=())
    assert receipt['returncode'] == 0 and receipt['pid'] > 0
    assert receipt['stderr_total_bytes'] == size
    assert receipt['stderr_stream_sha256'] == digest(b'x'*size)
    assert receipt['stderr_truncated'] == (size > STDERR_LIMIT)
    assert len(stderr) <= STDERR_LIMIT
    if size <= STDERR_LIMIT:
        assert stderr == b'x'*size
    else:
        assert b'[stderr middle omitted' in stderr


def test_original_python_traceback_survives_child_failure(tmp_path):
    stderr, receipt = capture_process([sys.executable, '-c', "raise ValueError('synthetic_guard_code')"],
        input_bytes=b'', cwd=tmp_path, pass_fds=())
    assert receipt['returncode'] != 0
    assert b'Traceback' in stderr and b'ValueError: synthetic_guard_code' in stderr


def _receipts(root, transport, *, returncode=0):
    intent = dict(contract='tm-common-process-intent-v1', transport_sha256=digest(encoded(transport)),
                  started_at=datetime.now(timezone.utc).isoformat(), NO_SEND=True)
    durable_json(root/'COMMON_PROCESS_INTENT.json', intent, exclusive=True)
    stderr = b'' if not returncode else b'private original traceback'
    durable_bytes(root/'COMMON_PROCESS_STDERR.txt', stderr, exclusive=True)
    exit_receipt = dict(contract='tm-common-process-exit-v1', NO_SEND=True,
        intent_sha256=digest(encoded(intent)), returncode=returncode,
        stderr_retained_bytes=len(stderr), stderr_retained_sha256=digest(stderr))
    durable_json(root/'COMMON_PROCESS_EXIT.json', exit_receipt, exclusive=True)
    return exit_receipt


def test_process_failure_or_lost_exit_cannot_materialize_a_terminal(tmp_path):
    transport = {'synthetic':'transport'}
    _receipts(tmp_path, transport, returncode=1)
    with pytest.raises(ValueError, match='process_exit_unverified'):
        common._verify_process_completion(tmp_path, transport)
    (tmp_path/'COMMON_PROCESS_EXIT.json').unlink()
    with pytest.raises(FileNotFoundError):
        common._verify_process_completion(tmp_path, transport)


def test_verified_exit_preserves_legacy_and_empty_stderr_but_detects_drift(tmp_path):
    transport = {'synthetic':'transport'}
    common._verify_process_completion(tmp_path, transport)  # saved pre-change result compatibility
    _receipts(tmp_path, transport)
    common._verify_process_completion(tmp_path, transport)
    assert os.stat(tmp_path/'COMMON_PROCESS_STDERR.txt').st_mode & 0o077 == 0
    durable_bytes(tmp_path/'COMMON_PROCESS_STDERR.txt', b'changed')
    with pytest.raises(ValueError, match='process_stderr_changed'):
        common._verify_process_completion(tmp_path, transport)


def test_process_transport_binding_cannot_be_reused_for_another_request(tmp_path):
    _receipts(tmp_path, {'request':'one'})
    with pytest.raises(ValueError, match='process_exit_unverified'):
        common._verify_process_completion(tmp_path, {'request':'two'})
