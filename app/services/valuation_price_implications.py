"""Presentation-only sensitivity of an already matched valuation quote.

The illustrative 90%/110% cases do not estimate earnings, BPS, a fair multiple,
a preferred price or an ENTRY. No result can enter the valuation candidate catalog.
"""
from collections import Counter
from decimal import Decimal, DecimalException, InvalidOperation, localcontext
import math
import re
from app.services.economic_review_context import denominator_comparison_allowed

VERSION = 'CURRENT_PRICE_IMPLICATIONS_V1'
EXPECTATION_VERSION = 'CURRENT_PRICE_IMPLICATIONS_V2'
_PROVIDER_SCOPE = 'FIXED_PROVIDER_NATIVE_RATIO_ARITHMETIC_ONLY'
_NEXT_SCOPE = 'LINKED_KIS_NEXT_ESTIMATE_AT_FIXED_QUALIFIED_QUOTE'
_FACTORS = (Decimal('0.9'), Decimal('1'), Decimal('1.1'))
_LABELS = {
    'FY1_EPS': 'FY1 예상 EPS', 'REPORTED_EPS': '보고 EPS', 'BPS': 'BPS',
}
_ORIGINS = {
    'REPORTED_ESTIMATE': '공개 추정',
    'PROVIDER_REPORTED_VALUE': '공급자 제공',
    'REPORTED_VALUE': '공시 보고',
    'DERIVED_VERIFIED_VALUE': '공시 검증 산출',
}


