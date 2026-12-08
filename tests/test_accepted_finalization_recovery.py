"""New review output only; original model and source artifacts remain immutable."""
from hashlib import sha256
import json

import pytest

from app.services.production_runtime_bridge import ProductionRuntimeBridgeV1
from app.services.research_request_storage import save_stage_request
from app.services.unified_run_artifacts import durable_json
from app.services.unified_runtime_v2 import CONTRACT
from app.services.unified_snapshot_contract import digest
from scripts.recover_accepted_finalization import _original_inputs, _verify_terminal, recover


def _file_hashes(root):
    return {str(p.relative_to(root)): sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}


@pytest.mark.parametrize('market,action', [('kr', 'HOLD'), ('us', None)])
def test_common_runner_retained_finalization_without_new_models(tmp_path, monkeypatch, market, action):
    from app.services.production_model_transport import OfficialProductionModelTransport
    from tests.test_exact_research_pipeline import test_exact_owner_routes_to_common_model_validate_render as original_run

    original = ProductionRuntimeBridgeV1._final_stage_messages
    def forced_rejection(self, request, *args, **kwargs):
        if request['stage'] == 'VALIDATE':
            raise ValueError('synthetic_final_language_rejection')
        return original(self, request, *args, **kwargs)
    monkeypatch.setattr(ProductionRuntimeBridgeV1, '_final_stage_messages', forced_rejection)
    # The shared fixture's last assertion expects normal completion; deliberately
    # stop at VALIDATE after all actual offline Source/model owners have accepted.
    with pytest.raises(AssertionError):
        original_run(tmp_path/'original', monkeypatch, market, action)
    monkeypatch.setattr(ProductionRuntimeBridgeV1, '_final_stage_messages', original)
    root, = list((tmp_path/'original'/'common'/'unified-snapshot-runs').iterdir())
    terminal = json.loads((root/'terminal.json').read_bytes())
    assert terminal['first_failure']['stage'] == 'VALIDATE'
    assert [r['stage'] for r in terminal['stage_receipts'] if r['status'] == 'PASS'] == ['MARKET', 'CORE', 'A', 'B', 'B2']
    before = _file_hashes(tmp_path/'original')
    def no_model(*args, **kwargs):
        pytest.fail('saved finalization must never call a model')
    monkeypatch.setattr(OfficialProductionModelTransport, 'request', no_model)
    result = recover(root, tmp_path/'recovered', expected_terminal_sha256=sha256((root/'terminal.json').read_bytes()).hexdigest(),
        holder_transport=tmp_path/'original'/'COMMON_TRANSPORT.json' if action else None)
    assert result['status'] == 'RECOVERED_MESSAGES_NO_SEND', result['failures']
    assert [row['message_id'] for row in result['messages']] == terminal['child_binding']['message_ids']
    assert result['financial_http'] == result['model_calls'] == result['operating_db_writes'] == 0
    assert result['original_terminal_status'] == 'FAILED_NO_SEND'
    assert result['publication_status'] == 'SEPARATE_EXPLICIT_RECONCILIATION_REQUIRED'
    assert all(row['NO_SEND'] for row in result['messages'])
    if action:
        assert result['messages'][1]['personal_holder']['state'] == 'CONSUMED'
    assert _file_hashes(tmp_path/'original') == before
    with pytest.raises(ValueError, match='fresh_external_output_directory'):
        recover(root, root/'overwrite', expected_terminal_sha256=before[str((root/'terminal.json').relative_to(tmp_path/'original'))])


def test_terminal_hash_and_failed_validate_scope_are_required(tmp_path):
    root = tmp_path/'sample'
    root.mkdir()
    terminal = dict(status='FAILED_NO_SEND', normal_messages_sent=False, failure_notifications_sent=False,
        first_failure={'stage': 'VALIDATE'}, stage_receipts=[dict(stage=s, status='PASS') for s in ('MARKET','CORE','A','B','B2')]
        + [dict(stage='VALIDATE', status='INTENT', logical_request_sha256='a'*64, storage_record_sha256='b'*64)])
    durable_json(root/'terminal.json', terminal)
    pin = sha256((root/'terminal.json').read_bytes()).hexdigest()
    assert _verify_terminal(root, pin) == terminal
    with pytest.raises(ValueError, match='hash_changed'):
        _verify_terminal(root, '0'*64)
    durable_json(root/'terminal.json', dict(terminal, normal_messages_sent=True))
    with pytest.raises(ValueError, match='requires_failed_validate'):
        _verify_terminal(root, sha256((root/'terminal.json').read_bytes()).hexdigest())


