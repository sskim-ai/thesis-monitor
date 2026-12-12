"""Remove template selection from the fresh integrated decision's copied input.

The B2 owner still supplies its frozen comparison unchanged.  Only the combined
request, which has not selected an option yet, uses this projection.  Candidate
order, eligibility, references and calculated values remain with their owners.
"""


def project_unselected_comparison(model_input):
    """Repoint an omitted template scenario to its matching supplied option.

    ``model_input`` is the new integrated builder's private copy.  This function
    neither edits a B2 request nor changes accepted historical input on readback.
    A missing matching scenario stays unavailable; no scenario is synthesized.
    """
    comparison = model_input.get('entry_structure_comparison')
    if not isinstance(comparison, dict):
        return
    comparison['scope'] = 'UNSELECTED_INTEGRATED_ENTRY_ALTERNATIVES'
    for field in ('selected_candidate_id', 'selection_basis', 'selection_reason'):
        comparison.pop(field, None)
    options = model_input.get('tactical_options', ())
    for candidate in comparison.get('candidates', ()):
        candidate.pop('selection', None)
        if candidate.get('scenario_path') != '/selected_entry_scenario':
            continue
        del candidate['scenario_path']
        for index, option in enumerate(options):
            scenario = option.get('selected_entry_scenario') or {}
            if (option.get('tactical_choice') == candidate.get('candidate_id')
                    and scenario.get('candidate_id') == candidate.get('candidate_id')
                    and scenario.get('evidence_ref') in candidate.get('evidence_refs', ())):
                candidate['scenario_path'] = f'/tactical_options/{index}/selected_entry_scenario'
                break
        else:
            candidate['scenario_state'] = 'NOT_SUPPLIED_WITH_THIS_ELIGIBLE_CANDIDATE'
