"""Cross-process archived reading with synthetic, ordinarily built projections.

Only completed-origin issuance is represented by a backend fixture.  The
canonical owned builder, derivative, original HMAC rejection and scoped read
checks are real.  No private financial input, financial call or model call.
"""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
import json
import multiprocessing
from pathlib import Path
import subprocess
import sys

import pytest

from app.services import quality_comparison_origin as origins
from app.services.direction_timing_ownership_service import verified_owned_packet_view
from app.services.quality_comparison_owned_read import archived_owned_read
from app.services.unified_snapshot_contract import digest, encoded
from tests.test_quality_comparison_admission import _approval, _origin, _accounting, _accept


def _make_archive(tickers=('AAA', 'BBB'), envelope_kind=None):
    """Run in a different interpreter so live seals cannot accidentally pass."""
    from app.services.cross_market_decision_engine_service import build_decision_evidence_packet
    from app.services.direction_timing_ownership_service import build_owned_evidence_packet
    from app.services.owned_evidence_derivative import restrict_owned_evidence
    from scripts.r2b_r2_contract import CONTRACT
    from scripts.m12da_source_use_contract import build_trusted_source_authority_manifest
    from scripts import r2b_r2_contract as contract
    source = dict(source_generation_id='ORIGINAL_SOURCE', stocks={}, prepared={},
        markets={'us': {'packet':{'assessment_date':'2026-12-09'}}},
        valuation_contexts={}, whole_source_sha256=digest('synthetic whole'))
    for ticker in tickers:
        fact = dict(fact_id='earnings:unadmitted', fact_type='earnings', as_of_date='2026-06-30',
            source='synthetic_unadmitted_context', fields={'reported_value': 10})
        native = dict(ticker=ticker, company_name='Synthetic comparison fixture', fact_catalog=[fact],
            thesis={}, current_price_context={'availability':'unavailable', 'current_price':None})
        packet = dict(packet_id='ORIGINAL_SOURCE:us:' + ticker, market='us',
            generated_at='2026-12-09T00:00:00+00:00', assessment_date='2026-12-09', stocks=[native])
        if envelope_kind:
            from app.services import reported_business_projection as business
            from app.services import reported_comparison_context as comparison
            module, field = (business, 'reported_business_projection') if envelope_kind == 'business' else (
                comparison, 'reported_comparison_context')
            payload = dict(contract=module.CONTRACT, ticker=ticker, packet_id=packet['packet_id'],
                assessment_date=packet['assessment_date'], entries={}, stock_sha256=digest(native),
                packet_metadata_sha256=digest({k:v for k,v in packet.items() if k != 'stocks'}))
            if envelope_kind == 'business':
                payload['entries'][fact['fact_id']] = business.ReportedBusinessProjection(
                    kind='QUALITY', ticker=ticker, market='us', security_id='security-' + ticker,
                    issuer_id='synthetic-issuer', source_generation='ORIGINAL_SOURCE',
                    packet_id=packet['packet_id'], projection_at=packet['generated_at'],
                    fact_id=fact['fact_id'], fact_sha256=digest(fact),
                    acquisition_sha256=digest('synthetic acquisition'),
                    selected_owner_sha256=digest('synthetic selected owner'),
                    projection_sha256=digest('synthetic projection'), quality_sha256=digest('synthetic quality'),
                    source_window_sha256=digest('synthetic window'), allowed_uses=('CONTEXT',)).model_dump(mode='json')
            native[field] = dict(payload=payload, signature=module._signature(payload))
        evidence = build_decision_evidence_packet(packet=packet, stock=native)
        owned = build_owned_evidence_packet(evidence, stock=native)
        raw = dict(ticker=ticker, market='us', packet=packet,
            evidence_packet=evidence.model_dump(mode='json'), ownership=owned.model_dump(mode='json'),
            fresh_run_id='ORIGINAL_SOURCE', canonical_security_id='security-' + ticker,
            status='PASS', mandatory_missing=[],
            component_binding=[dict(requirement='MANDATORY', eligible=True, selected_value_in_packet=True)],
            input_hashes={'local':digest({'ticker':ticker, 'limitation':'synthetic original'})})
        kept = tuple(ref.ref_id for ref in evidence.evidence if ref.ref_id.startswith('quality:'))
        assert kept and len(kept) < len(evidence.evidence)
        child = restrict_owned_evidence(owned, retained_refs=kept, purpose='DENIED_USE_FILTER')
        view = deepcopy(raw)
        view.update(evidence_packet=child.source_packet.model_dump(mode='json'),
                    ownership=child.model_dump(mode='json'))
        catalog = contract.build_subject_catalog(context=dict(evidence_packets=[view['evidence_packet']],
            evidence_ownership=[dict(ticker=ticker, core_ref_ids=sorted(child.core_refs),
                timing_ref_ids=sorted(child.timing_refs))]), ticker=ticker, atomic_claims=[])
        authority = dict(authority=build_trusted_source_authority_manifest(ticker=ticker,
            source_generation_id='ORIGINAL_SOURCE', catalog=catalog,
            source_metadata=view['evidence_packet']['evidence']))
        receipt = dict(contract=CONTRACT, ticker=ticker, raw_source_sha256=digest(raw),
            raw_authority_sha256=digest(authority), derived_evidence_sha256=digest(view['evidence_packet']),
            denied_refs=sorted(set(ref.ref_id for ref in evidence.evidence) - set(kept)),
            strategy={'status':'NOT_PRESENT'}, canonical_time_changes=0, time_errors=[], authority_widened=False)
        receipt['receipt_sha256'] = digest(receipt)
        source['stocks'][ticker] = raw
        source['prepared'][ticker] = dict(view=view, source_authority=authority, view_receipt=receipt,
            mode='UNKNOWN_LIMIT', recovery={}, initial_chain={'execution_generation_id':'ORIGINAL_COMPLETED'})
        source['valuation_contexts'][ticker] = {}
    return source


