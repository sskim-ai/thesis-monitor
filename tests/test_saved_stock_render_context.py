"""Retained stock context hydration, scope checks and post-terminal cleanup."""
from datetime import date
from types import SimpleNamespace

import pytest

from app.services import stock_render_context as saved
from app.services.detailed_stock_message_service import build_detailed_plan
from app.services.production_b2_execution import ProductionB2ExecutionAuthorizationV2
from app.services.production_message_renderer import PreparedStockRender
from app.services.unified_snapshot_contract import digest, encoded
from tests.test_r9_rev7_detailed_renderer import inputs


def _stage(stage, generation, snapshot_pin, output):
    return dict(status='PASS', stage=stage, errors=[], run_id=generation, generation_id=generation,
        snapshot_sha256=snapshot_pin, request_sha256=digest(stage + '-input'), output=output)


@pytest.fixture
def context(tmp_path, inputs, monkeypatch):
    base = build_detailed_plan(**inputs)
    entry = {'ticker': base.ticker}
    prepared = PreparedStockRender(inputs['packet'], base, entry, {})
    binding = dict(generation_id=base.execution_generation_id, source_generation_id=base.source_generation_id,
        owner_sha256=base.source_stock_sha256, source_envelope_sha256=digest('envelope'),
        core_sha256=digest(base.core), pass_a_sha256=digest(base.pass_a),
        pass_b_sha256=digest(base.accepted_calibration.decision))
    auth = ProductionB2ExecutionAuthorizationV2(ticker=base.ticker, security_id=base.valuation.security_id,
        **binding, **{name:digest(name) for name in ('prompt_sha256', 'schema_sha256', 'policy_sha256',
            'validator_sha256', 'request_sha256', 'authority_sha256')})
    request = dict(provider_request=dict(input=dict(authority_digests={'context':digest(entry)})))

    def verify(item, authorization, *, archived=False, **actual_binding):
        assert type(archived) is bool
        assert item == request and authorization == auth and actual_binding == binding

    # Isolate archive storage from the wire policy; production uses verify_authorization.
    monkeypatch.setattr(saved, 'verify_authorization', verify)
    original_b = _stage('B', auth.generation_id, digest('snapshot'), {'rows': []})
    scope = dict(request=request, authorization=auth, slot_id=digest('slot'), cutoff='2026-08-30T16:00:00Z',
        completed='2026-08-30', snapshot_sha256=digest('snapshot'), pass_b_stage_sha256=digest(original_b))
    directory = tmp_path/'b2'
    pin = saved._store_prepared(directory, prepared, **scope)
    path = saved._context_path(directory, base.ticker)
    blob = path.parent/saved._read(path)['source']['path']
    return SimpleNamespace(directory=directory, original_b=original_b, pin=pin, prepared=prepared, scope=scope, ticker=base.ticker,
        descriptor=path, blob=blob)


def test_roundtrip_exact_typed_base_and_complete_source(context):
    c = context
    descriptor = saved._read(c.descriptor)
    assert 'source_stock' not in descriptor['plan']
    assert c.blob.read_bytes() == encoded(c.prepared.base.source_stock) + b'\n'
    assert saved._store_prepared(c.directory, c.prepared, **c.scope) == c.pin
    restored = saved.load_render_context(c.directory, c.ticker, descriptor_sha256=c.pin, **c.scope)
    assert restored.prepared == c.prepared
    assert restored.request == c.scope['request']
    assert restored.current_binding['owner_sha256'] == descriptor['source']['logical_sha256']


@pytest.mark.parametrize('mutation,error', [
    ('descriptor','descriptor_drift'), ('different_ticker','original_scope'),
    ('missing',None), ('truncate','source_bytes'), ('changed_bytes','source_bytes'),
    ('schema','original_scope'), ('slot','original_scope'), ('wrong_blob','original_scope')])
def test_broken_reference_and_scope_are_rejected(context, mutation, error):
    c = context
    pin = c.pin
    scope = dict(c.scope)
    ticker = c.ticker
    if mutation in ('descriptor', 'wrong_blob'):
        value = saved._read(c.descriptor)
        value['source']['path'] = '../elsewhere'
        c.descriptor.write_bytes(encoded(value))
        if mutation == 'wrong_blob':
            pin = digest(value)
    elif mutation == 'different_ticker':
        ticker = 'EXAMPLE'
        saved._context_path(c.directory, ticker).write_bytes(c.descriptor.read_bytes())
    elif mutation == 'truncate':
        c.blob.write_bytes(c.blob.read_bytes()[:-20])
    elif mutation == 'changed_bytes':
        c.blob.write_bytes(c.blob.read_bytes()[:-1] + b' ')
    elif mutation == 'missing':
        c.blob.unlink()
    elif mutation == 'schema':
        scope['request'] = dict(scope['request'], changed_schema=True)
    elif mutation == 'slot':
        scope['slot_id'] = digest('different slot')
    with pytest.raises((OSError,ValueError), match=error):
        saved.load_render_context(c.directory, ticker, descriptor_sha256=pin, **scope)


