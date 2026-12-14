"""Compare saved BG/KR presentation inputs without writing to their artifacts."""
from copy import deepcopy
from hashlib import sha256
import json
import argparse
from pathlib import Path
import socket
import sqlite3
import subprocess
from types import ModuleType

from app.services import economic_entry_review as entry
from app.services import economic_review_context as economic
from app.services import regular_summary_compact as summary


def forbidden(*args, **kwargs):
    raise AssertionError('retained display replay forbids external work')


def frozen_module(name, *, repo, baseline_ref):
    relative = 'app/services/' + name + '.py'
    raw = subprocess.check_output(['git', 'show', baseline_ref + ':' + relative], cwd=repo)
    module = ModuleType('frozen_' + name)
    exec(compile(raw, str(repo / relative) + '@' + baseline_ref, 'exec'), module.__dict__)
    return module, sha256(raw).hexdigest()


def cli_args(description, *, baseline=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('--retained-root', type=Path, required=True,
                        help='Read-only directory containing bg6/ and kr/ retained packages')
    parser.add_argument('--output', type=Path, required=True,
                        help='New audit JSON path outside the retained directory')
    if baseline:
        parser.add_argument('--baseline-ref', required=True,
                            help='Existing local baseline Git commit/ref; never fetched')
    args = parser.parse_args()
    args.retained_root = args.retained_root.resolve(strict=True)
    if not args.retained_root.is_dir():
        parser.error('--retained-root must be a directory')
    args.output = args.output.resolve()
    if args.output == args.retained_root or args.retained_root in args.output.parents:
        parser.error('--output must be outside the read-only retained directory')
    if args.output.exists():
        parser.error('--output already exists; choose a new path to preserve prior results')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    return args


def main():
    args = cli_args('Compare retained method presentation and diagnostics', baseline=True)
    repo = Path(__file__).resolve().parents[1]
    socket.socket.connect = forbidden
    sqlite3.connect = forbidden
    old_summary, summary_sha = frozen_module('regular_summary_compact', repo=repo, baseline_ref=args.baseline_ref)
    old_economic, economic_sha = frozen_module('economic_review_context', repo=repo, baseline_ref=args.baseline_ref)
    old_entry, entry_sha = frozen_module('economic_entry_review', repo=repo, baseline_ref=args.baseline_ref)
    results = dict(baseline_snapshot_commit=args.baseline_ref, external_work=False,
        modified_originals=False, scope='FROZEN_PRESENTATION_AND_DIAGNOSTICS_ONLY',
        does_not_prove_new_model_quality=True, does_not_reaccept_saved_response=True,
        baseline_module_sha256=dict(regular_summary_compact=summary_sha,
            economic_review_context=economic_sha, economic_entry_review=entry_sha),
        presentation=[], quote_diagnostics=[], prompt_baselines=[])

    for cohort in ('bg6', 'kr'):
        directory = args.retained_root / cohort
        for path in sorted(directory.rglob('response.json')):
            if path.parent.name != 'render':
                continue
            raw = path.read_bytes()
            for item in json.loads(raw)['output']['messages']:
                row = item.get('summary_row') or item.get('report_row')
                if not row:
                    continue
                original = deepcopy(row)
                comparisons = {}
                for function in ('_method_line', '_method_reviews', '_independent_method_lines', '_methods_v7'):
                    before = getattr(old_summary, function)(row)
                    after = getattr(summary, function)(row)
                    assert before == after, (cohort, row['ticker'], function)
                    comparisons[function] = sha256(json.dumps(after, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                value = row.get('economic_method')
                if value:
                    assert old_entry.reinvestment_assumption_review(value) == entry.reinvestment_assumption_review(value)
                    assert old_entry.owned_presentation_lines(value) == entry.owned_presentation_lines(value)
                assert original == row
                results['presentation'].append(dict(cohort=cohort, ticker=row['ticker'],
                    source=str(path.relative_to(directory)), source_sha256=sha256(raw).hexdigest(),
                    comparison_sha256=comparisons, exact_equal=True))
            assert path.read_bytes() == raw

        for path in sorted(directory.rglob('derived-request.json')):
            raw = path.read_bytes()
            semantic = json.loads(raw)['semantic_input']
            bundle = semantic.get('valuation_method_owner') or {}
            inputs = bundle.get('inputs')
            if not inputs or not inputs.get('economic_review_context'):
                continue
            arguments = (inputs['subject'], inputs['denominators'], inputs['current_prices'],
                         inputs['economic_review_context']['chart_reference'])
            before = old_economic.quote_diagnostics(*arguments)
            after = economic.quote_diagnostics(*arguments)
            assert before == after
            assert path.read_bytes() == raw
            results['quote_diagnostics'].append(dict(cohort=cohort, ticker=semantic['ticker'],
                source=str(path.relative_to(directory)), source_sha256=sha256(raw).hexdigest(),
                rows=len(after), exact_equal=True))

        for path in sorted(directory.rglob('prompt.txt')):
            # Canonical request copies are authoritative; runtime duplicates are omitted.
            if '/canonical/sealed/requests/' not in str(path):
                continue
            raw = path.read_bytes()
            prefix, context = raw.rsplit(b'\nFROZEN_CONTEXT:\n', 1)
            results['prompt_baselines'].append(dict(cohort=cohort,
                source=str(path.relative_to(directory)), prompt_sha256=sha256(raw).hexdigest(),
                prompt_bytes=len(raw), instruction_bytes=len(prefix), frozen_context_bytes=len(context),
                design_limit_bytes=512*1024, design_headroom_bytes=512*1024-len(raw),
                existing_kr_us_transport_limit_bytes=640*1024, candidate_prompt=False))

    results['counts'] = dict(presentation_rows=len(results['presentation']),
        quote_inputs=len(results['quote_diagnostics']), prompt_baselines=len(results['prompt_baselines']))
    output = args.output
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(results['counts'], sort_keys=True))


if __name__ == '__main__':
    main()
