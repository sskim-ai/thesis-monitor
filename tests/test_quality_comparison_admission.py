"""Isolated admission/accounting boundaries; no live model or finance calls.

Origin issuance is represented by an explicitly synthetic backend fixture.
The two source-owner boundary tests stub packet validation and subject-input
construction, recording the exact immutable arguments they receive. They do
not claim Native-source integration. Ledger tests exercise the real retry
budget and durable ledger without a live model or completed Mac invocation.
"""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from app.services import prospective_class_c_owner as registration
from app.services import quality_comparison_origin as origins
from app.services.model_execution_plan import compile_model_plan, CORE_SINGLETON_RETRY_V2
from app.services.model_timeout_retry import ALL_MODEL_STAGE_TWO_RETRY_V2, b2_retry_binding
from app.services.production_model_profile import SolHighCallBudget
from app.services.production_source_seal import corpus_index
from app.services.scoped_monitoring_research import admit_quality_comparison_source, QUALITY_PURPOSE
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.unified_snapshot_contract import digest, encoded
from app.services.vnext_execution_profile import SOL_HIGH_V2
from tests import test_c41_combined_retry as fixtures, test_c22bf_timeout as attempts


def _approval(subjects, *, event='QUALITY_MASTER'):
    now = datetime.now(timezone.utc)
    return registration.record_backend_approval(registration.ApprovalDecision(
        event_id=event, approved=True, user_message_sha256=digest('SYNTHETIC_NEW_QUALITY_REQUEST'),
        effective_at=now - timedelta(seconds=1), expires_at=now + timedelta(hours=2),
        subjects=tuple(subjects)))


def _origin(tmp_path, source, *, security_ids=None, cutoff='2026-12-09T00:00:00+00:00',
            original_run='ORIGINAL_COMPLETED', seeds=None):
    run = tmp_path / 'original'
    (run / 'source').mkdir(parents=True)
    original = run / 'source' / 'original.bin'
    original.write_bytes(b'Synthetic immutable collected evidence.\n')
    snapshot = run / 'snapshot.json'
    snapshot.write_bytes(encoded(source))
    frozen = dict(generation_id=source['source_generation_id'])
    seal = dict(generation_id=frozen['generation_id'], source_plan_sha256=digest(frozen),
        files=corpus_index(run / 'source'))
    seal['receipt_sha256'] = digest(seal)
    subjects = sorted(source['stocks'])
    proof = dict(contract=origins.CONTRACT, original_run_id=original_run,
        source_generation=source['source_generation_id'], market=next(iter(source['markets'])),
        subjects=subjects, source_sha256=digest(source), original_child_binding=dict(cutoff=cutoff),
        registration_sha256=digest('original registration'),
        registration_capture_sha256=digest('original registration capture'),
        request_plan_sha256=digest('original source plan'),
        security_ids=security_ids or {t:'security-' + t for t in subjects})
    origin = object.__new__(origins.QualityComparisonOrigin)
    origins._ORIGINS[origin] = dict(pid=os.getpid(), proof=proof, proof_sha256=digest(proof),
        critical={snapshot:sha256(snapshot.read_bytes()).hexdigest()}, source=source,
        run_root=run, seal=seal, frozen=frozen, limitation_seeds=seeds or {})
    return origin, snapshot


