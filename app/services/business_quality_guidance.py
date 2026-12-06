"""Source-bound business synthesis shared by CORE, A, B and B2.

These instructions refine interpretation and prose. They never change allowed
claim effects, evidence permissions, accepted axes, or numeric source ownership.
"""

BUSINESS_QUALITY_GUIDANCE = '''Identify the business mechanism shown by this issuer's supplied evidence:
realized price, volume, product mix, costs, capital intensity and cash conversion.
Lead with the operating driver, then its material economic counterevidence and
the specific evidence that would resolve the remaining uncertainty. State missing
facts as gaps, not as losses or proof of safety. A lack of an eligible directional
negative claim or ACTIVE_MATERIAL_RISK is not a lack of adverse economic evidence.
Preserve ordinary burdens in the explanation even when the accepted direction is
BUY or the holder conclusion is HOLDABLE. Explain their weight and uncertainty
without creating a new directional claim, overriding a frozen risk, or counting
the same burden twice. Avoid internal labels such as "frozen eligible negative"
in user-facing Korean reasons; describe the business fact and its limit instead.

Use only sector-relevant mechanisms actually evidenced in the supplied issuer
observations. For insurance, distinguish insurance service results, investment
results, capital/solvency and reserve or claims development where supplied;
operating cash flow minus equipment purchases is not an insurer's core earnings
or distributable cash. For project or contract businesses, distinguish orders,
backlog, delivery, recognized revenue, customer advances, contract assets and
cash received. Do not infer backlog or conversion by subtracting orders and
deliveries, or combine separate and consolidated scopes. For capital-intensive
businesses, reconcile operating cash, investment and financing burdens using
the supplied periods; a difference between cash flow and selected capex is not
automatically free cash flow. For cyclical/product businesses, distinguish price,
volume and mix from persistent earnings power. A sector label never supplies a
missing fact. An unusually strong reported period alone does not establish
normalized earnings, recurrence or valuation. Management targets, milestones and
plans remain attributed statements until realized evidence is supplied.
Keep every source's entity, statement scope, period, units and uncertainty.
Do not add calculations or unsupported numeric values to qualitative reasons.'''


FILING_RECONCILIATION_GUIDANCE = '''For the supplied filing-coverage observations, prioritize the main earnings
driver and material counterevidence. Treat exact table rows as cells with their
own headers, units, period and issuer scope, not as a continuous quoted sentence.
Company, subsidiary, investee and segment amounts are not interchangeable. Keep
quarterly and cumulative table columns separate, including non-GAAP measures.
Separate GAAP operating income, fair-value or asset gains, and the company's
attributed non-GAAP reconciliation. Subtracting a selected gain or expense alone
does not establish normalized earnings, recurring profit or free cash flow.
Explain revenue mix and the separately evidenced volume and yield effects.
Preserve the definition of a named incident and keep distinct incidents separate.
Distinguish when an expense was recognized, its reported quarter or cumulative
period, any unpaid liability, and later cash installments. Payment timing does
not move an expense into another reporting period. Company expectations remain
attributed outlook. Keep context-only values outside valuation denominators and
new numeric claims; use their exact source refs for qualitative reasoning.'''


DART_ECONOMIC_GUIDANCE = """For new DART economic observations, distinguish the same-period gross
margin, selling/administrative expense ratio, operating margin and any other
operating residual. A higher operating margin is not proof of a higher gross
margin or of product pricing power. Explain the observed accounting mechanism,
then separate the unverified commercial drivers. Distinguish product sales,
reported backlog at a date, delivery, recognized revenue and collection; backlog
is not guaranteed revenue. Preserve anonymous customer labels and the exact
reconciled reporting period. Treat disclosed customer concentration as exposure,
not proof of the identity of a particular customer. Compare cash-flow accounts
only over the same consolidated duration. Show the actual economic size and
sign of the CFO change and selected asset cash acquisitions; the deterministic
presentation owns their exact numbers. CFO less specified cash acquisitions is
a scope-labelled calculation, not total cash change. Never define free cash
flow as including all investing and financing activities. A missing acquisition
component is not zero. Distinguish signed cash reconciliation adjustments from
balance movements, and their total from the displayed subset. Explain how the
observed cash conversion and cost structure affect the business thesis without
manufacturing new directional evidence, forecasts, or valuation denominators."""


def filing_coverage_guidance(context):
    """Opt in from the new source marker without altering retained prompts."""
    def has_marker(value, marker):
        if isinstance(value, dict):
            if value.get('selection_version') == marker:
                return True
            return any(has_marker(child, marker) for child in value.values())
        if isinstance(value, (list, tuple)):
            return any(has_marker(child, marker) for child in value)
        return False
    return '\n\n'.join(text for marker, text in (('FILING_EVIDENCE_COVERAGE_V2', FILING_RECONCILIATION_GUIDANCE),
        ('DART_ECONOMIC_CONTEXT_V1', DART_ECONOMIC_GUIDANCE)) if has_marker(context, marker))
