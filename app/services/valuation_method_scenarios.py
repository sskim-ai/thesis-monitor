"""Offline contract for B method proposals, arithmetic and B2 selection.

Callers supply denominator and evidence receipts from the existing owners.
This module does not issue those receipts or alter the live B/B2 contracts.
"""

from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
import math
from typing import Literal

from pydantic import Field, model_serializer, model_validator

from app.services.unified_snapshot_contract import ContractModel, digest


CONTRACT = 'economic-value-method-scenarios-v1'
FY1 = 'FY1_EPS_MULTIPLE'
BOOK = 'BOOK_VALUE_MULTIPLE'
EARNINGS = 'REPORTED_EPS_MULTIPLE'
METHODS = {FY1: 'FY1_EPS', BOOK: 'BPS'}
BOUNDARIES = ('low', 'base', 'high')
LEGACY_BASES = ('ARBITRARY_SENSITIVITY', 'COMPARABLE_MULTIPLES', 'ECONOMIC_MECHANISM')
EXPLANATION_MAX_CHARS = 160


class Subject(ContractModel):
    ticker: str = Field(min_length=1)
    security_id: str = Field(min_length=1)
    issuer_id: str = Field(min_length=1)
    share_class: str = Field(min_length=1)
    share_basis: Literal['CURRENT_TRADED_COMMON_SHARE', 'CURRENT_TRADED_DEPOSITARY_SHARE']
    currency: Literal['USD', 'KRW']
    assessment_date: date
    completed_session: date
    source_generation: str = Field(min_length=1)

    @model_validator(mode='after')
    def no_future_session(self):
        if self.completed_session > self.assessment_date:
            raise ValueError('valuation_completed_session_after_assessment')
        return self


class Denominator(ContractModel):
    subject: Subject
    ref_id: str = Field(min_length=1)
    kind: Literal['FY1_EPS', 'BPS', 'REPORTED_EPS']
    origin: Literal['REPORTED_ESTIMATE', 'REPORTED_VALUE', 'DERIVED_VERIFIED_VALUE', 'PROVIDER_REPORTED_VALUE']
    value: float = Field(allow_inf_nan=False, strict=True)
    unit: Literal['CURRENCY_PER_CURRENT_TRADED_SHARE', 'CURRENCY_PER_REPORTED_COMMON_SHARE']
    period: str = Field(min_length=1)
    observed_on: date
    owner_receipt_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    evidence_refs: tuple[str, ...] = Field(min_length=1)
    source_context: dict[str, object] | None = None

    @model_serializer(mode='wrap')
    def preserve_legacy_serialization(self, handler):
        result = handler(self)
        if self.source_context is None:
            result.pop('source_context', None)
        return result


class Evidence(ContractModel):
    subject: Subject
    ref_id: str = Field(min_length=1)
    as_of: date
    role: Literal['BUSINESS_DRIVER', 'COUNTEREVIDENCE', 'BUSINESS_CONTEXT', 'COMPARABLE_PE', 'COMPARABLE_PB']
    owner_receipt_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    multiple_low: float | None = Field(default=None, allow_inf_nan=False, strict=True)
    multiple_high: float | None = Field(default=None, allow_inf_nan=False, strict=True)


class MarketPrice(ContractModel):
    subject: Subject
    observed_on: date
    status: Literal['QUALIFIED_COMPLETED_CLOSE', 'CONFLICT', 'UNAVAILABLE']
    value: float | None = Field(allow_inf_nan=False, strict=True)
    owner_receipt_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class Multiple(ContractModel):
    unit: Literal['MULTIPLE_X']
    value: float = Field(gt=0, allow_inf_nan=False, strict=True)


class GrowthInputs(ContractModel):
    unit: Literal['DECIMAL_FRACTION']
    required_return: float = Field(gt=0, lt=1, allow_inf_nan=False, strict=True)
    sustainable_growth: float = Field(gt=-1, lt=1, allow_inf_nan=False, strict=True)