def _accounting(tmp_path, *, market='us', subjects=('AAA',), through=None,
                original_subjects=None, selected=None, execution='QUALITY_EXECUTION', first_attempt_cap=None):
    original_subjects = subjects if original_subjects is None else original_subjects
    source = dict(stocks=dict.fromkeys(original_subjects), prepared={}, markets={market:{}},
        source_generation_id='ORIGINAL_SOURCE')
    origin, original = _origin(tmp_path, source)
    base = fixtures.plan_for(market, tuple(subjects))
    cohort = replace(base.cohort, run_id=execution, source_generation='ORIGINAL_SOURCE')
    plan = compile_model_plan(cohort, topology='CANONICAL_PRODUCTION', batch_local_dependencies=True,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, execution_profile=SOL_HIGH_V2.contract)
    policy = b2_retry_binding(plan, ALL_MODEL_STAGE_TWO_RETRY_V2)
    approval = _approval(subjects)
    ledger = SelectedRunLedger(path=tmp_path / 'comparison' / 'campaign.jsonl', approval=approval,
        master_id='QUALITY_MASTER', children={market:dict(generation='ORIGINAL_SOURCE',
            execution_generation=execution, subjects=list(subjects))}, provider_caps={}, max_http=0,
        max_models=policy['maximum'], database_identity=None, staged_markets=True,
        runtime_cap={'endpoints':{'synthetic-accounting-only':[]}}, wallclock_seconds_max=3600,
        timeout_retry_market=market, b2_retry_policy=ALL_MODEL_STAGE_TWO_RETRY_V2,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, quality_origin=origin,
        quality_selected_subjects=selected, quality_through_stage=through, quality_first_attempt_cap=first_attempt_cap)
    selection = {key:deepcopy(ledger.identity['quality_source'][key]) for key in (
        'original_subjects', 'selected_subjects', 'excluded_subjects', 'selection_explicit')}
    selection.update(original_source_sha256=digest(source), source_projection_sha256=digest('projection'))
    receipt = dict(quality_origin_sha256=digest(origins._record(origin)['proof']),
        quality_approval_sha256=ledger.identity['approval_sha256'], purpose=QUALITY_PURPOSE,
        quality_source_selection=selection, generation_id=execution, source_generation_id='ORIGINAL_SOURCE',
        subjects=list(subjects), request_plan_sha256=digest('original source plan'))
    ledger._event('QUALITY_SOURCE_ADMITTED', market=market, receipt=receipt)
    ledger._event('MODEL_PLAN', market=market, sha256=plan.sha256, slots=len(plan.slots),
        slot_ids=[s.slot_id for s in plan.slots], slot_stages=policy['slot_stages'], b2_retry_binding=policy)
    budget = SolHighCallBudget(plan=plan, approved_max_invocations=policy['maximum'],
        approved_plan_sha256=plan.sha256, journal_path=tmp_path / 'comparison' / 'model-events.jsonl',
        run_ledger=ledger, b2_retry_policy=ALL_MODEL_STAGE_TWO_RETRY_V2)
    return origin, original, approval, plan, ledger, budget


def _accept(budget, slot, ordinal):
    request = fixtures.payload_for(budget.plan, slot)
    scope = budget.bind_stage(slot.stage, request)
    budget.consume(None, slot.stage, request['payload_sha256'], slot_scope=scope,
        attempt=attempts.attempt(ordinal))
    budget.record_acceptance(slot.slot_id, payload_sha256=request['payload_sha256'],
        output_sha256=digest('synthetic-output-' + slot.slot_id))


def _boundary_source(monkeypatch, subjects=('MU',)):
    """Only unit ports are substituted; production has no injection switch."""
    from app.services import canonical_monitoring_input as inputs
    from app.services import canonical_native_source_owner as native
    from app.services import scoped_monitoring_research as scoped
    source = dict(source_generation_id='ORIGINAL_SOURCE',
        markets={'us':{'packet':{'assessment_date':'2026-12-09'}}},
        stocks={}, prepared={}, valuation_contexts={}, whole_source_sha256=digest('original whole'),
        coverage={'original':'coverage'}, census={'original':'census'})
    seeds, calls = {}, []
    for ticker in subjects:
        seeds[ticker] = dict(ticker=ticker, limitation='original bounded seed')
        stock = dict(ticker=ticker, market='us', fresh_run_id='ORIGINAL_SOURCE',
            canonical_security_id='security-' + ticker, status='PASS', mandatory_missing=[],
            component_binding=[dict(requirement='MANDATORY', eligible=True, selected_value_in_packet=True)],
            packet=dict(generated_at='2026-12-09T00:00:00+00:00', stocks=[{'ticker':ticker}]),
            input_hashes={'local':digest(seeds[ticker])})
        authority = dict(status='PASS', authority_errors=[], authority_records=[dict(ref_id='denied',
            allowed_uses=['CONTEXT'], prohibited_uses=['OVERALL_DIRECTION', 'HOLDER_STANCE'],
            authority_state='RESOLVED', denial_reasons=['SYNTHETIC_LIMITED_SOURCE'])])
        source['stocks'][ticker] = stock
        source['prepared'][ticker] = dict(mode='UNKNOWN_LIMIT', view=deepcopy(stock),
            view_receipt={'raw_source_sha256':digest(stock)}, source_authority=authority,
            recovery={'original':'limitation'}, initial_chain={'execution_generation_id':'ORIGINAL_COMPLETED'},
            catalog={'original':'catalog'}, subject={'original':'subject'}, core_input={'original':'core'})
        source['valuation_contexts'][ticker] = {'original':'valuation'}
    def verified(stock):
        assert stock['ticker'] in source['stocks']
        assert stock == source['stocks'][stock['ticker']]
        return SimpleNamespace(core_refs=frozenset())
    def subject_inputs(view, authority, receipt, *, generation):
        prior = source['prepared'][view['ticker']]
        assert (view, authority, receipt) == (prior['view'], prior['source_authority'], prior['view_receipt'])
        calls.append(dict(ticker=view['ticker'], execution_generation=generation,
            view_sha256=digest(view), authority_sha256=digest(authority), receipt_sha256=digest(receipt)))
        return ({'new':'catalog'}, {'decision_evidence':[]}, dict(authority=deepcopy(authority),
            source_generation_id='ORIGINAL_SOURCE', execution_generation_id=generation))
    monkeypatch.setattr(scoped, 'verified_owned_packet_view', verified)
    monkeypatch.setattr(native, 'verified_owned_packet_view', verified)
    monkeypatch.setattr(inputs, 'subject_inputs', subject_inputs)
    return source, seeds, calls


