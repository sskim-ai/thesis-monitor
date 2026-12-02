"""Backend-owned constants for the compact B2 wire contract."""
from copy import deepcopy
import json

from app.services import new_buyer_base_contract as schema
from app.services.unified_snapshot_contract import digest
from scripts.m12cs_r1_provider_schema import project_provider_wire_schema

CONTRACT = 'newbuyer-qualified-valuation-context-v3-compact-wire'
EXPANSION = 'b2-constant-expansion-v1'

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


def split_branch(branch):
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
    return reduced, fixed


def wire_schema(internal):
    reduced = {'anyOf': [split_branch(branch)[0] for branch in internal['anyOf']]}
    return project_provider_wire_schema(schema.obj(dict(new_buyer_shadow=reduced)))


def expand(wire_output, internal):
    """Reconstruct constants only after one closed branch validates."""
    if not isinstance(wire_output, dict) or set(wire_output) != {'new_buyer_shadow'}:
        raise ValueError('b2_compact_output_envelope')
    row = wire_output['new_buyer_shadow']
    matches = []
    for branch in internal['anyOf']:
        reduced, fixed = split_branch(branch)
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
    if schema.validate_json_schema(output, branch):
        raise ValueError('b2_compact_expanded_branch_invalid')
    return dict(new_buyer_shadow=output), dict(contract=EXPANSION, matching_branch_count=1,
        branch_sha256=digest(branch), fields=fields)


def output_instructions(prompt):
    prompt = prompt.replace('Carry the exact backend timing unchanged as a separate axis.',
                            'Consider the supplied backend timing as a separate axis.')
    prompt = prompt.replace("Keep timing_context's selected zone, price relation and evidence unchanged.",
                            'Use the supplied timing without revising its selected zone, price relation or evidence.')
    return prompt + ('\nFollow only the compact response schema. Backend-owned constants are already frozen and '
        'are supplied after your response. Do not echo contract, input_sha256, timing_context, '
        'active_risk_refs, valuation authority, or the composite proof identifier. '
        'For reason and valuation evidence, supply refs only when required by the chosen branch. '
        'Still provide every model-owned choice, evaluation and explanation required by that branch.')