class PayoutInputs(GrowthInputs):
    payout_fraction: float = Field(gt=0, le=1, allow_inf_nan=False, strict=True)


class BookInputs(GrowthInputs):
    sustainable_roe: float = Field(gt=0, lt=1, allow_inf_nan=False, strict=True)


class Scenarios(ContractModel):
    low: Multiple | PayoutInputs | BookInputs
    base: Multiple | PayoutInputs | BookInputs
    high: Multiple | PayoutInputs | BookInputs


class BoundaryRationales(ContractModel):
    low: str = Field(min_length=1, max_length=320)
    base: str = Field(min_length=1, max_length=320)
    high: str = Field(min_length=1, max_length=320)


class EarningsFactors(ContractModel):
    """Ratios to the unmodified owned EPS. No new per-share fact is issued."""
    low: float = Field(gt=0, allow_inf_nan=False, strict=True)
    base: float = Field(gt=0, allow_inf_nan=False, strict=True)
    high: float = Field(gt=0, allow_inf_nan=False, strict=True)
    rationale: str = Field(min_length=1, max_length=EXPLANATION_MAX_CHARS)


class Proposal(ContractModel):
    method_id: Literal['FY1_EPS_MULTIPLE', 'BOOK_VALUE_MULTIPLE', 'REPORTED_EPS_MULTIPLE']
    denominator_ref: str = Field(min_length=1)
    period: str = Field(min_length=1)
    basis: Literal['ARBITRARY_SENSITIVITY', 'COMPARABLE_MULTIPLES', 'ECONOMIC_MECHANISM', 'BUSINESS_JUDGMENT']
    scenarios: Scenarios
    basis_refs: tuple[str, ...] = Field(max_length=8)
    driver_refs: tuple[str, ...] = Field(max_length=8)
    counterevidence_refs: tuple[str, ...] = Field(max_length=8)
    rationale: str = Field(min_length=1, max_length=320)
    invalidators: tuple[str, ...] = Field(max_length=4)
    boundary_rationales: BoundaryRationales | None = None
    eps_factors: EarningsFactors | None = None

    @model_serializer(mode='wrap')
    def preserve_legacy_serialization(self, handler):
        result = handler(self)
        if self.boundary_rationales is None:
            result.pop('boundary_rationales', None)
        if self.eps_factors is None:
            result.pop('eps_factors', None)
        return result


class Selection(ContractModel):
    state: Literal['METHOD_REJECTED', 'SENSITIVITY_ONLY', 'VALUE_RANGE_ONLY', 'CONDITIONAL_PREFERRED']
    candidate_id: str | None
    boundary: Literal['low', 'base', 'high'] | None
    rationale: str = Field(min_length=1, max_length=320)
    counterevidence_refs: tuple[str, ...] = Field(max_length=8)


def _methods(include_reported_eps):
    return {**METHODS, EARNINGS: 'REPORTED_EPS'} if include_reported_eps else METHODS


def _reported_period(denominator):
    basis = (denominator.source_context or {}).get('period_basis')
    if basis in ('TTM', 'PROVIDER_TTM'):
        return 'TTM'
    if basis in ('ANNUAL', 'PROVIDER_ANNUAL'):
        return 'ANNUAL'
    if basis in ('QUARTER', 'QUARTERLY', 'PROVIDER_QUARTERLY'):
        return 'QUARTERLY'
    return 'UNSPECIFIED'


def _scenario_use(denominator):
    context = denominator.source_context or {}
    use = context.get('scenario_use', 'CONDITIONAL_REVIEW')
    if use != 'CONDITIONAL_REVIEW':
        return use
    if (denominator.kind == 'REPORTED_EPS' or denominator.origin == 'PROVIDER_REPORTED_VALUE') \
            and _reported_period(denominator) == 'UNSPECIFIED':
        return 'SENSITIVITY_ONLY'
    return use


