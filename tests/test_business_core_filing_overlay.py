from copy import deepcopy

import pytest

from app.services.model_input_projection import (
    FILING_OVERLAY_MARKER, FILING_OVERLAY_VERSION, project_context, _reference_ids,
)
from app.services.unified_snapshot_contract import encoded


def _entry(ref='filing:1', **observation):
    return {'ref_id': ref, 'kind': 'FILING_EXCERPT_CONTEXT_ONLY', 'as_of': '2026-12-22',
            'observation': {'text': 'retained business evidence ' * 100, 'value': 12, **observation}}


def _context():
    economic = _entry()
    filing = deepcopy(economic)
    filing['observation'].update(source_query_cutoff='2026-12-26', context_only=True)
    filing['classification_note'] = 'unchanged'
    return {'T': {FILING_OVERLAY_MARKER: FILING_OVERLAY_VERSION,
                  'economic_context': {'observations': [economic]},
                  'classification_input': {'filing_context_only': [filing],
                                           'archetype_context_refs': ['filing:1']}}}


def _restore(wire):
    restored = deepcopy(wire)
    for row in restored.values():
        classification = row['classification_input']
        classification.pop('filing_context_reference_guide', None)
        econ = {r['ref_id']: r for r in row['economic_context']['observations']}
        for item in classification['filing_context_only']:
            if 'same_economic_observation_ref' not in item:
                continue
            ref = item.pop('same_economic_observation_ref')
            additions = item.pop('classification_observation_additions', {})
            base = deepcopy(econ[ref]['observation'])
            assert not base.keys() & additions.keys()
            item['observation'] = dict(base, **additions)
    return restored


def test_exact_overlay_round_trip_and_refs():
    context = _context()
    original = deepcopy(context)
    projected, details = project_context('BUSINESS_CORE', context)
    compact = projected['T']['classification_input']['filing_context_only'][0]
    assert compact['same_economic_observation_ref'] == 'filing:1'
    assert compact['classification_observation_additions'] == {
        'source_query_cutoff': '2026-12-26', 'context_only': True}
    assert compact['classification_note'] == 'unchanged'
    assert 'observation' not in compact
    assert encoded(_restore(projected)) == encoded(original)
    assert context == original
    assert _reference_ids(projected) == _reference_ids(context)
    assert not details['omitted_refs']
    assert '/T/classification_input/filing_context_only/0/observation' in details['removed_fields']
    assert len(encoded(projected)) < len(encoded(original))
    assert project_context('BUSINESS_CORE', context) == (projected, details)


def test_exact_match_without_additions():
    context = _context()
    row = context['T']
    row['classification_input']['filing_context_only'] = deepcopy(row['economic_context']['observations'])
    wire, _ = project_context('BUSINESS_CORE', context)
    compact = wire['T']['classification_input']['filing_context_only'][0]
    assert compact['same_economic_observation_ref'] == 'filing:1'
    assert 'classification_observation_additions' not in compact
    assert encoded(_restore(wire)) == encoded(context)


@pytest.mark.parametrize('case', ['unmarked', 'unknown_version', 'conflicting_value', 'missing_key',
                                 'different_type', 'different_kind', 'different_as_of', 'missing_as_of',
                                 'null_as_of', 'duplicate_economic', 'duplicate_classification', 'wrong_ref',
                                 'reserved_link', 'reserved_guide', 'empty_base', 'small'])
def test_nonidentical_or_ambiguous_stays_inline(case):
    context = _context()
    row = context['T']
    e = row['economic_context']['observations']
    classification = row['classification_input']
    f = classification['filing_context_only']
    if case == 'unmarked':
        row.pop(FILING_OVERLAY_MARKER)
    elif case == 'unknown_version':
        row[FILING_OVERLAY_MARKER] = 'future'
    elif case == 'conflicting_value':
        f[0]['observation']['value'] = 13
    elif case == 'missing_key':
        del f[0]['observation']['value']
    elif case == 'different_type':
        e[0]['observation']['value'] = True
        f[0]['observation']['value'] = 1
    elif case == 'different_kind':
        f[0]['kind'] = 'OTHER'
    elif case == 'different_as_of':
        f[0]['as_of'] = '2026-12-23'
    elif case == 'missing_as_of':
        del e[0]['as_of']
        del f[0]['as_of']
    elif case == 'null_as_of':
        e[0]['as_of'] = f[0]['as_of'] = None
    elif case == 'duplicate_economic':
        e.append(deepcopy(e[0]))
    elif case == 'duplicate_classification':
        f.append(deepcopy(f[0]))
    elif case == 'wrong_ref':
        f[0]['ref_id'] = 'filing:2'
    elif case == 'reserved_link':
        f[0]['same_economic_observation_ref'] = 'filing:other'
    elif case == 'reserved_guide':
        classification['filing_context_reference_guide'] = 'existing'
    elif case == 'empty_base':
        e[0]['observation'] = {}
    elif case == 'small':
        e[0]['observation']['text'] = 'a'
        f[0]['observation']['text'] = 'a'
    wire, details = project_context('BUSINESS_CORE', context)
    assert encoded(wire) == encoded(context)
    assert details['removed_fields'] == {}


def test_only_same_subject_and_only_original_classification_membership():
    context = _context()
    context['U'] = deepcopy(context['T'])
    context['U']['economic_context']['observations'] = [_entry('filing:other')]
    context['T']['economic_context']['observations'].append(_entry('filing:extra'))
    context['T']['classification_input']['filing_context_only'].append(_entry('filing:unmatched'))
    wire, _ = project_context('business-core', context)
    assert 'same_economic_observation_ref' not in wire['U']['classification_input']['filing_context_only'][0]
    assert [r['ref_id'] for r in wire['T']['classification_input']['filing_context_only']] == [
        'filing:1', 'filing:unmatched']
    assert encoded(_restore(wire)) == encoded(context)


@pytest.mark.parametrize('stage', ['CORE', 'A', 'B'])
def test_other_stages_do_not_apply_new_overlay(stage):
    context = _context()
    wire, _ = project_context(stage, context)
    assert encoded(wire) == encoded(context)


def test_existing_entry_authority_filter_and_non_price_permission_stay_exact():
    context = _context()
    context['T']['authority'] = {'authority_records': [
        {'ref_id': 'entry:1', 'allowed_uses': ['ENTRY']},
        {'ref_id': 'filing:1', 'allowed_uses': ['BUSINESS_CONTEXT']},
    ]}
    wire, details = project_context('BUSINESS_CORE', context)
    old = deepcopy(context)
    old['T'].pop(FILING_OVERLAY_MARKER)
    historical, old_details = project_context('BUSINESS_CORE', old)
    restored = _restore(wire)
    restored['T'].pop(FILING_OVERLAY_MARKER)
    assert encoded(restored) == encoded(historical)
    assert details['omitted_refs'] == old_details['omitted_refs'] == ['entry:1']
    assert [r['ref_id'] for r in wire['T']['authority']['authority_records']] == ['filing:1']


def test_overlay_does_not_hide_entry_only_ref_from_existing_rejection():
    context = _context()
    context['T']['authority'] = {'authority_records': [
        {'ref_id': 'filing:1', 'allowed_uses': ['ENTRY']},
    ]}
    with pytest.raises(ValueError, match='core_entry_only_ref_in_analytic_inputs'):
        project_context('BUSINESS_CORE', context)
