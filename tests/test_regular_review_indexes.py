import hashlib
import json

import pytest

from scripts.regular_review_indexes import dart_origins, timeout_subjects


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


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
