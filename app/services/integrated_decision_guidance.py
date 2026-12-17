"""Generation-only explanations for a newly built combined decision.

Descriptions do not add output fields, change any semantic validator or repair
retained responses.  Stored combined requests retain their own prompt/schema;
the legacy B2 builder and its historical freeze checks do not use this module.
"""
from copy import deepcopy

from app.services.provider_native_technical import INDICATORS


VERSION = 'integrated-decision-explanation-v5'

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

NATIVE_INTERPRETATION = '''Explain the technical structure, not an inventory of indicators.
Across the relevant available daily, weekly and monthly frames, compare price
with the moving-average ordering and the useful long/short average separation.
Discuss a slope or a narrowing/widening gap only when supplied observations or
owned prior values actually support that comparison; a single current value
cannot establish a slope. Do not require every MA or fill an unavailable one.
Distinguish the MACD line's position relative to zero, its relation to
MACD_SIGNAL, and MACD_HIST as their gap. A positive histogram is not by itself a
positive MACD line; a crossover or an improving/deteriorating histogram needs
the corresponding supplied temporal evidence. Explain an elevated RSI14 as
both momentum and possible extension when relevant, alongside actual volume
confirmation or non-confirmation. No RSI level, MA ordering or single indicator
is an automatic BUY/SELL rule. Explain conflicts with available volume and
stock-specific flow evidence without inventing causation or market attribution.
For a MIXED result, state which frame or component is recovering, weakening or
unconfirmed and what opposing evidence keeps the result mixed. Use the existing
change field and its enums only when the existing schema provides them and the
observations support the choice; introduce no required field or new state.
Distinguish completed observations from provisional weekly/monthly references;
a bar label is not a completion timestamp and a partial bar cannot prove a
completed trend. When technical_review is present, compare the past episode, its last event
and current counterevidence. Use the named Native fields' existing evidence_refs
and the matching frame or candidate refs. Dates are completed bar labels.
A rising upper line may reflect widening despite a falling middle. Separate
line crossings and falling-band effects from actual price progress. Compare
initial, crossing-day and current ranges, dispersion, failures and retests.
A base hold alone is not an early turn. Weigh close, MACD line and gap, RSI,
volume and candle together. Distinguish a fresh daily attempt from a damaged
weekly or monthly structure and its box. Never add overlapping frame sightings
as independent votes. Keep this reason qualitative, with exact available refs and
the existing numeric-display owner.'''

OVERALL_REASON = '''Explain the decisive issuer-specific operating driver, its effect
on earnings/cash or per-share value, and the strongest material counterpoint
using supplied evidence. Keep a complete short conclusion; generic improvement
and uncertainty labels alone do not explain the chosen direction. Do not invent
a driver or change the judgment merely to lengthen this field.'''

HOLDER_REASON = '''Lead with the evidence-based reason for the current company-level
holding assessment and why that case is preferred now. When eligible valuation
evidence supports the holding case or shows price burden, connect that assessment
to holding versus proactive partial reduction in qualitative forward reward,
risk and opportunity cost, using the holder axis's own allowed valuation refs.
Do not defer an available assessment to the reader with a vague condition such
as "if you think the expected reward is small". State which supplied business,
cash or eligible valuation evidence favors the present comparison, its strongest
counterpoint, and a concrete condition that would make the alternative preferable.
If that evidence is unavailable, state the limitation without inventing a price
judgment. Unknown personal purpose, horizon and exposure prevent a suitability or
quantity recommendation, but do not prevent this company-level comparison.
Distinguish proactive exposure review from defensive reduction after a thesis
failure. If an alternative is not favored, explain why. Keep the existing
fundamental Holder predicate: price/technical evidence alone cannot create its
REDUCE state. A HOLDABLE label may still explain a conditional partial-reduction
alternative. Compare maintaining exposure, a conditional addition and proactive reduction
where relevant. New-entry ineligibility alone cannot imply a sale. Distinguish
technical weakness from a broken business thesis. Use only the permitted company
axis reasons here. Personal additions belong to eligible personal review.
Do not assume a long-term holder or invent holdings, taxes or costs.'''

METHOD_REASON = '''State why the selected method or no-method choice is appropriate.
When no candidate is available, distinguish an unavailable denominator from an
eligible method examined but not proposed, and from a proposal excluded by the
backend. Give the actual economic link missing for each material eligible method
and a relevant reassessment condition; "no candidate" alone is not the reason.
Use only the supplied catalog and BUSINESS_CORE assumptions. Do not fabricate a
range, require every method or repeat a full accounting checklist.
Compare the adverse case with the base case. If a boundary is defensible despite
the main counterexample, explain why that specific registered boundary earns
CONDITIONAL_PREFERRED. If VALUE_RANGE_ONLY, name the missing protection and
what would justify a preference. Never upgrade sensitivity-only inputs.
At fixed assumed multiples the per-share change diagnostic measures the change
from the supplied EPS or BPS needed to match the economic quote. Interpret
qualitatively only when present; it is neither a forecast nor a chart level.'''

