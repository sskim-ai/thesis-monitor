"""Migration/research continuity without changing captured financial authority."""
from copy import deepcopy
from io import BytesIO
import json
from zipfile import ZipFile

import pytest

from app.services.historical_valuation_service import freeze_kr_history, read_frozen_kr_history
from app.services.retained_dart_annual import retain_prior_annual, prior_annual_filing
from app.services.retained_dart_reports import DartReportStore, document_proof
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from scripts.audit_retained_valuation import audit
from test_kr_valuation_archive import BASE, IDENTITY, METHOD, filing, price


def annual_fixture(tmp_path):
    plan = dict(ticker='111111', issuer='12345678', provider='opendart',
                cutoff='2026-12-04T07:00:00+00:00',
                security=dict(canonical_security_id=IDENTITY['security_id'], corp_code=IDENTITY['corp_code']))
    current = dict(report_code='11014', business_year=2026)
    row = dict(stock_code=plan['ticker'], corp_code=plan['issuer'], corp_name='예시',
               report_nm='사업보고서 (2025.12)', rcept_dt='20260320', rcept_no='20260320000001')
    annual = prior_annual_filing([row], plan, current)
    xml = (b'<DOCUMENT><DOCUMENT-NAME ACODE="11011">Annual</DOCUMENT-NAME>'
           b'<COMPANY-NAME AREGCIK="12345678">Sample</COMPANY-NAME></DOCUMENT>')
    body = BytesIO()
    with ZipFile(body, 'w') as zipped:
        zipped.writestr(annual['receipt_no'] + '.xml', xml)
    raw = body.getvalue()
    at = '2026-03-21T00:00:00+00:00'
    origin = dict(kind='independent', attempt=dict(event='ATTEMPT', number=1, endpoint='document.xml',
        subject=plan['ticker'], params={'rcept_no': annual['receipt_no']}, at=at),
        result=dict(event='RESULT', number=1, endpoint='document.xml', subject=plan['ticker'],
                    http=200, error=None, bytes=len(raw), at=at, transport_outcome='RESPONSE_CONFIRMED'))
    proof = document_proof(annual, raw, origin, at)
    directory = tmp_path/'kr-2026-12-03/source/financial/111111'
    durable_json(directory/'owner-acquisition.json', dict(dart_prior_annual=dict(
        status='RETAINED', filing=annual, origin=proof)), exclusive=True)
    (directory/'dart-prior-annual.zip').write_bytes(raw)
    return plan, current, row, annual, proof, raw, directory


def archive_fixture(tmp_path):
    stored = dict(payload=dict(BASE, filings=[filing('20261105000001', '2026-11-05')],
                               prices=[price('2026-11-27')]))
    stored['sha256'] = digest(stored['payload'])
    common = tmp_path/'kr-pit-archive/111111.json'
    durable_json(common, stored, exclusive=True)
    old = tmp_path/'kr-2026-12-02/source'
    freeze_kr_history(old, '2026-12-02', ['111111'], cutoff='2026-12-02T16:30:00+09:00',
                      expected_securities={'111111': (IDENTITY['security_id'], IDENTITY['corp_code'])})
    common.unlink()
    return stored, old


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}


def test_annual_frozen_copy_is_reused_after_common_store_migration_without_old_writes(tmp_path):
    plan, current, row, annual, proof, raw, old = annual_fixture(tmp_path)
    before = files(old)
    destination = tmp_path/'kr-2026-12-04/source/financial/111111'
    destination.mkdir(parents=True)
    acquisition = {}
    retain_prior_annual(DartReportStore(tmp_path), plan, current, [row], destination, acquisition)
    assert acquisition['dart_prior_annual']['status'] == 'RETAINED'
    assert acquisition['dart_prior_annual']['origin'] == proof
    assert acquisition['dart_prior_annual']['filing'] == annual
    assert (destination/'dart-prior-annual.zip').read_bytes() == raw
    assert files(old) == before


