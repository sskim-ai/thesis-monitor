"""Additive, read-only diagnostics after existing economic/ENTRY owner checks.

Do not attach to archived requests, alter catalog/selection, add evidence,
normalize earnings by assumption, or change investment/trading actions.
Call from the already-verified new-render path only. No provider access.
"""
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from math import ceil, floor

# This supplements (does not replace) existing Batch 3A reverse-current-price
# calculations. Every number is an implication of the MODEL ASSUMPTION.
REINVESTMENT_GUIDANCE = (
    'For a sustainable-growth model distinguish a reported EPS estimate from '
    'representative recurring earnings; explain why payout, retention and '
    'growth can coexist. The steady-state internally funded identity g = '
    'retention × ROE (constant reinvestment return, no external equity funding) '
    'is a diagnostic assumption, not an observed ROE. A positive growth assumption with no retained earnings needs a separate '
    'funding explanation; negative growth or a net distribution beyond '
    'earnings is a different capital-allocation scenario. Do not create a '
    'normalization haircut, sustainable ROE, or forecast EPS as a fact. '
    'If evidence supports the existing method, use it conditionally; missing '
    'historical multiples alone are not a veto. Otherwise explain the specific '
    'missing recurring-earnings or capital-return evidence.'
)


def _num(x):
    if isinstance(x,bool) or not isinstance(x,(int,float,str,Decimal)):
        raise ValueError('invalid numeric input')
    try:
        d=Decimal(str(x))
    except InvalidOperation as exc:
        raise ValueError('invalid numeric input') from exc
    if not d.is_finite():
        raise ValueError('nonfinite input')
    return d


def reinvestment_assumption_review(projection):
    """Compute implications for the selected owner's low/base/high assumptions.

    None for rejected or non-mechanism scenarios. Does not grade assumptions
    or block economic selection. No empirical ROE or preferred value created.
    """
    if not projection or projection.get('state') not in ('VALUE_RANGE_ONLY','CONDITIONAL_PREFERRED'):
        return None
    c=projection.get('candidate') or {}; a=c.get('assumptions') or {}
    if (projection.get('production_authorized') is not True or projection.get('action_authority') is not False
            or c.get('status')!='MODEL_METHOD_REVIEW_REQUIRED' or not c.get('candidate_id')
            or c['candidate_id']!=projection.get('candidate_id')):
        return None
    if a.get('basis')!='ECONOMIC_MECHANISM' or a.get('kind')!='MODEL_ASSUMPTION':
        return None
    method=c.get('method_id')
    if method not in ('FY1_EPS_MULTIPLE','BOOK_VALUE_MULTIPLE'):
        return None
    rows={}
    try:
        with localcontext() as ctx:
            ctx.prec=40
            for k in ('low','base','high'):
                s=a['scenarios'][k]
                if s.get('unit')!='DECIMAL_FRACTION':
                    return None
                g,r=(_num(s[x]) for x in ('sustainable_growth','required_return'))
                if not (-1<g<r<1 and r>0):
                    return None
                if method=='FY1_EPS_MULTIPLE':
                    payout=_num(s['payout_fraction'])
                    if not 0<payout<=1:return None
                    retention=1-payout
                    implied=g/retention if retention>0 and g>=0 else None
                    state=('NEGATIVE_GROWTH_DISTINCT_ASSUMPTION' if g<0 else
                           'POSITIVE_GROWTH_WITHOUT_RETENTION' if g>0 and retention==0 else
                           'NO_RETENTION_ZERO_GROWTH' if retention==0 else
                           'IMPLIED_RETURN_ON_RETAINED_EARNINGS')
                    vals=dict(payout_fraction=payout,retention_fraction=retention,
                              implied_reinvestment_roe=implied)
                else:
                    roe=_num(s['sustainable_roe'])
                    if not 0<roe<1 or roe<=g:return None
                    retention=g/roe
                    state=('NEGATIVE_GROWTH_NET_DISTRIBUTION_ASSUMPTION' if retention<0 else
                           'IMPLIED_RETENTION_FROM_ASSUMED_ROE')
                    vals=dict(assumed_roe=roe,implied_retention_fraction=retention,
                              implied_payout_fraction=1-retention)
                rows[k]=dict(state=state,**{key:None if value is None else format(value,'.10g') for key,value in vals.items()})
    except (ValueError,KeyError,TypeError,AttributeError,ArithmeticError):
        return None
    return dict(candidate_id=c.get('candidate_id'),method=method,scenarios=rows,
        interpretation='STEADY_STATE_ASSUMPTION_DIAGNOSTIC_ONLY',action_authority=False)