def test_existing_source_owner_creates_only_new_execution_chain(tmp_path, monkeypatch):
    source, seeds, calls = _boundary_source(monkeypatch)
    old_ledger = tmp_path / 'old-ledger.jsonl'
    old_ledger.write_bytes(b'{"state":"ORIGINAL_TERMINAL_MUST_REMAIN"}\n')
    old_bytes, source_pin = old_ledger.read_bytes(), digest(source)
    origin, snapshot = _origin(tmp_path, source, seeds=seeds)
    approval = _approval(('MU',))
    def forbidden(*args, **kwargs):
        raise AssertionError('quality comparison must not collect or open an operating database')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    new, owner, cohort = admit_quality_comparison_source(origin=origin, approval=approval,
        execution_generation='NEW_QUALITY_EXECUTION', enabled=True)
    cohort.verify_source_owner(owner)
    assert new['stocks'] == source['stocks']
    for key in ('view', 'view_receipt', 'source_authority', 'recovery', 'mode'):
        assert new['prepared']['MU'][key] == source['prepared']['MU'][key]
    assert new['prepared']['MU']['initial_chain']['execution_generation_id'] == 'NEW_QUALITY_EXECUTION'
    assert new['prepared']['MU']['initial_chain']['source_generation_id'] == 'ORIGINAL_SOURCE'
    assert calls == [dict(ticker='MU', execution_generation='NEW_QUALITY_EXECUTION',
        view_sha256=digest(source['prepared']['MU']['view']),
        authority_sha256=digest(source['prepared']['MU']['source_authority']),
        receipt_sha256=digest(source['prepared']['MU']['view_receipt']))]
    assert cohort.limitation_subjects == ('MU',) and owner.limitation_seed('MU') == seeds['MU']
    assert owner.acceptance()['quality_source_selection']['original_source_sha256'] == source_pin
    assert digest(source) == source_pin and old_ledger.read_bytes() == old_bytes
    assert snapshot.read_bytes() == encoded(source)
    registration.revoke_approval(approval)
    with pytest.raises(ValueError, match='approval'):
        owner.source()


def test_explicit_subset_keeps_original_proof_and_excluded_subjects(tmp_path, monkeypatch):
    source, seeds, calls = _boundary_source(monkeypatch, subjects=('IBM', 'MU'))
    origin, original = _origin(tmp_path, source, seeds=seeds)
    approval = _approval(('MU',))
    with pytest.raises(ValueError, match='fresh_model_only_scope'):
        admit_quality_comparison_source(origin=origin, approval=approval,
            execution_generation='NEW_QUALITY_EXECUTION', enabled=True)
    new, owner, cohort = admit_quality_comparison_source(origin=origin, approval=approval,
        execution_generation='NEW_QUALITY_EXECUTION', selected_subjects=['MU'], enabled=True)
    proof = owner.acceptance()['quality_source_selection']
    assert proof['original_subjects'] == ['IBM', 'MU']
    assert proof['selected_subjects'] == ['MU'] and proof['excluded_subjects'] == ['IBM']
    assert proof['selection_explicit'] is True
    assert proof['original_source_sha256'] == digest(source)
    assert proof['source_projection_sha256'] != proof['original_source_sha256']
    assert new['stocks'] == {'MU':source['stocks']['MU']}
    assert new['markets'] == source['markets']
    assert new['coverage'] == source['coverage'] and new['census'] == source['census']
    assert original.read_bytes() == encoded(source)
    cohort.verify_source_owner(owner)
    assert [call['ticker'] for call in calls] == ['MU']