PREFERENCE_REVIEW = '''Review the usefulness of a value range, the defensibility of a preferred
economic ceiling and today's entry separately. First test the main adverse observation
against the low, base and high mechanisms. Identify which risk is already reflected
in earnings or the multiple, which risk could still invalidate the range, and
whether a specific registered boundary compensates for that risk. Where the
quote is qualified, compare the existing calculated boundaries with that quote;
otherwise assess the boundaries without claiming present-price comparability.
Test whether the adverse case actually represents the ongoing business, not
merely a book stress reference or a numerically distant range. Compare the
economic roles of supported candidates rather than choosing the widest discount.
Distinguish a lower price that already compensates a bounded adverse outcome
from an operating change that must still occur for the valuation to be credible.
If a specific registered boundary compensates for the residual risk, consider
CONDITIONAL_PREFERRED even with technical WAIT or an unavailable quote. Explain
why that boundary is appropriate and what would invalidate it in
method_scenario_review.rationale. Cite the selected candidate's own
counterevidence_refs.
Do not default to low, target the current quote, interpolate a new boundary, or
require exact certainty. For VALUE_RANGE_ONLY, explain why even the adverse
boundary cannot supply a defensible preference and what specific evidence would
change that assessment. Reject an unsound method rather than presenting its low
case as an attractive price. Geography, lack of peers, and incomplete technical
data alone are not economic vetoes. A preferred boundary cannot establish current
comparability, satisfy ENTRY/RR, override a blocker or prescribe a holder action.
Where valuation_observation_refs is supplied, use it to look up the original
economic observations for the cited source-business IDs. These links add no
independent evidence or decision authority. Use only the IDs allowed by each field.'''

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

TACTICAL_REASON = '''The tactical_options are unselected alternatives for THIS
integrated response. No earlier Pass B choice or list order establishes a
preferred option. entry_structure_comparison describes the same owned candidates;
follow scenario_path and price_context_path to their exact supplied values.
In technical_assessment.reason, explain the purpose and timeframe of the option
you select and its decisive tradeoff against a materially different eligible
alternative when one is available. Use one or two concise comparison sentences
within the existing reason limit, alongside the material Native interpretation.
Identify the options by their supplied timeframe and support/retest role, not
an invented label. Compare a nearer or deeper structure using its actual
retest evidence, price position, invalidation and intervening obstacle or
resistance. Explain what supplied observation or confirmation would favor the
alternative. If the evidence does not distinguish them, say that instead of
inventing superiority. With no alternative, do not fabricate one. A scenario's
observation horizon does not establish the user's unknown investment horizon.
Read technical_review.paths by tactical_choice. route indexes routes, goal and
level ids index levels (all zero based). Read arrays in their supplied column
order. A null zone high equals low. Use matching frame refs for horizontal
observations and exact Native line refs for dynamic levels. Cite only permitted
refs, never an index or hash.
via are intermediate observations, at_target are overlapping observations. Count a
zone once. Only the supplied first eligible target and official RR govern ENTRY.
Contrast the most relevant recent independent low and the official stop. Compare
current versus anticipatory, pullback and confirmation costs where supported.
If economic evidence is strong, consider an early approach on its merits. A high
conditional RR can coexist with narrow ATR risk and intervening barriers. A lost
line requires a fresh case. Dynamic bands must be rechecked, obstacles are not a
mandatory checklist. A distant goal does not prove current appeal. Confirmation
requires repricing. Do not mix the valuation quote and adjusted chart price.
Explain the main barrier on the chosen route and what confirmation would cost
or resolve. A fresh wave low is provisional until independently confirmed.
External Stock hypotheses are observational only. If holder evidence is present,
weigh maintaining, adding and trimming against thesis damage versus temporary
price damage. Waiting for a new entry alone never implies a sale.
Keep each option's anchors, price basis, invalidation, target and RR together;
neither the nearest support nor the highest RR is an automatic selection rule.
An old confirmation date alone does not negate a supplied later reclaim. Missing
reaction history or undefined monthly invalidation remains unknown. Distinguish
the first eligible resistance from an intervening role-unconfirmed barrier and
a conditional extension; never remove an obstacle or mix candidates to improve
RR. State whether the chosen structure is a current entry opportunity or a
conditional observation zone. Current overlap, poor RR or a distant support
can require entry waiting while the economic new-buyer assessment remains
independent. Explain economic attractiveness in economic_reason, without using
this technical comparison to force its stance. Do not add numeric claims here:
the backend renders the existing prices and RR. Completed-close confirmation
and gaps remain execution risks, not guaranteed stop execution.'''