def _eligibility(denominator, subject, method, *, include_reported_eps=False):
    methods = _methods(include_reported_eps)
    if method not in methods:
        return 'VALUATION_METHOD_POLICY_DISABLED'
    if denominator.subject != subject:
        return 'ISSUER_SECURITY_CURRENCY_OR_SHARE_BASIS_MISMATCH'
    if denominator.observed_on > subject.assessment_date:
        return 'DENOMINATOR_AVAILABLE_AFTER_CUTOFF'
    if denominator.kind != methods[method] or (method == FY1) != (denominator.origin == 'REPORTED_ESTIMATE'):
        return 'METHOD_DENOMINATOR_KIND_MISMATCH'
    if denominator.value <= 0:
        return 'NONPOSITIVE_METHOD_DENOMINATOR'
    if denominator.source_context is not None or denominator.origin == 'PROVIDER_REPORTED_VALUE':
        if not include_reported_eps:
            return 'VALUATION_SOURCE_POLICY_DISABLED'
        if denominator.source_context is None:
            return 'PROVIDER_DENOMINATOR_CONTEXT_MISSING'
        comparison = denominator.source_context.get('comparison_eligible')
        if comparison is not None and type(comparison) is not bool:
            return 'DENOMINATOR_COMPARISON_ELIGIBILITY_INVALID'
    if method == EARNINGS and _reported_period(denominator) == 'QUARTERLY':
        return 'QUARTERLY_EPS_NOT_ANNUAL_PER_DENOMINATOR'
    if _scenario_use(denominator) not in ('CONDITIONAL_REVIEW', 'SENSITIVITY_ONLY'):
        return 'DENOMINATOR_SCENARIO_USE_UNAVAILABLE'
    return None


def method_registry(subject, denominators, *, history_status, include_reported_eps=False):
    """Keep source, method and availability states separate."""
    rows = []
    for method, kind in _methods(include_reported_eps).items():
        relevant = [d for d in denominators if d.kind == kind]
        failures = [_eligibility(d, subject, method, include_reported_eps=include_reported_eps) for d in relevant]
        eligible = [d.ref_id for d, failure in zip(relevant, failures, strict=True) if failure is None]
        rows.append(dict(method_id=method, state='PROPOSAL_REVIEW_REQUIRED' if eligible else 'UNAVAILABLE',
                         denominator_refs=sorted(eligible),
                         reasons=sorted({r for r in failures if r}) or ([] if eligible else ['INPUT_MISSING']),
                         history_gate=False, range_authority=False, preferred_authority=False, action_authority=False))
    for name, source in (
            ('HISTORICAL_TRAILING_PE_QUANTILE', 'PER'), ('HISTORICAL_PB_QUANTILE', 'PBR'),
            ('FINNHUB_QUARTERLY_REFERENCE', 'provider')):
        rows.append(dict(method_id=name, state='EXISTING_METHOD', source_state=history_status.get(source, 'INPUT_MISSING'),
                         history_gate=True))
    rows.extend(dict(method_id=name, state='NOT_IMPLEMENTED', range_authority=False,
                     preferred_authority=False, action_authority=False)
                for name in ('PEER_MODEL', 'DISCOUNTED_CASH_FLOW', 'RESIDUAL_INCOME', 'FFO_AFFO'))
    return rows


def _inline_schema(value, definitions):
    if isinstance(value, list):
        return [_inline_schema(item, definitions) for item in value]
    if not isinstance(value, dict):
        return value
    if '$ref' in value:
        return _inline_schema(definitions[value['$ref'].removeprefix('#/$defs/')], definitions)
    return {key: _inline_schema(item, definitions) for key, item in value.items()
            if key not in ('$defs', 'title', 'default')}