def conditional_price_overlap(semantic_input, projection, *, existing_owner_basis_verified=False):
    """Combine only an accepted preferred ceiling and the existing band RR2.

    Integration prerequisite: the existing economic/ENTRY owners must already
    verify the request, accepted selection, and price-basis relationship.
    `existing_owner_basis_verified` is a private caller condition from the
    existing owner (never model JSON). It cannot mint proof and must remain
    False when cross-basis evidence is unavailable. Equal numbers alone do
    not establish comparable shares, price adjustment or trading session.
    The result is presentation-only; it cannot grant or change entry authority.
    """
    def outcome(state,**extra):
        return dict(state=state,action_authority=False,**extra)
    if not projection or projection.get('state')!='CONDITIONAL_PREFERRED':
        return outcome('ECONOMIC_PREFERRED_NOT_SELECTED')
    c=projection.get('candidate') or {};s=c.get('subject') or {}
    if (c.get('status')!='MODEL_METHOD_REVIEW_REQUIRED' or projection.get('action_authority') is not False
            or projection.get('production_authorized') is not True
            or not c.get('candidate_id') or projection.get('candidate_id')!=c['candidate_id']):
        return outcome('ACCEPTED_OWNER_SELECTION_REQUIRED')
    from app.services.economic_review_context import denominator_comparison_allowed
    if not denominator_comparison_allowed(c.get('denominator') or {}):
        return outcome('ECONOMIC_PRICE_COMPARISON_UNAVAILABLE')
    sel=projection.get('selection') or {};prices=projection.get('prices') or {}
    if sel.get('state')!='CONDITIONAL_PREFERRED' or sel.get('candidate_id')!=c['candidate_id'] or sel.get('boundary') not in ('low','base','high'):
        return outcome('ACCEPTED_OWNER_SELECTION_REQUIRED')
    scenario=semantic_input.get('selected_entry_scenario');exec_context=semantic_input.get('entry_execution_context') or {}
    if (not isinstance(scenario,dict) or scenario.get('chart_only') is not True
            or scenario!=exec_context.get('scenario') or not scenario.get('candidate_id')
            or scenario['candidate_id']!=exec_context.get('selected')):
        return outcome('SELECTED_TECHNICAL_SCENARIO_UNAVAILABLE')
    q=exec_context.get('price') or {};currency=s.get('currency');session=s.get('completed_session')
    if (currency not in ('KRW','USD') or not session
            or not all(s.get(k) and s[k]==semantic_input.get(k) for k in ('ticker','security_id','source_generation'))
            or scenario.get('currency')!=currency or q.get('currency')!=currency
            or scenario.get('as_of')!=session or q.get('as_of')!=session):
        return outcome('SUBJECT_SESSION_OR_CURRENCY_MISMATCH')
    if (projection.get('comparison') or {}).get('state')!='CURRENT_PRICE_COMPARISON_QUALIFIED':
        return outcome('ECONOMIC_PRICE_COMPARISON_UNAVAILABLE')
    if existing_owner_basis_verified is not True:
        return outcome('ECONOMIC_CHART_PRICE_BASIS_UNVERIFIED')
    # Confirm the exact method quote from the frozen owner bundle as well.
    # This module supports identical price units only, not share conversions.
    denom=c.get('denominator') or {}
    prices_by_ref=semantic_input.get('valuation_method_owner',{}).get('inputs',{}).get('current_prices',{})
    economic_quote=prices_by_ref.get(denom.get('ref_id')) or {}
    try:
        equal_quote=(_num(economic_quote.get('value'))==_num(q.get('value')) and _num(q.get('value'))>0)
    except (ValueError,TypeError,ArithmeticError):
        equal_quote=False
    if (not denom.get('ref_id') or economic_quote.get('status')!='QUALIFIED_COMPLETED_CLOSE'
            or economic_quote.get('subject')!=s or economic_quote.get('observed_on')!=session
            or not equal_quote):
        return outcome('ECONOMIC_CHART_PRICE_IDENTITY_MISMATCH')
    # Only the band's already selected target (not the current distant target).
    # Do not manufacture a nearer target or remove a barrier.
    rr_state=scenario.get('rr2_intersection')
    if rr_state=='EMPTY':return outcome('TECHNICAL_RR2_EMPTY')
    if rr_state=='BELOW_DISPLAY_PRECISION':return outcome('TECHNICAL_RR2_BELOW_DISPLAY_PRECISION')
    if rr_state!='DISPLAYABLE':return outcome('TECHNICAL_RR2_UNAVAILABLE')
    if scenario.get('band_overlap') is not False or scenario.get('active_obstacle') is not False:
        return outcome('TECHNICAL_STRUCTURE_REVIEW_REQUIRED')
    try:
        n=lambda x:Fraction(_num(x))
        ceiling=n(projection['preferred_value'])
        if ceiling<=0 or ceiling!=n(prices[sel['boundary']]) or prices!=c['calculation']['prices']:
            return outcome('PREFERRED_VALUE_BINDING_MISMATCH')
        lo,hi,stop,target,rrlo,rrhi=(n(scenario[k]) for k in ('low','high','invalidation','band_target','rr2_low','rr2_high'))
        current=n(q['value'])
        if current<=0 or current!=n(scenario['reference_price']) or not 0<stop<lo<=hi<target:
            return outcome('TECHNICAL_BAND_INVALID')
        exact_cap=(target+2*stop)/3
        if not lo<=rrlo<=rrhi<=min(hi,exact_cap):
            return outcome('TECHNICAL_RR2_BINDING_MISMATCH')
        if ceiling<rrlo:return outcome('ECONOMIC_TECHNICAL_INTERSECTION_EMPTY')
        # Display inward, using the project's existing currency display
        # precision; this is not an exchange tick or an execution price.
        unit=1 if currency=='KRW' else 100
        first,last=ceil(rrlo*unit),floor(min(rrhi,ceiling)*unit)
        if first>last:return outcome('COMBINED_INTERVAL_BELOW_DISPLAY_PRECISION')
        def fmt(x):return str(x) if unit==1 else f'{x//100}.{x%100:02d}'
        return outcome('CONDITIONAL_INTERSECTION_DISPLAYABLE',currency=currency,
            low=fmt(first),high=fmt(last),economic_candidate_id=c['candidate_id'],
            technical_candidate_id=scenario['candidate_id'],
            assumption=scenario.get('band_target_assumption'),
            note='Existing technical band and conditional economic ceiling only; existing action and invalidation conditions unchanged.')
    except (KeyError,ValueError,TypeError,AttributeError,ArithmeticError):
        return outcome('INPUT_ARITHMETIC_UNAVAILABLE')