@pytest.mark.parametrize('mutation', ['bytes', 'identity', 'time', 'symlink'])
def test_annual_frozen_copy_rejects_corruption_wrong_identity_future_capture_and_symlink(tmp_path, mutation):
    plan, current, row, _, _, _, old = annual_fixture(tmp_path)
    path = old/'owner-acquisition.json'
    registered = json.loads(path.read_bytes())
    if mutation == 'bytes':
        (old/'dart-prior-annual.zip').write_bytes(b'changed')
    elif mutation == 'identity':
        registered['dart_prior_annual']['origin']['pin']['filing']['corp_code'] = '87654321'
        path.write_text(json.dumps(registered))
    elif mutation == 'time':
        plan['cutoff'] = '2026-03-20T00:00:00+00:00'
    else:
        body = old/'dart-prior-annual.zip'
        body.rename(old/'moved.zip')
        body.symlink_to(old/'moved.zip')
    destination = tmp_path/'new'
    destination.mkdir()
    acquisition = {}
    retain_prior_annual(DartReportStore(tmp_path), plan, current, [row], destination, acquisition)
    assert acquisition['dart_prior_annual']['status'] == 'UNAVAILABLE'
    assert not (destination/'dart-prior-annual.zip').exists()


def test_latest_correction_is_not_replaced_by_older_retained_annual(tmp_path):
    plan, current, row, *_ = annual_fixture(tmp_path)
    correction = dict(row, report_nm='[기재정정]사업보고서 (2025.12)',
                      rcept_dt='20260401', rcept_no='20260401000001')
    acquisition = {}
    retain_prior_annual(DartReportStore(tmp_path), plan, current, [row, correction], tmp_path/'new', acquisition)
    assert acquisition['dart_prior_annual']['status'] == 'UNAVAILABLE'
    assert acquisition['dart_prior_annual']['filing']['receipt_no'] == correction['rcept_no']


def test_pit_frozen_copy_survives_common_store_migration_and_current_source_seal_is_self_contained(tmp_path):
    original, old = archive_fixture(tmp_path)
    before = files(old)
    current = tmp_path/'kr-2026-12-04/source'
    freeze_kr_history(current, '2026-12-04', ['111111'], cutoff='2026-12-04T16:00:00+09:00',
        expected_securities={'111111': (IDENTITY['security_id'], IDENTITY['corp_code'])})
    folder = current/'financial/111111'
    result = read_frozen_kr_history(folder, ticker='111111', session='2026-12-04')
    assert result['archive_admission'] == 'FROZEN'
    assert result['archive_source_selection'] == dict(kind='FROZEN_SOURCE', session='2026-12-02',
                                                     archive_sha256=original['sha256'])
    assert result['series'][0]['archive_methods']['PER'][METHOD]['coverage']['valid_weeks'] == 1
    assert files(old) == before
    # The newest cycle remains independently replayable after its old input moves.
    (old/'financial/111111/kr-pit-archive-input.json').unlink()
    assert read_frozen_kr_history(folder, ticker='111111', session='2026-12-04') == result


@pytest.mark.parametrize('mutation', ['audit', 'payload', 'identity', 'cutoff', 'symlink', 'common_corrupt'])
def test_pit_fallback_preserves_binding_and_never_hides_corrupt_common_store(tmp_path, mutation):
    _, old = archive_fixture(tmp_path)
    directory = old/'financial/111111'
    expected = (IDENTITY['security_id'], IDENTITY['corp_code'])
    cutoff = '2026-12-04T16:00:00+09:00'
    if mutation == 'audit':
        (directory/'kr-pit-weekly-audit.json').write_text('{}')
    elif mutation == 'payload':
        path = directory/'kr-pit-archive-input.json'
        stored = json.loads(path.read_bytes())
        stored['payload']['filings'][0]['denominators']['PER']['value'] = 999
        path.write_text(json.dumps(stored))
    elif mutation == 'identity':
        expected = ('different-share-class', IDENTITY['corp_code'])
    elif mutation == 'cutoff':
        cutoff = '2026-12-01T00:00:00+09:00'
    elif mutation == 'common_corrupt':
        (tmp_path/'kr-pit-archive/111111.json').write_text('{}')
    else:
        path = directory/'kr-pit-archive-input.json'
        path.rename(directory/'moved.json')
        path.symlink_to(directory/'moved.json')
    current = tmp_path/'kr-2026-12-04/source'
    freeze_kr_history(current, '2026-12-04', ['111111'], cutoff=cutoff,
                      expected_securities={'111111': expected})
    result = read_frozen_kr_history(current/'financial/111111', ticker='111111', session='2026-12-04')
    assert result['archive_admission'] == ('SECURITY_MISMATCH' if mutation == 'identity' else 'NOT_ADMITTED')
    assert result['series'] == []
    assert not (current/'financial/111111/kr-pit-archive-input.json').exists()


