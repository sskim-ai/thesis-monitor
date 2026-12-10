"""Cold QC boundaries. Fixtures are synthetic, with no model/financial calls."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from app.services import quality_comparison_origin as origins
from app.services import quality_comparison_render as render
from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.unified_snapshot_contract import digest, encoded
from app.services.vnext_execution_profile import SOL_62_HIGH_V1
from tests import test_integrated_readback as cold
from tests.test_quality_comparison_render import fake_origin
from tests.test_sol62_integration import profile_timeout


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded(value))


@pytest.mark.parametrize('outcome', ['PASS', 'REJECT', 'TIMEOUT'])
def test_new_origin_uses_original_plan_and_real_cold_verification(monkeypatch, tmp_path, outcome):
    monkeypatch.setattr(cold, 'SOL_HIGH_V2', SOL_62_HIGH_V1)
    monkeypatch.setattr(cold, '_timeout', profile_timeout)
    cycle, plan, journal, ticker = cold.cold_fixture(monkeypatch, tmp_path,
        decision_outcome=outcome)
    run = tmp_path / 'normal-run'
    write(run / 'model-plan.json', dict(model_plan=plan.to_dict(), sha256=plan.sha256))
    terminal = json.loads((cycle / 'terminal.json').read_bytes())
    before = {str(p): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    critical = set()
    verified = origins._integrated_original(cycle, run, terminal['child_binding'], journal, critical)
    assert verified['physical_attempts'] == (5 if outcome == 'TIMEOUT' else 3)
    assert verified['separate_b2_model_calls'] == 0
    assert verified['unissued'] == ([] if outcome == 'PASS' else [ticker])
    assert run / 'model-plan.json' in critical
    assert not (cycle / 'b2').exists()
    assert before == {str(p): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    saved = json.loads((run / 'model-plan.json').read_bytes())
    saved['model_plan']['topology'] = 'CANONICAL_PRODUCTION'
    write(run / 'model-plan.json', saved)
    with pytest.raises(ValueError):
        origins._integrated_original(cycle, run, terminal['child_binding'], journal, set())


def test_new_plan_is_saved_immutably_without_changing_legacy_wire(tmp_path):
    from tests.test_sol62_runtime_policy import plan as make_plan
    plan = make_plan(8, 'kr')
    events = []
    owner = SimpleNamespace(acceptance=lambda: {'source': 'fictional'})
    child = SimpleNamespace(verify=lambda: None, plan=plan, owner=owner, market='kr')
    ledger = SimpleNamespace(path=tmp_path / 'campaign.jsonl',
        identity={'analysis_topology': INTEGRATED},
        state=lambda: {'sources': {'kr': digest(owner.acceptance())}},
        _event=lambda *args, **kwargs: events.append((args, kwargs)))
    SelectedRunLedger.bind_model_plan(ledger, child)
    saved = json.loads((tmp_path / 'model-plan.json').read_bytes())
    assert saved == {'model_plan': plan.to_dict(), 'sha256': plan.sha256}
    assert events[0][1]['sha256'] == saved['sha256']
    before = (tmp_path / 'model-plan.json').read_bytes()
    SelectedRunLedger.bind_model_plan(ledger, child)
    assert (tmp_path / 'model-plan.json').read_bytes() == before
    write(tmp_path / 'model-plan.json', dict(saved, sha256='0' * 64))
    with pytest.raises(ValueError, match='retained_model_plan_changed'):
        SelectedRunLedger.bind_model_plan(ledger, child)


def test_retained_plan_cannot_follow_a_symlink_even_if_bytes_match(tmp_path):
    from tests.test_sol62_runtime_policy import plan as make_plan
    plan = make_plan(8, 'kr')
    owner = SimpleNamespace(acceptance=lambda: {'source': 'fictional'})
    child = SimpleNamespace(verify=lambda: None, plan=plan, owner=owner, market='kr')
    ledger = SimpleNamespace(path=tmp_path / 'campaign.jsonl',
        identity={'analysis_topology': INTEGRATED},
        state=lambda: {'sources': {'kr': digest(owner.acceptance())}},
        _event=lambda *args, **kwargs: None)
    target = tmp_path / 'unrelated-plan.json'
    write(target, {'model_plan': plan.to_dict(), 'sha256': plan.sha256})
    before = target.read_bytes()
    (tmp_path / 'model-plan.json').symlink_to(target)
    with pytest.raises(ValueError, match='retained_model_plan_symlink'):
        SelectedRunLedger.bind_model_plan(ledger, child)
    assert target.read_bytes() == before


@pytest.mark.parametrize('stage,subject,batch', [('MARKET', [], None),
    (BUSINESS, ['EXAMPLE'], 1), (DECISION, ['EXAMPLE'], 1)])
def test_integrated_request_uses_actual_market_canonical_store(tmp_path, stage, subject, batch):
    payload = {'input': {'fixture': stage}, 'prompt': 'fixture', 'response_schema': {}}
    request = dict(payload=payload, payload_sha256=digest(payload), subjects=subject,
        source_generation_id='original-source')
    scope = dict(stage=stage, subjects=subject, batch_id=batch, market='us',
        payload_sha256=digest(payload), build_receipt_sha256=digest(request),
        source_generation='original-source')
    name = {'MARKET': 'market', BUSINESS: 'business-core', DECISION: 'investment-decision'}[stage]
    leaf = subject[0] if stage == DECISION else 'batch-01'
    path = tmp_path / 'market/canonical/sealed/requests' / name / 'us' / leaf / 'request-receipt.json'
    write(path, request)
    critical = set()
    assert origins._request(tmp_path, scope, critical, integrated=True) == (path, request)
    assert path in critical
    write(path, dict(request, payload={'changed': True}))
    with pytest.raises(ValueError, match='original_request_payload_or_scope_changed'):
        origins._request(tmp_path, scope, set(), integrated=True)


def test_completed_transport_with_rejected_subject_is_never_reported_as_accepted(tmp_path):
    consumer, runtime = tmp_path / 'consumer', tmp_path / 'runtime'
    payload = {'input': 'fictional', 'prompt': 'fictional', 'response_schema': {}}
    request = dict(payload=payload, payload_sha256=digest(payload), subjects=['EXAMPLE'],
        source_generation_id='source', execution_generation_id='run')
    scope = dict(stage=DECISION, subjects=['EXAMPLE'], batch_id=1, market='us',
        source_generation='source', plan_sha256='plan', cohort_sha256='cohort',
        security_ids=['security'], payload_sha256=digest(payload), build_receipt_sha256=digest(request))
    write(consumer / 'market/canonical/sealed/requests/investment-decision/us/EXAMPLE/request-receipt.json', request)
    prompt, schema, raw = b'fictional prompt', b'{}', b'{"rejected":"fictional"}'
    pin = hashlib.sha256(raw).hexdigest()
    attempt = dict(attempt_id='attempt', ordinal=1,
        prompt_sha256=hashlib.sha256(prompt).hexdigest(), schema_sha256=hashlib.sha256(schema).hexdigest())
    folder = runtime / 'attempt'
    write(folder / 'production-authorization.json', dict(slot_scope=scope, attempt=attempt))
    write(folder / 'transport-receipt.json', dict(status='PASS', transport=dict(
        model_plan_scope=scope, transport_attempts=1, execution_policy={'retries': 0})))
    write(folder / 'parent-exit.json', dict(status='WORKER_EXITED', child_reaped=True,
        worker_group_reaped=True, returncode=0, raw_bytes=len(raw), raw_sha256=pin))
    (folder / 'approved-input').mkdir()
    (folder / 'approved-input/prompt.txt').write_bytes(prompt)
    (folder / 'approved-input/provider-wire-schema.json').write_bytes(schema)
    (folder / 'raw-output.json').write_bytes(raw)
    rejection = {'EXAMPLE': {'classification': 'SEMANTIC_REJECT', 'errors': ['axis_ref_missing']}}
    state = dict(attempts={'slot': [attempt]}, bound={'slot': scope}, timeouts={},
        accepted={'slot': pin}, semantic_rejected={}, format_rejected={}, physical_calls=1,
        subject_partitions={'slot': {'accepted_subjects': [], 'rejected': rejection}})
    binding = dict(market='us', source_generation='source', plan_sha256='plan',
        cohort_sha256='cohort', run_id='run', analysis_topology=INTEGRATED)
    stages = {DECISION: {'value': {'output': {'rows': {}, 'model_rows': [dict(
        payload_sha256=digest(payload), raw_sha256=pin, subjects=['EXAMPLE'])]}}}}
    models, securities = origins._models(runtime, consumer, state, binding, stages, set())
    assert models[0]['original_status'] == 'REJECTED_PRESERVED'
    assert models[0]['accepted_path'] is None and models[0]['accepted_subjects'] == []
    assert models[0]['rejected_subjects'] == rejection
    assert securities == {'EXAMPLE': 'security'}


def test_integrated_rerender_selects_receipt_and_preserves_holder_without_b2_authority(tmp_path, monkeypatch):
    handle, record = fake_origin(tmp_path, monkeypatch, holder=True)
    record['child_binding']['analysis_topology'] = INTEGRATED
    record.update(holder_context={'original': 'holder'}, stock_reference={'original': 'stock'})
    prepared, receipt = object(), object()
    request, accepted = {'request_sha256': 'old'}, {'original': 'accepted'}
    monkeypatch.setattr(render, '_integrated_detail', lambda *args: (prepared, request, receipt, accepted))
    def forbidden(*args, **kwargs):
        raise AssertionError('integrated rendering cannot mint/use a B2 execution authorization')
    monkeypatch.setattr(render, '_b2', forbidden)
    monkeypatch.setattr(render, 'legacy_render_context', forbidden)
    def finish(p, q, r, a, **kwargs):
        assert (p, q, r, a) == (prepared, request, receipt, accepted)
        assert kwargs['private_holder'] == (record['holder_context'], record['stock_reference'])
        return dict(message_id='006400', generation_id='original-analysis', text='fictional rerender', NO_SEND=True)
    monkeypatch.setattr(render, 'finish_stock_message', finish)
    monkeypatch.setattr(render, '_guidance', lambda request: {'newly_added_model_guidance_applied': False})
    message, details = render._detail(record, render._Reader(record['consumer']), '006400', include_summary=False)
    assert details['status'] == 'RENDERED_FROM_ORIGINAL_INTEGRATED_ACCEPTANCE'
    assert details['holder_status'] == 'RENDERED_FROM_ORIGINAL_ACCEPTED_CONTEXT'
    assert message['NO_SEND'] is True
