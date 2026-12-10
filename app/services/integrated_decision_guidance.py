"""Generation-only explanations for a newly built combined decision.

Descriptions do not add output fields, change any semantic validator or repair
retained responses.  Stored combined requests retain their own prompt/schema;
the legacy B2 builder and its historical freeze checks do not use this module.
"""
from copy import deepcopy

from app.services.provider_native_technical import INDICATORS


VERSION = 'integrated-decision-explanation-v1'

NATIVE_REASON = '''Use qualitative Korean prose and the exact supplied indicator keys.
If an indicator name contains digits, copy its full key, including the period,
multiplier and line suffix. BB50, BB50_MID, BB_50_MID and a bare numeric period
are not supported names. BB_50_2.25_MID, BB_50_2.25_UPPER and
BB_50_2.25_LOWER name different lines; never infer one from a shortened alias.
Alternatively use a numberless family/line description such as 볼린저밴드 중심선,
with the exact evidence_refs for the observation actually used. Do not echo
indicator values, dates or new numeric claims in this reason. An exact name is
not evidence by itself: use only available, non-null values and their supplied
refs at the matching timeframe/completed date. Keep all useful supplied lines;
this naming rule does not select only MID or require every indicator to agree.'''

OVERALL_REASON = '''Explain the decisive issuer-specific operating driver, its effect
on earnings/cash or per-share value, and the strongest material counterpoint
using supplied evidence. Keep a complete short conclusion; generic improvement
and uncertainty labels alone do not explain the chosen direction. Do not invent
a driver or change the judgment merely to lengthen this field.'''

HOLDER_REASON = '''Explain the company's holding case and the relevant alternative.
When current reward or price burden matters, compare conditional holding with
proactive partial reduction in qualitative forward reward, risk and opportunity
cost. Unknown personal purpose, horizon and exposure prevent a suitability or
quantity recommendation, but do not prevent a general conditional comparison.
Distinguish proactive exposure review from defensive reduction after a thesis
failure. If an alternative is not favored, explain why. Keep the existing
fundamental Holder predicate: price/technical evidence alone cannot create its
REDUCE state. A HOLDABLE label may still explain a conditional partial-reduction
alternative. Do not assume a long-term holder or invent holdings, taxes or costs.'''

METHOD_REASON = '''State why the selected method or no-method choice is appropriate.
When no candidate is available, distinguish an unavailable denominator from an
eligible method examined but not proposed, and from a proposal excluded by the
backend. Give the actual economic link missing for each material eligible method
and a relevant reassessment condition; "no candidate" alone is not the reason.
Use only the supplied catalog and BUSINESS_CORE assumptions. Do not fabricate a
range, require every method or repeat a full accounting checklist.'''

ECONOMIC_REASON = '''Assess current economic attractiveness independently of whether
an independent numeric value range can be proposed. Compare the strongest
supported favorable case from eligible current PER/PBR or period-labelled fPER
and earnings/cash returns with the material recurrence, reinvestment or funding
countercase. Explain which case carries more weight at this price and what
specific supplied operating, cash or price condition would change that balance.
Missing range assumptions alone must not force WAIT or prove overvaluation;
low multiples alone must not force ATTRACTIVE. Preserve metric eligibility,
typed risk and stance predicates. Use only supplied evidence, without inventing
numbers, a fair value or an unsupported favorable case.'''


def prompt_guidance():
    """The unchanged Native registry supplies names, never recalculated values."""
    return ('\n' + VERSION + '\nTECHNICAL REASON NAMING:\n' + NATIVE_REASON
        + '\nNative indicator registry (availability is determined by this input):\n'
        + ', '.join(INDICATORS)
        + '\nCOMPANY EXPLANATION:\n' + OVERALL_REASON
        + '\nHOLDER ALTERNATIVES:\n' + HOLDER_REASON
        + '\nMETHOD SELECTION:\n' + METHOD_REASON
        + '\nECONOMIC BALANCE:\n' + ECONOMIC_REASON
        + '\nUse the existing length limits with complete concise Korean sentences. '
          'No minimum length, new action requirement or numerical target is introduced.')


def with_reason_descriptions(schema):
    """Annotate only model-written reasons in a fresh combined wire schema."""
    result = deepcopy(schema)

    def annotate(node, field, guidance):
        if not isinstance(node, dict):
            return
        for branch in node.get('anyOf', ()):
            annotate(branch, field, guidance)
        spec = node.get('properties', {}).get(field)
        if isinstance(spec, dict) and spec.get('type') == 'string':
            existing = spec.get('description', '')
            spec['description'] = (existing + '\n' + guidance).strip()

    company = result['properties']['decision']['properties']
    annotate(company.get('overall'), 'overall_reason', OVERALL_REASON)
    annotate(company.get('holder_axis'), 'holder_reason', HOLDER_REASON)
    for branch in result['properties']['new_buyer_shadow']['anyOf']:
        props = branch.get('properties', {})
        annotate(branch, 'economic_reason', ECONOMIC_REASON)
        annotate(props.get('technical_assessment'), 'reason', NATIVE_REASON)
        annotate(props.get('method_scenario_review'), 'rationale', METHOD_REASON)
    return result