def presentation_lines(reinvestment, overlap):
    """Short deterministic supplement; use only for new accepted renders."""
    def pct(value):
        return format((_num(value)*100).quantize(Decimal('0.01')), 'f')+'%'
    result=[]
    if reinvestment:
        for key,label in [('low','하단'),('base','기준'),('high','상단')]:
            s=reinvestment['scenarios'][key]
            if reinvestment['method']=='FY1_EPS_MULTIPLE':
                text=f'{label} 가정: 이익 유보율 {pct(s["retention_fraction"])}'
                if s['implied_reinvestment_roe'] is not None:
                    text+=f' · 내부유보 성장에 필요한 재투자 ROE {pct(s["implied_reinvestment_roe"])}'
                elif s['state']=='POSITIVE_GROWTH_WITHOUT_RETENTION':
                    text+=' · 양의 성장에 별도 자금조달 설명 필요'
                elif s['state']=='NEGATIVE_GROWTH_DISTINCT_ASSUMPTION':
                    text+=' · 역성장 가정은 내부유보 성장과 별개'
                else:
                    text+=' · 유보·성장 모두 0'
            else:
                text=(f'{label} 가정: 성장률과 ROE에서 역산한 유보율 {pct(s["implied_retention_fraction"])}'
                      f' · 분배율 {pct(s["implied_payout_fraction"])}')
                if s['state']=='NEGATIVE_GROWTH_NET_DISTRIBUTION_ASSUMPTION':
                    text+=' · 순자본환원/축소 가정 별도 검토'
            result.append(text+' (모델 가정의 산술 진단, 실측 아님)')
    labels={
        'ECONOMIC_CHART_PRICE_BASIS_UNVERIFIED':'경제적·기술적 가격 기준 동등성 미확인: 가격 조건 결합 보류',
        'ECONOMIC_CHART_PRICE_IDENTITY_MISMATCH':'경제적 가격과 기술적 가격의 동일 시점·가격 기준 연결 미충족: 결합 보류',
        'ECONOMIC_PRICE_COMPARISON_UNAVAILABLE':'경제적 가격 비교 미적격: 가격 조건 결합 보류',
        'ECONOMIC_TECHNICAL_INTERSECTION_EMPTY':'경제적 선호 상한과 기존 기술 RR2 구간의 교집합 없음',
        'TECHNICAL_RR2_EMPTY':'기존 기술 RR2 구간 교집합 없음',
        'TECHNICAL_RR2_UNAVAILABLE':'기존 기술 RR2 구간 미확정',
        'TECHNICAL_RR2_BELOW_DISPLAY_PRECISION':'기존 기술 RR2 구간은 표시 정밀도 미만',
        'COMBINED_INTERVAL_BELOW_DISPLAY_PRECISION':'결합 가정 구간은 표시 정밀도 미만',
    }
    if overlap and overlap.get('state')=='CONDITIONAL_INTERSECTION_DISPLAYABLE':
        result.append(f'조건부 가격 교집합: {overlap["low"]}–{overlap["high"]} {overlap["currency"]} · 기존 지지·RR2 및 모델 선호 상한의 산술 교집합; 구조·행동 조건 별도 유지')
    elif overlap and overlap.get('state') in labels:
        result.append(labels[overlap['state']])
    return result


