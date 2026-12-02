"""Market narrative and final fact rendering share the typed numeric boundary."""
from app.services.kis_night_rest import KIS_NIGHT_POLICY
from app.services.market_numeric_claim_service import (
    COMPLETED_NIGHT_MARKET_CONTRACT, KIS_NIGHT_PERIOD_REFERENCE_CLAIM, numeric_catalog,
    validate_catalog, narrative_errors, NUMERIC_FREE_RULE, PROSE_FIELDS,
)
from app.services.market_display_view import BREADTH_COUNTS, scoped_kr_breadth
from scripts import m12ds_r4_r1_market as previous
from scripts.m12ds_r2_schemas import refs
from copy import deepcopy
import re

NIGHT_EXCLUSION_NOTICE = '한국 야간선물은 이번 미국 점검의 입력에서 제외했습니다.'
PROMPT = previous.PROMPT + "\n" + NUMERIC_FREE_RULE + "\nDated aggregate flow references are context only, not directional citation refs or stock attribution. Do not infer BUY/SELL or market expectations from these amounts alone." + "\nWhen korean_night_futures.economic_use is false, omit Korean night futures from all narrative fields. No price, change, direction or market inference may be based on them. The backend adds the unavailable/exclusion notice. Other eligible market facts remain usable."

PROMPT += """
When macro_context is supplied, analyze its latest published dated observations in rates_or_macro_context,
citing only the actually used macro_context_refs. These are valid financial-conditions context, NOT
completed-session direction facts. Keep supporting_refs and contradicting_refs within facts and the
existing regime rules. Even with DATA_INSUFFICIENT market direction, explain available macro conditions.
If macro observations are absent, say which context is missing without obstructing market analysis.
Distinguish levels from changes against the actual previous observation; missing changes are unknown.
Compare the yield curve and nominal/real yields and inflation compensation only on compatible dates.
Discuss financing costs, discount rates, risk appetite, FX and energy risks without assuming causation
or an automatic stock effect. DTWEXBGS is the broad dollar index, not DXY. FX impact is exposure-dependent.
Use actual sector, size, participation and relative strength evidence; price proxies are not
exchange breadth or cash flows. When aggregate_flow_context is present, explain its
validated dated KR market-level investor flows in flows_or_participation. The original
economic_use=False remains a direction/stock-attribution denial, not a prohibition
on describing those observations. Do not infer concentration, cause or a regime
from flows alone, and do not force a zero sum across participants. Compare with
index moves without asserting causation. Avoid repeating industry lists or typed
numeric rows. Use complete concise Korean sentences well below the character cap. A single-session rotation does not prove a persistent trend.
Do not repeat the same market risk as multiple independent signals. Keep market judgment export-only.
Use scoped_breadth_observations, when present, to explain covered KOSPI and KOSDAQ participation
separately from each index direction. These context observations describe only the selected source
universe. Cite the existing eligible aggregate breadth ref if used for a regime conclusion.
For the US, describe equal-weight and small-cap returns as price proxies and mark exchange breadth
or actual flows unavailable when their source is absent. Explain the most relevant transmission
channel (e.g. borrowing costs, valuation duration, export FX exposure) with its evidence limits.
Treat a policy-rate level as a monetary-policy setting. Interpret government maturity rates and
real/nominal yields as their own measures. Compare changes only within the same series and spread
levels only within a common observation date. A single eligible observation supports a level.
"""

COMPLETED_NIGHT_PROMPT = """
completed_kr_night_context contains dated, completed Korean overnight fixed-contract facts.
An eligible overnight close can be described as context. Interpret a change against the day
session only when comparison_verified is true and use the supplied comparison; an absent
comparison is unknown. Dated levels are not a current US futures quote. Weekly and monthly
observations marked in progress or partial cannot establish a completed trend. Do not infer
index breadth, a market regime or individual-stock decisions from these observations.
If you use an observation in rates_or_macro_context, list its fact_ref in night_context_refs.
Keep supporting_refs and contradicting_refs within the existing directional facts.
"""

