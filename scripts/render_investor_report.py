"""Read-only presentation replay from a supplied completed render export.

This command never resumes analysis or issues a new acceptance.  It creates a
new HTML/brief bundle; saved source, model input/output, and messages stay old.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from app.services.investor_report import verify_report_bundle, write_report_bundle
from app.services.market_display_plan import build_display_plan
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_json


def render_export(*, archive_root, market, output_root, kind='regular', excluded_subjects=()):
    """archive_root is the supplied review's qc/<market> directory."""
    root, output = plain_path(archive_root), plain_path(output_root)
    if output == root or output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError('investor_report_output_overlaps_export')
    if output.exists():
        raise ValueError('investor_report_preview_output_exists')
    read_pins = {}

    def read(relative):
        path = plain_path(root / relative)
        if not path.is_relative_to(root):
            raise ValueError('investor_report_input_outside_export')
        body = path.read_bytes()
        read_pins[str(path.relative_to(root))] = hashlib.sha256(body).hexdigest()
        return json.loads(body)

    response = read('stages/render/response.json')
    if response.get('status') != 'PASS' or response.get('stage') != 'RENDER':
        raise ValueError('investor_report_completed_render_required')
    messages = response['output']['messages']
    candidates = list((root / 'consumed-source').glob('*.json'))
    if len(candidates) != 1:
        raise ValueError('investor_report_one_supplied_source_required')
    snapshot = read(candidates[0].relative_to(root))
    source = snapshot['collection']['monitoring_input']
    market_source = source['markets'][market]
    packet = market_source['packet']
    source_context = packet['market_context']
    # Reuse the existing display selector on the supplied frozen observations.
    # This is not a Source import, reacceptance, or original seal verification.
    display = build_display_plan(source_context, market=market,
        assessment_date=packet['assessment_date'],
        eligible_refs=market_source['context']['request_eligible_refs'],
        display_view=market_source['views']['display'],
        sector_taxonomy_version='sector-universe-user-confirmed-v2')
    market_stage = read('stages/market/response.json')
    rows = market_stage['output'].get('rows', [])
    decision = rows[0].get('output', {}) if len(rows) == 1 else {}
    financial = {}
    contexts = root / 'stages/market/canonical/sealed/requests/business-core' / market
    for path in sorted(contexts.glob('*/subject-context.json')):
        for ticker, core_input in read(path.relative_to(root)).items():
            financial[ticker] = {
                'core_input': core_input,
                'view': (source.get('prepared', {}).get(ticker, {}).get('view')
                         or source.get('stocks', {}).get(ticker, {})),
                'forward': source.get('forward_views', {}).get(ticker),
            }
    context = dict(market=market, kind=kind, market_source=market_source,
        market_display=display.model_dump(mode='json'), market_decision=decision,
        financial_contexts=financial, excluded_subjects=list(excluded_subjects))
    receipt = write_report_bundle(output, messages, report_context=context)
    verify_report_bundle(output, receipt, messages)
    for relative, expected in read_pins.items():
        if hashlib.sha256(plain_path(root / relative).read_bytes()).hexdigest() != expected:
            raise ValueError('investor_report_export_changed:' + relative)
    result = dict(status='PRESENTATION_REPLAY_NO_SEND', investor_report=receipt,
        input_files=read_pins, original_files_read_unchanged=True,
        original_messages_preserved=True, model_calls=0, financial_calls=0,
        operational_database_access=0, sends=0, original_acceptance_reissued=False,
        source_kind='SUPPLIED_COMPLETED_RENDER_EXPORT',
        note='보존 결과의 출력 형식 비교. 새 분석·재수락·운영 회차 성공을 뜻하지 않음.')
    durable_json(output / 'replay-result.json', result, exclusive=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-root', type=Path, required=True,
                        help='Unpacked independent-review qc/kr or qc/us directory')
    parser.add_argument('--market', choices=('kr', 'us'), required=True)
    parser.add_argument('--kind', choices=('regular', 'research'), default='regular')
    parser.add_argument('--output-root', type=Path, required=True)
    parser.add_argument('--excluded-subject', action='append', default=[])
    args = parser.parse_args()
    result = render_export(archive_root=args.archive_root, market=args.market,
        output_root=args.output_root, kind=args.kind, excluded_subjects=args.excluded_subject)
    print(json.dumps({k: v for k, v in result.items() if k != 'input_files'}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
