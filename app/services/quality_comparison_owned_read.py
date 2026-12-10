"""Scoped semantic reading of exact owned projections from a completed origin.

Old process HMACs and derivative registries are not restored or reissued.  A
current canonical builder independently checks the archived root's semantic
payload; its temporary seal is discarded.  Exact archived, narrowing-only
views can then be read in this process/thread/context for comparison only.
This module grants no Source collection, model dispatch or delivery authority.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import os
import threading

from app.services.unified_snapshot_contract import digest


_ACTIVE = ContextVar('quality_comparison_owned_read', default=None)
_PID = os.getpid()


def _require(condition, reason):
    if not condition:
        raise ValueError('quality_owned_read_' + reason)


def _current():
    row = _ACTIVE.get()
    if row is None:
        return None
    _require(row['open'] and row['pid'] == os.getpid() == _PID
             and row['thread'] == threading.get_ident(), 'scope_inactive_or_wrong_process_thread')
    from app.services.quality_comparison_origin import origin_record
    record = origin_record(row['origin'])
    _require(digest(record['proof']) == row['origin_sha256'], 'origin_changed')
    if row['approval'] is not None:
        from app.services.prospective_class_c_owner import _approval
        decision = _approval(row['approval'])
        _require(digest(decision.model_dump(mode='json')) == row['approval_sha256'],
                 'current_approval_changed')
    return row


def permits_archived_envelope(stock, fact, *, kind, ticker, packet_id,
                              assessment_date, market=None):
    """Exact original envelope membership, followed by the ordinary verifier.

The caller still checks its stock binding, entry, fact hash, time and allowed
uses.  No archived signature is represented as a current-process signature.
"""
    row = _current()
    if row is None:
        return False
    field = {'business': 'reported_business_projection',
             'comparison': 'reported_comparison_context'}.get(kind)
    if field is None:
        return False
    key = (kind, ticker, packet_id, assessment_date)
    expected = row['envelopes'].get(key)
    return bool(expected and (market is None or market == expected['market'])
        and digest(stock) == expected['stock_sha256']
        and digest(stock.get(field)) == expected['envelope_sha256']
        and digest(fact) in expected['fact_sha256s'])


def permits_archived_owned(context, *, scope):
    """Read exact original owned bytes after independent semantic validation."""
    row = _current()
    if row is None or scope != 'OWNED_EVIDENCE':
        return False
    return digest(context.model_dump(mode='json')) in row['owned']


def _register_envelopes(row, raw, packet):
    stocks = raw['packet']['stocks']
    _require(len(stocks) == 1 and stocks[0].get('ticker') == packet.ticker,
             'single_original_stock_required')
    stock = stocks[0]
    facts = stock.get('fact_catalog', ())
    _require(len(facts) == len({f['fact_id'] for f in facts}), 'duplicate_original_fact')
    for kind, field in (('business', 'reported_business_projection'),
                        ('comparison', 'reported_comparison_context')):
        envelope = stock.get(field)
        if envelope is None:
            continue
        _require(isinstance(envelope, dict) and set(envelope) == {'payload', 'signature'}
                 and isinstance(envelope['signature'], str), 'original_envelope_shape')
        key = (kind, packet.ticker, packet.packet_id, packet.assessment_date)
        _require(key not in row['envelopes'], 'duplicate_original_envelope')
        row['envelopes'][key] = dict(market=packet.market, stock_sha256=digest(stock),
            envelope_sha256=digest(envelope), fact_sha256s=frozenset(digest(f) for f in facts))
    return stock


def _root(row, raw, *, ticker, market):
    from app.services.cross_market_decision_engine_service import DecisionEvidencePacket
    from app.services.direction_timing_ownership_service import (
        OwnedEvidencePacket, build_owned_evidence_packet,
    )
    from app.services.legacy_context_authority import LegacyContextSeal, _payload_identity
    from app.services.reported_business_projection import validate_packet_binding

    packet = DecisionEvidencePacket.model_validate(raw['evidence_packet'])
    owned = OwnedEvidencePacket.model_validate(raw['ownership'])
    _require(raw.get('ticker') == ticker and raw.get('market') == market
             and packet.ticker == ticker and packet.market == market
             and owned.source_packet == packet
             and all(raw['packet'].get(key) == getattr(packet, key)
                     for key in ('packet_id', 'market', 'assessment_date')), 'original_root_identity')
    seal = owned.backend_seal
    _require(isinstance(seal, LegacyContextSeal) and seal.scope == 'OWNED_EVIDENCE'
             and seal.payload_sha256 == _payload_identity(owned), 'original_root_payload')
    stock = _register_envelopes(row, raw, packet)
    validate_packet_binding(stock, raw['packet'])
    # This is a deterministic common-builder read proof.  The temporary
    # context and its new process seal are never stored, returned or installed
    # in the archived Source.  Native indicator values are not recalculated.
    rebuilt = build_owned_evidence_packet(packet, stock=stock)
    _require(rebuilt.model_dump(mode='json', exclude={'backend_seal'})
             == owned.model_dump(mode='json', exclude={'backend_seal'}),
             'canonical_semantic_payload_changed')
    row['owned'].add(digest(owned.model_dump(mode='json')))
    return owned


def _view(row, raw, prepared, parent):
    from app.services.direction_timing_ownership_service import OwnedEvidencePacket
    from app.services.legacy_context_authority import _payload_identity
    from app.services.owned_evidence_derivative import OwnedEvidenceDerivativeSeal
    from scripts.r2b_r2_contract import CONTRACT

    view, receipt = prepared['view'], prepared['view_receipt']
    _require({k: v for k, v in view.items() if k not in {'ownership', 'evidence_packet'}}
             == {k: v for k, v in raw.items() if k not in {'ownership', 'evidence_packet'}},
             'non_evidence_source_changed')
    child = OwnedEvidencePacket.model_validate(view['ownership'])
    _require(child.source_packet.model_dump(mode='json') == view['evidence_packet'],
             'derived_packet_mismatch')
    parent_refs = tuple(ref.ref_id for ref in parent.source_packet.evidence)
    kept = tuple(ref.ref_id for ref in child.source_packet.evidence)
    _require(len(set(parent_refs)) == len(parent_refs) and len(set(kept)) == len(kept)
             and set(kept) <= set(parent_refs), 'derived_refs_expanded_or_duplicated')
    if child != parent:
        seal = child.backend_seal
        _require(isinstance(seal, OwnedEvidenceDerivativeSeal)
                 and seal.scope == 'OWNED_EVIDENCE' and seal.purpose == 'DENIED_USE_FILTER'
                 and seal.depth == 1 and seal.parent_payload_sha256 == _payload_identity(parent)
                 and seal.payload_sha256 == _payload_identity(child), 'derived_ancestry_changed')
        expected = parent.model_copy(update=dict(
            source_packet=parent.source_packet.model_copy(update={
                'evidence': tuple(ref for ref in parent.source_packet.evidence if ref.ref_id in kept)}),
            evidence=tuple(item for item in parent.evidence if item.ref.ref_id in kept),
            backend_seal=None))
        _require(seal.retained_refs == tuple(item.ref.ref_id for item in expected.evidence)
                 and child.model_dump(mode='json', exclude={'backend_seal'})
                 == expected.model_dump(mode='json', exclude={'backend_seal'}),
                 'derived_not_exact_ordered_narrowing')
    _require(receipt.get('contract') == CONTRACT and receipt.get('ticker') == raw['ticker']
             and receipt.get('raw_source_sha256') == digest(raw)
             and receipt.get('raw_authority_sha256') == digest(prepared['source_authority'])
             and receipt.get('derived_evidence_sha256') == digest(view['evidence_packet'])
             and receipt.get('denied_refs') == sorted(set(parent_refs) - set(kept))
             and receipt.get('canonical_time_changes') == 0
             and receipt.get('time_errors') == [] and receipt.get('authority_widened') is False
             and receipt.get('receipt_sha256')
                 == digest({k: v for k, v in receipt.items() if k != 'receipt_sha256'}),
             'original_view_receipt_changed')
    row['owned'].add(digest(child.model_dump(mode='json')))


@contextmanager
def archived_owned_read(origin, *, subjects=None, approval=None, execution_generation=None):
    """Open a bounded historical read; optional current model-only scope is checked.