def _archive(kind=None):
    command = ('import json; from tests.test_quality_comparison_owned_read import _make_archive; '
               'print(json.dumps(_make_archive(envelope_kind=' + repr(kind) + ')))')
    result = subprocess.run([sys.executable, '-c', command], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


@pytest.fixture(scope='module')
def source():
    return _archive()


def test_default_current_process_verification_remains_unchanged_without_archive_scope():
    source = _make_archive(('AAA',), envelope_kind='business')
    raw, view = source['stocks']['AAA'], source['prepared']['AAA']['view']
    verified_owned_packet_view(raw)
    verified_owned_packet_view(view)
    changed = deepcopy(raw)
    changed['ownership']['sector_framework'] = 'changed'
    with pytest.raises(ValueError, match='legacy_context_backend_seal_mismatch'):
        verified_owned_packet_view(changed)
    changed = deepcopy(view)
    changed['ownership']['source_packet']['company_name'] = 'changed'
    with pytest.raises(ValueError, match='owned_derivative_payload_mismatch'):
        verified_owned_packet_view(changed)


def test_cross_process_exact_root_and_narrowed_view_only_and_original_unchanged(tmp_path, source):
    source = deepcopy(source)
    origin, path = _origin(tmp_path, source)
    original_bytes = path.read_bytes()
    original_payload = encoded(source)
    raw, view = source['stocks']['AAA'], source['prepared']['AAA']['view']
    from app.services import owned_evidence_derivative as derivative
    registry_before = dict(derivative._ISSUED)
    with pytest.raises(ValueError, match='legacy_context_backend_seal_mismatch'):
        verified_owned_packet_view(raw)
    with pytest.raises(ValueError, match='owned_derivative_unissued_or_wrong_scope'):
        verified_owned_packet_view(view)
    with archived_owned_read(origin, subjects=('AAA',)) as proof:
        assert proof['read_only'] and not proof['source_authority_issued']
        assert isinstance(verified_owned_packet_view(raw).timing_refs, frozenset)
        verified_owned_packet_view(view)
        assert dict(derivative._ISSUED) == registry_before
        with pytest.raises(ValueError, match='legacy_context_backend_seal_mismatch'):
            verified_owned_packet_view(source['stocks']['BBB'])
        with pytest.raises(ValueError, match='nested_scope_forbidden'):
            with archived_owned_read(origin):
                pass
    assert path.read_bytes() == original_bytes and encoded(source) == original_payload
    with pytest.raises(ValueError, match='legacy_context_backend_seal_mismatch'):
        verified_owned_packet_view(raw)
    with pytest.raises(ValueError, match='owned_derivative_unissued_or_wrong_scope'):
        verified_owned_packet_view(view)


def test_exact_membership_rejects_mutation_other_origin_and_scope_reuse(tmp_path, source):
    origin, _ = _origin(tmp_path/'one', deepcopy(source))
    other = _archive()
    other_origin, _ = _origin(tmp_path/'two', other)
    raw = source['stocks']['AAA']
    wrong = deepcopy(raw)
    wrong['ownership']['sector_framework'] = 'financials'
    with archived_owned_read(origin):
        saved = copy_context()
        with pytest.raises(ValueError):
            verified_owned_packet_view(wrong)
        with pytest.raises(ValueError, match='legacy_context_backend_seal_mismatch'):
            verified_owned_packet_view(other['stocks']['AAA'])
    with pytest.raises(ValueError, match='scope_inactive_or_wrong_process_thread'):
        saved.run(verified_owned_packet_view, raw)
    with archived_owned_read(other_origin):
        verified_owned_packet_view(other['stocks']['AAA'])


def test_copied_context_cannot_escape_thread_or_process(tmp_path, source):
    origin, _ = _origin(tmp_path, deepcopy(source))
    raw = source['stocks']['AAA']
    with archived_owned_read(origin):
        context = copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(context.run, verified_owned_packet_view, raw)
            with pytest.raises(ValueError, match='scope_inactive_or_wrong_process_thread'):
                future.result()
        if 'fork' in multiprocessing.get_all_start_methods():
            ctx = multiprocessing.get_context('fork')
            parent, child = ctx.Pipe()
            def worker():
                try:
                    verified_owned_packet_view(raw)
                except ValueError as exc:
                    child.send(str(exc))
                else:
                    child.send('UNEXPECTED_PASS')
                child.close()
            process = ctx.Process(target=worker)
            process.start()
            child.close()
            assert parent.poll(5)
            assert 'owner_process_mismatch' in parent.recv()
            process.join(5)
            assert process.exitcode == 0


@pytest.mark.parametrize('kind', ('business', 'comparison'))
def test_nested_envelope_exact_membership_keeps_native_binding_checks(tmp_path, kind):
    source = _archive(kind)
    origin, _ = _origin(tmp_path, source)
    raw = source['stocks']['AAA']
    native = raw['packet']['stocks'][0]
    fact = native['fact_catalog'][0]
    packet = raw['evidence_packet']
    from app.services.reported_business_projection import projection_for_fact
    from app.services.reported_comparison_context import context_for_fact
    function = projection_for_fact if kind == 'business' else context_for_fact
    args = dict(ticker='AAA', packet_id=packet['packet_id'], assessment_date=packet['assessment_date'])
    if kind == 'business':
        args['market'] = 'us'
    with pytest.raises(ValueError, match='unissued_or_changed'):
        function(native, fact, **args)
    with archived_owned_read(origin, subjects=('AAA',)):
        value = function(native, fact, **args)
        assert value is None if kind == 'comparison' else value.allowed_uses == ('CONTEXT',)
        for changed_native, changed_fact, changed_args in (
            (dict(native, company_name='changed'), fact, args),
            (native, dict(fact, fields={'reported_value':100}), args),
            (native, fact, dict(args, ticker='BBB')),
            (native, fact, dict(args, packet_id='other-packet'))):
            with pytest.raises(ValueError, match='unissued_or_changed'):
                function(changed_native, changed_fact, **changed_args)
    with pytest.raises(ValueError, match='unissued_or_changed'):
        function(native, fact, **args)


def test_nested_business_use_gate_remains_after_archived_membership(tmp_path):
    source = _archive('business')
    native = source['stocks']['AAA']['packet']['stocks'][0]
    entry = native['reported_business_projection']['payload']['entries']['earnings:unadmitted']
    entry['allowed_uses'] = ['OVERALL_DIRECTION']
    origin, _ = _origin(tmp_path, source)
    with pytest.raises(ValueError, match='business_projection_fact_or_use_mismatch'):
        with archived_owned_read(origin):
            pass


@pytest.mark.parametrize('mutation', ('owned_semantics', 'view_ref', 'view_receipt', 'source_hash', 'packet_identity'))
def test_tampered_original_or_derivative_cannot_issue_read_proof(tmp_path, source, mutation):
    changed = deepcopy(source)
    if mutation == 'owned_semantics':
        # Even a test-origin pinned to this bad context must not bypass the
        # canonical builder.  Rehashing does not recreate semantic ownership.
        from app.services.direction_timing_ownership_service import OwnedEvidencePacket
        from app.services.legacy_context_authority import _payload_identity
        own = changed['stocks']['AAA']['ownership']
        own['sector_framework'] = 'banks'
        own['backend_seal']['payload_sha256'] = _payload_identity(OwnedEvidencePacket.model_validate(own))
    elif mutation == 'view_ref':
        changed['prepared']['AAA']['view']['ownership']['backend_seal']['retained_refs'] = ['made-up-ref']
    elif mutation == 'view_receipt':
        changed['prepared']['AAA']['view_receipt']['raw_source_sha256'] = digest('changed')
    elif mutation == 'packet_identity':
        changed['stocks']['AAA']['packet']['packet_id'] = 'different packet'
    origin, _ = _origin(tmp_path, changed)
    if mutation == 'source_hash':
        changed['stocks']['AAA']['packet']['stocks'][0]['company_name'] = 'changed after pin'
    with pytest.raises(ValueError, match='quality_owned_read_'):
        with archived_owned_read(origin):
            pass


def test_current_approval_is_distinct_revocable_and_has_no_source_authority(tmp_path, source):
    from app.services.prospective_class_c_owner import revoke_approval
    origin, _ = _origin(tmp_path, deepcopy(source))
    approval = _approval(('AAA',))
    raw = source['stocks']['AAA']
    with archived_owned_read(origin, subjects=('AAA',), approval=approval,
                             execution_generation='NEW_COMPARISON'):
        verified_owned_packet_view(raw)
        revoke_approval(approval)
        with pytest.raises(ValueError, match='prospective_live_operator_approval_required'):
            verified_owned_packet_view(raw)
    approval = _approval(('AAA',))
    try:
        with pytest.raises(ValueError, match='fresh_model_only_scope_required'):
            with archived_owned_read(origin, subjects=('AAA',), approval=approval,
                                     execution_generation='ORIGINAL_SOURCE'):
                pass
    finally:
        revoke_approval(approval)


def test_archived_source_factory_uses_actual_common_chain_and_new_model_plan(tmp_path, source):
    """Synthetic UNKNOWN_LIMIT pipeline, no packet/chain validator substitution.

    This proves ordinary common ownership and chain integration after a new
    process starts.  It is not a financial/Native38 or Mac-original positive.
    """
    from app.services.prospective_class_c_owner import revoke_approval
    from app.services.scoped_monitoring_research import admit_quality_comparison_source
    from app.services.model_execution_plan import compile_model_plan, CORE_SINGLETON_RETRY_V2
    from app.services.research_no_send_run import MarketResearchChild
    source = deepcopy(source)
    seeds = {t: {'ticker':t, 'limitation':'synthetic original'} for t in source['stocks']}
    origin, path = _origin(tmp_path, source, seeds=seeds)
    before = path.read_bytes()
    approval = _approval(('AAA',))
    owner = None
    try:
        with archived_owned_read(origin, subjects=('AAA',), approval=approval,
                                 execution_generation='NEW_QUALITY_EXECUTION'):
            new, owner, cohort = admit_quality_comparison_source(origin=origin, approval=approval,
                execution_generation='NEW_QUALITY_EXECUTION', selected_subjects=('AAA',), enabled=True)
            prepared = new['prepared']['AAA']
            assert prepared['initial_chain']['validation']['status'] == 'PASS'
            assert prepared['initial_chain']['source_generation_id'] == 'ORIGINAL_SOURCE'
            assert prepared['initial_chain']['execution_generation_id'] == 'NEW_QUALITY_EXECUTION'
            assert new['stocks']['AAA'] == source['stocks']['AAA']
            assert prepared['view'] == source['prepared']['AAA']['view']
            assert prepared['mode'] == 'UNKNOWN_LIMIT'
            plan = compile_model_plan(cohort, topology='CANONICAL_PRODUCTION', batch_local_dependencies=True,
                core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, execution_profile='SOL_61_HIGH_EXECUTION_V2')
            MarketResearchChild(plan, owner, include_summary=True).verify()
            assert cohort.limitation_subjects == ('AAA',)
            assert path.read_bytes() == before
    finally:
        if owner is not None:
            owner.close()
        revoke_approval(approval)


def test_completed_quality_ledger_revocation_preserves_terminal_and_accounting(tmp_path):
    from app.services.prospective_class_c_owner import revoke_approval
    origin, _, approval, plan, ledger, budget = _accounting(tmp_path, through='MARKET')
    for i, slot in enumerate(plan.slots):
        if slot.stage == 'MARKET':
            _accept(budget, slot, i+1)
    result = dict(status='QUALITY_STAGE_COMPLETE_NO_SEND', NO_SEND=True, through_stage='MARKET')
    # The public terminal method requires an actual child.  This real-ledger
    # boundary test supplies the same event after real slot acceptance.
    from app.services.selected_run_lifecycle import _quality_prefix_accounting
    ledger._event('QUALITY_STAGE_COMPLETE', market='us', stage='MARKET',
        plan_sha256=plan.sha256, accounting=_quality_prefix_accounting(
            ledger.state(), ledger.identity, 'us', 'MARKET'), result_sha256=digest(result))
    before = ledger.state()
    revoke_approval(approval)
    after = ledger.state()
    assert after['state'] == before['state'] == 'QUALITY_STAGE_COMPLETE_NO_SEND'
    assert after['quality_approval_revoked'] is True
    for key in ('models', 'http_total', 'db_connection_attempts', 'model_acceptances'):
        assert after.get(key) == before.get(key)
    assert json.loads(ledger.path.read_text().splitlines()[-1])['event'] == 'STOP'

