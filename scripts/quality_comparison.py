#!/usr/bin/env python3
"""Inspect, render or explicitly run an isolated preserved-Source comparison."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import quality_comparison_run as run
from app.services.unified_run_artifacts import durable_json


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='action', required=True)
    audit = sub.add_parser('audit-export', help='Verify the review ZIP export; never a live Source grant')
    audit.add_argument('--export-root', required=True)
    audit.add_argument('--run', choices=('KR_REGULAR','US_REGULAR','SAMSUNG_SDI'))
    audit.add_argument('--output', required=True)
    inspect = sub.add_parser('inspect', help='Read the unmasked Mac originals and write an inspection manifest')
    for name in ('original-run','original-runtime','output'):
        inspect.add_argument('--'+name, required=True)
    for name in ('snapshot','request-path','stock-receipt','common-transport'):
        inspect.add_argument('--'+name)
    prepare = sub.add_parser('prepare-live', help='Prepare a local opt-in plan; model calls remain zero')
    for name in ('manifest-path','configuration-path','regular-configuration','output-root','test-id',
                 'not-before','deadline','mcp-source','mcp-python','policy','job-root','base-catalog'):
        prepare.add_argument('--'+name, required=True)
    prepare.add_argument('--consumer-pid',type=int,required=True)
    prepare.add_argument('--consumer-wrapper-observation',
                         help='Existing operator readback of the installed wrapper queue binding')
    prepare.add_argument('--mode',choices=('FULL','STAGE'),default='FULL')
    prepare.add_argument('--analysis-topology', choices=('CANONICAL_PRODUCTION','INTEGRATED_ANALYSIS_V1'),
                         help='Omit to use the installed regular analysis topology')
    prepare.add_argument('--through-stage',choices=(*run.MODEL_STAGES,'BUSINESS_CORE','INVESTMENT_DECISION'))
    prepare.add_argument('--subjects',nargs='+',dest='selected_subjects')
    prepare.add_argument('--first-attempt-cap',type=int,
                         help='Exact approved STAGE prefix count, no retries or core recovery')
    prepare.add_argument('--resume-from', help='Original failed, locally closed integrated QC run root; new ID required')
    prepare.add_argument('--restart-stage', choices=('BUSINESS_CORE','INVESTMENT_DECISION'))
    prepare.add_argument('--execution-profile', choices=('SOL_62_HIGH_EXECUTION_V1',),
                         help='Explicit isolated model policy; omit to preserve the existing configuration')
    prepare.add_argument('--model-binding', help='Separately prepared private binding; existing file is preserved')
    prepare.add_argument('--model-binding-sha256')
    for action in ('preflight','execute'):
        command = sub.add_parser(action, help=('Observe Mac gates without a model call' if action == 'preflight'
                                   else 'One isolated attempt; consumed IDs are never resumed'))
        command.add_argument('--configuration',required=True)
        command.add_argument('--configuration-sha256',required=True)
        if action == 'execute':
            command.add_argument('--enable-model-calls',action='store_true',required=True)
    render = sub.add_parser('render',help='Re-render preserved accepted outputs with zero model calls')
    render.add_argument('--manifest',required=True)
    render.add_argument('--output-root',required=True)
    render.add_argument('--subjects',nargs='+',dest='selected_subjects')
    from app.services.investor_display import REFINED_DISPLAY_REVISIONS
    render.add_argument('--display-revision', choices=REFINED_DISPLAY_REVISIONS,
                        help='Explicit presentation-only comparison; omit to preserve saved rendering')
    compare = sub.add_parser('compare',help='Read two result roots and write human-review differences')
    for name in ('baseline-root','candidate-root','output-root'):
        compare.add_argument('--'+name,required=True)
    compare.add_argument('--metadata',required=True,help='JSON metadata file including mode and execution_kind')
    compare.add_argument('--baseline-model-runtime-root', help='Read only the baseline calls linked by stage receipts')
    compare.add_argument('--candidate-model-runtime-root', help='Read only the candidate calls linked by stage receipts')
    readback = sub.add_parser('readback', help='Verify recorded stage and physical-call evidence without execution')
    for name in ('cycle', 'comparison-plan', 'invocation-journal', 'output'):
        readback.add_argument('--'+name, required=True)
    return p


def main(argv=None):
    os.umask(0o077)
    args = vars(parser().parse_args(argv))
    action = args.pop('action')
    if action == 'audit-export':
        from app.services.quality_comparison_origin import inspect_export
        output = run._isolation(args.pop('output'),originals=(args['export_root'],))
        result = inspect_export(**args)
        durable_json(output,result,exclusive=True)
        result = {k:v for k,v in result.items() if k not in ('files','runs')}
        result['report'] = str(output)
    elif action == 'inspect':
        result = run.inspect_to_file(**{k:v for k,v in args.items() if v is not None})
        result = dict(status='INSPECTED_NOT_EXECUTED',output=args['output'],
            origin_sha256=result['origin_sha256'],origin=result['origin'],model_calls=0,financial_calls=0,NO_SEND=True)
    elif action == 'prepare-live':
        result = run.prepare_live(**args)
    elif action in ('execute','preflight'):
        args.pop('enable_model_calls',None)
        result = asyncio.run(run.execute(args['configuration'],
            expected_configuration_sha256=args['configuration_sha256'],preflight_only=action == 'preflight'))
    elif action == 'readback':
        from app.services.model_execution_plan import ModelExecutionPlan
        from app.services.model_timeout_retry import read_no_send_partition
        cycle = run._path(args['cycle'])
        journal = run._path(args['invocation_journal'])
        saved = run._json(args['comparison_plan'])
        plan = ModelExecutionPlan.from_dict(saved['model_plan'])
        output = run._isolation(args['output'], originals=(cycle, journal.parent))
        result = read_no_send_partition(cycle, plan=plan, invocation_journal=journal, archived=True)
        result.update(read_only=True, model_calls_during_readback=0, financial_calls_during_readback=0,
            plan_sha256=plan.sha256, NO_SEND=True)
        durable_json(output, result, exclusive=True)
    elif action == 'render':
        from app.services.quality_comparison_render import render_preserved
        from app.services.quality_comparison_origin import origin_record
        from app.services.quality_comparison_report import write_comparison_report
        origin = run._origin(run._json(args.pop('manifest')))
        result = render_preserved(origin=origin,**args)
        output = Path(args['output_root'])
        comparison = output.with_name(output.name+'-comparison')
        write_comparison_report(baseline_root=origin_record(origin)['consumer'],candidate_root=output,
            output_root=comparison,metadata=dict(mode='RENDER',execution_kind='OFFLINE_RENDER',
                selected_subjects=args['selected_subjects'],new_model_calls=0,new_financial_calls=0,
                newly_added_model_guidance_applied=False))
        result = {k:v for k,v in result.items() if k != 'messages'}
        result['comparison_root'] = str(comparison)
    else:
        from app.services.quality_comparison_report import write_comparison_report
        args['metadata'] = run._json(args['metadata'])
        result = write_comparison_report(**args)
    print(json.dumps(result,ensure_ascii=False,sort_keys=True,default=str))
    return 2 if result.get('status') in {
        'QUALITY_TEST_FAILED_NO_SEND', 'QUALITY_COMPARISON_REPORT_FAILED_NO_SEND', 'NOT_COMPLETED'
    } else 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps(dict(status='NOT_COMPLETED',error_type=type(error).__name__,
            reason=str(error)[:2000],automatic_retry=False,NO_SEND=True),ensure_ascii=False),file=sys.stderr)
        raise SystemExit(2)
