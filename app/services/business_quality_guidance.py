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


DART_COMPARATIVE_GUIDANCE = """Use the admitted comparative DART note tables as a whole. Discuss the
actual current and prior same-duration reported segment revenue and profit drivers,
material negative offsets, and concentration. Continuing-operations profit is not
operating profit. Never add a subtotal to its components or equate segment revenue
with external sales when intersegment adjustments exist. The selected table's
reconciliation is an accounting bridge, not evidence of causal commercial drivers.
Read reconciliation_states: COMPONENTS_DO_NOT_RECONCILE and REPORTED_MEASURE_NOT_RECONCILED_TO_CFS
are explicitly partial reported comparisons, not complete profit contribution or
margin bridges. Do not invent a residual or relabel a reported segment profit.
PARTIAL_REPORTED_CASH_ADJUSTMENTS is not a complete cash-generation bridge.
Separate observed cost, price, volume and mix from unverified hypotheses. Explain
reported cash-generation adjustments (profit adjustments and operating asset/liability
changes) separately from operating cash flow after tax/interest payments. Do not add
partial working-capital rows to their own total. Use these groups as context only,
not additional independent direction, recurring profit, or valuation denominator
claims. Preserve insurance-specific earnings, reserves, and capital evidence;
do not force industrial margins or cash-generation proxies on insurers. Link contract
business evidence to delivery/recognition/collection, not guaranteed future revenue.
Compare reported per-share periods and FY1 estimate date/period if supplied. A dated
forecast before a later filing is not automatically post-filing or current consensus;
only compare compatible share class, currency, accounting and duration. Do not annualize
quarter/cumulative EPS or subtract it from a provider forecast to assert a fourth-quarter
result without an independently verified common denominator. Distinguish capital
allocation plans and completed events; no invented transaction economics."""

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
    from app.services.dart_financial_sector import GUIDANCE as FINANCIAL_GUIDANCE, VERSION, SEC_VERSION
    base = '\n\n'.join(text for marker, text in (('FILING_EVIDENCE_COVERAGE_V2', FILING_RECONCILIATION_GUIDANCE),
        ('DART_ECONOMIC_CONTEXT_V1', DART_ECONOMIC_GUIDANCE),
        ('DART_COMPARATIVE_BUSINESS_V1', DART_COMPARATIVE_GUIDANCE),
        ('DART_COMPARATIVE_COVERAGE_V1',
         'Comparison-table selection counts describe only the verified document and the scoped parser path. '
         'They are process diagnostics, not issuer performance or additional business evidence. '
         'Distinguish an unpaired or unqualified period group from a byte-budget exclusion. '
         'An omitted group is unavailable for interpretation; do not reconstruct its amounts or infer '
         'missing business facts. Zero selected groups does not establish absence of a disclosure.'))
        if has_marker(context, marker))
    bank_comparison = any(r.get('kind') == 'REPORTED_COMPARISON'
        and r.get('observation', {}).get('metric') == 'bank_net_revenue'
        for r in ((context or {}).get('economic_context') or {}).get('observations', ()))
    if bank_comparison:
        bank_note = ('Bank_net_revenue is reported revenue net of interest expense, not industrial sales, '
                     'operating income or a valuation denominator. Use the separate reported net-interest, '
                     'noninterest income, expense, provision and pretax context where present without overlap.')
        return '\n\n'.join(filter(None, (base, FINANCIAL_GUIDANCE, bank_note)))
    if has_marker(context, VERSION) or has_marker(context, SEC_VERSION):
        return '\n\n'.join(filter(None, (base, FINANCIAL_GUIDANCE)))
    return base


def operating_bridge_guidance(contexts):
    text = """Trace the decisive reported driver through segment contribution, margins,
cash tied up or released, and reinvestment or financing needs where evidenced.
Explain which part of the business could sustain per-share earnings through a
different cycle and which assumption is least secure. Separate observed results
from unit-price, volume, utilization or mix hypotheses. Do not turn changes in
receivables or inventory into causes without support. Compare like durations;
operating cash less specified purchases is a proxy, not standardized free cash flow.
Adapt to the issuer and use only the applicable evidence, without a checklist.
For capital allocation, separate proposal, authorization, execution and funding.
Do not assume a payout repeats, that authorization reduces shares, or that a
management objective is fair value. Do not infer no events from partial coverage."""
    from app.services.dart_financial_sector import has_financial_sector_context
    if any(has_financial_sector_context(c.get('economic_context', {}).get('observations', ()))
           for c in contexts.values()):
        text = text.replace('operating cash less specified purchases is a proxy, not standardized free cash flow.',
            'for non-financial businesses, operating cash less specified purchases is a proxy, not standardized free cash flow. '
            'For evidenced financial-sector operations, that industrial residual is not an economic or distribution proxy.')
    if any(r.get('observation', {}).get('statement_basis') == 'capital_allocation'
           for c in contexts.values() for r in c.get('economic_context', {}).get('observations', ())):
        text += """
DART capital_allocation excerpts are periodic report context. A reference to
another filing is only a pointer. Never infer its terms, later events or actual
performance. Use the filing date, distinguish policy from cash paid and test
distribution capacity against investment and debt service. No new numeric facts."""
    return text