# Batch 3B: one versioned, owner-bound presentation supplement. The existing
# selection/calculator and chart authority stay unchanged.
LEGACY_OWNED_PRESENTATION_VERSION = 'ECONOMIC_ENTRY_PRESENTATION_V1'
OWNED_PRESENTATION_VERSION = 'ECONOMIC_ENTRY_PRESENTATION_V2'
SUPPORTED_OWNED_PRESENTATION_VERSIONS = (
    LEGACY_OWNED_PRESENTATION_VERSION, OWNED_PRESENTATION_VERSION,
)


def presentation_version(inputs):
    return (inputs.get('economic_review_context') or {}).get('post_selection_presentation_version')


def _base_registered_diagnostics(value, *, version=OWNED_PRESENTATION_VERSION):
    """Derive display numbers from the accepted model assumptions, not facts.

    Use exact rational operands from the candidate's base case. Decimal
    rounding is for presentation only. Huge unrepresentable display values
    omit this optional supplement rather than invalidate an accepted method.
    """
    from app.services.unified_snapshot_contract import digest
    diagnostic = reinvestment_assumption_review(value)
    if diagnostic is None:
        return None
    c = value['candidate']; a = c['assumptions']['scenarios']['base']
    base = diagnostic['scenarios']['base']; state = base['state']
    cid = c['candidate_id']
    prefix = cid + ':assumptions.base.'
    try:
        g = Fraction(_num(a['sustainable_growth']))
        if diagnostic['method'] == 'FY1_EPS_MULTIPLE':
            payout = Fraction(_num(a['payout_fraction'])); retention = 1-payout
            derived = [('retention_pct', retention, '1-payout_fraction', ['payout_fraction'])]
            if base['implied_reinvestment_roe'] is not None:
                derived.append(('implied_reinvestment_roe_pct', g/retention,
                    'sustainable_growth/(1-payout_fraction)', ['sustainable_growth','payout_fraction']))
        else:
            roe = Fraction(_num(a['sustainable_roe'])); retention = g/roe
            derived = [('implied_retention_pct', retention, 'sustainable_growth/sustainable_roe',
                        ['sustainable_growth','sustainable_roe']),
                       ('implied_payout_pct', 1-retention, '1-sustainable_growth/sustainable_roe',
                        ['sustainable_growth','sustainable_roe'])]
        rows=[]
        for field, fraction, formula, inputs in derived:
            # Exact half-away-from-zero to two percentage decimal places.
            # No rounding of input growth or retention before the division.
            scaled = fraction * 10000
            cents = floor(abs(scaled)+Fraction(1,2))
            if scaled < 0: cents=-cents
            if abs(cents)>10**14:
                return None
            display = ('-' if cents<0 else '') + f'{abs(cents)//100}.{abs(cents)%100:02d}'
            row = dict(key=cid+':post_selection_review.base.'+field, value=float(display),
                unit='%', value_kind='DERIVED', registered=True, input_kind='EXPLICIT_MODEL_ASSUMPTION',
                interpretation='STEADY_STATE_ASSUMPTION_DIAGNOSTIC_ONLY',
                formula='100*('+formula+')', input_registry_keys=[prefix+k for k in inputs],
                input_values={k:a[k] for k in inputs}, exact_fraction=[fraction.numerator,fraction.denominator],
                display_value=display, display_precision=2, rounding='HALF_AWAY_FROM_ZERO',
                formula_input_unit='DECIMAL_FRACTION', field=field, candidate_id=cid,
                catalog_sha256=value['catalog_sha256'], owner_receipt_sha256=value['owner_receipt_sha256'],
                accepted_selection_sha256=digest(value['selection']), action_authority=False)
            if version == OWNED_PRESENTATION_VERSION:
                # Keep the registered rounded number and exact fraction. A
                # nonzero input rounding to 0.00 must not read as actual zero.
                # Frozen V1 rows omit this field, preserving their bytes.
                row['display_qualifier'] = (
                    'POSITIVE_BELOW_DISPLAY_PRECISION' if cents == 0 and fraction > 0 else
                    'NEGATIVE_BELOW_DISPLAY_PRECISION' if cents == 0 and fraction < 0 else
                    'EXACT_ZERO' if fraction == 0 else 'NONZERO_DISPLAY')
            rows.append(row)
        return dict(state=state, method=diagnostic['method'], registry=rows)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def owned_presentation(context, value):
    """Called only by valuation_method_owner.projection after accept_selection.

    The current sources do NOT prove cross-basis equivalence. A numeric
    match or an input flag must never set the private proof condition True.
    """
    from app.services.unified_snapshot_contract import digest
    bundle = context.get('valuation_method_owner') or {}
    version = presentation_version(bundle.get('inputs', {}))
    if (version not in SUPPORTED_OWNED_PRESENTATION_VERSIONS
            or bundle.get('method_review_version') != 2
            or value.get('owner_receipt_sha256') != bundle.get('receipt_sha256')
            or value.get('production_authorized') is not True or value.get('action_authority') is not False
            or not value.get('candidate') or not value.get('method_review_audit')
            or value.get('state') not in ('VALUE_RANGE_ONLY','CONDITIONAL_PREFERRED')):
        return None
    base = _base_registered_diagnostics(value, version=version)
    overlap = conditional_price_overlap(context, value) # proof remains False
    # Fail closed even if a future standalone helper changes its interface.
    if overlap.get('state') == 'CONDITIONAL_INTERSECTION_DISPLAYABLE':
        raise ValueError('economic_entry_cross_basis_authority_unavailable')
    body=dict(version=version, candidate_id=value['candidate_id'],
              owner_receipt_sha256=value['owner_receipt_sha256'], catalog_sha256=value['catalog_sha256'],
              accepted_selection_sha256=digest(value['selection']), base=base,
              overlap_state=overlap['state'], cross_basis_verified=False, action_authority=False)
    return dict(body, review_sha256=digest(body))


