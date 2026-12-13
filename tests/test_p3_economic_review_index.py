from copy import deepcopy

import pytest

from app.services.canonical_monitoring_input import reported_economic_review
from app.services.reported_filing_context import merger_passage_scope
from app.services.reported_fact_use_policy import RoleEvidenceState, role_requirements


def note(text, *, classification='COMPANY_REPORTED_OBSERVATION', form='SOURCE_PASSAGE', topics=()):
    return dict(excerpt=text, classification=classification, excerpt_format=form, evidence_topics=list(topics))


@pytest.mark.parametrize('text,expected', (
    ('The company completed its acquisition on May 16, 2025.', 'COMPLETED_ACQUISITION'),
    ('The company completed its acquisition on July 16, 2025.', 'COMPLETED_ACQUISITION'),
    ('The statements of income include results from the date of the acquisition.', 'ACTUAL_CONSOLIDATION_SCOPE'),
    ('The pro forma revenue assumes the acquisition completed in January.', 'PRO_FORMA_NOT_ACTUAL'),
    ('The acquisition has not yet been completed.', 'PENDING_OR_CONDITIONAL'),
    ('The company reported organic revenue growth separately.', 'ORGANIC_REPORTED_BASIS'),
    ('The company recognized integration costs after the acquisition.', 'INTEGRATION_COST_REPORTED_INCURRED'),
    ('The company expects integration costs next year.', 'INTEGRATION_COST_EXPECTED'),
    ('The group achieved synergies from the combination.', 'SYNERGY_REPORTED_REALIZED'),
    ('The group expects synergies next year.', 'SYNERGY_EXPECTED'),
    ('The company did not realize expected synergies.', 'SYNERGY_MIXED_OR_UNRESOLVED'),
    ('The company achieved synergies and expects further savings.', 'SYNERGY_MIXED_OR_UNRESOLVED'),
    ('Revenue rose after the acquisition.', None),
))
def test_merger_evidence_keeps_actual_outlook_and_mixed_scopes_separate(text, expected):
    assert merger_passage_scope(note(text)) == expected


def test_index_reuses_owned_visible_rows_without_making_a_role_grant():
    econ = dict(observations=[
        dict(kind='REPORTED_COMPARISON', ref_id='sales', observation={'metric': 'revenue'}),
        dict(kind='REPORTED_ABSOLUTE_CONTEXT_ONLY', ref_id='cfo-cur', observation={'metric': 'operating_cashflow'}),
        dict(kind='REPORTED_ABSOLUTE_CONTEXT_ONLY', ref_id='cfo-prev', observation={'metric': 'operating_cashflow'}),
        dict(kind='FILING_EXCERPT_CONTEXT_ONLY', ref_id='cause', observation=note(
            'Operating cash flow fell due to changes in working capital.', classification='MANAGEMENT_EXPLANATION',
            topics=('cash',))),
        dict(kind='FILING_EXCERPT_CONTEXT_ONLY', ref_id='deal',
             observation=note('The company completed the acquisition on July 16, 2025.')),
        dict(kind='REPORTED_EVENT_CONTEXT_ONLY', ref_id='news', observation='Synergies expected'),
    ], relationships=[
        dict(kind='REPORTED_DURATION_COMPARISON_CONTEXT_ONLY', metric='operating_cashflow',
             source_refs=['cfo-cur', 'cfo-prev']),
        dict(kind='REPORTED_DURATION_COMPARISON_CONTEXT_ONLY', metric='gross_profit',
             source_refs=['cfo-cur', 'missing']),
        dict(kind='OPERATING_MARGIN_COMPARISON', metric='gross_profit', source_refs=['sales', 'cause']),
    ])
    immutable = deepcopy(econ)
    assert reported_economic_review(econ) == {
        'comparison_refs': {'operating_cash_flow': ['cfo-cur', 'cfo-prev'], 'revenue': ['sales']},
        'issuer_explanation_refs_not_causal_proof': {'cash': 'cause'},
        'merger_passage_refs_not_quantified': {'COMPLETED_ACQUISITION': 'deal'},
    }
    assert econ == immutable
    policy = role_requirements(RoleEvidenceState(material_anchor='UNKNOWN', mechanism='UNKNOWN', recurrence='UNKNOWN',
        counterevidence='MISSING_REQUIRED', independent_support=False, all_core_roles=False))
    assert policy.disposition == 'CONTEXT_ONLY' and not policy.automatic_roles
    assert not policy.new_investment_preference_authorized


def test_not_all_filing_text_is_observed_evidence():
    assert merger_passage_scope(note('The company expects synergies next year.', form='TABLE_CONTEXT')) is None
    assert merger_passage_scope(note('The company completed the acquisition on July 16, 2025.',
                                     classification='MANAGEMENT_OUTLOOK_OR_ESTIMATE')) == (
        'TRANSACTION_EFFECT_OUTLOOK_OR_UNRESOLVED')