def test_redacted_upstream_response_never_repaired_or_resigned(tmp_path):
    root = tmp_path/'sample'
    binding = dict(run_id='sample', market='us', source_generation='original', cutoff='dated')
    snapshot = dict(child_binding=binding, collection=dict(market='us', production_envelope=dict(generation_id='sample', subjects=['EXAMPLE']),
        monitoring_input=dict(source_generation_id='original')))
    inputs = {}
    for stage in ('MARKET','CORE','A','B','B2'):
        response = dict(runtime_contract=CONTRACT, run_id='sample', generation_id='sample', stage=stage,
            snapshot_sha256=digest(snapshot), request_sha256=digest(stage), status='PASS', errors=[], output={})
        durable_json(root/stage.lower()/'response.json', response)
        inputs[stage] = response
    req = dict(contract=CONTRACT, run_id='sample', stage='VALIDATE', snapshot_sha256=digest(snapshot),
        snapshot=snapshot, inputs=inputs, configuration_sha256=digest('config'))
    saved = save_stage_request(root, req)
    before = (root/'validate'/'request.json').read_bytes()
    durable_json(root/'b2'/'response.json', {'status': '[REDACTED]'})
    with pytest.raises(ValueError, match='upstream_hash_drift'):
        _original_inputs(root, {'child_binding': binding, 'stage_receipts': [
            dict(stage='VALIDATE', status='INTENT', **saved)]})
    assert (root/'validate'/'request.json').read_bytes() == before


@pytest.mark.parametrize('include_summary', [False, True])
def test_market_recovery_preserves_regular_and_exact_display_options(monkeypatch, include_summary):
    from scripts import recover_accepted_finalization as recovery
    seen = []
    def display(session, **options):
        seen.append(options)
        return {'message_id': 'MARKET_US', 'text': 'Synthetic market'}
    monkeypatch.setattr(recovery, 'market_message', display)
    request = dict(run_id='sample', snapshot_sha256='a'*64,
        snapshot=dict(child_binding=dict(market='us', include_summary=include_summary),
            collection=dict(monitoring_input=dict(markets={'us': {}}, stocks={}))),
        inputs={'MARKET': {'output': {'rows': [{'output': {}}]}}})
    value = recovery._market(request)
    assert seen == [{'allow_partition': include_summary, 'include_preopen': include_summary}]
    assert value['NO_SEND'] is True


def test_one_failed_stock_does_not_skip_the_remaining_recovery_subjects(tmp_path, monkeypatch):
    from scripts import recover_accepted_finalization as recovery
    root = tmp_path/'source'
    root.mkdir()
    (root/'terminal.json').write_text('{}')
    pin = sha256((root/'terminal.json').read_bytes()).hexdigest()
    binding = dict(run_id='source', market='us', include_summary=True,
        message_ids=['MARKET_US', 'SUMMARY_US', 'AAA', 'BBB'])
    terminal = {'status': 'FAILED_NO_SEND', 'child_binding': binding}
    req = dict(snapshot_sha256='b'*64, snapshot=dict(child_binding=binding,
        collection={'production_envelope': {'subjects': ['AAA', 'BBB']}}))
    monkeypatch.setattr(recovery, '_verify_terminal', lambda *args: terminal)
    monkeypatch.setattr(recovery, '_original_inputs', lambda *args: req)
    monkeypatch.setattr(recovery, '_market', lambda req: dict(message_id='MARKET_US', text='Synthetic market', NO_SEND=True))
    calls = []
    def stock(root, request, terminal, ticker, **kwargs):
        calls.append(ticker)
        if ticker == 'AAA':
            raise ValueError('synthetic_stock_validation_failed')
        return dict(message_id=ticker, text='Synthetic verified text', NO_SEND=True)
    monkeypatch.setattr(recovery, '_stock', stock)
    monkeypatch.setattr(recovery, '_summary', lambda *args: pytest.fail('incomplete cohort cannot get a complete summary'))
    result = recovery.recover(root, tmp_path/'output', expected_terminal_sha256=pin)
    assert calls == ['AAA', 'BBB']
    assert result['status'] == 'RECOVERY_INCOMPLETE_NO_SEND'
    assert [row['message_id'] for row in result['messages']] == ['MARKET_US', 'BBB']
    assert [row['status'] for row in result['subjects']] == ['FAILED', 'RENDERED_NO_SEND']
    assert (tmp_path/'output/subjects/BBB.txt').is_file()
    assert (root/'terminal.json').read_text() == '{}'