def _scenario_schema(spec, method, *, business_judgment):
    """Keep the fresh schema small while retaining each method's permitted units."""
    for boundary in BOUNDARIES:
        variants = spec['properties']['scenarios']['properties'][boundary]['anyOf']
        allowed = [row for row in variants if 'value' in row['properties'] or
                   not business_judgment and method != EARNINGS and
                   ('payout_fraction' if method == FY1 else 'sustainable_roe') in row['properties']]
        spec['properties']['scenarios']['properties'][boundary] = allowed[0] if len(allowed) == 1 else {'anyOf': allowed}


def _allows_factors(denominator, method):
    return (_scenario_use(denominator) == 'CONDITIONAL_REVIEW' and
            (method == FY1 or method == EARNINGS and _reported_period(denominator) in ('TTM', 'ANNUAL')))


def proposal_schema(subject, denominators, *, include_reported_eps=False, include_eps_factors=False,
                    strict_business_basis_refs=False):
    """Project a closed B proposal array over the independently owned inputs."""
    template = Proposal.model_json_schema()
    template = _inline_schema(template, template.get('$defs', {}))
    rationales = template['properties'].pop('boundary_rationales')
    factors = template['properties'].pop('eps_factors')
    # Existing frozen requests must keep their exact schema and receipt bytes.
    template['properties']['basis']['enum'] = list(LEGACY_BASES)
    if include_reported_eps:
        template['properties']['invalidators']['items']['maxLength'] = EXPLANATION_MAX_CHARS
    branches = []
    eligible_methods = set()
    for method in _methods(include_reported_eps):
        for denominator in denominators:
            if _eligibility(denominator, subject, method, include_reported_eps=include_reported_eps) is not None:
                continue
            eligible_methods.add(method)
            spec = deepcopy(template)
            props = spec['properties']
            props.update(method_id={'const': method}, denominator_ref={'const': denominator.ref_id},
                         period={'const': denominator.period})
            if include_reported_eps:
                if method == EARNINGS:
                    props['basis']['enum'].remove('ECONOMIC_MECHANISM')
                _scenario_schema(spec, method, business_judgment=False)
            branches.append(spec)
            if include_reported_eps:
                business = deepcopy(template)
                business['properties'].update(method_id={'const': method},
                    denominator_ref={'const': denominator.ref_id}, period={'const': denominator.period},
                    basis={'const': 'BUSINESS_JUDGMENT'},
                    boundary_rationales=deepcopy(next(row for row in rationales['anyOf'] if row.get('type') == 'object')))
                business['required'].append('boundary_rationales')
                if strict_business_basis_refs:
                    # _candidate consumes basis_refs only for COMPARABLE_MULTIPLES.
                    # Keep that existing semantic rule visible on fresh business proposals.
                    business['properties']['basis_refs']['maxItems'] = 0
                for boundary in BOUNDARIES:
                    business['properties']['boundary_rationales']['properties'][boundary]['maxLength'] = EXPLANATION_MAX_CHARS
                _scenario_schema(business, method, business_judgment=True)
                branches.append(business)
                if include_eps_factors and _allows_factors(denominator, method):
                    # Separate closed alternatives preserve the fixed-EPS shape.
                    scaled = deepcopy(business)
                    scaled['properties']['eps_factors'] = deepcopy(next(
                        row for row in factors['anyOf'] if row.get('type') == 'object'))
                    scaled['required'].append('eps_factors')
                    branches.append(scaled)
    empty = {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}
    count = len(eligible_methods) if include_reported_eps else min(len(METHODS), len(branches))
    return {'type': 'array', 'maxItems': count,
            'items': {'anyOf': branches} if branches else empty}


def _catalog_by_ref(rows):
    result = {row.ref_id: row for row in rows}
    if len(result) != len(rows):
        raise ValueError('duplicate_valuation_authority_refs')
    return result