AXIS_VALUATION_REFS = '''Bind each valuation claim to the references of its own axis.
If new_buyer_reason uses an eligible PER, PBR, fPER or EPS observation, select the
matching supplied metric ref in new_buyer_valuation_refs. If holder_reason uses
one, select it independently in holder_valuation_refs. A ref selected by the
other axis or by new_buyer_shadow does not support this axis automatically.
Each mentioned metric needs its own matching eligible ref; a PER ref cannot
support PBR, and an EPS denominator ref is distinct from an fPER ratio ref.
For Korean forward valuation, distinguish CURRENT_FY1_FPER at the current price
from RESEARCH_FY1_PER at the research snapshot and FY1_EPS as the denominator.
Keep the supplied period, provider and single-house/consensus limitations;
do not relabel an unspecified forward horizon as FY1. Select only exact refs
already allowed by this axis's schema. The same owned ref may be selected by
both axes when both use it. Leave refs empty when no eligible metric is used;
if the needed metric is unavailable, explain the limitation rather than invent
a metric or ref. Keep valuation refs out of Overall, CORE, directional scores
and business-risk refs. Before returning, check each reason against its own
ref list; this is generation guidance, not permission to repair a saved output.'''

SHADOW_VALUATION_REFS = '''Select the actually used eligible valuation refs in this
new_buyer_shadow object's valuation_context.valuation_evidence_refs. Selection
here does not populate or satisfy decision.new_buyer_axis.new_buyer_valuation_refs
or decision.holder_axis.holder_valuation_refs. Each reason and reference list
must independently match its own existing contract.'''


def prompt_guidance():
    """The unchanged Native registry supplies names, never recalculated values."""
    return ('\n' + VERSION + '\nTECHNICAL REASON NAMING:\n' + NATIVE_REASON
        + '\nNative indicator registry (availability is determined by this input):\n'
        + ', '.join(INDICATORS)
        + '\nTECHNICAL INTERPRETATION:\n' + NATIVE_INTERPRETATION
        + '\nTACTICAL CHOICE AND ALTERNATIVE:\n' + TACTICAL_REASON
        + '\nCOMPANY EXPLANATION:\n' + OVERALL_REASON
        + '\nHOLDER ALTERNATIVES:\n' + HOLDER_REASON
        + '\nAXIS-LOCAL VALUATION REFERENCES:\n' + AXIS_VALUATION_REFS
        + '\nSHADOW VALUATION REFERENCES:\n' + SHADOW_VALUATION_REFS
        + '\nMETHOD SELECTION:\n' + METHOD_REASON
        + '\nECONOMIC BALANCE:\n' + ECONOMIC_REASON
        + '\nUse the existing length limits with complete concise Korean sentences. '
          'No minimum length, new action requirement or numerical target is introduced.')


def with_reason_descriptions(schema):
    """Annotate fresh reason/ref fields without changing any output constraint."""
    result = deepcopy(schema)

    def annotate(node, field, guidance):
        if not isinstance(node, dict):
            return
        for branch in node.get('anyOf', ()):
            annotate(branch, field, guidance)
        spec = node.get('properties', {}).get(field)
        if isinstance(spec, dict) and spec.get('type') in {'string', 'array'}:
            existing = spec.get('description', '')
            spec['description'] = (existing + '\n' + guidance).strip()

    company = result['properties']['decision']['properties']
    annotate(company.get('overall'), 'overall_reason', OVERALL_REASON)
    annotate(company.get('holder_axis'), 'holder_reason', HOLDER_REASON)
    for axis in ('new_buyer', 'holder'):
        annotate(company.get(axis + '_axis'), axis + '_reason', AXIS_VALUATION_REFS)
        annotate(company.get(axis + '_axis'), axis + '_valuation_refs', AXIS_VALUATION_REFS)
    for branch in result['properties']['new_buyer_shadow']['anyOf']:
        props = branch.get('properties', {})
        annotate(branch, 'economic_reason', ECONOMIC_REASON)
        annotate(props.get('technical_assessment'), 'reason',
            NATIVE_REASON + '\n' + NATIVE_INTERPRETATION + '\n' + TACTICAL_REASON)
        annotate(props.get('method_scenario_review'), 'rationale', METHOD_REASON)
        annotate(branch, 'economic_reason', SHADOW_VALUATION_REFS)
        annotate(props.get('valuation_context'), 'valuation_evidence_refs', SHADOW_VALUATION_REFS)
    return result