def test_missing_original_limitation_seed_blocks_before_owner_or_model(tmp_path):
    # This exercises an admission prerequisite, not a valid WRD packet fixture.
    source = dict(source_generation_id='ORIGINAL_SOURCE', markets={'us':{}},
        stocks={'WRD':{}}, prepared={'WRD':{'mode':'UNKNOWN_LIMIT'}}, valuation_contexts={'WRD':{}},
        whole_source_sha256=digest('whole'))
    origin, original = _origin(tmp_path, source)
    with pytest.raises(ValueError, match='original_limitation_seeds_required'):
        admit_quality_comparison_source(origin=origin, approval=_approval(('WRD',)),
            execution_generation='NEW_QUALITY_EXECUTION', enabled=True)
    assert original.read_bytes() == encoded(source)
    assert not (tmp_path / 'comparison').exists()


@pytest.mark.parametrize('event,value', [
    ('DB_INTENT', {}), ('DB_OPEN', {}), ('REGISTRATION', {}), ('PHYSICAL_INTENT', {}),
    ('PLAN', {}), ('CAPTURE', {}), ('SOURCE', {}), ('INTENT', {'kind':'HTTP'}),
    ('RETAINED_SOURCE_ADMITTED', {}), ('MODEL_RETAINED', {}),
])
def test_comparison_ledger_denies_all_financial_and_old_execution_ports(tmp_path, event, value):
    _, _, _, _, ledger, _ = _accounting(tmp_path)
    before = ledger.path.read_bytes()
    with pytest.raises(ValueError, match='no_financial_or_database_authority'):
        ledger._event(event, **value)
    assert ledger.path.read_bytes() == before
    assert ledger.state()['model_total'] == ledger.state()['http_total'] == ledger.state()['db_connection_attempts'] == 0


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_prefix_accounting_stops_before_later_stage_and_not_as_render(tmp_path, market):
    _, original, _, plan, ledger, budget = _accounting(tmp_path, market=market, through='MARKET')
    before = original.read_bytes()
    _accept(budget, plan.slots[0], 1)
    next_slot = plan.slots[1]
    request = fixtures.payload_for(plan, next_slot)
    scope = budget.bind_stage(next_slot.stage, request)
    with pytest.raises(ValueError, match='later_stage_call_not_authorized'):
        ledger.before_model(plan, scope, attempt=attempts.attempt(2))
    with pytest.raises(ValueError, match='not_render_completion'):
        ledger._event('RENDER_MARKET', market=market)
    from app.services.selected_run_lifecycle import _quality_prefix_accounting
    accounting = _quality_prefix_accounting(ledger.state(), ledger.identity, market, 'MARKET')
    ledger._event('QUALITY_STAGE_COMPLETE', market=market, stage='MARKET', plan_sha256=plan.sha256,
        accounting=accounting, result_sha256=digest('stage result'))
    state = ledger.state()
    assert state['state'] == 'QUALITY_STAGE_COMPLETE_NO_SEND' and not state['rendered_markets']
    assert state['model_total'] == 1 and state['http_total'] == 0
    assert state['quality_stage_complete']['accounting']['accepted_slots'] == [plan.slots[0].slot_id]
    assert original.read_bytes() == before
    with pytest.raises(ValueError, match='terminal_no_new_work'):
        ledger.before_model(plan, budget.bound[plan.slots[0].slot_id], attempt=attempts.attempt(3))


def test_unaccepted_prefix_cannot_claim_stage_completion(tmp_path):
    _, _, _, _, ledger, _ = _accounting(tmp_path, through='CORE')
    from app.services.selected_run_lifecycle import _quality_prefix_accounting
    with pytest.raises(ValueError, match='prefix_incomplete'):
        _quality_prefix_accounting(ledger.state(), ledger.identity, 'us', 'CORE')


def test_subset_and_old_execution_require_explicit_new_scope(tmp_path):
    with pytest.raises(ValueError, match='fresh_model_only_approval_scope'):
        _accounting(tmp_path / 'implicit', subjects=('AAA',), original_subjects=('AAA', 'BBB'))
    _, _, _, _, ledger, _ = _accounting(tmp_path / 'explicit', subjects=('AAA',),
        original_subjects=('AAA', 'BBB'), selected=['AAA'])
    assert ledger.identity['quality_source']['excluded_subjects'] == ['BBB']
    with pytest.raises(ValueError, match='fresh_model_only_approval_scope'):
        _accounting(tmp_path / 'old', execution='ORIGINAL_COMPLETED')
