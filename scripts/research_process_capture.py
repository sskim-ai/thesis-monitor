"""Bounded private stderr and an observed child exit, without model retries."""

from datetime import datetime, timezone
from hashlib import sha256
import subprocess
from threading import Thread


STDERR_LIMIT = 60 * 1024
_HEAD = STDERR_LIMIT // 3
_TAIL = STDERR_LIMIT - _HEAD


def capture_process(command, *, input_bytes, cwd, pass_fds):
    """Drain stderr while retaining at most 60 KiB; never log its contents."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, cwd=cwd, pass_fds=pass_fds, start_new_session=True)
    capture = dict(head=b'', tail=b'', total=0, digest=sha256(), error=None)

    def collect():
        try:
            while block := process.stderr.read(16384):
                capture['total'] += len(block)
                capture['digest'].update(block)
                missing = _HEAD - len(capture['head'])
                capture['head'] += block[:max(0, missing)]
                capture['tail'] = (capture['tail'] + block)[-_TAIL:]
        except Exception as error:
            capture['error'] = type(error).__name__
        finally:
            process.stderr.close()

    reader = Thread(target=collect, name='research-stderr-capture', daemon=True)
    reader.start()
    try:
        process.stdin.write(input_bytes)
        process.stdin.flush()
    except BrokenPipeError:
        # The exit receipt and stderr, rather than this write, explain an early
        # child refusal (for example failed policy verification).
        pass
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
    returncode = process.wait()
    reader.join(timeout=2)
    if reader.is_alive() or capture['error']:
        # An inherited stderr writer may still be alive. Do not certify a
        # settled execution from the direct child's return code alone.
        raise ValueError('common_research_stderr_stream_unsettled')
    size = capture['total']
    if size <= _HEAD:
        retained = capture['head']
    elif size <= STDERR_LIMIT:
        retained = capture['head'] + capture['tail'][-(size - _HEAD):]
    else:
        marker = b'\n[stderr middle omitted; full stream SHA-256 in exit receipt]\n'
        retained = capture['head'] + marker + capture['tail'][-(_TAIL - len(marker)):]
    return retained, dict(pid=process.pid, returncode=returncode,
        exited_at=datetime.now(timezone.utc).isoformat(), stderr_total_bytes=size,
        stderr_stream_sha256=capture['digest'].hexdigest(), stderr_truncated=size > STDERR_LIMIT)
