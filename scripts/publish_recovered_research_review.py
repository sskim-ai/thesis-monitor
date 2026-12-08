"""Make an already recovered, locally verified NO_SEND review readable by exact reference."""
from argparse import ArgumentParser
import json
from pathlib import Path
import sys

from app.services.recovered_research_result import publish_recovered_review


def _offline(event, args):
    if event.startswith(('socket.', 'subprocess.', 'sqlite3.connect', 'os.system', 'os.posix_spawn')):
        raise RuntimeError('recovered_review_external_io_forbidden')


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--job-root', type=Path, required=True)
    parser.add_argument('--request-id', required=True)
    parser.add_argument('--recovery-file', type=Path, required=True)
    parser.add_argument('--expected-recovery-sha256', required=True)
    args = parser.parse_args()
    if not args.job_root.is_absolute() or not args.recovery_file.is_absolute():
        parser.error('absolute_local_paths_required')
    sys.dont_write_bytecode = True
    sys.addaudithook(_offline)
    print(json.dumps(publish_recovered_review(args.job_root, request_id=args.request_id,
        recovery_file=args.recovery_file, expected_recovery_sha256=args.expected_recovery_sha256)))


if __name__ == '__main__':
    main()