def _owned_refs(refs, facts, *, role, subject):
    if len(refs) != len(set(refs)):
        raise ValueError('duplicate_valuation_evidence_refs')
    for ref in refs:
        row = facts.get(ref)
        allowed = {role, 'BUSINESS_CONTEXT'} if role in {'BUSINESS_DRIVER', 'COUNTEREVIDENCE'} else {role}
        if row is None or row.subject != subject or row.as_of > subject.assessment_date or row.role not in allowed:
            raise ValueError('valuation_method_evidence_not_owned')
    return [facts[ref] for ref in refs]


def _as_decimal(value):
    return Decimal(str(value))


def _positive_number(value):
    try:
        numeric = float(value)
    except (InvalidOperation, OverflowError, ValueError) as error:
        raise ValueError('valuation_scenario_arithmetic_unrepresentable') from error
    if not math.isfinite(numeric) or numeric <= 0:
        raise ValueError('valuation_scenario_arithmetic_unrepresentable')
    return numeric


def _multiple(scenario, method, basis):
    if basis != 'ECONOMIC_MECHANISM':
        if type(scenario) is not Multiple:
            raise ValueError('valuation_scenario_multiple_unit_mismatch')
        return _as_decimal(scenario.value)
    expected = PayoutInputs if method == FY1 else BookInputs
    if type(scenario) is not expected:
        raise ValueError('valuation_scenario_rate_or_unit_mismatch')
    growth = _as_decimal(scenario.sustainable_growth)
    spread = _as_decimal(scenario.required_return) - growth
    numerator = (_as_decimal(scenario.payout_fraction) if method == FY1
                 else _as_decimal(scenario.sustainable_roe) - growth)
    if spread <= 0 or numerator <= 0:
        raise ValueError('valuation_economic_assumptions_incompatible')
    return numerator / spread


