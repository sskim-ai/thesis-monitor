import hashlib
from io import BytesIO
import json
from zipfile import ZipFile

import pytest

from app.services.retained_dart_reports import document_proof
from app.services.unified_snapshot_contract import digest, pointer
from scripts.regular_review_indexes import dart_origins, export_indexes, quality_provenance, timeout_subjects, valuation_provenance


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def test_quality_index_binds_projection_and_summary_without_refreshing_legacy(tmp_path):
    from app.services.model_input_projection import project_context, projection_receipt

    stage = tmp_path / 'core'
    request = stage / 'request-receipt.json'
    full = {'source_sha256': '0' * 64, 'fact': 'price'}
    wire, _ = project_context('MARKET', full)
    payload = dict(input=wire, prompt='prompt\nFROZEN_CONTEXT:\n' + json.dumps(wire), response_schema={})
    projection = projection_receipt('MARKET', [], full, payload, validation_schema={})
    dump(stage / 'subject-context.json', full)
    dump(stage / 'internal-semantic-schema.json', {})
    dump(stage / 'wire-context.json', wire)
    dump(stage / 'wire-projection.json', projection)
    dump(request, dict(stage='MARKET', subjects=[], payload=payload, payload_sha256=digest(payload),
                       wire_projection_sha256=digest(projection)))
    model = {'MARKET': [{'request_or_build_receipt': 'core/request-receipt.json'}]}
    legacy = dict(message_id='SUMMARY_KR', text='보존 원문')
    dump(tmp_path / 'terminal.json', dict(child_binding={'market': 'kr'}, messages=[legacy]))
    assert 'summary' not in quality_provenance(tmp_path, model)

    binding = {'presentation_version': 'compact-summary-v2'}
    message = dict(legacy, summary_binding=binding, plan_sha256=digest(binding), content_sha256=digest(legacy['text']))
    dump(tmp_path / 'terminal.json', dict(child_binding={'market': 'kr', 'summary_presentation_version': 'compact-summary-v2'},
                                         messages=[message], messages_sha256=digest([message])))
    index = quality_provenance(tmp_path, model)
    assert index['summary']['pointer'] == '/messages/0'
    assert index['model_projections'][0]['full_context']['path'] == 'core/subject-context.json'
    dump(stage / 'wire-context.json', {'fact': 'changed'})
    with pytest.raises(ValueError, match='projection differs'):
        quality_provenance(tmp_path, model)


def test_quality_index_replays_original_wire_and_expanded_artifacts(tmp_path):
    import asyncio

    from app.services.production_b2_execution import execute_b2
    from tests.test_b2_compact_output import _wire, request_and_auth
    from tests.test_production_b2_execution import Transport

    root = tmp_path / 'slot'
    request, auth, binding = request_and_auth()
    raw = json.dumps(_wire(request['output_schema']['anyOf'][0])).encode()
    accepted = asyncio.run(execute_b2(request, auth, current_binding=binding,
                                       transport=Transport([raw]), directory=root))
    model = {'B2': [{'request_or_build_receipt': 'slot/request.json', 'outcome': 'ACCEPTED'}]}
    [row] = quality_provenance(tmp_path, model)['model_projections']
    assert row['wire_output_sha256'] == accepted['wire_output_sha256']
    assert row['expanded_output_sha256'] == accepted['output_sha256']
    assert row['raw']['sha256'] == hashlib.sha256(raw).hexdigest()
    (root / 'attempt-1/response.raw').write_bytes(raw + b' ')
    with pytest.raises(ValueError, match='artifact_drift'):
        quality_provenance(tmp_path, model)


def test_retained_dart_points_at_the_origin_of_that_filing_and_preserves_new_download(tmp_path):
    filing = {'ticker': 'TEST', 'receipt_no': 'filing-a'}
    artifact = 'source/financial/TEST/request-019-retained.body'
    retained = dict(ticker='TEST', filing=filing, path=artifact, raw_sha256='body-hash', status='RETAINED')
    new = dict(status='CAPTURED', origin='source/financial/OTHER/dart-origin-filing-b.json')
    origin = dict(filing=filing, raw_sha256='body-hash')
    receipt_path = (tmp_path / artifact).with_suffix('.receipt.json')
    dump(receipt_path, dict(artifact='request-019-retained.body', filing=filing,
                           raw_sha256='body-hash', retained_dart_origin=origin))
    rows = dart_origins(tmp_path, [retained, new.copy()])
    path, fragment = rows[0]['origin'].split('#')
    assert json.loads((tmp_path / path).read_text())[fragment.removeprefix('/')] == origin
    assert rows[1] == new
    with pytest.raises(ValueError, match='differs from index'):
        dart_origins(tmp_path, [dict(retained, filing={'ticker': 'TEST', 'receipt_no': 'other'})])