def _minimal_original_request(root):
    binding = dict(run_id=root.name, market='us', source_generation='original', cutoff='dated')
    snapshot = dict(child_binding=binding, collection=dict(market='us',
        production_envelope=dict(generation_id=root.name, subjects=['AAA']),
        monitoring_input=dict(source_generation_id='original')))
    inputs, receipts = {}, []
    for stage in ('MARKET','CORE','A','B','B2'):
        response = dict(runtime_contract=CONTRACT, run_id=root.name, generation_id=root.name, stage=stage,
            snapshot_sha256=digest(snapshot), request_sha256=digest(stage), status='PASS', errors=[],
            output={'rows': {'AAA': {}}, 'unissued': {}} if stage=='B2' else {})
        durable_json(root/stage.lower()/'response.json', response)
        inputs[stage] = response
        receipts.append(dict(stage=stage, status='PASS', response_sha256=digest(response),
                             logical_request_sha256=digest(stage)))
    req = dict(contract=CONTRACT, run_id=root.name, stage='VALIDATE', snapshot_sha256=digest(snapshot),
        snapshot=snapshot, inputs=inputs, configuration_sha256=digest('original-config'))
    saved = save_stage_request(root, req)
    receipts.append(dict(stage='VALIDATE', status='INTENT', **saved))
    return req, dict(child_binding=binding, stage_receipts=receipts)


def test_validate_request_storage_bytes_are_pinned_by_original_terminal(tmp_path):
    root = tmp_path/'sample'
    request, terminal = _minimal_original_request(root)
    assert _original_inputs(root, terminal) == request
    path = root/'validate/request.json'
    path.write_bytes(path.read_bytes()+b' ')
    with pytest.raises(ValueError, match='research_storage_record_hash_drift'):
        _original_inputs(root, terminal)


def test_self_rehashed_validate_request_cannot_replace_terminal_logical_pin(tmp_path):
    root = tmp_path/'sample'
    request, terminal = _minimal_original_request(root)
    path = root/'validate/request.json'
    record = json.loads(path.read_bytes())
    changed = dict(request, configuration_sha256=digest('changed-config'))
    record['header']['configuration_sha256'] = changed['configuration_sha256']
    record['logical_request_sha256'] = digest(changed)
    durable_json(path, record)
    # Even if a storage pin is supplied for the changed representation, the
    # terminal's independently frozen logical request must still agree.
    terminal['stage_receipts'][-1]['storage_record_sha256'] = sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='research_storage_logical_pin_drift'):
        _original_inputs(root, terminal)


@pytest.mark.parametrize('mutation', ['missing','duplicate','wrong-status','missing-pin'])
def test_failed_validate_requires_one_original_intent_receipt(tmp_path, mutation):
    root = tmp_path/'sample'
    request, terminal = _minimal_original_request(root)
    if mutation=='missing':
        terminal['stage_receipts'].pop()
    elif mutation=='duplicate':
        terminal['stage_receipts'].append(dict(terminal['stage_receipts'][-1]))
    elif mutation=='wrong-status':
        terminal['stage_receipts'][-1]['status']='PASS'
    else:
        terminal['stage_receipts'][-1].pop('storage_record_sha256')
    with pytest.raises(ValueError, match='recovery_original_validate_intent_required'):
        _original_inputs(root, terminal)


