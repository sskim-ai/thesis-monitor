"""Descriptive comparison of already eligible, frozen entry structures.

This projection does not select a support, replace an obstacle, calculate RR,
or grant ENTRY use. The original B choice and each source scenario survive.
"""
from copy import deepcopy

from app.services.entry_candidate_basis import selected_entry_scenario, statement
from app.services.new_buyer_base_contract import number


VERSION = 'entry-structure-comparison-v1'
GUIDANCE = '''Use entry_structure_comparison to explain the frozen selected structure
against a materially different eligible alternative when one is supplied. The
scenario_path and price_context_path, when present, point to exact unchanged
copies supplied elsewhere in this input; follow them for the omitted fields.
Pass B selection is fixed; its original selection rationale was not supplied.
Explain present suitability and tradeoffs, not an invented reason for B's choice.
Keep each candidate's own timeframe, confirmation date, price basis, invalidation,
and target together. A recent support is not automatically better than an older
one; an old confirmation date alone does not invalidate an observed reclaim.
Distinguish the first eligible resistance lower edge used in structural RR from
a guaranteed profit objective, an intervening role-unconfirmed barrier, and a
conditional extension beyond that barrier. Explain support/resistance congestion
when material. Do not remove a near resistance, choose a farther target, tighten
invalidation, or mix candidates to improve RR. Preserve the supplied roles and
retest evidence; missing reaction history stays unknown. A favorable alternative
is a different conditional structure, not a replacement for backend timing.
Use the existing qualitative technical_assessment.reason for the most material
comparison, without listing every candidate or new numeric facts. The distance
to invalidation is not maximum loss or a guaranteed execution price; completed
close confirmation and gaps remain execution risks. These are entry explanations,
not changes to business direction, economics, native indicators, or user holdings.'''


_SCENARIO_FIELDS = (
    'reference_price', 'invalidation', 'status', 'confirmation_bar',
    'current_position', 'current_recovery', 'recovery_basis',
    'observed_support_reclaim', 'current_target', 'current_target_basis',
    'current_rr', 'current_rr_reason', 'classification',
    'possible_current_barrier', 'possible_current_barrier_basis',
    'active_obstacle', 'current_overlap', 'band_overlap', 'band_reason',
    'band_blocker_basis', 'band_target', 'band_target_basis',
    'band_target_assumption', 'band_rr', 'rr2_intersection',
)


def _target_explanation(scenario):
    """Name the existing producer rule only when its provenance is supplied."""
    target = number(scenario.get('current_target'))
    price = number(scenario.get('reference_price'))
    basis = scenario.get('current_target_basis') or {}
    if not isinstance(basis, dict):
        basis = {}
    role = basis.get('role_basis')
    known_role = (role in ('ORIGINAL_RESISTANCE', 'resistance')
                  or isinstance(role, str) and role.startswith('OBSERVED_RETEST:'))
    linked = (isinstance(basis, dict) and bool(basis.get('anchor_refs'))
              and basis.get('timeframe') in ('daily', 'weekly', 'monthly'))
    if target is not None and price is not None and target > price and known_role and linked:
        return dict(role='FIRST_ELIGIBLE_RESISTANCE_LOWER_EDGE',
            selection_rule='EXISTING_PRODUCER_NEAREST_ELIGIBLE_RESISTANCE_ABOVE_REFERENCE_PRICE',
            execution_price_guaranteed=False)
    return dict(role='NOT_ESTABLISHED_FROM_SUPPLIED_SCENARIO',
                selection_rule='NOT_ESTABLISHED_FROM_SUPPLIED_SCENARIO',
                execution_price_guaranteed=False)