def test_export_keeps_annual_origin_and_archive_input_separate_from_regular_dart(tmp_path):
    root, output = tmp_path / 'raw', tmp_path / 'new-review'
    folder = root / 'source/financial/111111'
    folder.mkdir(parents=True)
    dump(root / 'review/DART_INDEX.json', [])
    dump(root / 'review/MODEL_ARTIFACT_INDEX.json', {})
    (root / 'campaign.jsonl').write_text('')
    export_indexes(root, output)
    assert not (output / 'review/VALUATION_PROVENANCE_INDEX.json').exists()

    filing = dict(ticker='111111', corp_code='12345678', receipt_no='20260324000111',
                  receipt_date='2026-03-24', report_code='11011', business_year=2025, role='fiscal_operand')
    xml = (b'<DOCUMENT><DOCUMENT-NAME ACODE="11011">Annual</DOCUMENT-NAME>'
           b'<COMPANY-NAME AREGCIK="12345678">Sample</COMPANY-NAME></DOCUMENT>')
    buf = BytesIO()
    with ZipFile(buf, 'w') as zipped:
        zipped.writestr(filing['receipt_no'] + '.xml', xml)
    raw = buf.getvalue()
    acquisition = folder / 'owner-acquisition.json'
    at = '2026-03-25T12:00:00+09:00'
    attempt = dict(event='ATTEMPT', number=1, at=at, endpoint='document.xml', subject=filing['ticker'],
                   params={'rcept_no': filing['receipt_no']})
    result = dict(event='RESULT', number=1, at=at, endpoint='document.xml', subject=filing['ticker'],
                  http=200, error=None, bytes=len(raw), transport_outcome='RESPONSE_CONFIRMED')
    document = document_proof(filing, raw, dict(kind='independent', attempt=attempt, result=result), at)
    dump(acquisition, dict(dart_prior_annual=dict(status='RETAINED', filing=filing, origin=document)))
    artifact = folder / 'dart-prior-annual.zip'
    artifact.write_bytes(raw)
    identity = dict(ticker='111111', security_id='issuer-share')
    payload = dict(identity=identity, dataset_frozen_at='2026-11-30T18:00:00+09:00',
                   filings=[{'receipt_no': filing['receipt_no']}], prices=[])
    archive = folder / 'kr-pit-archive-input.json'
    envelope = {'payload': payload, 'sha256': digest(payload)}
    dump(archive, envelope)
    assert valuation_provenance(root)['archive'] == []

    methods = dict(PER={}, PBR={})
    audit = dict(identity=identity, archive_sha256=digest(payload), assessment_session='2026-12-01', methods=methods)
    dump(folder / 'kr-pit-weekly-audit.json', audit)
    binding = dict(archive_sha256=digest(payload), input_payload_sha256=digest(envelope), audit_sha256=digest(audit))
    counts = dict(dated_periods=0, undated_distinct_raw=0)
    series = dict(security_id=identity['security_id'], currency='KRW', archive=binding, methods=methods,
                  archive_methods=methods, provider=dict(PER=counts, PBR=counts))
    history = dict(ticker='111111', market='kr', session=audit['assessment_session'], series=[series], unreadable_sessions=0)
    dump(folder / 'prior-multiple-history.json', dict(history, sha256=digest(history)))
    export_indexes(root, output)
    assert json.loads((output / 'review/DART_INDEX.json').read_bytes()) == []

    indexed = json.loads((output / 'review/VALUATION_PROVENANCE_INDEX.json').read_bytes())

    def read_fragment(value):
        path, fragment = value.split('#')
        return pointer(json.loads((root / path).read_bytes()), fragment)

    [annual], [historical] = indexed['retained_annual'], indexed['archive']
    assert read_fragment(annual['origin']) == document
    assert annual['member'] == filing['receipt_no'] + '.xml'
    assert annual['retrieved_at'] == at
    assert annual['raw_sha256'] == hashlib.sha256((root / annual['path']).read_bytes()).hexdigest()
    assert annual['xml_sha256'] == hashlib.sha256(xml).hexdigest()
    assert read_fragment(historical['filings']) == payload['filings']
    assert historical['archive_sha256'] == digest(payload)
    assert read_fragment(historical['archive_binding']) == binding
    assert 'weekly_audit' in historical
    assert json.loads(archive.read_bytes())['payload'] == payload
    dump(archive, {'payload': payload, 'sha256': 'wrong'})
    with pytest.raises(ValueError, match='hash differs'):
        valuation_provenance(root)
    dump(archive, {'payload': payload, 'sha256': digest(payload)})
    artifact.write_bytes(b'corrupted')
    with pytest.raises(ValueError, match='dart_retained_source_mismatch'):
        valuation_provenance(root)


