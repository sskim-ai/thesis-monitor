"""One provider slot per CORE business facet; canonical evidence rules stay local.

This is an output representation for newly frozen requests. It never repairs a
legacy facet array or joins, drops, or rewrites a model's reasons or references.
"""
from copy import deepcopy
import json

from app.services.core_business_risk_explanations import BUSINESS_FACETS
from app.services.unified_snapshot_contract import digest
from scripts.m12cs_r1_provider_schema import project_provider_wire_schema


CONTRACT = 'core-business-facets-keyed-wire-v1'
EXPANSION = 'core-business-facets-keyed-expansion-v1'
PROMPT_RULE = '''For this response, business_assessment.facets is an object with the five
named facet keys in the response schema. Set each key to null when it has no supported
assessment, otherwise supply one reason and its evidence_refs. The key identifies the
facet; do not repeat it as an array row or inside its value. Within one facet, synthesize
distinct business segments or cash-flow subtopics into that single reason, retaining
the important scope distinctions and counterevidence. Keep the reason within the existing
two hundred thirty character limit and select at most four original eligible references.
Do not invent another facet or use an unrelated facet to evade these limits.'''


def _keyed_schema(internal):
    keyed, subjects = deepcopy(internal), []
    cores = keyed.get('properties', {}).get('cores', {}).get('properties', {})
    for ticker, row in cores.items():
        assessment = row.get('properties', {}).get('business_assessment')
        if assessment is None:
            continue
        facets = assessment['properties']['facets']
        item = facets.get('items', {})
        props = item.get('properties', {})
        # A future canonical representation needs its own reviewed projection.
        if (facets.get('type') != 'array' or facets.get('minItems', 0) != 0
                or facets.get('maxItems') != len(BUSINESS_FACETS)
                or set(facets) - {'type', 'minItems', 'maxItems', 'items', 'description', 'title'}
                or item.get('type') != 'object' or item.get('additionalProperties') is not False
                or set(props) != {'facet', 'reason', 'evidence_refs'}
                or set(item.get('required', [])) != set(props)
                or props['facet'].get('type') != 'string'
                or len(props['facet'].get('enum', [])) != len(BUSINESS_FACETS)
                or set(props['facet'].get('enum', [])) != set(BUSINESS_FACETS)):
            raise ValueError('core_facet_canonical_schema_unsupported')
        value = deepcopy(item)
        del value['properties']['facet']
        value['required'].remove('facet')
        assessment['properties']['facets'] = dict(type='object',
            properties={name: {'anyOf': [deepcopy(value), {'type': 'null'}]}
                        for name in BUSINESS_FACETS},
            required=list(BUSINESS_FACETS), additionalProperties=False)
        subjects.append(ticker)
    return keyed, subjects


def project_schema(internal):
    keyed, subjects = _keyed_schema(internal)
    wire, receipt = project_provider_wire_schema(keyed)
    if subjects:
        # This composed projection starts at the saved canonical schema. The
        # intermediate keyed shape has its own explicit hash below.
        receipt['internal_semantic_schema_sha256'] = digest(internal)
        receipt['output_projection'] = dict(contract=CONTRACT, subjects=subjects,
            canonical_schema_sha256=digest(internal), keyed_schema_sha256=digest(keyed),
            wire_schema_sha256=digest(wire))
    return wire, receipt


def verify_request(stage, request, internal):
    """Only a declared, exact new wire contract authorizes keyed expansion."""
    projection = request.get('output_projection')
    if projection is None:
        return None
    if stage not in ('CORE', 'BUSINESS_CORE') or not isinstance(projection, dict) or projection.get('contract') != CONTRACT:
        raise ValueError('core_facet_output_projection_contract')
    wire, receipt = project_schema(internal)
    if (projection != receipt.get('output_projection')
            or request['payload']['response_schema'] != wire):
        raise ValueError('core_facet_output_projection_drift')
    return wire


def expand_output(output, *, projection):
    """Expand already shape-validated subjects without modifying their content."""
    if not isinstance(projection, dict) or projection.get('contract') != CONTRACT:
        raise ValueError('core_facet_output_projection_contract')
    expanded = deepcopy(output)
    subjects = []
    for ticker in projection['subjects']:
        if ticker not in expanded.get('cores', {}):
            continue  # A subject-local partition includes only its own row.
        assessment = expanded['cores'][ticker]['business_assessment']
        facets = assessment['facets']
        if not isinstance(facets, dict) or set(facets) != set(BUSINESS_FACETS):
            raise ValueError('core_facet_keyed_output_required')
        rows = []
        for name in BUSINESS_FACETS:
            value = facets[name]
            if value is None:
                continue
            if not isinstance(value, dict) or set(value) != {'reason', 'evidence_refs'}:
                raise ValueError('core_facet_keyed_value_shape')
            rows.append(dict(facet=name, **value))
        assessment['facets'] = rows
        subjects.append(ticker)
    return expanded, dict(contract=EXPANSION, subjects=subjects,
        output_projection_sha256=digest(projection), wire_output_sha256=digest(output),
        canonical_output_sha256=digest(expanded))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('core_facet_duplicate_json_key')
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError('core_facet_non_json_number')


def decode_response(raw, *, stage, output_projection=None):
    """Retain old parsing outside the explicitly versioned new CORE response."""
    if (stage == 'CORE' and isinstance(output_projection, dict)
            and output_projection.get('contract') == CONTRACT):
        return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    return json.loads(raw)