def _isolated_recovery(tmp_path, monkeypatch):
    from scripts import recover_accepted_finalization as recovery
    root = tmp_path/'original'
    root.mkdir()
    (root/'terminal.json').write_text('{}')
    pin = sha256((root/'terminal.json').read_bytes()).hexdigest()
    binding = dict(run_id='original', market='us', include_summary=True, cutoff='dated',
                   message_ids=['MARKET_US','SUMMARY_US','AAA','BBB'])
    terminal = dict(status='FAILED_NO_SEND', child_binding=binding)
    request = dict(snapshot_sha256='b'*64, snapshot=dict(child_binding=binding,
        collection=dict(production_envelope={'subjects':['AAA','BBB']},
            monitoring_input={'markets':{'us':{'packet':{'market_context':{'session':{
                'latest_completed_regular_session_date':'2026-12-03'}}}}}})))
    monkeypatch.setattr(recovery, '_verify_terminal', lambda *args: terminal)
    monkeypatch.setattr(recovery, '_original_inputs', lambda *args: request)
    monkeypatch.setattr(recovery, '_market', lambda *args: dict(
        message_id='MARKET_US',text='Synthetic accepted market',NO_SEND=True))
    monkeypatch.setattr(recovery, '_stock', lambda root,req,term,ticker,**kwargs: dict(
        message_id=ticker,text='Synthetic accepted stock',NO_SEND=True))
    return recovery, root, pin


def test_rejected_summary_never_enters_recovered_messages(tmp_path, monkeypatch):
    recovery, root, pin = _isolated_recovery(tmp_path, monkeypatch)
    monkeypatch.setattr(recovery, '_summary', lambda *args: dict(
        message_id='SUMMARY_US',text='Synthetic invalid summary',NO_SEND=True))
    monkeypatch.setattr(recovery, 'telegram_message_parts', lambda message: [message['text']])
    def rejected(**kwargs):
        raise ValueError('synthetic_summary_rejected')
    monkeypatch.setattr(recovery, 'verify_summary_message', rejected)
    result = recovery.recover(root, tmp_path/'output', expected_terminal_sha256=pin)
    assert result['status']=='RECOVERY_INCOMPLETE_NO_SEND'
    assert [row['message_id'] for row in result['messages']]==['MARKET_US','AAA','BBB']
    assert all('telegram_parts' not in row for row in result['messages'])
    assert result['failures']==[dict(message_id='SUMMARY_US',type='ValueError',code='synthetic_summary_rejected')]


@pytest.mark.parametrize('failed_file', ['AAA.json','AAA.txt'])
def test_subject_write_failure_cannot_leave_a_success_message(tmp_path, monkeypatch, failed_file):
    recovery, root, pin = _isolated_recovery(tmp_path, monkeypatch)
    original_json, original_bytes = recovery.durable_json, recovery.durable_bytes
    def guarded(original):
        def write(path,*args,**kwargs):
            if path.parent.name=='subjects' and path.name==failed_file:
                raise OSError(28,'synthetic disk failure')
            return original(path,*args,**kwargs)
        return write
    monkeypatch.setattr(recovery, 'durable_json', guarded(original_json))
    monkeypatch.setattr(recovery, 'durable_bytes', guarded(original_bytes))
    monkeypatch.setattr(recovery, '_summary', lambda *args: pytest.fail('failed subject must suppress summary'))
    result = recovery.recover(root, tmp_path/'output', expected_terminal_sha256=pin)
    assert result['status']=='RECOVERY_INCOMPLETE_NO_SEND'
    assert [row['message_id'] for row in result['messages']]==['MARKET_US','BBB']
    assert [row['status'] for row in result['subjects']]==['FAILED','RENDERED_NO_SEND']
    assert (tmp_path/'output/subjects/BBB.txt').is_file()
    assert json.loads((tmp_path/'output/progress/AAA.json').read_bytes())['status']=='FAILED'