def test_confirmed_batch_and_its_later_retry_use_actual_request_members(tmp_path):
    index = {'B': []}
    events = []
    for slot, ordinal, subjects, outcome in [
        ('batch-y', 1, ['B', 'C'], 'TRANSPORT_FAILURE'), ('batch-x', 1, ['A'], 'ACCEPTED'),
        ('batch-y', 2, ['B', 'C'], 'ACCEPTED'),
    ]:
        prompt = (slot + '-prompt').encode()
        (tmp_path / slot).write_bytes(prompt)
        req, rec = slot + '-request.json', slot + f'-attempt-{ordinal}.json'
        dump(tmp_path / req, dict(payload_sha256=slot, subjects=subjects))
        dump(tmp_path / rec, dict(request_sha256=slot, ordinal=ordinal))
        index['B'].append(dict(slot=slot, ordinal=ordinal, classification=outcome, receipt=rec,
                              request={'prompt.txt': slot, 'request-receipt.json': req}))
        key = f'{slot}-{ordinal}'
        events.append(dict(event='INTENT', recorded_at=key, value=dict(kind='MODEL', slot=slot, key=key,
                           stage='B', attempt=dict(ordinal=ordinal, attempt_id=key,
                           prompt_sha256=hashlib.sha256(prompt).hexdigest()))))
    assert not timeout_subjects(tmp_path, index, events)
    events.append(dict(event='MODEL_CONFIRMED_TIMEOUT', value=dict(key='batch-y-1')))
    summary = timeout_subjects(tmp_path, index, events)
    assert [(r['subjects'], r['outcome']) for r in summary.values()] == [
        (['B','C'], 'CONFIRMED_TIMEOUT'), (['B','C'], 'ACCEPTED')]
    assert 'subjects' not in index['B'][1]
    for row in (index['B'][0], index['B'][2]):
        path, fragment = row['subjects_source'].split('#')
        assert json.loads((tmp_path / path).read_text())[fragment.removeprefix('/')] == row['subjects']


@pytest.mark.parametrize(('stage','subjects'), [('MARKET', []), ('B2', ['X'])])
def test_market_and_single_stock_timeout_do_not_acquire_other_batch_members(tmp_path, stage, subjects):
    if stage == 'B2':
        files = {'full_provider_request': 'request.json'}
        dump(tmp_path / 'request.json', dict(request_sha256='payload', provider_request={'input': {'ticker':'X'}}))
    else:
        files = {'prompt.txt':'prompt', 'request-receipt.json':'request.json'}
        (tmp_path / 'prompt').write_bytes(b'prompt')
        dump(tmp_path / 'request.json', dict(payload_sha256='payload', subjects=subjects))
    dump(tmp_path / 'receipt.json', dict(request_sha256='payload', ordinal=1,
                                       execution_observation={'invocation':'inv', 'subjects':subjects}))
    row = dict(slot='X' if stage=='B2' else 'model-1', ordinal=1, request=files, receipt='receipt.json',
               classification='TRANSPORT_FAILURE')
    events = [dict(event='MODEL_PLAN', value={'b2_retry_binding':{'b2_slots':{'slot':'X'}}}),
              dict(event='INTENT', recorded_at='start', value=dict(slot='slot', stage=stage, kind='MODEL', key='key',
                   attempt=dict(ordinal=1, attempt_id='inv', prompt_sha256=hashlib.sha256(b'prompt').hexdigest()))),
              dict(event='MODEL_CONFIRMED_TIMEOUT', value={'key':'key'})]
    result = timeout_subjects(tmp_path, {stage:[row]}, events)
    assert result[stage, 1, 'start']['subjects'] == subjects