KIS_ONLY_NIGHT_PROMPT = """
completed_kr_night_context contains fixed-contract Korean overnight context from KIS.
observations are completed overnight closes. Interpret a change only when comparison_verified
is true and use its reference_session and reference_date. DAY means the same contract's preceding
day-session close. NIGHT means its preceding completed overnight close. An absent comparison
is unknown. These levels are dated Korean futures, not a current US futures quote.
period_only gives partial weekly or monthly references without a confirmed daily close.
Weekly and monthly observations marked in progress or partial cannot establish a completed trend.
Do not infer index breadth, a market regime or individual stock decisions from this context.
For any observations or period references used in rates_or_macro_context, list their fact_ref
in night_context_refs. Keep supporting_refs and contradicting_refs within the existing directional facts.
"""


def prompt_for(context):
    night = context.get('completed_kr_night_context')
    if not night:
        return PROMPT
    return PROMPT + (KIS_ONLY_NIGHT_PROMPT if night.get('kis_night_policy') == KIS_NIGHT_POLICY
                     else COMPLETED_NIGHT_PROMPT)


def excluded_night_narrative_errors(row, context, *, fields=PROSE_FIELDS):
    """The exclusion notice belongs to the backend, never to model inference."""
    night = context.get('korean_night_futures', {})
    if night.get('state') != 'EXCLUDED_BEFORE_COLLECTION' and night.get('economic_use') is not False:
        return []
    errors = []
    for key in fields:
        text = str(row.get(key, ''))
        # This exclusion concerns Korea's night market, not named US futures.
        text = re.sub(r'(?:미국|나스닥|US|U\.S\.|Nasdaq)\s*(?:야간\s*선물|(?:night|overnight)\s+futures)',
            '', text, flags=re.IGNORECASE)
        if re.search(r'야간\s*선물|(?:KRX|KOSPI|KOSDAQ|Korean)[ -]*(?:\d+[ -]*)?(?:night|overnight)[ -]*futures',
                text, flags=re.IGNORECASE):
            errors.append('excluded_korean_night_futures_narrative:' + key)
    return errors