def build_context(context, subject):
    """Project the source context at the original B -> B2 request boundary.

    Call only for new requests. Historical requests without this version keep
    their original input and prompt; no saved result is enriched on readback.
    ``subject.tactical_catalog`` already contains the common basis assessment.
    Excluded rows retain diagnostics only, never price authority.
    """
    evidence = {row['ref_id']: row for row in context.get('decision_evidence', ())}
    selected = subject.get('selected_tactical_candidate')
    candidates, excluded = [], {}
    for candidate in subject.get('tactical_catalog', ()):
        if not (candidate.get('eligible') and candidate.get('relation_basis_proven')):
            excluded[candidate['candidate_id']] = dict(
                candidate_id=candidate['candidate_id'],
                evidence_refs=deepcopy(candidate.get('evidence_refs', [])),
                failure_reasons=deepcopy(candidate.get('failure_reasons', [])))
            continue
        refs = candidate.get('evidence_refs', [])
        row = dict(candidate_id=candidate['candidate_id'],
            selection='SELECTED' if candidate['candidate_id'] == selected else 'ALTERNATIVE',
            evidence_refs=deepcopy(refs), low=candidate['low'], high=candidate['high'],
            currency=candidate['currency'], as_of=candidate.get('as_of'),
            price_basis=candidate.get('price_basis'))
        if len(refs) == 1:
            fields = statement(evidence.get(refs[0], {}))
            row['support_basis'] = {key: deepcopy(fields[key]) for key in (
                'timeframe', 'entry_role', 'entry_role_basis', 'confirmation_bar') if key in fields}
        scenario = selected_entry_scenario(context, candidate)
        if scenario is not None:
            row['scenario'] = {key: deepcopy(scenario[key]) for key in _SCENARIO_FIELDS
                               if key in scenario}
            row['target_explanation'] = _target_explanation(scenario)
        else:
            row['scenario_state'] = 'NOT_SUPPLIED_WITH_THIS_ELIGIBLE_CANDIDATE'
        candidates.append(row)
    for diagnostic in context.get('entry_candidate_diagnostics', ()):
        if not diagnostic.get('eligible') and diagnostic['candidate_id'] not in excluded:
            excluded[diagnostic['candidate_id']] = dict(
                candidate_id=diagnostic['candidate_id'],
                evidence_refs=deepcopy(diagnostic.get('evidence_refs', [])),
                failure_reasons=deepcopy(diagnostic.get('failure_reasons', [])))
    return dict(version=VERSION, scope='FROZEN_ENTRY_COMPARISON_NOT_NEW_SELECTION',
        ticker=subject['ticker'], security_id=subject['security_id'],
        source_generation_id=subject['source_generation_id'],
        context_sha256=subject['frozen_authority']['context'],
        reference_price=deepcopy(subject['current_price']),
        selected_candidate_id=selected,
        selection_reason='FROZEN_PASS_B_SELECTION_REASON_NOT_SUPPLIED',
        candidates=candidates, excluded_candidates=list(excluded.values()))


def compact_view(wire, removed):
    """Omit only exact repeats in the copied provider view of this version.

    The full authorized projection is kept in semantic input. No candidate is
    dropped or ranked. If any correspondence is uncertain, keep its values.
    """
    comparison = wire.get('entry_structure_comparison')
    if not isinstance(comparison, dict) or comparison.get('version') != VERSION:
        return
    root = '/entry_structure_comparison'
    selected = wire.get('selected_entry_scenario')
    quote = comparison.get('reference_price')
    for index, candidate in enumerate(comparison.get('candidates', ())):
        path = f'{root}/candidates/{index}'
        scenario = candidate.get('scenario')
        if (candidate.get('selection') == 'SELECTED' and isinstance(selected, dict)
                and candidate.get('candidate_id') == selected.get('candidate_id')
                and selected.get('evidence_ref') in candidate.get('evidence_refs', ())
                and isinstance(scenario, dict) and scenario
                and all(key in selected and value == selected[key] for key, value in scenario.items())):
            del candidate['scenario']
            candidate['scenario_path'] = '/selected_entry_scenario'
            removed[path + '/scenario'] = 'EXACT_COPY_OF_SELECTED_ENTRY_SCENARIO_FIELDS'
        fields = {'currency': 'currency', 'as_of': 'as_of', 'price_basis': 'basis'}
        if (not isinstance(quote, dict) or not all(
                key in candidate and original in quote and quote[original] is not None
                and candidate[key] == quote[original] for key, original in fields.items())):
            continue
        for key in fields:
            del candidate[key]
            removed[path + '/' + key] = 'EXACT_COPY_OF_ENTRY_COMPARISON_REFERENCE_PRICE'
        candidate['price_context_path'] = root + '/reference_price'
        # The selected copy above already points to the intact original. The
        # remaining candidates retain their own I/T/RR and independent basis.
        scenario = candidate.get('scenario')
        if (isinstance(scenario, dict) and 'reference_price' in scenario
                and 'value' in quote and quote['value'] is not None
                and scenario['reference_price'] == quote['value']):
            del scenario['reference_price']
            removed[path + '/scenario/reference_price'] = 'EXACT_COPY_OF_ENTRY_COMPARISON_REFERENCE_PRICE'