Origin inspection performs the initial full corpus check.  This boundary
checks the opaque proof and exact in-memory original once, without rehashing
the complete disk corpus on every owned-context read.  The runner verifies
original files again after cleanup.  No proof or old seal leaves this scope.
"""
    from app.services.quality_comparison_origin import origin_record
    from app.services.prospective_class_c_owner import _approval

    _require(_ACTIVE.get() is None, 'nested_scope_forbidden')
    record = origin_record(origin)
    proof, source = record['proof'], record['source']
    _require(digest(source) == proof['source_sha256'], 'original_source_changed')
    all_subjects = tuple(sorted(proof['subjects']))
    selected = all_subjects if subjects is None else tuple(subjects)
    _require(isinstance(subjects, (tuple, list, type(None)))
             and selected and len(set(selected)) == len(selected)
             and set(selected) <= set(all_subjects), 'explicit_original_subject_scope_required')
    selected = tuple(sorted(selected))
    _require(set(source['stocks']) == set(all_subjects)
             and set(source['prepared']) == set(all_subjects), 'original_cohort_changed')
    decision = None
    _require((approval is None) == (execution_generation is None), 'current_scope_pair_required')
    if approval is not None:
        decision = _approval(approval)
        _require(decision.approved and tuple(sorted(decision.subjects)) == selected
                 and decision.manual_no_send_source_seconds is None
                 and decision.routine_us_no_send_source_seconds is None
                 and isinstance(execution_generation, str) and execution_generation
                 and execution_generation not in (proof['original_run_id'], proof['source_generation'])
                 and decision.event_id != proof['original_run_id'], 'fresh_model_only_scope_required')
    row = dict(origin=origin, origin_sha256=digest(proof), pid=os.getpid(),
        thread=threading.get_ident(), open=True, approval=approval,
        approval_sha256=digest(decision.model_dump(mode='json')) if decision is not None else None,
        execution_generation=execution_generation, subjects=selected, owned=set(), envelopes={})
    token = _ACTIVE.set(row)
    try:
        for ticker in selected:
            raw, prepared = source['stocks'][ticker], source['prepared'][ticker]
            parent = _root(row, raw, ticker=ticker, market=proof['market'])
            _view(row, raw, prepared, parent)
        _current()
        yield dict(origin_sha256=row['origin_sha256'], subjects=list(selected),
            read_only=True, source_authority_issued=False, original_bytes_changed=False)
    finally:
        # A copied Context cannot outlive the scope and no thread/process may
        # use it.  Nothing is inserted in old derivative/signing registries.
        row['open'] = False
        row['owned'].clear()
        row['envelopes'].clear()
        _ACTIVE.reset(token)