def market_context(packet):
    context = previous.market_context(packet)
    context['numeric_catalog'] = numeric_catalog(packet['market_context'],market=packet['market'],
        assessment_date=packet['assessment_date'],eligible_refs=context['request_eligible_refs'])
    reference=packet['market_context'].get('aggregate_flow_reference')
    if reference is not None:
        context['dated_aggregate_flow_references']=dict(value=deepcopy(reference['value']),
            economic_use=False,directional_citation_eligible=False,stock_attribution=False)
    # Reuse only validated numeric-catalog components; the original raw reference
    # does not become a directional fact or stock-attribution source.
    if packet['market'] == 'kr':
        breadth = scoped_kr_breadth(packet['market_context'])
        if breadth:
            context['scoped_breadth_observations'] = dict(observations=[
                dict(venue=venue, as_of=fact['as_of_date'], **{key: fact['fields'][key] for key in BREADTH_COUNTS})
                for venue, fact in breadth.items()], scope='OBSERVED_UNIVERSE', directional_citation_eligible=False)
        facts = {f['fact_id']:f for f in packet['market_context'].get('fact_catalog',())}
        flows = []
        for claim in context['numeric_catalog']['claims']:
            if claim['claim_type'] != 'DATED_AGGREGATE_FLOW':
                continue
            part = claim['components'][0]
            fields = facts[part['source_fact_ref']]['fields']
            flows.append(dict(ref_id=claim['claim_id'], market=fields['market_scope'],
                participant=fields['actor'], net_buy_amount=part['exact_value'],
                unit=part['display_unit'], as_of=part['observation_date']))
        if flows:
            context['aggregate_flow_context'] = dict(observations=flows,
                narrative_use=True,directional_citation_eligible=False,stock_attribution=False)
    night = packet['market_context'].get('night_futures_ownership') or {}
    if night.get('contract') == COMPLETED_NIGHT_MARKET_CONTRACT:
        source = packet['market_context']
        by_fact = {row['fact_id']: row for row in source.get('night_futures') or []}
        by_id = {row['fact_id']: row for row in source.get('fact_catalog') or []}
        observations, period_only = [], []
        kis_only = night.get('kis_night_policy') == KIS_NIGHT_POLICY
        for claim in context['numeric_catalog']['claims']:
            metadata = claim['metadata']
            if claim['claim_type'] == 'COMPLETED_KR_NIGHT':
                row = by_fact[metadata['fact_ref']]
                observations.append(dict(fact_ref=metadata['fact_ref'],
                    series_code=row['series_code'], contract_code=row['contract_code'],
                    received_at=row['received_at'], provider_date=row['provider_raw_bas_dd'],
                    session_start_at=metadata['session_start_at'], session_end_at=metadata['session_end_at'],
                    provider=metadata['provider'], unit='points', comparison_verified=metadata['comparison_verified'],
                    comparison_reason=metadata['comparison_reason'], exact_fields=claim['components'],
                    period_references={period:frame['status'] for period,frame in (row.get('night_periods') or {}).items()},
                    **(dict(reference_session=metadata['reference_session'], reference_date=metadata['reference_date'])
                        if kis_only else {})))
            elif claim['claim_type'] == KIS_NIGHT_PERIOD_REFERENCE_CLAIM:
                fields = by_id[metadata['fact_ref']]['fields']
                period_only.append(dict(fact_ref=metadata['fact_ref'], series_code=fields['series_code'],
                    contract_code=fields['contract_code'], timeframe=fields['timeframe'], status=fields['status'],
                    provider=fields['provider'], provider_date=fields['provider_raw_date'], received_at=fields['received_at'],
                    exact_fields=claim['components']))
        if observations or period_only:
            context['completed_kr_night_context'] = dict(observations=observations,
                directional_citation_eligible=False, stock_attribution=False,
                **(dict(kis_night_policy=KIS_NIGHT_POLICY, period_only=period_only) if kis_only else {}))
    elif night.get('state') == 'EXCLUDED_BEFORE_COLLECTION' or str(night.get('state', '')).startswith('UNAVAILABLE_'):
        context['korean_night_futures'] = dict(state=night['state'],
            collected=night.get('collected', night['state'] != 'EXCLUDED_BEFORE_COLLECTION'),
            economic_use=False, directional_citation_eligible=False)
    return context


def market_schema(context):
    schema = previous.market_schema(context)
    if 'macro_context' in context:
        known = list(context['macro_context'])
        schema['properties']['macro_context_refs'] = refs(known, 1 if known else 0, 12)
        schema['required'].append('macro_context_refs')
    if observed := context.get('completed_kr_night_context'):
        known = [row['fact_ref'] for row in (*observed['observations'], *observed.get('period_only', ()))]
        schema['properties']['night_context_refs'] = refs(known, 0, len(known))
        schema['required'].append('night_context_refs')
    for key in PROSE_FIELDS:
        schema['properties'][key]['maxLength'] = 500
        schema['properties'][key]['pattern'] = r'^[^0-9]*$'
        schema['properties'][key]['description'] = 'Qualitative narrative only. Numeric facts/dates/instruments are rendered by the typed backend owner.'
    return schema


def validate_market(row,context):
    receipt = previous.validate_market(row,context)
    receipt['errors'] += narrative_errors(row)
    receipt['errors'] += excluded_night_narrative_errors(row, context)
    if 'macro_context' in context:
        known = set(context['macro_context'])
        selected = row.get('macro_context_refs')
        if (not isinstance(selected, list) or len(selected) != len(set(selected))
                or not set(selected) <= known or (known and not selected)):
            receipt['errors'].append('macro_context_ref_mismatch')
    if observed := context.get('completed_kr_night_context'):
        known = {row['fact_ref'] for row in (*observed['observations'], *observed.get('period_only', ()))}
        selected = row.get('night_context_refs')
        if not isinstance(selected, list) or len(selected) != len(set(selected)) or not set(selected) <= known:
            receipt['errors'].append('completed_kr_night_context_ref_mismatch')
    receipt['status'] = 'FAIL' if receipt['errors'] else 'PASS'
    return receipt


def numeric_boundary(context,source):
    return validate_catalog(context['numeric_catalog'],source)