def _verified_review(value):
    from app.services.unified_snapshot_contract import digest
    review = value.get('post_selection_review')
    if review is None:
        return None
    allowed_overlap = {'ECONOMIC_PREFERRED_NOT_SELECTED','ACCEPTED_OWNER_SELECTION_REQUIRED',
        'SELECTED_TECHNICAL_SCENARIO_UNAVAILABLE','SUBJECT_SESSION_OR_CURRENCY_MISMATCH',
        'ECONOMIC_PRICE_COMPARISON_UNAVAILABLE','ECONOMIC_CHART_PRICE_BASIS_UNVERIFIED'}
    if (not isinstance(review, dict) or set(review) != {'version','candidate_id','owner_receipt_sha256',
                'catalog_sha256','accepted_selection_sha256','base','overlap_state',
                'cross_basis_verified','action_authority','review_sha256'}
            or not value.get('candidate') or value.get('state') not in ('VALUE_RANGE_ONLY','CONDITIONAL_PREFERRED')
            or value.get('production_authorized') is not True or value.get('action_authority') is not False
            or not value.get('method_review_audit')
            or review.get('version') not in SUPPORTED_OWNED_PRESENTATION_VERSIONS
            or review.get('review_sha256') != digest({k:v for k,v in review.items() if k!='review_sha256'})
            or review.get('candidate_id') != value.get('candidate_id')
            or review.get('owner_receipt_sha256') != value.get('owner_receipt_sha256')
            or review.get('catalog_sha256') != value.get('catalog_sha256')
            or review.get('accepted_selection_sha256') != digest(value['selection'])
            or review.get('action_authority') is not False or review.get('cross_basis_verified') is not False
            or review.get('overlap_state') not in allowed_overlap
            or review.get('base') != _base_registered_diagnostics(value, version=review['version'])):
        raise ValueError('economic_entry_presentation_binding_changed')
    return review