def test_exact_research_can_use_explicit_common_root_and_cannot_use_future_source(tmp_path):
    retained = tmp_path/'retained'
    archive_fixture(retained)
    # A future cycle with corrupt content is neither searched nor accepted.
    future = retained/'kr-2026-12-05/source/financial/111111'
    future.mkdir(parents=True)
    (future/'kr-pit-archive-input.json').write_text('{}')
    exact = tmp_path/'research/request-1/source'
    freeze_kr_history(exact, '2026-12-04', ['111111'], cutoff='2026-12-04T17:00:00+09:00',
        expected_securities={'111111': (IDENTITY['security_id'], IDENTITY['corp_code'])}, retained_root=retained)
    result = read_frozen_kr_history(exact/'financial/111111', ticker='111111', session='2026-12-04')
    assert result['archive_admission'] == 'FROZEN'
    with pytest.raises(ValueError, match='must_be_absolute'):
        freeze_kr_history(exact, '2026-12-04', ['111111'], retained_root='relative')


def test_read_only_continuity_audit_keeps_bps_qualification_separate_from_price_authority(tmp_path):
    plan, _, _, annual, *_ = annual_fixture(tmp_path)
    archive_fixture(tmp_path)
    root = tmp_path/'kr-2026-12-04/source'
    frozen = dict(selected_market='kr', sessions={'kr': '2026-12-04'}, frozen_at=plan['cutoff'],
                  generation_id='generation', candidate=dict(financial_plans={'111111': plan}))
    durable_json(root/'production-frozen-source-plan.json', frozen, exclusive=True)
    durable_json(root/'financial/111111/owner-acquisition.json',
                 dict(dart_prior_annual=dict(status='UNAVAILABLE', filing=annual)), exclusive=True)
    view = dict(price=100, price_session='2026-12-04', price_basis='adjusted_close', currency='KRW',
        official_per_share={'PBR': dict(qualified=True, value=40, period_end='2026-09-30',
            quote_basis_comparable=False, simple_multiple=None,
            reasons=['KIS_REGULAR_DAILY_AND_KIWOOM_RAW_WEEK_OHLC_CONFLICT'], evidence_refs=['original-filing'])})
    monitoring = dict(source_generation_id='generation', forward_views={'111111': dict(native=view,
                       kis={'price': dict(close='99', session_date='2026-12-04', price_basis='regular_close')})})
    snapshot = dict(collection={'monitoring_input': monitoring})
    snapshot_path = tmp_path/'snapshots'/(digest(snapshot) + '.json')
    durable_json(snapshot_path, snapshot, exclusive=True)
    before = files(tmp_path)
    result = audit(root, tmp_path, snapshot_path=snapshot_path)
    assert result['eligible_originals'] == result['eligible_archives'] == 1
    price_result = result['rows'][0]['price_basis']
    assert price_result['methods']['PBR']['denominator_qualified']
    assert price_result['methods']['PBR']['denominator_value'] == 40
    assert not price_result['methods']['PBR']['quote_basis_comparable']
    assert price_result['methods']['PBR']['simple_multiple'] is None
    assert price_result['chart_quote']['value'] == 100
    assert price_result['kis_quote']['value'] == '99'
    assert not result['database_access'] and result['source_calls'] == result['model_calls'] == 0
    assert files(tmp_path) == before


def test_continuity_audit_rejects_snapshot_hash_or_generation_mismatch(tmp_path):
    plan, *_ = annual_fixture(tmp_path)
    root = tmp_path/'current/source'
    durable_json(root/'production-frozen-source-plan.json', dict(selected_market='kr',
        sessions={'kr': '2026-12-04'}, frozen_at=plan['cutoff'], generation_id='generation',
        candidate=dict(financial_plans={'111111': plan})), exclusive=True)
    snapshot = dict(collection={'monitoring_input': dict(source_generation_id='other')})
    path = tmp_path/(digest(snapshot) + '.json')
    durable_json(path, snapshot, exclusive=True)
    with pytest.raises(ValueError, match='generation_mismatch'):
        audit(root, tmp_path, snapshot_path=path)
    changed = deepcopy(snapshot)
    changed['collection']['monitoring_input']['source_generation_id'] = 'generation'
    path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match='hash_mismatch'):
        audit(root, tmp_path, snapshot_path=path)
