"""Backend-owned constants for the compact B2 wire contract."""
from copy import deepcopy
import json

from app.services import new_buyer_base_contract as schema
from app.services.unified_snapshot_contract import digest
from scripts.m12cs_r1_provider_schema import project_provider_wire_schema

LEGACY_CONTRACT = 'newbuyer-qualified-valuation-context-v3-compact-wire'
CONTRACT = 'newbuyer-qualified-valuation-context-v4-single-evidence-wire'
SUPPORTED_CONTRACTS = frozenset({LEGACY_CONTRACT, CONTRACT})
LEGACY_EXPANSION = 'b2-constant-expansion-v1'
EXPANSION = 'b2-single-evidence-expansion-v2'

_FIXED = (
    ('contract',), ('input_sha256',), ('timing_context',), ('active_risk_refs',),
    ('valuation_context', 'authority'), ('valuation_context', 'all_metrics_unusable_proof_ref'),
)
_CONDITIONAL = (
    ('reason_evidence_refs',), ('valuation_context', 'valuation_evidence_refs'),
    ('valuation_context', 'business_evidence_refs'),
)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('b2_compact_duplicate_output_key')
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError('b2_compact_non_json_number')


def decode_wire(raw):
    return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


def _under(node, parents):
    for key in parents:
        node = node['properties'][key]
    return node


def _derived_reason(branch, wire_contract):
    if wire_contract not in SUPPORTED_CONTRACTS:
        raise ValueError('b2_compact_contract_unsupported')
    props = branch['properties']
    return (wire_contract == CONTRACT and props['reason_class'].get('const')
            in {'VALUATION_NEUTRAL', 'VALUATION_BURDENSOME'})


def split_branch(branch, *, wire_contract=CONTRACT):
    reduced, fixed = deepcopy(branch), {}
    for path in _FIXED + _CONDITIONAL:
        node = _under(reduced, path[:-1])
        spec = node['properties'][path[-1]]
        if 'const' not in spec:
            if path in _FIXED:
                raise ValueError('b2_compact_backend_field_not_constant')
            continue
        if (len(path) > 1 and path[-1].endswith('evidence_refs') and spec['const'] != []):
            raise ValueError('b2_compact_backend_refs_must_be_empty')
        fixed[path] = spec['const']
        del node['properties'][path[-1]]
        node['required'].remove(path[-1])
    if _derived_reason(branch, wire_contract):
        props = reduced['properties']
        # These two fields have the exact same meaning in these branches only.
        # Keep the model's selected valuation refs, then derive the duplicate.
        # Independent economic/business/risk reasons are never merged here.
        if props['reason_evidence_refs'] != props['valuation_context']['properties']['valuation_evidence_refs']:
            raise ValueError('b2_compact_reason_derivation_schema_mismatch')
        del props['reason_evidence_refs']
        reduced['required'].remove('reason_evidence_refs')
    return reduced, fixed


def wire_schema(internal, *, wire_contract=CONTRACT):
    reduced = {'anyOf': [split_branch(branch, wire_contract=wire_contract)[0]
                         for branch in internal['anyOf']]}
    return project_provider_wire_schema(schema.obj(dict(new_buyer_shadow=reduced)))


def expand(wire_output, internal, *, wire_contract=CONTRACT):
    """Reconstruct constants and typed aliases after one closed branch validates.

    The retained wire object is never edited. V3 retains its original duplicate
    evidence predicate, so an old rejected response is not silently repaired.
    """
    if not isinstance(wire_output, dict) or set(wire_output) != {'new_buyer_shadow'}:
        raise ValueError('b2_compact_output_envelope')
    row = wire_output['new_buyer_shadow']
    matches = []
    for branch in internal['anyOf']:
        reduced, fixed = split_branch(branch, wire_contract=wire_contract)
        if not schema.validate_json_schema(row, reduced):
            matches.append((branch, fixed))
    if len(matches) != 1:
        raise ValueError('b2_compact_branch_not_unique')
    branch, fixed = matches[0]
    output = deepcopy(row)
    fields = []
    for path, value in fixed.items():
        node = output
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = deepcopy(value)
        fields.append(dict(pointer='/new_buyer_shadow/' + '/'.join(path),
                           source='FROZEN_INTERNAL_BRANCH_CONST', value_sha256=digest(value)))
    if _derived_reason(branch, wire_contract):
        value = output['valuation_context']['valuation_evidence_refs']
        output['reason_evidence_refs'] = deepcopy(value)
        fields.append(dict(pointer='/new_buyer_shadow/reason_evidence_refs',
            source='VALIDATED_MODEL_SELECTED_VALUATION_REFS',
            source_pointer='/new_buyer_shadow/valuation_context/valuation_evidence_refs',
            predicate_reason_class=output['reason_class'], value_sha256=digest(value)))
    if schema.validate_json_schema(output, branch):
        raise ValueError('b2_compact_expanded_branch_invalid')
    return dict(new_buyer_shadow=output), dict(
        contract=EXPANSION if wire_contract == CONTRACT else LEGACY_EXPANSION, matching_branch_count=1,
        branch_sha256=digest(branch), fields=fields)


def output_instructions(prompt, *, wire_contract=CONTRACT):
    if wire_contract not in SUPPORTED_CONTRACTS:
        raise ValueError('b2_compact_contract_unsupported')
    prompt = prompt.replace('Carry the exact backend timing unchanged as a separate axis.',
                            'Consider the supplied backend timing as a separate axis.')
    prompt = prompt.replace("Keep timing_context's selected zone, price relation and evidence unchanged.",
                            'Use the supplied timing without revising its selected zone, price relation or evidence.')
    prompt += ('\nFollow only the compact response schema. Backend-owned constants are already frozen and '
        'are supplied after your response. Do not echo contract, input_sha256, timing_context, '
        'active_risk_refs, valuation authority, or the composite proof identifier. '
        'For reason and valuation evidence, supply refs only when required by the chosen branch. '
        'Still provide every model-owned choice, evaluation and explanation required by that branch.')
    if wire_contract == CONTRACT:
        prompt += ('\nFor VALUATION_NEUTRAL or VALUATION_BURDENSOME, select the valuation evidence '
            'once in valuation_context.valuation_evidence_refs. The backend links those exact '
            'validated refs to the reason; do not emit reason_evidence_refs for those branches. '
            'Other reasons retain their separate evidence selection as specified in the schema.')
    return prompt