def _positive(value):
    if isinstance(value, bool):
        return None
    try:
        x = Decimal(str(value))
        return x if x.is_finite() and x > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _finite(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result > 0 else None
    except (OverflowError, ValueError):
        return None


def price_implications(subject, denominators, eligible_refs, quotes):
    """Use only the valuation owner's prequalified quote/denominator pairs.

    The caller passes the recomputed quote diagnostics and registry's eligible
    denominator references, not chart prices or native provider ratios. This is
    an arithmetic output after the integrated method selection.
    """
    refs = set(eligible_refs)
    quote_by_ref = {}
    duplicates = set()
    for q in quotes:
        ref = q.get('denominator_ref')
        if ref in quote_by_ref:
            duplicates.add(ref)
        quote_by_ref[ref] = q
    results = []
    denominator_counts = Counter(d.get('ref_id') for d in denominators)
    for d in denominators:
        ref = d.get('ref_id')
        if denominator_counts[ref] != 1 or ref in duplicates or ref not in refs or d.get('subject') != subject:
            continue
        kind, origin = d.get('kind'), d.get('origin')
        if (kind not in _LABELS or origin not in _ORIGINS
                or (kind == 'FY1_EPS') != (origin == 'REPORTED_ESTIMATE')
                or not isinstance(d.get('period'), str) or not d['period']
                or not denominator_comparison_allowed(d)):
            continue
        q = quote_by_ref.get(ref) or {}
        if (q.get('kind') != kind or q.get('quote_state') != 'QUALIFIED_COMPLETED_CLOSE'
                or q.get('combined_price_authority') is not False):
            continue
        denom, price = _positive(d.get('value')), _positive(q.get('quote_value'))
        if denom is None or price is None:
            continue
        try:
            with localcontext() as ctx:
                ctx.prec = 50
                # Lower/higher illustrative denominator implies the inverse multiple.
                multiples = tuple(_finite(price/(denom * factor)) for factor in _FACTORS)
        except DecimalException:
            continue
        if any(x is None for x in multiples):
            continue
        results.append(dict(denominator_ref=ref,kind=kind,origin=origin,
            period=d['period'],multiple_unit='x',
            lower_input_multiple=multiples[0],reference_multiple=multiples[1],
            higher_input_multiple=multiples[2],factors=[0.9,1.0,1.1],
            evidence_refs=list(d.get('evidence_refs') or ()),
            scope='FIXED_QUALIFIED_VALUATION_QUOTE_ARITHMETIC_ONLY',
            price_target_authority=False,action_authority=False))
    return results


def _following_at_same_quote(subject, denominator, quote, following):
    """The existing KIS owner supplies one linked FY2 column, never a new denominator."""
    period = denominator.get('period')
    match = re.fullmatch(r'([0-9]{4})\.(0[1-9]|1[0-2])E', period) if isinstance(period, str) else None
    if (not match or not isinstance(following, dict)
            or subject.get('currency') != 'KRW'
            or denominator.get('kind') != 'FY1_EPS'
            or denominator.get('unit') != 'CURRENCY_PER_CURRENT_TRADED_SHARE'
            or following.get('fy1_receipt_sha256') != denominator.get('owner_receipt_sha256')
            or following.get('estdate') != denominator.get('observed_on')
            or following.get('period') != f'{int(match[1])+1}.{match[2]}E'
            or following.get('unit') != 'KRW_PER_SHARE'
            or following.get('source_kind') != 'KIS_HOUSE_RESEARCH_NOT_CONSENSUS'
            or following.get('use') != 'VALUATION_CONTEXT_ONLY'):
        return None
    reference, following_value, price = (
        _positive(denominator.get('value')), _positive(following.get('value')),
        _positive(quote.get('quote_value')))
    if reference is None or following_value is None or price is None:
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            growth = float(100 * (following_value / reference - 1))
            multiple = _finite(price / following_value)
    except (DecimalException, OverflowError, ValueError):
        return None
    if not math.isfinite(growth) or multiple is None:
        return None
    return dict(scope=_NEXT_SCOPE, period=following['period'], estdate=following['estdate'],
                source_kind=following['source_kind'], fy1_receipt_sha256=following['fy1_receipt_sha256'],
                eps_growth_pct=growth, multiple_at_same_quote=multiple,
                price_target_authority=False, action_authority=False)


def _native_forward_row(subject, facts):
    """A provider atomic FY1 ratio supports only relative, not price or EPS, arithmetic."""
    if subject.get('currency') != 'USD' or not isinstance(facts, dict):
        return None
    matching = [(ref, row) for ref, row in facts.items()
                if isinstance(row, dict) and row.get('metric') == 'FORWARD_PE']
    if len(matching) != 1:
        return None
    ref, row = matching[0]
    meta, fact, registry = (row.get(key) for key in ('metadata', 'source_fact', 'registry'))
    if not all(isinstance(part, dict) for part in (meta, fact, registry)):
        return None
    qualification = fact.get('economic_qualification')
    if (qualification is not None and (not isinstance(qualification, dict)
                                      or qualification.get('judgment_eligible') is not True)):
        return None
    if (row.get('source_kind') != 'ATOMIC_PROVIDER_SNAPSHOT'
            or row.get('current_scope') != 'FROZEN_INPUT_ONLY'
            or row.get('ticker') != subject.get('ticker')
            or row.get('security_id') != subject.get('security_id')
            or ref != 'current-valuation:' + str(subject.get('security_id')) + ':FORWARD_PE'
            or meta.get('fact_ref') != ref or fact.get('fact_id') != ref
            or meta.get('metric') != 'FORWARD_PE' or meta.get('provider') != 'finnhub'
            or meta.get('provider_field') != 'forwardPE'
            or fact.get('ticker') != subject.get('ticker')
            or fact.get('source_method') != 'provider_native_latest_snapshot'
            or fact.get('overall_direction_use') is not False
            or meta.get('overall_direction_use') is not False
            or meta.get('judgment_eligible') is False
            or registry.get('registered') is not True or registry.get('unit') != 'x'
            or registry.get('fact_id') != ref or registry.get('field_path') != 'fields.forward_pe'
            or registry.get('judgment_eligible') is False
            or not isinstance(fact.get('fields'), dict)):
        return None
    from app.services.provider_native_valuation_snapshot import (
        ProviderNativeForwardValuationSnapshot, FORWARD_FY1_QUALIFIED)
    try:
        snap = ProviderNativeForwardValuationSnapshot.model_validate(fact.get('provider_snapshot'))
    except (ValueError, TypeError):
        return None
    value = _positive(snap.value)
    if (value is None or snap.state != FORWARD_FY1_QUALIFIED
            or snap.canonical_horizon != 'FY1'
            or snap.run_id != subject.get('source_generation')
            or snap.requested_security_id != subject.get('ticker')
            or snap.canonical_security_id != subject.get('security_id')
            or snap.currency not in (None, 'USD')
            or not snap.display_eligible or not snap.new_buyer_valuation_context_eligible
            or snap.same_session_recomputation is not False
            or meta.get('state') != snap.state
            or meta.get('snapshot_sha256') != snap.snapshot_sha256
            or meta.get('canonical_horizon') != 'FY1'
            or meta.get('horizon_authority') != snap.horizon_authority
            or value != _positive(meta.get('value'))
            or value != _positive(registry.get('value'))
            or set(fact.get('fields') or {}) != {'forward_pe'}
            or value != _positive(fact['fields'].get('forward_pe'))):
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            multiples = tuple(_finite(value / factor) for factor in _FACTORS)
    except DecimalException:
        return None
    if any(v is None for v in multiples):
        return None
    return dict(valuation_metric_ref=ref, scope=_PROVIDER_SCOPE, provider='finnhub',
                snapshot_sha256=snap.snapshot_sha256,
                retrieval_timestamp=snap.retrieval_timestamp.isoformat(),
                metric_asof=snap.metric_asof.isoformat() if snap.metric_asof else None,
                horizon='FY1', horizon_authority=snap.horizon_authority,
                multiple_unit='x', factors=[0.9, 1.0, 1.1],
                lower_input_multiple=multiples[0], reference_multiple=multiples[1],
                higher_input_multiple=multiples[2], evidence_refs=[ref],
                price_target_authority=False, action_authority=False,
                same_session_recomputation=False, denominator_reconstructed=False)


def price_expectations(subject, denominators, eligible_refs, quotes, *,
                       following_eps=None, provider_facts=None, forward_multiple_only=False):
    """Pre-decision, non-authorizing diagnostics derived from already filtered owners."""
    rows = price_implications(subject, denominators, eligible_refs, quotes)
    denominator_by_ref = {d.get('ref_id'): d for d in denominators}
    quote_by_ref = {q.get('denominator_ref'): q for q in quotes}
    for row in rows:
        ref = row['denominator_ref']
        next_estimate = _following_at_same_quote(
            subject, denominator_by_ref[ref], quote_by_ref[ref], following_eps)
        if next_estimate is not None:
            row['following_estimate'] = next_estimate
    provider_rows = []
    if forward_multiple_only is True:
        native = _native_forward_row(subject, provider_facts)
        if native is not None:
            provider_rows.append(native)
    if not rows and not provider_rows:
        return None
    return dict(version=EXPECTATION_VERSION, price_target_authority=False,
                action_authority=False, rows=rows, provider_rows=provider_rows)


def _qualifies(row):
    return (isinstance(row.get('denominator_ref'), str) and bool(row['denominator_ref'])
            and isinstance(row.get('period'), str) and bool(row['period'])
            and isinstance(row.get('evidence_refs'), list)
            and row.get('scope') == 'FIXED_QUALIFIED_VALUATION_QUOTE_ARITHMETIC_ONLY'
            and row.get('price_target_authority') is False and row.get('action_authority') is False
            and row.get('factors') == [0.9,1.0,1.1]
            and row.get('kind') in _LABELS and row.get('origin') in _ORIGINS
            and all(type(row.get(k)) in (int, float) and _positive(row.get(k)) for k in ('lower_input_multiple','reference_multiple','higher_input_multiple'))
            and row['lower_input_multiple'] >= row['reference_multiple'] >= row['higher_input_multiple'])


def _qualifies_following(row):
    if not isinstance(row, dict):
        return False
    growth = row.get('eps_growth_pct')
    return (row.get('scope') == _NEXT_SCOPE
            and row.get('price_target_authority') is False and row.get('action_authority') is False
            and row.get('source_kind') == 'KIS_HOUSE_RESEARCH_NOT_CONSENSUS'
            and isinstance(row.get('period'), str) and isinstance(row.get('estdate'), str)
            and isinstance(row.get('fy1_receipt_sha256'), str)
            and type(growth) in (int, float) and math.isfinite(growth)
            and _positive(row.get('multiple_at_same_quote')) is not None)


def _qualifies_provider(row):
    return (isinstance(row, dict) and row.get('scope') == _PROVIDER_SCOPE and row.get('provider') == 'finnhub'
            and row.get('horizon') == 'FY1'
            and row.get('horizon_authority') in ('USER_AUTHORIZED_PRODUCT_POLICY', 'OFFICIAL_FIELD_DEFINITION')
            and isinstance(row.get('valuation_metric_ref'), str)
            and isinstance(row.get('retrieval_timestamp'), str)
            and row.get('evidence_refs') == [row['valuation_metric_ref']]
            and row.get('same_session_recomputation') is False and row.get('denominator_reconstructed') is False
            and row.get('price_target_authority') is False and row.get('action_authority') is False
            and row.get('factors') == [0.9, 1.0, 1.1]
            and all(type(row.get(k)) in (int, float) and _positive(row.get(k)) for k in (
                'lower_input_multiple', 'reference_multiple', 'higher_input_multiple'))
            and row['lower_input_multiple'] >= row['reference_multiple'] >= row['higher_input_multiple'])


def implication_lines(value):
    review = value.get('economic_review_context') or {}
    block = review.get('price_implications') or {}
    version = block.get('version')
    if (version not in (VERSION, EXPECTATION_VERSION)
            or (version == VERSION and value.get('candidate') is not None)
            or block.get('price_target_authority') is not False
            or (version == EXPECTATION_VERSION and block.get('action_authority') is not False)):
        return []
    lines = []
    for row in block.get('rows', ()):
        if not _qualifies(row):
            continue
        metric = 'PBR' if row['kind'] == 'BPS' else 'PER'
        lines.append(f"현재 가치평가 가격 역산 민감도 · {_LABELS[row['kind']]} ({_ORIGINS[row['origin']]} · {row['period']}) "
            f"{metric} {row['reference_multiple']:.2f}배. 주당 기준값을 가상 -10% / +10%로 바꾸고 같은 가격을 유지하려면 "
            f"각각 {row['lower_input_multiple']:.2f}배 / {row['higher_input_multiple']:.2f}배가 필요합니다. "
            "산술 예시이며 이익 전망·적정 배수·목표가·매매 조건이 아닙니다.")
        if version == EXPECTATION_VERSION and _qualifies_following(row.get('following_estimate') or {}):
            next_eps = row['following_estimate']
            lines.append(f"동일 KIS 단일 증권사 추정({next_eps['estdate']}) · {row['period']}→{next_eps['period']} "
                f"EPS 변화 {next_eps['eps_growth_pct']:+.2f}% · 동일 가치평가 가격 기준 PER "
                f"{row['reference_multiple']:.2f}배→{next_eps['multiple_at_same_quote']:.2f}배. "
                "다음 결산기 추정 실현을 가정한 비교이며 시장 합의·적정 배수·목표가가 아닙니다.")
    if version == EXPECTATION_VERSION:
        for row in block.get('provider_rows', ()):
            if not _qualifies_provider(row):
                continue
            horizon = ('FY1 제품 정책 기준' if row['horizon_authority'] == 'USER_AUTHORIZED_PRODUCT_POLICY'
                       else 'FY1 공급자 정의 기준')
            asof = row.get('metric_asof') or '미제공'
            lines.append(f"Finnhub fPER({horizon}) {row['reference_multiple']:.2f}배 · 지표일 {asof} · "
                f"공급자 상대 이익 기준값 -10% / +10% 민감도 "
                f"{row['lower_input_multiple']:.2f}배 / {row['higher_input_multiple']:.2f}배. "
                "공급자 원래 배수의 상대 산술로 차트 종가·절대 EPS·목표가를 역산하지 않았습니다.")
    return lines


def implication_registry(value):
    review = value.get('economic_review_context') or {}
    block = review.get('price_implications') or {}
    version = block.get('version')
    if (version not in (VERSION, EXPECTATION_VERSION)
            or (version == VERSION and value.get('candidate') is not None)
            or block.get('price_target_authority') is not False
            or (version == EXPECTATION_VERSION and block.get('action_authority') is not False)):
        return []
    result = []
    for row in block.get('rows', ()):
        if not _qualifies(row):
            continue
        for change in (-10, 10):
            result.append(dict(key='fixed-quote-illustration:'+row['denominator_ref']+':'+str(change),
                value=change,unit='%',value_kind='DERIVED',registered=True,
                input_kind='ILLUSTRATIVE_ARITHMETIC_FACTOR',
                formula='100 * (illustrative factor - 1)',
                denominator_ref=row['denominator_ref'],owner_receipt_sha256=value['owner_receipt_sha256'],
                evidence_refs=[]))
        for key in ('lower_input_multiple','reference_multiple','higher_input_multiple'):
            result.append(dict(key='fixed-quote-implication:'+row['denominator_ref']+':'+key,
                value=row[key],unit='x',value_kind='DERIVED',registered=True,
                input_kind='FACT_AND_ILLUSTRATIVE_ARITHMETIC_FACTOR',
                formula='qualified economic close / (owned per-share input * illustrative factor)',
                denominator_ref=row['denominator_ref'],owner_receipt_sha256=value['owner_receipt_sha256'],
                evidence_refs=row['evidence_refs']))
        if version == EXPECTATION_VERSION and _qualifies_following(row.get('following_estimate') or {}):
            following = row['following_estimate']
            for key, unit, formula in (
                    ('eps_growth_pct', '%', '100 * (linked FY2 estimate / owned FY1 estimate - 1)'),
                    ('multiple_at_same_quote', 'x', 'qualified economic close / linked FY2 estimate')):
                result.append(dict(key='linked-next-estimate:'+row['denominator_ref']+':'+key,
                    value=following[key],unit=unit,value_kind='DERIVED',registered=True,
                    input_kind='LINKED_KIS_HOUSE_ESTIMATES',formula=formula,
                    denominator_ref=row['denominator_ref'],owner_receipt_sha256=value['owner_receipt_sha256'],
                    fy1_receipt_sha256=following['fy1_receipt_sha256'],period=following['period'],
                    evidence_refs=row['evidence_refs']))
    if version == EXPECTATION_VERSION:
        for row in block.get('provider_rows', ()):
            if not _qualifies_provider(row):
                continue
            ref = row['valuation_metric_ref']
            for change in (-10, 10):
                result.append(dict(key='provider-fixed-ratio-illustration:'+ref+':'+str(change),
                    value=change,unit='%',value_kind='DERIVED',registered=True,
                    input_kind='ILLUSTRATIVE_ARITHMETIC_FACTOR',
                    formula='100 * (illustrative factor - 1)',
                    valuation_metric_ref=ref,owner_receipt_sha256=value['owner_receipt_sha256'],
                    evidence_refs=[]))
            for key in ('lower_input_multiple','reference_multiple','higher_input_multiple'):
                result.append(dict(key='provider-fixed-ratio-implication:'+ref+':'+key,
                    value=row[key],unit='x',value_kind='DERIVED',registered=True,
                    input_kind='ATOMIC_RATIO_AND_ILLUSTRATIVE_ARITHMETIC_FACTOR',
                    formula='owned provider ratio / illustrative factor',
                    valuation_metric_ref=ref,owner_receipt_sha256=value['owner_receipt_sha256'],
                    evidence_refs=row['evidence_refs']))
    return result


def compact_expectation_line(value):
    """One conditional diagnostic for fresh V2 summaries; never change V1 presentation."""
    block = (value.get('economic_review_context') or {}).get('price_implications') or {}
    if (block.get('version') != EXPECTATION_VERSION
            or block.get('price_target_authority') is not False
            or block.get('action_authority') is not False):
        return None
    valid = [r for r in block.get('rows', ()) if _qualifies(r)]
    for row in valid:
        if _qualifies_following(row.get('following_estimate') or {}):
            nxt = row['following_estimate']
            return (f"KIS FY2 추정 실현 시 동일 가치평가 가격 PER "
                    f"{row['reference_multiple']:.2f}→{nxt['multiple_at_same_quote']:.2f}배 "
                    "(동일 증권사 추정, 산술 비교)")
    for row in sorted(valid, key=lambda r: ('FY1_EPS', 'REPORTED_EPS', 'BPS').index(r['kind'])):
        label = _LABELS[row['kind']]
        metric = 'PBR' if row['kind'] == 'BPS' else 'PER'
        return (f"{label} 가상 -10% 시 동일 가치평가 가격 {metric} "
                f"{row['reference_multiple']:.2f}→{row['lower_input_multiple']:.2f}배 (산술 민감도)")
    for row in block.get('provider_rows', ()):
        if _qualifies_provider(row):
            return (f"Finnhub fPER 공급자 기준 상대 이익 -10% 시 "
                    f"{row['reference_multiple']:.2f}→{row['lower_input_multiple']:.2f}배 "
                    "(가상 민감도, 차트 가격과 별도)")
    return None
