"""Read-only continuity audit for migrated KR retained valuation inputs.

No provider, model, database, archive promotion or Source write is performed.
An eligible original can be reused by the next Source collection; this audit
does not qualify a missing EPS denominator or an economic valuation range.
"""
import argparse
import json
from pathlib import Path
import re

from app.services.dart_report_artifact import extract_dart_xml
from app.services.historical_valuation_service import _retained_kr_archive
from app.services.research_artifact_budget import plain_path
from app.services.retained_dart_reports import DartReportStore
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest


def _reason_code(error):
    value = str(error)
    return value if re.fullmatch(r'[a-z_]{1,120}', value) else type(error).__name__


def _price_diagnostics(view, forward):
    """Describe saved decisions without recalculating or relaxing their gates."""
    methods = {}
    for key, item in (view.get('official_per_share') or {}).items():
        methods[key] = dict(
            denominator_qualified=item.get('qualified') is True,
            denominator_value=item.get('value') if item.get('qualified') is True else None,
            denominator_period_end=item.get('period_end'),
            quote_basis_comparable=item.get('quote_basis_comparable') is True,
            simple_multiple=item.get('simple_multiple'),
            reasons=item.get('reasons', []), evidence_refs=item.get('evidence_refs', []),
            source_proof_sha256=digest(item))
        methods[key]['interpretation_ko'] = (
            '공시 분모와 현재 가격의 비교 기준이 모두 확인되었습니다.'
            if item.get('qualified') and item.get('quote_basis_comparable') else
            '공시 분모는 적격입니다. 현재 가격과의 비교 기준은 미확정이므로 현재 배수는 계산하지 않습니다.'
            if item.get('qualified') else '해당 공시 분모의 기간·보통주 귀속 근거가 아직 충족되지 않았습니다.')
    kis = (forward.get('kis') or {}).get('price') or {}
    return dict(
        status='SAVED_SOURCE_DIAGNOSTIC_ONLY',
        filing_denominator_and_current_multiple_are_separate=True,
        price_basis_tolerance_applied=False,
        chart_quote=dict(value=view.get('price'), session=view.get('price_session'),
                         basis=view.get('price_basis'), currency=view.get('currency'),
                         source_sha256=view.get('price_context_sha256')),
        kis_quote=dict(value=kis.get('close'), session=kis.get('session_date'),
                       basis=kis.get('price_basis'), state=kis.get('state'),
                       source_sha256=kis.get('receipt_sha256')),
        methods=methods)


