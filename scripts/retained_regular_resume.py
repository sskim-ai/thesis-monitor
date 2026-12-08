#!/usr/bin/env python3
"""Explicit offline prepare / bounded Mac continuation. Never a scheduled retry."""
import argparse
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services.retained_regular_resume import prepare_manifest, execute_retained_regular


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode',required=True)
    prepare = modes.add_parser('prepare',help='Verify unmasked originals and write a hash-pinned plan; no model or finance calls')
    prepare.add_argument('--original-run',required=True)
    prepare.add_argument('--original-runtime',required=True)
    prepare.add_argument('--output',required=True)
    execute = modes.add_parser('execute',help='Use a separate private local config and current shared schedule protection')
    execute.add_argument('--configuration',required=True)
    execute.add_argument('--configuration-sha256',required=True)
    args = parser.parse_args()
    if args.mode == 'prepare':
        result = prepare_manifest(original_run=args.original_run,original_runtime=args.original_runtime,output=args.output)
        print(json.dumps({key:result[key] for key in ('contract','origin_sha256','source_file_count','new_financial_calls','new_model_calls','NO_SEND')}))
    else:
        result = asyncio.run(execute_retained_regular(args.configuration,
            expected_configuration_sha256=args.configuration_sha256))
        print(json.dumps(dict(status=result['status'],retained_resume=result.get('retained_resume'),NO_SEND=True)))


if __name__ == '__main__':
    main()
