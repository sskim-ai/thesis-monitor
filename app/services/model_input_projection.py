"""Versioned prompt views over an unchanged, already authorized model context."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation

from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded


CONTRACT = 'monitoring-model-input-projection-v1'
_STAGE_NAMES = {'market': 'MARKET', 'core': 'CORE', 'pass-a': 'A', 'pass-b': 'B',
                'MARKET': 'MARKET', 'CORE': 'CORE', 'A': 'A', 'B': 'B', 'B2': 'B2',
                'business-core': 'BUSINESS_CORE', 'BUSINESS_CORE': 'BUSINESS_CORE'}
_AUDIT_FIELDS = frozenset({
    'acquisition_sha256', 'actual_final_view_sha256', 'authority_manifest_sha256', 'binding_sha256',
    'blocker_census_receipt_sha256', 'canonical_fact_sha256', 'catalog_sha256', 'claim_parent_binding_sha256',
    'context_sha256', 'core_binding_sha256', 'coverage_receipt_sha256', 'current_input_expectation_sha256',
    'current_source_family_receipts_sha256', 'current_source_policy_sha256', 'emitted_claims_sha256',
    'emitted_evidence_serialized_sha256', 'emitted_evidence_sha256', 'expectation_sha256',
    'expected_final_view_sha256', 'expected_source_metadata_sha256', 'fact_sha256', 'intermediate_claims_sha256',
    'intermediate_evidence_serialized_sha256', 'intermediate_receipt_sha256',
    'legacy_context_backend_audit_sha256', 'model_permission_view_sha256', 'parent_authority_sha256',
    'permission_derivation_sha256', 'policy_sha256', 'projection_sha256', 'quality_sha256',
    'raw_source_metadata_sha256', 'selected_owner_sha256', 'source_binding_sha256', 'source_hash',
    'source_market_sha256', 'source_metadata_sha256', 'source_session_sha256', 'source_sha256',
    'source_use_binding_sha256', 'source_view_receipt_sha256', 'source_window_sha256',
    'validated_source_metadata_sha256', 'valuation_view_sha256',
})
_AUDIT_OBJECTS = {'A': ('source_evidence_binding',), 'B': ('source_evidence_binding',),
                  'B2': ('authority_digests', 'valuation_method_owner'), 'CORE': (), 'MARKET': (),
                  'BUSINESS_CORE': ()}
_ENTRY_USES = {'ENTRY', 'PRICE_ENTRY_CONTEXT'}
_CORE_USES = {'BUSINESS_CONTEXT', 'CONFIDENCE', 'EARNINGS_QUALITY_CONTEXT',
              'EXPECTATIONS_CONTEXT', 'HOLDER_STANCE', 'OVERALL_DIRECTION'}
_POINTER_NAMES = ('facts', 'macro_context', 'observed_propositions', 'frozen_fact_fields',
                  'qualified_usable_valuation_facts', 'r2_core_effects')


def _pointer(parent, key):
    return parent + '/' + str(key).replace('~', '~0').replace('/', '~1')


def _remove(target, keys, path, removed, reason):
    for key in keys:
        if key in target:
            del target[key]
            removed[_pointer(path, key)] = reason


def _remove_audit_hashes(value, path, removed):
    if isinstance(value, dict):
        _remove(value, (key for key in sorted(_AUDIT_FIELDS)
                        if isinstance(value.get(key), str) and len(value[key]) == 64),
                path, removed, 'BACKEND_CUSTODY_HASH')
        for key, child in value.items():
            _remove_audit_hashes(child, _pointer(path, key), removed)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _remove_audit_hashes(child, _pointer(path, index), removed)


def _core_row(row, path, removed, *, combined=False):
    records = (row.get('authority') or {}).get('authority_records')
    if not isinstance(records, list):
        return
    permitted = {r['ref_id'] for r in row.get('metadata', [])}
    permitted.update(r['source_ref'] for r in row.get('observed_propositions', {}).values())
    if combined:
        # Include the same-response classification and method-assumption refs.
        # Never drop an entry-only record actually referenced by an analytic input.
        permitted.update(_reference_ids({k: v for k, v in row.items() if k != 'authority'}))
    base = _pointer(_pointer(path, 'authority'), 'authority_records')
    retained = []
    for index, authority in enumerate(records):
        uses = set(authority.get('allowed_uses') or ())
        entry_only = uses & _ENTRY_USES and not uses & _CORE_USES
        if combined:
            # Preserve additional A/valuation or future analytical permissions.
            entry_only = uses & _ENTRY_USES and uses <= _ENTRY_USES | {'CONTEXT'}
        if entry_only:
            if authority['ref_id'] in permitted:
                raise ValueError('core_entry_only_ref_in_analytic_inputs')
            removed[_pointer(base, index)] = 'ENTRY_ONLY_OUTSIDE_CORE'
        else:
            retained.append(authority)
    row['authority']['authority_records'] = retained


def _permission_groups(row, path, removed):
    projection = row.get('source_use_projection')
    if not isinstance(projection, dict) or not projection.get('source_permissions'):
        return
    groups = {}
    rows = projection['source_permissions']
    for source in rows:
        if 'ref_id' not in source:
            return
        common = {key: value for key, value in source.items() if key != 'ref_id'}
        key = encoded(common)
        group = groups.setdefault(key, dict(common, ref_ids=[]))
        group['ref_ids'].append(source['ref_id'])
    grouped = list(groups.values())
    if len(encoded(grouped)) < len(encoded(rows)):
        _remove(projection, ('source_permissions',), _pointer(path, 'source_use_projection'),
                removed, 'IDENTICAL_PERMISSIONS_GROUPED_BY_ORIGINAL_REF')
        projection['source_permission_groups'] = grouped


def _native_fields(row, path, removed):
    native = row.get('native_technical_context') or {}
    schema = native.get('indicator_schema')
    references = {}
    for timeframe, period in native.get('periods', {}).items():
        _remove(period, ('recent_path',), _pointer(_pointer(_pointer(path, 'native_technical_context'),
                'periods'), timeframe), removed, 'DEDICATED_B2_TIMING_PATH')
        for field, ref in period.get('evidence_refs', {}).items():
            if ref not in references:
                references[ref] = (timeframe, field, period)
            else:
                references[ref] = None  # Ambiguous native identity stays inline.
    for index, item in enumerate(row.get('decision_evidence', ())):
        match = references.get(item.get('ref_id'))
        if not match or item.get('category') != 'technical_feature':
            continue
        timeframe, field, period = match
        expected = (f'Provider native {field}; {schema}; completed-bar technical context for entry assessment; '
                    'provider formula and value preserved.')
        if (item.get('statement') != expected or item.get('as_of') != period.get('as_of')
                or item.get('label') != f'{timeframe}:provider-native:{field}' or item.get('unit') is not None):
            continue
        try:
            same = Decimal(str(item['value'])) == Decimal(str(period['indicators'][field]))
        except (InvalidOperation, KeyError):
            continue
        if not same:
            continue
        source = _pointer(_pointer(path, 'decision_evidence'), index)
        _remove(item, ('statement', 'value'), source, removed, 'EXACT_NATIVE_FIELD_AND_FIXED_TEMPLATE')
        item['same_native_field'] = [timeframe, field]


def _exact_repeats(row, path, removed):
    catalog = row.get('r2_eligible_range_catalog')
    if isinstance(catalog, dict):
        _remove(catalog, (key for key in ('current_price', 'tactical_candidates')
                          if key in row and row[key] == catalog.get(key)),
                _pointer(path, 'r2_eligible_range_catalog'), removed, 'EXACT_COPY_AT_SUBJECT_ROOT')
    inputs = row.get('valuation_evaluability')
    if isinstance(inputs, dict):
        copies = {'valuation_metric_resolution_refs': 'metric_resolution_refs',
                  'valuation_metric_blocker_refs': 'metric_blocker_refs',
                  'all_metrics_unusable_proof_ref': 'all_metrics_unusable_proof_ref'}
        _remove(row, (key for key, original in copies.items()
                      if key in row and original in inputs and row[key] == inputs[original]),
                path, removed, 'EXACT_COPY_IN_VALUATION_EVALUABILITY')
    timing = row.get('timing_context')
    if isinstance(timing, dict):
        copies = {'timing_state': 'state', 'timing_refs': 'evidence_refs'}
        _remove(row, (key for key, original in copies.items()
                      if key in row and original in timing and row[key] == timing[original]),
                path, removed, 'EXACT_COPY_IN_TIMING_CONTEXT')


def _valuation_subject_repeats(row, removed):
    """New-policy wire rows inherit an identical catalog subject only.

    Full subjects remain in the sealed numeric owner and semantic catalog.
    Preserve distinct subjects, references, values and every analytic explanation.
    """
    from app.services.valuation_method_owner import MULTI_SOURCE_POLICY
    policy = row.get('valuation_method_owner', {}).get('inputs', {}).get('valuation_source_policy')
    if policy != MULTI_SOURCE_POLICY:
        return
    catalog = row.get('valuation_method_catalog') or {}
    subject = catalog.get('subject')
    if not isinstance(subject, dict) or not subject:
        return
    for index, candidate in enumerate(catalog.get('candidates', ())):
        path = f'/valuation_method_catalog/candidates/{index}'
        records = [(candidate, path),
                   (candidate.get('denominator') or {}, path + '/denominator')]
        records.extend((fact, path + f'/evidence/{i}')
                       for i, fact in enumerate(candidate.get('evidence', ())))
        for record, location in records:
            if record.get('subject') == subject:
                _remove(record, ('subject',), location, removed, 'EXACT_COPY_OF_VALUATION_CATALOG_SUBJECT')


# Opt in only at the fresh shared BUSINESS_CORE builder. Retained subject
# contexts without this marker must replay the original wire byte-for-byte.
FILING_OVERLAY_MARKER = 'business_core_filing_projection_version'
FILING_OVERLAY_VERSION = 'SAME_REF_OBSERVATION_OVERLAY_V1'
_FILING_LINK = 'same_economic_observation_ref'
_FILING_ADDITIONS = 'classification_observation_additions'
_FILING_GUIDE = 'filing_context_reference_guide'
_FILING_GUIDANCE = (
    'Each filing_context_only row with same_economic_observation_ref refers to the unique '
    'economic_context.observations row with that ref_id in this same ticker. Its full '
    'classification observation is that row’s observation plus classification_observation_additions '
    '(if present). All other filing rows remain inline. Use only the listed classification rows '
    'and their existing permissions; this representation does not grant new evidence uses.'
)


def _unique_observation_rows(rows):
    if not isinstance(rows, list) or not rows:
        return None
    result = {}
    for item in rows:
        if not isinstance(item, dict):
            return None
        ref = item.get('ref_id')
        if not isinstance(ref, str) or not ref or ref in result:
            return None
        result[ref] = item
    return result


def _filing_observation_overlay(row, path, removed):
    if row.get(FILING_OVERLAY_MARKER) != FILING_OVERLAY_VERSION:
        return
    economic = row.get('economic_context')
    classification = row.get('classification_input')
    if not isinstance(economic, dict) or not isinstance(classification, dict):
        return
    if _FILING_GUIDE in classification:
        return
    filing = classification.get('filing_context_only')
    index = _unique_observation_rows(economic.get('observations'))
    if index is None or _unique_observation_rows(filing) is None:
        return
    # Reserved fields cannot be confused with ordinary source fields.
    if any(_FILING_LINK in item or _FILING_ADDITIONS in item for item in filing):
        return
    projected = deepcopy(filing)
    changed = []
    for i, item in enumerate(filing):
        source = index.get(item['ref_id'])
        if source is None or any(not isinstance(source.get(key), str) or not source[key]
                                 or not isinstance(item.get(key), str)
                                 or encoded(source[key]) != encoded(item[key])
                                 for key in ('kind', 'as_of')):
            continue
        base = source.get('observation')
        complete = item.get('observation')
        if not isinstance(base, dict) or not base or not isinstance(complete, dict):
            continue
        # Compare canonical bytes, not Python equality (e.g. True == 1).
        if any(key not in complete or encoded(value) != encoded(complete[key])
               for key, value in base.items()):
            continue
        additions = {key: value for key, value in complete.items() if key not in base}
        replacement = projected[i]
        del replacement['observation']
        replacement[_FILING_LINK] = item['ref_id']
        if additions:
            replacement[_FILING_ADDITIONS] = additions
        if len(encoded(replacement)) >= len(encoded(item)):
            projected[i] = item
            continue
        changed.append(i)
    if not changed:
        return
    candidate = dict(classification, filing_context_only=projected)
    candidate[_FILING_GUIDE] = _FILING_GUIDANCE
    if len(encoded(candidate)) >= len(encoded(classification)):
        return
    row['classification_input'] = candidate
    for i in changed:
        location = _pointer(_pointer(_pointer(path, 'classification_input'),
                                     'filing_context_only'), i)
        removed[_pointer(location, 'observation')] = (
            'EXACT_SAME_SUBJECT_ECONOMIC_OBSERVATION_WITH_CLASSIFICATION_ADDITIONS')


def _reference_ids(root):
    refs = set()
    def walk(node, role=''):
        if isinstance(node, dict):
            if role in _POINTER_NAMES:
                refs.update(node)
            for k, v in node.items():
                if role == 'evidence_refs' and isinstance(v, str):
                    refs.add(v)
                walk(v, k)
        elif isinstance(node, list):
            for child in node:
                walk(child, role)
        elif isinstance(node, str) and (role in {'ref', 'ref_id', 'claim_ref', 'fact_ref',
                                                 'observation_id', 'ref_ids'} or role.endswith(('_ref', '_refs'))):
            refs.add(node)
    walk(root)
    return refs


def project_context(stage, context):
    """Only reform the model view; return a separate, reproducible provenance map."""
    stage = _STAGE_NAMES[stage]
    wire = deepcopy(context)
    removed = {}
    if stage == 'MARKET':
        if wire.get('packet_eligible_refs') == wire.get('request_eligible_refs'):
            _remove(wire, ('packet_eligible_refs',), '', removed, 'EXACT_COPY_OF_REQUEST_ELIGIBLE_REFS')
    elif stage == 'B2':
        _valuation_subject_repeats(wire, removed)
        _remove(wire, _AUDIT_OBJECTS[stage], '', removed, 'BACKEND_AUTHORITY_RECEIPT')
        _exact_repeats(wire, '', removed)
        from app.services.entry_structure_comparison import compact_view
        compact_view(wire, removed)
        if 'technical_review' in wire:
            from app.services.technical_paths import compact_review
            compact_review(wire, removed)
    else:
        for subject, row in wire.items():
            path = _pointer('', subject)
            _remove(row, _AUDIT_OBJECTS[stage], path, removed, 'BACKEND_SOURCE_BINDING_RECEIPT')
            if stage == 'CORE':
                _core_row(row, path, removed)
            elif stage == 'BUSINESS_CORE':
                _core_row(row, path, removed, combined=True)
                # Fresh requests may represent exact shared observations once;
                # all other non-authority analytical content stays unchanged.
                _filing_observation_overlay(row, path, removed)
                authority = row.get('authority')
                if isinstance(authority, dict):
                    _remove_audit_hashes(authority, _pointer(path, 'authority'), removed)
            elif stage == 'A':
                _permission_groups(row, path, removed)
            elif stage == 'B':
                _permission_groups(row, path, removed)
                _native_fields(row, path, removed)
                _exact_repeats(row, path, removed)
    if stage != 'BUSINESS_CORE':
        _remove_audit_hashes(wire, '', removed)
    original, emitted = _reference_ids(context), _reference_ids(wire)
    return wire, dict(removed_fields=removed, retained_refs=sorted(original & emitted),
                      omitted_refs=sorted(original - emitted))


def projection_prompt(stage, base):
    stage = _STAGE_NAMES[stage]
    if stage in {'A', 'B'}:
        return base + ('\nEach source_permission_groups row applies its permissions and restrictions to every '
                       'original ref in ref_ids. Each same_native_field pair points to the exact timeframe '
                       'and indicator value in native_technical_context. Identical catalog prices or '
                       'candidate lists may be listed once at subject level.')
    if stage == 'B2':
        return base + ('\nUse the supplied original evidence refs. A repeated reference list may appear once '
                       'in valuation_evaluability or timing_context. Backend custody hashes are not evidence.')
    return base


def projection_receipt(stage, subjects, context, provider, *, validation_schema):
    """Bind the authorized full input to the actual prompt and schema payload."""
    from app.services.production_model_transport import render_prompt

    stage = _STAGE_NAMES[stage]
    wire, details = project_context(stage, context)
    if provider['input'] != wire:
        raise ValueError('model_wire_context_projection_drift')
    return dict(contract=CONTRACT, stage=stage, subjects=list(subjects),
                validation_context_sha256=digest(context), wire_context_sha256=digest(wire),
                payload_sha256=digest(provider), prompt_sha256=sha256_bytes(render_prompt(provider, stage)),
                wire_schema_sha256=sha256_bytes(encoded(provider['response_schema'])),
                validation_schema_sha256=digest(validation_schema), **details)