def _candidate(proposal, *, subject, denominators, facts, include_reported_eps=False,
               include_eps_factors=False):
    denominator = denominators.get(proposal.denominator_ref)
    if denominator is None:
        raise ValueError('valuation_method_denominator_not_owned')
    if reason := _eligibility(denominator, subject, proposal.method_id, include_reported_eps=include_reported_eps):
        raise ValueError(reason)
    if proposal.basis == 'BUSINESS_JUDGMENT' and not include_reported_eps:
        raise ValueError('valuation_business_judgment_policy_disabled')
    if proposal.method_id == EARNINGS and proposal.basis == 'ECONOMIC_MECHANISM':
        raise ValueError('valuation_reported_eps_economic_mechanism_unsupported')
    if proposal.period != denominator.period:
        raise ValueError('valuation_method_period_mismatch')
    if include_reported_eps and any(len(text) > EXPLANATION_MAX_CHARS for text in proposal.invalidators):
        raise ValueError('valuation_method_invalidator_length_exceeded')
    drivers = _owned_refs(proposal.driver_refs, facts, role='BUSINESS_DRIVER', subject=subject)
    counter = _owned_refs(proposal.counterevidence_refs, facts, role='COUNTEREVIDENCE', subject=subject)
    explained = proposal.basis != 'ARBITRARY_SENSITIVITY'
    if not proposal.rationale.strip() or any(not value.strip() for value in proposal.invalidators):
        raise ValueError('valuation_method_explanation_missing')
    from app.services.detailed_stock_message_service import _safe_prose
    for text in (proposal.rationale, *proposal.invalidators):
        _safe_prose(text, (*proposal.basis_refs, *proposal.driver_refs, *proposal.counterevidence_refs))
    if explained and (not drivers or not counter or not proposal.invalidators):
        raise ValueError('valuation_explained_method_requires_drivers_counterevidence_and_invalidators')
    if proposal.basis == 'BUSINESS_JUDGMENT':
        if proposal.boundary_rationales is None:
            raise ValueError('valuation_business_judgment_requires_boundary_rationales')
        for text in proposal.boundary_rationales.model_dump().values():
            if not text.strip():
                raise ValueError('valuation_business_judgment_requires_boundary_rationales')
            if len(text) > EXPLANATION_MAX_CHARS:
                raise ValueError('valuation_business_judgment_boundary_rationale_length_exceeded')
            _safe_prose(text, (*proposal.driver_refs, *proposal.counterevidence_refs))
    elif proposal.boundary_rationales is not None:
        raise ValueError('valuation_method_boundary_rationales_unused')
    factors = proposal.eps_factors
    if factors is not None:
        if (not include_eps_factors or not include_reported_eps or proposal.basis != 'BUSINESS_JUDGMENT'
                or not _allows_factors(denominator, proposal.method_id)):
            raise ValueError('valuation_eps_factor_not_permitted')
        if not factors.rationale.strip():
            raise ValueError('valuation_eps_factor_explanation_missing')
        _safe_prose(factors.rationale, (*proposal.driver_refs, *proposal.counterevidence_refs))
    comparables = []
    with localcontext() as arithmetic:
        arithmetic.prec = 60
        multiples = [_multiple(getattr(proposal.scenarios, scenario), proposal.method_id, proposal.basis)
                     for scenario in BOUNDARIES]
        if proposal.basis == 'COMPARABLE_MULTIPLES':
            family = 'COMPARABLE_PE' if proposal.method_id in (FY1, EARNINGS) else 'COMPARABLE_PB'
            comparables = _owned_refs(proposal.basis_refs, facts, role=family, subject=subject)
            if not comparables or any(row.multiple_low is None or row.multiple_high is None
                    or not 0 < row.multiple_low <= row.multiple_high for row in comparables):
                raise ValueError('valuation_comparable_range_missing')
            if not any(_as_decimal(row.multiple_low) <= multiples[0] <= multiples[-1]
                       <= _as_decimal(row.multiple_high) for row in comparables):
                raise ValueError('valuation_multiple_outside_source_range')
        elif proposal.basis_refs:
            raise ValueError('valuation_method_basis_refs_unused')
        amounts = [_as_decimal(denominator.value) * multiple for multiple in multiples]
        if factors is not None:
            # A factor is a level relative to the same owner, never compounded.
            scaled_eps = [_as_decimal(denominator.value) * _as_decimal(getattr(factors, k))
                          for k in BOUNDARIES]
            amounts = [eps * multiple for eps, multiple in zip(scaled_eps, multiples, strict=True)]
        if not amounts[0] <= amounts[1] <= amounts[2]:
            raise ValueError('valuation_scenario_order_mismatch')
        prices = dict(zip(BOUNDARIES, (_positive_number(value) for value in amounts), strict=True))
        sensitivity = dict(low_vs_base=float(amounts[0] / amounts[1] - 1),
                           high_vs_base=float(amounts[2] / amounts[1] - 1))
    if not all(math.isfinite(value) for value in sensitivity.values()):
        raise ValueError('valuation_sensitivity_unrepresentable')
    formula = ('FY1 EPS × target PER' if proposal.method_id == FY1 else 'BPS × target PBR')
    if proposal.method_id == EARNINGS:
        period = _reported_period(denominator)
        formula = (f'Reported {period} EPS × target PER' if period in ('TTM', 'ANNUAL')
                   else 'Reported EPS (period unspecified) × sensitivity multiple')
    if proposal.basis == 'ECONOMIC_MECHANISM':
        formula += ('; target PER = payout / (return − growth)' if proposal.method_id == FY1
                    else '; target PBR = (ROE − growth) / (return − growth)')
    if factors is not None:
        formula = formula.replace('EPS × target PER', 'EPS × conditional EPS factor × target PER')
    inputs = proposal.model_dump(mode='json')
    status = ('MODEL_METHOD_REVIEW_REQUIRED' if explained else 'SENSITIVITY_ONLY')
    if _scenario_use(denominator) == 'SENSITIVITY_ONLY':
        status = 'SENSITIVITY_ONLY'
    row = dict(contract=CONTRACT, subject=subject.model_dump(mode='json'), method_id=proposal.method_id,
               status=status,
               denominator=dict(value_kind='DERIVED' if denominator.origin == 'DERIVED_VERIFIED_VALUE' else 'FACT',
                                **denominator.model_dump(mode='json')),
               assumptions=dict(kind='MODEL_ASSUMPTION', basis=proposal.basis, scenarios=inputs['scenarios']),
               calculation=dict(kind='DERIVED', formula=formula, prices=prices,
                                applied_multiples=dict(zip(BOUNDARIES, map(_positive_number, multiples), strict=True)),
                                sensitivity=sensitivity),
               rationale=proposal.rationale, invalidators=list(proposal.invalidators),
               evidence=[fact.model_dump(mode='json') for fact in (*comparables, *drivers, *counter)],
               counterevidence_refs=list(proposal.counterevidence_refs), price_target_authorized=False,
               policy_assumptions=dict(kind='VERSIONED_POLICY_ASSUMPTION', version=CONTRACT,
                                       existing_entry_checks_retained=True))
    if proposal.boundary_rationales is not None:
        row['assumptions']['boundary_rationales'] = inputs['boundary_rationales']
    if factors is not None:
        row['assumptions']['eps_factors'] = inputs['eps_factors']
        row['calculation']['conditional_eps'] = dict(zip(BOUNDARIES, map(_positive_number, scaled_eps), strict=True))
    return dict(candidate_id=f'value-method:{digest(row)}', **row)


