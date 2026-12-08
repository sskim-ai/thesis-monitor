"""Pure accepted business-plan binding shared by runtime and offline capture."""
from app.services.accepted_calibration_message_service import AcceptedCalibrationPlan, digest


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def stock_plan(proof, ticker, ep, *, require=_require):
    core = proof.cores[ticker]
    capability = proof.POLICY.axis_capability(core, proof.chains[ticker],
        proof.catalogs[ticker], proof.subjects[ticker]['decision_evidence'])
    require(capability == proof.caps[ticker], 'CAPTURE_CAPABILITY_DRIFT')
    detail = None
    if getattr(proof, 'DETAILED_PRESENTATION', False):
        detail = (proof.arows[ticker], proof.bctx[ticker], proof.fresh_stocks[ticker])
    candidate = None
    if getattr(proof, 'TYPED_PRESENTATION', False):
        stock = next(s for packet in proof.packets.values() for s in packet['stocks'] if s['ticker'] == ticker)
        candidate = stock.get('current_price_context')
    return bind_accepted_stock(ticker=ticker, packet=ep, generation=proof.gen,
        source_generation=proof.source_gen, core=core, decision=proof.brows[ticker],
        entries=proof.entries[ticker], policy=proof.POLICY, capability=capability,
        ranges=proof.ranges[ticker], detail=detail, candidate=candidate, require=require)


def bind_accepted_stock(*, ticker, packet, generation, source_generation, core, decision,
                        entries, policy, capability, ranges, detail=None, candidate=None, require=_require):
    """Bind the accepted decision using its original Pass-B capability and source inputs."""
    check = policy.validate_decision(decision, capability, ranges)
    require(check['status'] == 'PASS', 'CAPTURE_POLICY_NOT_ACCEPTED')
    lineage = {c['claim_ref']: tuple(c['parent_source_refs']) for c in core['atomic_claims']}
    receipt = dict(status='PASS', errors=[], ticker=ticker, source_generation_id=source_generation,
        execution_generation_id=generation, evidence_packet_sha256=digest(packet.model_dump(mode='json')),
        decision_sha256=digest(decision), entries_sha256=digest(entries), claim_lineage_sha256=digest(lineage))
    plan_type, extra = AcceptedCalibrationPlan, {}
    if detail is not None:
        from app.services.accepted_calibration_message_service import AcceptedDetailedCalibrationPlan
        pass_a, pass_b_context, stock = detail
        provenance = dict(core_sha256=digest(core), pass_a_sha256=digest(pass_a),
            pass_b_input_sha256=digest(pass_b_context), pass_b_sha256=digest(decision),
            fresh_stock_sha256=digest(stock))
        receipt['stage_provenance_sha256'] = digest(provenance)
        plan_type, extra = AcceptedDetailedCalibrationPlan, {'stage_provenance': provenance}
    quote = None
    if candidate and candidate.get('availability') == 'ready' and any(
            entries.get(k) is not None for k in ('fundamental_entry_low','tactical_watch_low')):
        quote = candidate
        receipt['quote_context_sha256'] = digest(quote)
    return plan_type(ticker=ticker, source_generation_id=source_generation,
        execution_generation_id=generation, evidence_packet_sha256=receipt['evidence_packet_sha256'],
        decision=decision, entries=entries, claim_lineage=lineage, acceptance=receipt,
        acceptance_sha256=digest(receipt), quote_context=quote, **extra)