def test_cleanup_preserves_shared_source_and_non_feature_files(context):
    c = context
    duplicate = dict(saved._read(c.descriptor), ticker='ANOTHER')
    other = saved._context_path(c.directory,'ANOTHER')
    other.write_bytes(encoded(duplicate))
    original = c.directory/'prior-sealed-request.json'
    original.write_bytes(b'original')
    pins = {c.ticker:c.pin, 'ANOTHER':digest(duplicate)}
    scope = {k:c.scope[k] for k in ('snapshot_sha256','pass_b_stage_sha256')}
    pin = saved.finalize_render_index(c.directory, pins, {c.ticker:{'status':'B2_UNISSUED_TIMEOUT'}}, **scope)
    with pytest.raises(ValueError,match='index_drift'):
        saved.cleanup_render_contexts(c.directory, index_sha256=digest('unknown index'))
    assert other.is_file()
    saved.cleanup_render_contexts(c.directory, index_sha256=pin)
    assert c.descriptor.is_file() and c.blob.is_file() and original.read_bytes() == b'original'
    assert not other.exists()
    assert saved._read(c.descriptor.parent/'index.json')['subjects'] == {c.ticker:c.pin}


def test_ineligible_base_never_loads_a_source_or_issues_a_request(tmp_path):
    base = SimpleNamespace(is_current=False, status='PARTIAL', subjects=('EXAMPLE',))
    with pytest.raises(ValueError, match='BASE_RENDER_INPUT_UNAVAILABLE'):
        saved.load_saved_render_context(run_root=tmp_path, base=base, ticker='EXAMPLE', cache_root=tmp_path)


@pytest.mark.parametrize('status', ['retained', 'unavailable', 'missing_index', 'stale_pin'])
def test_modern_terminal_checks_index_and_never_falls_back_to_legacy(context, status):
    c = context
    auth = c.scope['authorization']
    root = c.directory.parent
    ticker = c.ticker
    omission = dict(status='B2_UNISSUED_TIMEOUT', attempts=1, request_sha256=auth.request_sha256,
                    slot_id=c.scope['slot_id'])
    scope = {k:c.scope[k] for k in ('snapshot_sha256','pass_b_stage_sha256')}
    pin = saved.finalize_render_index(c.directory, {ticker:c.pin}, {ticker:omission}, **scope)
    stage_output = dict(unissued={ticker:omission}, rows={}, retained_context_index_sha256=pin)
    if status == 'unavailable':
        stage_output['render_context_unavailable'] = {ticker:'BASE_RENDER_INPUT_UNAVAILABLE'}
    elif status == 'missing_index':
        del stage_output['retained_context_index_sha256']
    snapshot = scope['snapshot_sha256']
    stages = [c.original_b, _stage('B2', auth.generation_id, snapshot, stage_output)]
    terminal = dict(child_binding={'run_id':auth.generation_id, 'cutoff':c.scope['cutoff']},
                    retained_context_index_sha256=pin, stage_receipts=[])
    for response in stages:
        stage = response['stage']
        saved._store(root/stage.lower()/'response.json', encoded(response), 'result')
        terminal['stage_receipts'].append(dict(status='PASS', stage=stage,
            logical_request_sha256=response['request_sha256'], response_sha256=digest(response)))
    original = c.directory/ticker
    receipt = dict(ordinal=1, generation_id=auth.generation_id, classification='TRANSPORT_FAILURE',
        authorization_sha256=digest(auth.model_dump(mode='json')), request_sha256=auth.request_sha256)
    for name, value in [('request',c.scope['request']),('authorization',auth.model_dump(mode='json')),
                        ('unissued',omission),('attempt-1/receipt',receipt)]:
        saved._store(original/(name+'.json'), encoded(value), 'result')
    base = SimpleNamespace(is_current=True, status='PARTIAL', subjects=(ticker,), consumer_dir=root,
        omitted={ticker:omission}, snapshot_pin=snapshot, terminal=terminal, generation_id=auth.generation_id,
        source_generation_id=auth.source_generation_id, session=date.fromisoformat(c.scope['completed']),
        source_snapshot=lambda: pytest.fail('unexpected legacy snapshot access'))
    kw = dict(run_root=root, base=base, ticker=ticker, cache_root=root/'cache',
              expected_descriptor_sha256=digest('other') if status=='stale_pin' else c.pin)
    if status == 'retained':
        assert saved.load_saved_render_context(**kw).prepared == c.prepared
    else:
        with pytest.raises(ValueError, match='BASE_RENDER_INPUT_UNAVAILABLE'):
            saved.load_saved_render_context(**kw)