def compile_method_catalog(*, subject, proposals, denominators, evidence, isolate_duplicate_methods=False,
                           include_reported_eps=False, include_eps_factors=False):
    """Keep one sealed candidate per proposed method without guessing any input."""
    duplicates = {p.method_id for p in proposals if sum(other.method_id == p.method_id for other in proposals) > 1}
    if len(proposals) > len(_methods(include_reported_eps)) or duplicates and not isolate_duplicate_methods:
        raise ValueError('valuation_methods_require_one_proposal_per_method')
    sources, facts = _catalog_by_ref(denominators), _catalog_by_ref(evidence)
    candidates = []
    exclusions = [dict(method_id=method, state='UNAVAILABLE', reason='DUPLICATE_METHOD_PROPOSALS')
                  for method in sorted(duplicates)]
    for proposal in sorted(proposals, key=lambda p: p.method_id):
        if proposal.method_id in duplicates:
            continue
        try:
            candidates.append(_candidate(proposal, subject=subject, denominators=sources, facts=facts,
                                         include_reported_eps=include_reported_eps,
                                         include_eps_factors=include_eps_factors))
        except ValueError as error:
            exclusions.append(dict(method_id=proposal.method_id, state='UNAVAILABLE', reason=str(error)))
    catalog = dict(contract=CONTRACT, subject=subject.model_dump(mode='json'), candidates=candidates,
                   excluded=exclusions, production_authorized=False)
    if isolate_duplicate_methods:
        catalog['proposal_policy'] = 'EXCLUDE_AMBIGUOUS_METHOD_KEEP_ORIGINAL_PROPOSALS_V1'
    return dict(catalog, catalog_sha256=digest(catalog))


def price_comparison(candidate, subject, current_price):
    if (candidate['subject'] != subject.model_dump(mode='json')
            or (candidate['denominator'].get('source_context') or {}).get('comparison_eligible') is False
            or current_price is None or current_price.status != 'QUALIFIED_COMPLETED_CLOSE'
            or current_price.subject != subject or current_price.observed_on != subject.completed_session
            or current_price.value is None or current_price.value <= 0):
        return dict(state='CURRENT_PRICE_COMPARISON_UNAVAILABLE', relation=None, entry_condition_met=None)
    prices = candidate['calculation']['prices']
    price = current_price.value
    return dict(state='CURRENT_PRICE_COMPARISON_QUALIFIED',
                relation='BELOW' if price < prices['low'] else 'ABOVE' if price > prices['high'] else 'INSIDE',
                entry_condition_met=None)