def owned_numeric_registry(value):
    review = _verified_review(value)
    return [] if not review or not review['base'] else review['base']['registry']


def owned_presentation_lines(value):
    review = _verified_review(value)
    if not review: return []
    lines=[]
    if review['base']:
        base=review['base']
        qualifiers = {
            'POSITIVE_BELOW_DISPLAY_PRECISION': ' (양수이나 표시 정밀도 미만)',
            'NEGATIVE_BELOW_DISPLAY_PRECISION': ' (음수이나 표시 정밀도 미만)',
        }
        amounts={r['field']:r['display_value']+'%'+qualifiers.get(r.get('display_qualifier'), '')
                 for r in base['registry']}
        if base['method']=='FY1_EPS_MULTIPLE':
            text='기준 모델 가정 · 이익 유보율 '+amounts['retention_pct']
            if 'implied_reinvestment_roe_pct' in amounts:
                text+=' · 내부유보 성장에 필요한 재투자 ROE '+amounts['implied_reinvestment_roe_pct']
            elif base['state']=='NEGATIVE_GROWTH_DISTINCT_ASSUMPTION':
                text+=' · 역성장 가정은 내부유보 성장과 별도'
            # Full payout / positive growth is already explained by Batch 3A.
        else:
            text=('기준 모델 가정 · 성장률·ROE가 요구하는 유보율 '+amounts['implied_retention_pct']
                  +' · 분배율 '+amounts['implied_payout_pct'])
            if base['state']=='NEGATIVE_GROWTH_NET_DISTRIBUTION_ASSUMPTION':
                text+=' · 순자본환원·사업 축소 가정 별도 검토'
        lines.append(text+' (일정 재투자 수익률·외부 자기자본 조달 없음 가정의 산술 진단, 실측 아님)')
    labels={
        'SELECTED_TECHNICAL_SCENARIO_UNAVAILABLE':'경제적 선호가격과 결합할 기존 선택 기술 구간 미확정',
        'SUBJECT_SESSION_OR_CURRENCY_MISMATCH':'경제적·기술적 가격의 증권·통화·완료장 대조 미충족: 결합 보류',
        'ECONOMIC_PRICE_COMPARISON_UNAVAILABLE':'경제적 현재가격 비교 미적격: 기술 가격과의 결합 보류',
        'ECONOMIC_CHART_PRICE_BASIS_UNVERIFIED':'경제적·기술적 가격 기준 동등성 미확인: 가격 조건 결합 보류',
        'ACCEPTED_OWNER_SELECTION_REQUIRED':'경제적 선호가격의 수락 근거 미확정: 결합 보류',
    }
    if review['overlap_state'] in labels:
        lines.append(labels[review['overlap_state']]+'. 기존 행동 및 무효화 조건은 유지합니다.')
    return lines