def audit(source_root, retained_root, *, snapshot_path=None):
    source_root, retained_root = plain_path(source_root), plain_path(retained_root)
    frozen_path = source_root/'production-frozen-source-plan.json'
    frozen = json.loads(plain_path(frozen_path).read_bytes())
    if frozen.get('selected_market') != 'kr':
        raise ValueError('retained_valuation_audit_requires_kr_source')
    session, cutoff = frozen['sessions']['kr'], frozen['frozen_at']
    monitoring, snapshot_sha = {}, None
    if snapshot_path is not None:
        path = plain_path(snapshot_path)
        snapshot = json.loads(path.read_bytes())
        snapshot_sha = digest(snapshot)
        if path.stem != snapshot_sha:
            raise ValueError('retained_valuation_audit_snapshot_hash_mismatch')
        monitoring = snapshot['collection']['monitoring_input']
        if monitoring['source_generation_id'] != frozen['generation_id']:
            raise ValueError('retained_valuation_audit_snapshot_generation_mismatch')
    store, rows = DartReportStore(retained_root, source_root=source_root), []
    for ticker, plan in sorted(frozen['candidate']['financial_plans'].items()):
        if plan['provider'] != 'opendart':
            continue
        acquisition_path = source_root/'financial'/ticker/'owner-acquisition.json'
        acquisition = json.loads(plain_path(acquisition_path).read_bytes())
        annual = acquisition.get('dart_prior_annual') or {}
        prior = dict(recorded_status=annual.get('status', 'NOT_SELECTED'),
                     status='NOT_SELECTED', receipt_no=None)
        if annual.get('filing') is not None:
            filing = annual['filing']
            prior.update(status='NOT_FOUND', receipt_no=filing['receipt_no'])
            try:
                found = store.find(plan, filing)
                if found is not None:
                    proof, raw = found
                    extract_dart_xml(raw, filing['receipt_no'], corp_code=filing['corp_code'],
                                     report_code='11011')
                    prior.update(status='ELIGIBLE_ORIGINAL', raw_sha256=sha256_bytes(raw),
                                 origin_sha256=digest(proof), retrieved_at=proof['pin']['retrieved_at'])
            except (OSError, ValueError, KeyError, TypeError) as error:
                prior['status'] = 'REJECTED_OR_UNREADABLE'
                prior['reason_code'] = _reason_code(error)
        expected = (plan['security']['canonical_security_id'], plan['security']['corp_code'])
        history = dict(status='NOT_FOUND', selection=None)
        try:
            found, selected = _retained_kr_archive(retained_root, source_root, ticker=ticker,
                session=session, cutoff=cutoff, observations=[], expected=expected)
            history['selection'] = selected
            if found is not None:
                original, replay = found
                history.update(status='ELIGIBLE_ARCHIVE', archive_sha256=original['sha256'],
                    dataset_frozen_at=replay['dataset_frozen_at'],
                    methods={metric: {name: dict(status=item['status'],
                        reasons=item.get('reasons', []), coverage=item.get('coverage', {}))
                        for name, item in methods.items()} for metric, methods in replay['methods'].items()})
        except (OSError, ValueError, KeyError, TypeError) as error:
            history['status'] = 'REJECTED_OR_UNREADABLE'
            history['reason_code'] = _reason_code(error)
        prior['interpretation_ko'] = {
            'ELIGIBLE_ORIGINAL': '동일 공시의 원본·신원·수집 시각을 확인했습니다. 다음 Source에서 재사용할 수 있습니다.',
            'NOT_FOUND': '선택된 전기 연차 공시 원본이 검색 범위에 없습니다. 현재 원본을 보존 위치에서 복구해야 합니다.',
            'NOT_SELECTED': '이 Source는 재사용할 전기 연차 공시를 선택하지 않았습니다.',
            'REJECTED_OR_UNREADABLE': '원본을 확인하지 못했습니다. 실패 원인을 해결하기 전에는 재사용하지 않습니다.',
        }[prior['status']]
        history['interpretation_ko'] = {
            'ELIGIBLE_ARCHIVE': '신원·원본 해시·공개 시점 검증을 통과했습니다. 역사적 구간의 적격성은 방법별 관측 수를 따로 확인합니다.',
            'NOT_FOUND': '공용 저장소와 이전 Source에서 적격 PIT 보존본을 찾지 못했습니다.',
            'REJECTED_OR_UNREADABLE': 'PIT 보존본의 신원·해시·기준 시각 또는 동결 연결 검증이 실패했습니다.',
        }[history['status']]
        row = dict(ticker=ticker, prior_annual=prior, historical_archive=history,
                   acquisition_sha256=sha256_bytes(acquisition_path.read_bytes()))
        if monitoring:
            forward = monitoring.get('forward_views', {}).get(ticker) or {}
            view = forward.get('native') or monitoring.get('stocks', {}).get(ticker, {}).get('valuation_view')
            if view is not None:
                row['price_basis'] = _price_diagnostics(view, forward)
        rows.append(row)
    result = dict(contract='retained-valuation-continuity-audit-v1', read_only=True,
        database_access=False, source_calls=0, model_calls=0,
        assessment_session=session, source_cutoff=cutoff,
        source_plan_sha256=sha256_bytes(frozen_path.read_bytes()), snapshot_sha256=snapshot_sha,
        subjects=len(rows), eligible_originals=sum(r['prior_annual']['status'] == 'ELIGIBLE_ORIGINAL' for r in rows),
        eligible_archives=sum(r['historical_archive']['status'] == 'ELIGIBLE_ARCHIVE' for r in rows),
        rows=rows)
    return dict(result, receipt_sha256=digest(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--retained-root', type=Path, required=True)
    parser.add_argument('--snapshot', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = plain_path(args.output)
    if any(output == plain_path(root) or output.is_relative_to(plain_path(root))
           for root in (args.source_root, args.retained_root)):
        raise ValueError('audit_output_must_be_outside_retained_and_source_roots')
    result = audit(args.source_root, args.retained_root, snapshot_path=args.snapshot)
    durable_json(output, result, exclusive=True)
    print(json.dumps(dict(output=str(output), subjects=result['subjects'],
        eligible_originals=result['eligible_originals'], eligible_archives=result['eligible_archives']),
        ensure_ascii=False))


if __name__ == '__main__':
    main()