def selection_schema(catalog):
    """Constrain B2 to catalog references. The local validator recomputes the catalog."""
    schemas = []
    for candidate in [None, *catalog['candidates']]:
        allowed = ['METHOD_REJECTED']
        if candidate:
            allowed += (['SENSITIVITY_ONLY'] if candidate['status'] == 'SENSITIVITY_ONLY'
                        else ['VALUE_RANGE_ONLY', 'CONDITIONAL_PREFERRED'])
        for state in allowed:
            ref = candidate['candidate_id'] if candidate else None
            refs = candidate['counterevidence_refs'] if candidate else []
            props = dict(state={'const': state}, candidate_id={'const': ref},
                         boundary={'type': 'string', 'enum': list(BOUNDARIES)} if state == 'CONDITIONAL_PREFERRED' else {'const': None},
                         rationale={'type': 'string', 'minLength': 1, 'maxLength': 320},
                         counterevidence_refs={'type': 'array', 'maxItems': len(refs),
                             'minItems': int(state == 'CONDITIONAL_PREFERRED'),
                             'items': {'type': 'string', **({'enum': refs} if refs else {})}})
            schemas.append(dict(type='object', properties=props, required=list(props), additionalProperties=False))
    return {'anyOf': schemas}


def accept_method_selection(selection, catalog, *, expected_catalog_sha256, subject, proposals, denominators,
                            evidence, current_price=None, isolate_duplicate_methods=False,
                            include_reported_eps=False, include_eps_factors=False):
    """Recalculate authority at the local B2 boundary before materializing any value."""
    rebuilt = compile_method_catalog(subject=subject, proposals=proposals, denominators=denominators,
                                     evidence=evidence, isolate_duplicate_methods=isolate_duplicate_methods,
                                     include_reported_eps=include_reported_eps,
                                     include_eps_factors=include_eps_factors)
    if rebuilt != catalog or rebuilt['catalog_sha256'] != expected_catalog_sha256:
        raise ValueError('valuation_method_catalog_changed')
    if not selection.rationale.strip():
        raise ValueError('valuation_method_selection_reason_missing')
    from app.services.detailed_stock_message_service import _safe_prose
    _safe_prose(selection.rationale, selection.counterevidence_refs)
    candidate = next((row for row in rebuilt['candidates'] if row['candidate_id'] == selection.candidate_id), None)
    if (selection.candidate_id is not None and candidate is None
            or candidate is None and selection.state != 'METHOD_REJECTED'):
        raise ValueError('valuation_method_selection_id_not_owned')
    if candidate is not None:
        allowed = ({'METHOD_REJECTED', 'SENSITIVITY_ONLY'} if candidate['status'] == 'SENSITIVITY_ONLY'
                   else {'METHOD_REJECTED', 'VALUE_RANGE_ONLY', 'CONDITIONAL_PREFERRED'})
        if selection.state not in allowed:
            raise ValueError('valuation_method_selection_authority_denied')
    counter = selection.counterevidence_refs
    submit = selection.state == 'CONDITIONAL_PREFERRED'
    if (len(counter) != len(set(counter)) or not set(counter) <= set(candidate['counterevidence_refs'] if candidate else [])
            or (selection.boundary is not None) != submit or (submit and not counter)):
        raise ValueError('valuation_method_selection_counterevidence_or_boundary_mismatch')
    accepted = candidate if selection.state != 'METHOD_REJECTED' else None
    return dict(contract=CONTRACT, state=selection.state, candidate_id=selection.candidate_id,
                prices=accepted['calculation']['prices'] if accepted else None,
                preferred_value=accepted['calculation']['prices'][selection.boundary] if submit else None,
                comparison=price_comparison(accepted, subject, current_price) if accepted else None,
                existing_entry_checks_retained=True, production_authorized=False)
