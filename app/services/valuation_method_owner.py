"""Source-bound B proposals and deterministic B2 valuation method ownership.

No collection or dispatch occurs here. A B proposal can introduce a labelled
assumption; it cannot introduce a denominator, source fact, or executable trade.
"""
from copy import deepcopy
from datetime import date

from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import (
    BOOK, FY1, EARNINGS, Denominator, Evidence, MarketPrice, Proposal, Selection, Subject,
    accept_method_selection, compile_method_catalog, method_registry, proposal_schema,
)

CONTRACT = 'production-economic-method-owner-v1'
REVIEW_VERSION = 2
MULTI_SOURCE_POLICY = 'MULTI_SOURCE_INVESTMENT_VALUATION_V1'
PROPOSAL_REFERENCE_VERSION = 1
EPS_FACTOR_VERSION = 'conditional-earnings-factors-v1'
# Exact method vocabulary emitted by the existing SEC/DART denominator owners.
# Scope, identity, period and source binding are still checked by _book first.
OFFICIAL_EPS_PERIODS = {
    'ANNUAL_REPORTED_BASIC_EPS': 'ANNUAL',
    'ANNUAL_REPORTED_DILUTED_EPS': 'ANNUAL',
    'FOUR_QUARTER_REPORTED_BASIC_EPS': 'TTM',
    'FOUR_QUARTER_REPORTED_DILUTED_EPS': 'TTM',
    'DART_REPORTED_ANNUAL_BASIC_EPS': 'ANNUAL',
    'DART_REPORTED_ANNUAL_DILUTED_EPS': 'ANNUAL',
    'DART_FOUR_QUARTER_REPORTED_BASIC_EPS': 'TTM',
    'DART_FOUR_QUARTER_REPORTED_DILUTED_EPS': 'TTM',
    'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS': 'TTM',
}
MULTI_SOURCE_PROMPT = '''Use the listed provider-reported denominators as labelled
investment inputs; missing official reconstruction is not a universal veto.
Keep reported TTM/annual EPS, FY1 estimates and BPS separate. Do not infer EPS
from a multiple or treat retrieval time as a fiscal/publication date. Unknown
period inputs support sensitivity only. BUSINESS_JUDGMENT allows economically
explained low/base/high multiples: give each boundary's rationale, owned business
support, opposing evidence and invalidators. These multiples are MODEL_ASSUMPTION,
not observed peers or market statistics. Preserve disagreements between sources
and justify the chosen denominator. A conditional value boundary can exist
without a comparable quote; current-price and technical use remain separate.
Keep each boundary explanation and invalidator within 160 characters. In the
method catalog, an omitted nested subject inherits the catalog subject.
basis_refs is reserved for owned COMPARABLE_MULTIPLES evidence. For
BUSINESS_JUDGMENT, ECONOMIC_MECHANISM and ARBITRARY_SENSITIVITY return
basis_refs as an empty array. Put business support in driver_refs and opposing
evidence in counterevidence_refs, using the supplied owned observation IDs.
An official denominator whose field names a weighted trailing derivation is a
verified derived TTM value, not four directly reported quarterly EPS values.'''
PROMPT = '''Optionally propose valuation_method_proposals using only the listed owned
denominator refs. An empty array is valid. Preserve the stated fiscal period and
share/currency basis. All scenario parameters are MODEL_ASSUMPTION, not facts.
Use ARBITRARY_SENSITIVITY when a target multiple lacks an economic explanation.
For ECONOMIC_MECHANISM explain sustainable growth, required return, payout or ROE,
their business support, counterevidence, and invalidation conditions. A historical
coverage gap is not a veto on a separately supported earnings/book scenario.
Do not create prices; the backend calculates and B2 reviews them. Do not infer
EPS from a ratio, turn book into tangible book, or change company/holder direction.
These scenarios do not grant immediate entry permission. Return Korean rationale.'''
REVIEW_PROMPT = '''Review every eligible family in valuation_method_inputs once in
valuation_method_reviews. Return either its source-bound proposal or a reasoned
not_proposed branch (NOT_SUITABLE or INSUFFICIENT_EVIDENCE). The code reports
source-unavailable families; do not invent denominators or complete missing inputs.
Availability does not establish economic suitability. Assess earnings/book
representativeness, cash conversion, capital allocation, business change and the
opposite evidence. For each proposed ECONOMIC_MECHANISM explain sustainable ROE or
payout, required return, growth and invalidation. These are MODEL_ASSUMPTION, not
observed facts. Keep FY1 estimates separate from reported annual/trailing EPS;
atomic forwardPE does not supply an EPS denominator. Use ARBITRARY_SENSITIVITY for
unexplained target multiples. Existing historical ranges use their own B2 review
channel; a gap there does not veto a separately supported method. A reasoned
decline is valid and requires no price. The backend computes proposed scenarios
and B2 decides whether any range or preferred boundary is useful. Return concise
Korean explanations. Do not create a price, change company/holder direction or
grant immediate entry permission.'''
B2_PROMPT = '''Review valuation_method_catalog independently of historical ranges.
The backend owns prices and input classification. Select one candidate ID and,
only for CONDITIONAL_PREFERRED, a registered low/base/high boundary. A method
with unexplained multiples is SENSITIVITY_ONLY. VALUE_RANGE_ONLY is appropriate
when a method is useful but uncertainty precludes a preferred boundary. Reject
an unsuitable method, explain the material counterevidence and remaining conditions.
Never alter inputs, repeat prices in prose, waive active risk or infer current-price
comparability. CONDITIONAL_PREFERRED is a model assumption based review price,
not an order or a new business, current-multiple, timing, or Holder authority.'''
B2_REVIEW_PROMPT = '''When method_review_audit is present, distinguish unavailable
source inputs, B's reasoned nonproposal, and a proposal excluded by the backend.
Explain the actual remaining limitation when no method is selected; do not say
all financial data or all valuation methods are missing. A valid available
method may still be unsuitable. Assess a preferred low/base/high boundary using
the stated assumptions and opposite evidence, not because the price is the
lowest number. A selected range with no preferred boundary remains useful.'''


def _seal(value, field='receipt_sha256'):
    return dict(value, **{field: digest(value)})


def _verify(value, field='receipt_sha256'):
    if value.get(field) != digest({k: v for k, v in value.items() if k != field}):
        raise ValueError('valuation_method_owner_changed')


def _subject(context, view, security, assessment_date):
    from app.services.security_identity_service import has_depositary_type
    # `security` is the existing fresh-stock owner's bounded identity projection,
    # not the full SecurityMaster; its enclosing Source hash is checked by the
    # session before every capture. The original full identity hash stays on view.
    if (security.get('ticker') != view.ticker
            or security.get('canonical_security_id') != view.security_id
            or not security.get('canonical_company_id') or context['ticker'] != view.ticker
            or context['valuation_context']['security_id'] != view.security_id
            or context['valuation_context']['run_id'] != view.run_id):
        raise ValueError('valuation_method_source_security_binding')
    return Subject(ticker=view.ticker, security_id=view.security_id,
        issuer_id=security['canonical_company_id'], share_class=security.get('share_class') or security['security_type'],
        share_basis='CURRENT_TRADED_DEPOSITARY_SHARE' if has_depositary_type(security)
                    else 'CURRENT_TRADED_COMMON_SHARE', currency=view.currency,
        assessment_date=assessment_date, completed_session=view.price_session, source_generation=view.run_id)


def _book(subject, view, *, metric='PBR'):
    scope, basis = view.denominator_scope_receipt or {}, view.security_basis_receipt
    row = (view.official_per_share or {}).get(metric) or {}
    inventory = view.denominator_candidate_inventory
    if view.independent_filing_denominators is not None:
        from app.services.security_valuation_basis import SecurityValuationBasisReceipt
        independent = view.independent_filing_denominators
        _verify(independent)
        scope, row = independent['scope'], independent['methods'].get(metric) or {}
        basis = SecurityValuationBasisReceipt.model_validate(independent['basis'])
        inventory = independent['inventory']
    if not row.get('qualified') or basis is None:
        return None, None
    _verify(scope)
    raw = scope.get('raw_source_projection') or {}
    selected = {r['occurrence_id']: r for r in inventory if r['selected']}
    refs = row.get('occurrence_ids') or []
    scoped = scope.get('metrics', {}).get(metric, {})
    if (basis.status not in {'FILING_DENOMINATOR_QUALIFIED', 'METHOD_SPECIFIC_PRICE_BASIS_QUALIFIED'}
            or basis.denominator_adjustment_basis != 'AS_REPORTED_FILING_SHARE_BASIS'
            or scope.get('ticker') != subject.ticker or scope.get('security_sha256') != view.security_sha256
            or raw.get('security_sha256') != view.security_sha256
            or scope.get('projection_sha256') != view.financial_projection_sha256
            or scoped.get('status') != 'QUALIFIED_FILING_DENOMINATOR'
            or scoped.get('owned_denominator_refs') != refs or not refs or not set(refs) <= selected.keys()
            or row.get('currency') != subject.currency or not row.get('evidence_refs')
            or not set(row['evidence_refs']) <= set(basis.provenance_refs)
            or any(selected[r]['security_class_dimensions'] != 'FILING_CONFIRMED_COMMON_SECURITY'
                   or selected[r]['split_basis'] != 'AS_REPORTED_FILING_SHARE_BASIS' for r in refs)
            or not row.get('period_end') or not row.get('publication_date')
            or not date.fromisoformat(row['period_end']) <= date.fromisoformat(row['publication_date'])
                   <= subject.assessment_date):
        raise ValueError('valuation_method_filing_denominator_binding')
    extra = {}
    if metric == 'PER':
        method = row.get('method', '')
        period_basis = OFFICIAL_EPS_PERIODS.get(method)
        if period_basis is None:
            return None, None
        extra['source_context'] = dict(provider='official_filing', field=method,
            period_basis=period_basis, period_end=row['period_end'],
            observed_on_basis='FILING_PUBLICATION_DATE', scenario_use='CONDITIONAL_REVIEW',
            limitation_codes=[], official_reproof=True)
    denominator = Denominator(subject=subject,
        ref_id=('filing-bps:' if metric == 'PBR' else 'filing-eps:') + digest(row),
        kind='BPS' if metric == 'PBR' else 'REPORTED_EPS',
        origin='DERIVED_VERIFIED_VALUE', value=float(row['value']), unit='CURRENCY_PER_REPORTED_COMMON_SHARE',
        period=row['period_end'], observed_on=row['publication_date'],
        owner_receipt_sha256=digest([view.model_dump(mode='json'), scope['receipt_sha256'], basis.basis_sha256]),
        evidence_refs=tuple(row['evidence_refs']), **extra)
    quote = row.get('price_basis_evidence') or {}
    comparable = (row.get('quote_basis_comparable') is True and view.price is not None
                  and quote.get('quote_session') == subject.completed_session.isoformat())
    price = MarketPrice(subject=subject, observed_on=subject.completed_session,
        status='QUALIFIED_COMPLETED_CLOSE' if comparable else 'CONFLICT' if view.price is not None else 'UNAVAILABLE',
        value=float(quote.get('numerator', view.price)) if comparable else None,
        owner_receipt_sha256=digest([row, view.price_context_sha256]))
    if metric == 'PER':
        denominator = Denominator.model_validate(dict(denominator.model_dump(mode='json'),
            source_context=dict(denominator.source_context, comparison_eligible=comparable)))
    return denominator, price


def _provider_quote(subject, view, price_state):
    """Reuse a completed regular-close owner without asserting chart equivalence."""
    if price_state is not None:
        from app.services.completed_price_state import require_runtime
        state = require_runtime(price_state)
        if (state.ticker, state.security_id, state.source_generation, state.target_session) != (
                subject.ticker, subject.security_id, subject.source_generation, subject.completed_session):
            raise ValueError('valuation_method_completed_price_binding')
        if state.state == 'AVAILABLE':
            owner = state.numeric_owner
            if owner.currency != subject.currency or owner.adjustment_basis != 'regular_close':
                raise ValueError('valuation_method_completed_price_currency_or_basis')
            return MarketPrice(subject=subject, observed_on=subject.completed_session,
                status='QUALIFIED_COMPLETED_CLOSE', value=owner.current_price,
                owner_receipt_sha256=state.receipt_sha256)
        return MarketPrice(subject=subject, observed_on=subject.completed_session,
            status='UNAVAILABLE', value=None, owner_receipt_sha256=state.receipt_sha256)
    regular = view.price is not None and view.price_basis in {'close', 'regular_close'}
    return MarketPrice(subject=subject, observed_on=subject.completed_session,
        status='QUALIFIED_COMPLETED_CLOSE' if regular else 'UNAVAILABLE',
        value=view.price if regular else None, owner_receipt_sha256=view.price_context_sha256)


def _provider_denominators(subject, view, price_state):
    from app.services.provider_native_valuation_snapshot import provider_reported_value_inputs
    rows = provider_reported_value_inputs(view.provider_reference_context,
        [m.native_snapshot for m in view.metrics if m.native_snapshot is not None],
        security_id=subject.security_id, currency=subject.currency, as_of=view.price_session)
    quote = _provider_quote(subject, view, price_state)
    restricted = {d['metric'] for d in (view.economic_qualification or {}).get('decisions', ())
                  if d.get('reason_codes')}
    result, prices, nonpositive = [], {}, []
    snapshots = {m.metric: m.native_snapshot for m in view.metrics if m.native_snapshot is not None}
    for row in rows:
        if row['metric'] in restricted:
            continue
        if row['scenario_use'] == 'UNAVAILABLE_NONPOSITIVE':
            nonpositive.append(row['metric'])
            continue
        context = {key: deepcopy(value) for key, value in row.items()
                   if key not in ('ref_id', 'value', 'metric', 'currency', 'period', 'origin')}
        comparable = quote.status == 'QUALIFIED_COMPLETED_CLOSE' and row['scenario_use'] == 'CONDITIONAL_REVIEW'
        context.update(comparison_eligible=comparable,
            comparison_basis='PROVIDER_REPORTED_TRADED_SHARE_POLICY',
            official_reproof=False)
        if not comparable:
            context['limitation_codes'].append('CURRENT_PRICE_DIRECT_COMPARISON_UNAVAILABLE')
        denominator = Denominator(subject=subject, ref_id=row['ref_id'],
            kind='REPORTED_EPS' if row['metric'] == 'PER' else 'BPS',
            origin='PROVIDER_REPORTED_VALUE', value=row['value'],
            unit='CURRENCY_PER_CURRENT_TRADED_SHARE', period=row['period'],
            observed_on=row['observed_on'], owner_receipt_sha256=digest([
                view.model_dump(mode='json'), row['raw_sha256'], row['source_receipt_sha256']]),
            evidence_refs=(row['ref_id'], row['raw_sha256'], row['source_receipt_sha256'],
                f"current-valuation:{subject.security_id}:{row['metric']}",
                snapshots[row['metric']].snapshot_sha256),
            source_context=context)
        result.append(denominator)
        prices[denominator.ref_id] = quote.model_dump(mode='json') if comparable else MarketPrice(
            subject=subject, observed_on=subject.completed_session, status='UNAVAILABLE',
            value=None, owner_receipt_sha256=quote.owner_receipt_sha256).model_dump(mode='json')
    return result, prices, nonpositive


def multi_source(inputs):
    marker = inputs.get('valuation_source_policy')
    if marker is not None and marker != MULTI_SOURCE_POLICY:
        raise ValueError('valuation_method_source_policy_unknown')
    return marker == MULTI_SOURCE_POLICY


def method_ids(inputs):
    return (FY1, BOOK, EARNINGS) if multi_source(inputs) else (FY1, BOOK)


def denominator_projection(row, *, business_only=False):
    value = {k: deepcopy(row[k]) for k in ('ref_id', 'kind', 'origin', 'value', 'unit', 'period', 'observed_on')}
    source = row.get('source_context')
    if source is not None:
        keys = ('provider', 'field', 'period_basis', 'period_end', 'observed_on_basis',
                'scenario_use', 'limitation_codes')
        value['source_context'] = {k: deepcopy(source[k]) for k in keys if k in source}
        if business_only:
            value['source_context']['limitation_codes'] = [c for c in source.get('limitation_codes', ())
                if c != 'CURRENT_PRICE_DIRECT_COMPARISON_UNAVAILABLE']
        else:
            value['source_context']['comparison_eligible'] = source.get('comparison_eligible', True)
    return value


def _evidence(subject, context):
    """Economic context may support or challenge assumptions without directional authority."""
    result, descriptions = [], []
    capability = context.get('r2_policy_capability') or {}
    directional = set(capability.get('positive', ())) | set(capability.get('negative', ())) | set(capability.get('holder_risk', ()))
    for claim in context.get('accepted_fundamental_claims', ()):
        if claim['claim_ref'] not in directional:
            continue
        role = 'BUSINESS_DRIVER' if claim['polarity'] == 'BULLISH' else 'COUNTEREVIDENCE'
        # Neutral confidence/quality caveats are limitations, not bearish facts.
        row = Evidence(subject=subject, ref_id=claim['claim_ref'], as_of=subject.assessment_date,
                       role=role, owner_receipt_sha256=digest(claim))
        result.append(row)
        descriptions.append(dict(ref_id=row.ref_id, role=role, statement=claim['text'],
                                  source_refs=claim['parent_source_refs']))
    economic = context.get('economic_context') or {}
    for family, rows in (economic.get('business_assessment') or {}).items():
        for item in rows:
            if not item.get('evidence_refs'):
                continue
            role = 'COUNTEREVIDENCE' if family == 'risk_materiality' else 'BUSINESS_CONTEXT'
            ref = 'economic-assessment:' + digest(item)
            result.append(Evidence(subject=subject, ref_id=ref, as_of=subject.assessment_date,
                role=role, owner_receipt_sha256=digest(item)))
            descriptions.append(dict(ref_id=ref, role=role, statement=item['reason'], source_refs=item['evidence_refs']))
    return result, descriptions


_FILING_LIMITATIONS = {
    'ANNUAL_OR_FOUR_CONTIGUOUS_SAME_SHARE_BASIS_QUARTERS_MISSING': '연간 또는 같은 주식 기준의 연속 분기 EPS 근거 부족',
    'FOUR_REPORTED_STANDALONE_QUARTERS_INCOMPLETE': '독립 분기 EPS 연결 미완료',
    'DART_FY_CROSS_FILING_BASIS_UNRESOLVED': '결산 공시 간 EPS 기준 미확인',
    'SECURITY_CLASS_DIMENSIONS_UNRESOLVED': '주식 종류별 귀속 미확인',
    'MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY': '종류주식별 보통주 자본 귀속 미확인',
    'COMMON_EQUITY_PREFERRED_ATTRIBUTION_UNRESOLVED': '우선청구권 차감 및 보통주 자본 귀속 미확인',
    'SAME_INSTANT_OUTSTANDING_COMMON_SHARES_UNPROVEN': '같은 결산일의 유통 보통주 수 미확인',
    'ROUNDED_CLASS_SHARE_COUNT_OBSERVATION_ONLY': '반올림된 보통주 수는 참고 관측만 가능',
    'DEPOSITARY_OR_ISSUER_BRIDGE_HAS_NO_TRADED_SHARE_CONVERSION': '거래 증권 환산 근거 미확정',
    'TRADED_COMMON_SECURITY_IDENTITY_UNRESOLVED': '거래 보통주 식별 미확정',
}


def _source_review(view, subject):
    """Diagnostic subset of the verified view. Never supply new method evidence."""
    independent = view.independent_filing_denominators
    rows = independent['methods'] if independent else view.official_per_share or {}
    reasons = {}
    for metric in ('PER', 'PBR'):
        row = rows.get(metric) or {}
        allowed = [code for code in row.get('reasons', ()) if code in _FILING_LIMITATIONS]
        if not row.get('qualified') and allowed:
            reasons[metric] = sorted(set(allowed))
    state = getattr(view, 'price_state', None)
    return dict(filing_limits=reasons,
                depositary=subject.share_basis == 'CURRENT_TRADED_DEPOSITARY_SHARE',
                own_ohlc_rejected=(state is not None and view.price is None
                    and state.reason_code == 'completed_close_own_ohlc_integrity_failed'),
                forward_multiple_only=any(m.metric == 'FORWARD_PE' and m.status == 'QUALIFIED'
                    and m.display_eligible and m.native_snapshot is not None for m in view.metrics))


def denominator_review(inputs, rows, *, business_only):
    """Summarize the sources left after exclusions, re-filtered for B2."""
    source = inputs['denominator_review']
    refs = {ref for method in inputs['methods'] if method.get('state') == 'PROPOSAL_REVIEW_REQUIRED'
            for ref in method['denominator_refs']}
    available = [d for d in rows if d['ref_id'] in refs]
    def paths(kind):
        labels = set()
        for d in available:
            if d['kind'] != kind:
                continue
            origin = d['origin']
            meta = d.get('source_context') or {}
            if origin == 'PROVIDER_REPORTED_VALUE':
                if meta.get('scenario_use') == 'SENSITIVITY_ONLY':
                    labels.add('PROVIDER_SENSITIVITY_ONLY')
                elif meta.get('period_basis') in ('PROVIDER_TTM', 'TTM') and kind == 'REPORTED_EPS':
                    labels.add('PROVIDER_TTM')
                else:
                    labels.add('PROVIDER_REPORTED')
            elif origin == 'DERIVED_VERIFIED_VALUE':
                if kind == 'BPS':
                    labels.add('FILING_BPS')
                elif meta.get('period_basis') in ('TTM', 'ANNUAL'):
                    labels.add('FILING_' + meta['period_basis'])
        return sorted(labels)

    eligible = any(d['kind'] == 'FY1_EPS' for d in available)
    result = dict(earnings=paths('REPORTED_EPS'), book=paths('BPS'),
                  direct_fy1=eligible, depositary=source['depositary'],
                  filing_limits=deepcopy(source['filing_limits']))
    if source.get('nonpositive_provider_metrics'):
        result['nonpositive_provider_metrics'] = list(source['nonpositive_provider_metrics'])
    if not business_only:
        result.update(own_ohlc_rejected=source['own_ohlc_rejected'],
                      forward_multiple_without_estimate=source['forward_multiple_only'] and not eligible)
    return result


def build_inputs(*, context, valuation_view, security, assessment_date, forward_view=None,
                 include_reported_eps=False, completed_price_state=None, source_use_exclusions=()):
    from app.services.unavailable_price_valuation import parse_view
    from app.services.kr_forward_valuation_context import KrForwardValuationView, forward_bindings
    view = parse_view(valuation_view)
    subject = _subject(context, view, security, assessment_date)
    denominators, prices = [], {}
    book, price = _book(subject, view)
    if book is not None:
        denominators.append(book)
        prices[book.ref_id] = price.model_dump(mode='json')
    if include_reported_eps:
        earnings, earnings_price = _book(subject, view, metric='PER')
        if earnings is not None:
            denominators.append(earnings)
            prices[earnings.ref_id] = earnings_price.model_dump(mode='json')
        direct, provider_prices, nonpositive = _provider_denominators(subject, view, completed_price_state)
        denominators.extend(direct)
        prices.update(provider_prices)
    if forward_view is not None:
        forward = KrForwardValuationView.model_validate(forward_view)
        if forward.native != view or context['valuation_context']['valuation_view_sha256'] != digest(forward.model_dump(mode='json')):
            raise ValueError('valuation_method_forward_owner_binding')
        bindings = forward_bindings(forward)
        eps = forward.kis['eps']
        if 'FY1_EPS' in bindings:
            fact = bindings['FY1_EPS']['fact']
            denominator = Denominator(subject=subject, ref_id=fact['fact_id'], kind='FY1_EPS',
                origin='REPORTED_ESTIMATE', value=float(eps['value']), unit='CURRENCY_PER_CURRENT_TRADED_SHARE',
                period=eps['period'], observed_on=eps['estdate'], owner_receipt_sha256=eps['receipt_sha256'],
                evidence_refs=(fact['fact_id'],))
            denominators.append(denominator)
            quote = forward.kis.get('price')
            qualified = bool(quote and forward.kis['current_fper']['state'] == 'QUALIFIED')
            prices[denominator.ref_id] = MarketPrice(subject=subject, observed_on=subject.completed_session,
                status='QUALIFIED_COMPLETED_CLOSE' if qualified else 'UNAVAILABLE',
                value=float(quote['close']) if qualified else None,
                owner_receipt_sha256=digest([quote, forward.kis['current_fper']])).model_dump(mode='json')
    excluded = []
    if include_reported_eps:
        blocked = set(source_use_exclusions)
        for denominator in denominators:
            refs = ({denominator.ref_id} | set(denominator.evidence_refs)) & blocked
            if refs:
                excluded.append(dict(ref_id=denominator.ref_id, kind=denominator.kind,
                    reason_code='SOURCE_USE_RESTRICTED', affected_refs=sorted(refs)))
        denied = {row['ref_id'] for row in excluded}
        denominators = [row for row in denominators if row.ref_id not in denied]
        prices = {ref: price for ref, price in prices.items() if ref not in denied}
    evidence, descriptions = _evidence(subject, context)
    # B does not consume historical distributions here. They retain their own
    # source-qualified B2 path; NOT_EVALUATED must not be displayed as missing.
    history_status = {key: 'SEPARATE_HISTORICAL_REVIEW' for key in ('PER', 'PBR', 'provider')}
    value = dict(contract=CONTRACT, method_review_version=REVIEW_VERSION,
        subject=subject.model_dump(mode='json'),
        denominators=[r.model_dump(mode='json') for r in denominators],
        evidence=[r.model_dump(mode='json') for r in evidence], current_prices=prices,
        source_view_sha256=digest(view.model_dump(mode='json')), security_sha256=view.security_sha256,
        security_projection_sha256=digest(security),
        context_authority_sha256=digest(context['source_evidence_binding']),
        business_descriptions=descriptions,
        methods=method_registry(subject, denominators, history_status=history_status,
                                include_reported_eps=include_reported_eps))
    if include_reported_eps:
        value['valuation_source_policy'] = MULTI_SOURCE_POLICY
        review = _source_review(view, subject)
        if nonpositive and not blocked and not review['depositary']:
            review['nonpositive_provider_metrics'] = sorted(set(nonpositive))
        if blocked:
            review['forward_multiple_only'] = False
        value['denominator_review'] = review
        # Only newly built inputs opt into the tighter proposal wire shape.
        # Stored reviews without this field keep their original schema.
        value['proposal_reference_version'] = PROPOSAL_REFERENCE_VERSION
        if excluded:
            value['denominator_use_exclusions'] = excluded
            kinds = {FY1: 'FY1_EPS', BOOK: 'BPS', EARNINGS: 'REPORTED_EPS'}
            for method in value['methods']:
                if (method.get('state') == 'UNAVAILABLE'
                        and any(row['kind'] == kinds.get(method['method_id']) for row in excluded)):
                    method['reasons'] = ['SOURCE_USE_RESTRICTED']
    if (forward_view is not None and forward.kis.get('following_eps')
            and any(d.kind == 'FY1_EPS' for d in denominators)):
        from scripts.kis_output3_protocol_owner import following_context
        value['following_eps'] = following_context(forward.kis['eps'], forward.kis['following_eps'])
    from app.services.economic_review_context import VERSION, SCENARIO_GUIDANCE_VERSION
    from app.services.economic_entry_review import OWNED_PRESENTATION_VERSION
    value['economic_review_context'] = dict(version=VERSION,
        scenario_guidance_version=SCENARIO_GUIDANCE_VERSION,
        post_selection_presentation_version=OWNED_PRESENTATION_VERSION, chart_reference=
        dict(value=view.price, session=view.price_session.isoformat(), currency=view.currency))
    return _seal(value)


def model_inputs(inputs):
    _verify(inputs)
    # Reuse the evidence already visible in B; only new generated facet IDs need
    # a short explanation. This keeps the frozen B prompt below its original cap.
    value = dict(contract=CONTRACT, input_receipt_sha256=inputs['receipt_sha256'],
        subject=inputs['subject'], methods=inputs['methods'],
        denominators=[denominator_projection(r) for r in inputs['denominators']],
        evidence=[dict(ref_id=r['ref_id'], role=r['role'], source_refs=r['source_refs'])
                  for r in inputs['business_descriptions']])
    if multi_source(inputs):
        value['valuation_source_policy'] = MULTI_SOURCE_POLICY
    if inputs.get('method_review_version') == REVIEW_VERSION:
        value['method_review_version'] = REVIEW_VERSION
        value['output_field'] = 'valuation_method_reviews'
        # These facets have new IDs. Unlike existing business claims their
        # statement cannot be recovered by looking up an already visible ID.
        descriptions = {r['ref_id']: r for r in inputs['business_descriptions']}
        for row in value['evidence']:
            if row['ref_id'].startswith('economic-assessment:'):
                row['statement'] = descriptions[row['ref_id']]['statement']
    review = _quote_review(inputs, inputs['denominators'])
    if review is not None:
        value['economic_review_context'] = review
    return value


def _quote_review(inputs, denominators):
    from app.services.economic_review_context import VERSION, SCENARIO_GUIDANCE_VERSION, quote_diagnostics
    review = inputs.get('economic_review_context') or {}
    if review.get('version') != VERSION:
        return None
    result = dict(version=VERSION, quote_diagnostics=quote_diagnostics(inputs['subject'], denominators,
        inputs['current_prices'], review['chart_reference']))
    if inputs.get('reported_yield_review') is True:
        from app.services.economic_review_context import attach_reported_yield
        attach_reported_yield(result['quote_diagnostics'], denominators,
                              include_filing_ttm='denominator_review' in inputs)
    if review.get('scenario_guidance_version') == SCENARIO_GUIDANCE_VERSION:
        result['scenario_guidance_version'] = SCENARIO_GUIDANCE_VERSION
    return result


def _typed(inputs):
    _verify(inputs)
    return dict(subject=Subject.model_validate(inputs['subject']),
        denominators=[Denominator.model_validate(r) for r in inputs['denominators']],
        evidence=[Evidence.model_validate(r) for r in inputs['evidence']],
        include_reported_eps=multi_source(inputs),
        include_eps_factors=(multi_source(inputs) and inputs.get('assumption_stage') == 'BUSINESS_CORE'
                             and inputs.get('eps_factor_version') == EPS_FACTOR_VERSION))


def schema(inputs):
    typed = _typed(inputs)
    return proposal_schema(typed['subject'], typed['denominators'],
                           include_reported_eps=typed['include_reported_eps'],
                           include_eps_factors=typed['include_eps_factors'],
                           strict_business_basis_refs=inputs.get('proposal_reference_version') == PROPOSAL_REFERENCE_VERSION)


def review_schema(inputs):
    """One keyed decision per eligible method; source-unavailable is code-owned.

    A proposal and its nonproposal explanation are mutually exclusive. There
    is no duplicated model-generated status/ID list to reconcile later.
    """
    typed = _typed(inputs)
    proposals = proposal_schema(typed['subject'], typed['denominators'],
        include_reported_eps=typed['include_reported_eps'],
        include_eps_factors=typed['include_eps_factors'],
        strict_business_basis_refs=inputs.get('proposal_reference_version') == PROPOSAL_REFERENCE_VERSION)['items'].get('anyOf', [])
    props = {}
    for method in method_ids(inputs):
        branches = [row for row in proposals if row['properties']['method_id']['const'] == method]
        if not branches:
            continue
        refs = sorted({r.ref_id for r in typed['evidence']} |
                      {row['properties']['denominator_ref']['const'] for row in branches})
        declined = dict(type='object', properties=dict(
            reason_code={'type': 'string', 'enum': ['NOT_SUITABLE', 'INSUFFICIENT_EVIDENCE']},
            rationale={'type': 'string', 'minLength': 1, 'maxLength': 320},
            evidence_refs={'type': 'array', 'maxItems': min(8, len(refs)),
                           'items': {'type': 'string', 'enum': refs}}),
            required=['reason_code', 'rationale', 'evidence_refs'], additionalProperties=False)
        props[method] = {'anyOf': [
            dict(type='object', properties={'proposal': {'anyOf': branches}},
                 required=['proposal'], additionalProperties=False),
            dict(type='object', properties={'not_proposed': declined},
                 required=['not_proposed'], additionalProperties=False)]}
    return dict(type='object', properties=props, required=list(props), additionalProperties=False)


def compile_review_bundle(inputs, raw_reviews, *, accepted_b, context):
    """Normalize a new B review once, retaining the unchanged model response."""
    from jsonschema import Draft202012Validator
    from app.services.detailed_stock_message_service import _safe_prose
    if inputs.get('method_review_version') != REVIEW_VERSION:
        raise ValueError('valuation_method_review_version_mismatch')
    Draft202012Validator(review_schema(inputs)).validate(raw_reviews)
    # Persisted JSON sorts object keys. Proposal order must not depend on the
    # provider's object order when an accepted bundle is replayed later.
    proposals = [deepcopy(raw_reviews[method]['proposal']) for method in sorted(raw_reviews)
                 if 'proposal' in raw_reviews[method]]
    bundle = compile_bundle(inputs, proposals, accepted_b=accepted_b, context=context)
    audit = []
    for method in inputs['methods']:
        name = method['method_id']
        if name not in method_ids(inputs):
            continue
        raw = raw_reviews.get(name)
        if raw is None:
            audit.append(dict(method_id=name, state='SOURCE_UNAVAILABLE', reasons=method['reasons']))
        elif 'not_proposed' in raw:
            decline = raw['not_proposed']
            refs = decline['evidence_refs']
            if len(refs) != len(set(refs)):
                raise ValueError('valuation_method_decline_duplicate_evidence')
            _safe_prose(decline['rationale'], refs)
            audit.append(dict(method_id=name, state=decline['reason_code'], rationale=decline['rationale'],
                              evidence_refs=list(refs)))
        else:
            excluded = [row['reason'] for row in bundle['catalog']['excluded'] if row['method_id'] == name]
            audit.append(dict(method_id=name, state='PROPOSAL_EXCLUDED' if excluded else 'PROPOSAL_COMPILED',
                              reasons=excluded))
    bundle = {key: value for key, value in bundle.items() if key != 'receipt_sha256'}
    bundle.update(method_review_version=REVIEW_VERSION, raw_method_reviews=deepcopy(raw_reviews),
                  method_review_audit=audit)
    return _seal(bundle)


def compile_bundle(inputs, raw_proposals, *, accepted_b, context):
    typed = _typed(inputs)
    proposals = [Proposal.model_validate(p) for p in raw_proposals]
    catalog = compile_method_catalog(**typed, proposals=proposals, isolate_duplicate_methods=True)
    return _seal(dict(contract=CONTRACT, inputs=inputs, proposals=deepcopy(raw_proposals), catalog=catalog,
        accepted_b_sha256=digest(accepted_b), context_sha256=digest(context),
        source_generation=typed['subject'].source_generation, ticker=typed['subject'].ticker))


def verify_bundle(bundle, *, authority=None):
    _verify(bundle)
    if bundle['contract'] != CONTRACT:
        raise ValueError('valuation_method_owner_contract')
    typed = _typed(bundle['inputs'])
    rebuilt = compile_method_catalog(**typed, proposals=[Proposal.model_validate(r) for r in bundle['proposals']],
                                     isolate_duplicate_methods=True)
    if (rebuilt != bundle['catalog'] or bundle['ticker'] != typed['subject'].ticker
            or bundle['source_generation'] != typed['subject'].source_generation):
        raise ValueError('valuation_method_catalog_changed')
    if bundle.get('method_review_version') == REVIEW_VERSION:
        # Recompute only the review projection; the existing numeric owner is
        # revalidated above and remains the only scenario calculator.
        reviewed = compile_review_bundle(bundle['inputs'], bundle['raw_method_reviews'],
            accepted_b=None, context=None)
        if (reviewed['proposals'] != bundle['proposals']
                or reviewed['method_review_audit'] != bundle['method_review_audit']):
            raise ValueError('valuation_method_review_projection_changed')
    adapter = bundle.get('context_adapter')
    if adapter is not None:
        _verify(adapter)
        from app.services.completed_price_state import require_runtime
        state = require_runtime(adapter['price_state'])
        if (state.state == 'AVAILABLE' or adapter['kind'] != 'TYPED_UNAVAILABLE_PRICE_MAPPING_ONLY'
                or adapter['source_view_sha256'] != bundle['inputs']['source_view_sha256']
                or adapter['original_context_sha256'] != bundle['original_context_sha256']
                or adapter['adapted_context_sha256'] != bundle['context_sha256']
                or (state.ticker, state.security_id, state.source_generation, state.target_session)
                != (typed['subject'].ticker, typed['subject'].security_id,
                    typed['subject'].source_generation, typed['subject'].completed_session)):
            raise ValueError('valuation_method_context_adapter_changed')
    if authority is not None and (bundle['accepted_b_sha256'] != authority['accepted_b']
                                  or bundle['context_sha256'] != authority['context']):
        raise ValueError('valuation_method_accepted_b_or_context_changed')
    return typed


def bind_request_context(bundle, context, valuation_view):
    """Bind the existing typed missing-price adapter, with no new price authority."""
    verify_bundle(bundle)
    if bundle['context_sha256'] == digest(context):
        return deepcopy(bundle)
    from app.services.unavailable_price_valuation import parse_view
    view = parse_view(valuation_view)
    if view.price is not None or digest(view.model_dump(mode='json')) != bundle['inputs']['source_view_sha256']:
        raise ValueError('valuation_method_context_changed')
    state = view.price_state
    expected = dict(value=None, currency=view.currency, basis=view.price_basis, as_of=None,
        ref_id=None, price_state_ref=state.receipt_sha256, availability=state.state)
    original = dict(context, current_price=None)
    if context.get('current_price') != expected or digest(original) != bundle['context_sha256']:
        raise ValueError('valuation_method_context_adapter_scope')
    adapted = {k:deepcopy(v) for k,v in bundle.items() if k != 'receipt_sha256'}
    adapted['original_context_sha256'] = bundle['context_sha256']
    adapted['context_sha256'] = digest(context)
    adapted['context_adapter'] = _seal(dict(kind='TYPED_UNAVAILABLE_PRICE_MAPPING_ONLY',
        original_context_sha256=bundle['context_sha256'], adapted_context_sha256=digest(context),
        source_view_sha256=bundle['inputs']['source_view_sha256'], price_state=state.model_dump(mode='json')))
    return _seal(adapted)


def visible_observation_aliases(model_input):
    '''One exact, non-ambiguous observation per ref in the consumer's own view.'''
    rows = (model_input.get('economic_context') or {}).get('observations', ())
    by_ref = {}
    for row in rows:
        if ref := row.get('ref_id'):
            by_ref[ref] = row if ref not in by_ref else None
    return {'source-business:' + digest(row): ref for ref, row in by_ref.items() if row}


def _b2_catalog(bundle, model_input):
    """Apply the existing B2 exact source restrictions to each independent method."""
    typed = verify_bundle(bundle, authority=model_input['authority_digests'])
    claims = {r['claim_ref'] for r in model_input.get('business_context', ())}
    claims.update(r['claim_ref'] for r in model_input.get('active_risk_context', ()))
    observations = {r['ref_id'] for r in model_input.get('economic_context', {}).get('observations', ())}
    descriptions = {r['ref_id']: r for r in bundle['inputs']['business_descriptions']}
    integrated_source = (bundle['inputs'].get('assumption_stage') == 'BUSINESS_CORE'
        and bundle['inputs'].get('source_business_evidence_version') == 'business-source-observations-v1')
    exact = integrated_source and bundle['inputs'].get('eps_factor_version') == EPS_FACTOR_VERSION
    aliases = visible_observation_aliases(model_input) if exact else {}

    def visible(row):
        ref = row.ref_id
        if exact and ref.startswith('source-business:'):
            return (ref in aliases and ref in descriptions
                    and descriptions[ref]['source_refs'] == [aliases[ref]])
        return ref in claims or (
            (ref.startswith('economic-assessment:') or integrated_source and ref.startswith('source-business:'))
            and ref in descriptions and set(descriptions[ref]['source_refs']) <= observations)

    typed['evidence'] = [row for row in typed['evidence'] if visible(row)]
    blocked = {ref for row in model_input.get('typed_current_blockers', ())
               for ref in row.get('affected_metric_refs', ())}
    typed['denominators'] = [row for row in typed['denominators']
        if not (set(row.evidence_refs) | {row.ref_id}) & blocked]
    catalog = compile_method_catalog(**typed,
        proposals=[Proposal.model_validate(r) for r in bundle['proposals']], isolate_duplicate_methods=True)
    return typed, catalog


def _visible_review_audit(bundle, typed, catalog):
    """Apply B2's existing evidence restrictions to explanatory review text too."""
    available = {row.ref_id for row in (*typed['evidence'], *typed['denominators'])}
    rows = []
    for raw in bundle.get('method_review_audit', ()):
        row = deepcopy(raw)
        if not set(row.get('evidence_refs', ())) <= available:
            row = dict(method_id=row['method_id'], state='REVIEW_SOURCE_RESTRICTED',
                       reasons=['SOURCE_USE_RESTRICTED'])
        elif row['state'] == 'PROPOSAL_COMPILED':
            excluded = [r['reason'] for r in catalog['excluded'] if r['method_id'] == row['method_id']]
            if excluded:
                row.update(state='PROPOSAL_EXCLUDED', reasons=excluded)
        rows.append(row)
    return rows


def _visible_economic_review(bundle, typed, catalog, model_input=None):
    from app.services.economic_review_context import assumption_diagnostics, multiple_stress
    review = _quote_review(bundle['inputs'], [r.model_dump(mode='json') for r in typed['denominators']])
    if review is None:
        return None
    rows = review['quote_diagnostics']
    quotes = {r['denominator_ref']: r for r in rows}
    scenarios = []
    for candidate in catalog['candidates']:
        result = assumption_diagnostics(candidate, quotes.get(candidate['denominator']['ref_id'], {}))
        if result is None and bundle['inputs'].get('multiple_stress_review') is True:
            result = multiple_stress(candidate, quotes.get(candidate['denominator']['ref_id'], {}))
        if result is not None:
            scenarios.append(result)
    result = dict(version=review['version'], quote_diagnostics=rows, assumption_diagnostics=scenarios)
    if 'denominator_review' in bundle['inputs']:
        result['denominator_review'] = denominator_review(bundle['inputs'],
            [d.model_dump(mode='json') for d in typed['denominators']], business_only=False)
    if bundle['inputs'].get('following_eps') and any(d.kind == 'FY1_EPS' for d in typed['denominators']):
        result['following_eps'] = deepcopy(bundle['inputs']['following_eps'])
    if 'scenario_guidance_version' in review:
        result['scenario_guidance_version'] = review['scenario_guidance_version']
    from app.services.valuation_price_implications import EXPECTATION_VERSION, price_expectations
    if bundle['inputs'].get('price_implication_review') == EXPECTATION_VERSION:
        eligible = {ref for method in bundle['inputs']['methods']
                    if method.get('state') == 'PROPOSAL_REVIEW_REQUIRED'
                    for ref in method['denominator_refs']}
        expectations = price_expectations(bundle['inputs']['subject'],
            [d.model_dump(mode='json') for d in typed['denominators']], eligible, rows,
            following_eps=result.get('following_eps'),
            provider_facts=(model_input or {}).get('qualified_usable_valuation_facts'),
            forward_multiple_only=result.get('denominator_review', {}).get(
                'forward_multiple_without_estimate', False))
        if expectations is not None:
            result['price_implications'] = expectations
    return result


def attach_semantic(model_input, bundle):
    verify_bundle(bundle, authority=model_input['authority_digests'])
    if (bundle['ticker'], bundle['source_generation'], bundle['inputs']['subject']['security_id']) != (
            model_input['ticker'], model_input['source_generation'], model_input['security_id']):
        raise ValueError('valuation_method_b2_subject_changed')
    model_input['valuation_method_owner'] = deepcopy(bundle)
    typed, catalog = _b2_catalog(bundle, model_input)
    model_input['valuation_method_catalog'] = catalog
    if bundle.get('method_review_version') == REVIEW_VERSION:
        catalog['method_review_audit'] = _visible_review_audit(bundle, typed, catalog)
    if (review := _visible_economic_review(bundle, typed, catalog, model_input)) is not None:
        catalog['economic_review_diagnostics'] = review
    model_input['prompt_version'] += '-economic-method-v1'
    model_input['schema_version'] += '-economic-method-v1'


def verify_semantic(model_input):
    bundle = model_input['valuation_method_owner']
    typed, catalog = _b2_catalog(bundle, model_input)
    if bundle.get('method_review_version') == REVIEW_VERSION:
        catalog['method_review_audit'] = _visible_review_audit(bundle, typed, catalog)
    if (review := _visible_economic_review(bundle, typed, catalog, model_input)) is not None:
        catalog['economic_review_diagnostics'] = review
    if model_input['valuation_method_catalog'] != catalog:
        raise ValueError('valuation_method_visible_catalog_changed')
    return typed


def accept_selection(selection, model_input):
    typed = verify_semantic(model_input)
    bundle = model_input['valuation_method_owner']
    selected = Selection.model_validate(selection)
    catalog = {k: v for k, v in model_input['valuation_method_catalog'].items() if k not in ('method_review_audit', 'economic_review_diagnostics')}
    candidate = next((r for r in catalog['candidates'] if r['candidate_id'] == selected.candidate_id), None)
    quote = (bundle['inputs']['current_prices'].get(candidate['denominator']['ref_id']) if candidate else None)
    result = accept_method_selection(selected, catalog,
        expected_catalog_sha256=catalog['catalog_sha256'],
        proposals=[Proposal.model_validate(r) for r in bundle['proposals']],
        current_price=MarketPrice.model_validate(quote) if quote else None,
        isolate_duplicate_methods=True, **typed)
    result.update(production_authorized=True, owner_receipt_sha256=bundle['receipt_sha256'],
        catalog_sha256=catalog['catalog_sha256'],
        candidate=deepcopy(candidate) if result['prices'] else None,
        selection=selected.model_dump(mode='json'), action_authority=False)
    if typed['include_eps_factors']:
        result['eps_factor_version'] = EPS_FACTOR_VERSION
    if multi_source(bundle['inputs']):
        result['valuation_source_policy'] = MULTI_SOURCE_POLICY
    if bundle.get('method_review_version') == REVIEW_VERSION:
        result['method_review_audit'] = deepcopy(model_input['valuation_method_catalog']['method_review_audit'])
    review = model_input['valuation_method_catalog'].get('economic_review_diagnostics')
    if review is not None:
        different = {r['denominator_ref'] for r in review['quote_diagnostics']
                     if r['chart_relationship'] == 'DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED' or 'reported_yield_pct' in r}
        result['economic_review_context'] = dict(version=review['version'],
            quote_diagnostics=deepcopy(review['quote_diagnostics']),
            basis_evidence_refs=sorted({ref for r in typed['denominators'] if r.ref_id in different
                                        for ref in r.evidence_refs}),
            assumption_diagnostics=[deepcopy(r) for r in review['assumption_diagnostics']
                                    if result['candidate'] and r['candidate_id'] == selected.candidate_id])
        for key in ('following_eps', 'denominator_review'):
            if key in review:
                result['economic_review_context'][key] = deepcopy(review[key])
        # V2 is verified with the semantic input, then retained regardless of
        # optional independent value selection. V1 stays on its original path.
        from app.services.valuation_price_implications import EXPECTATION_VERSION
        if bundle['inputs'].get('price_implication_review') == EXPECTATION_VERSION:
            if 'price_implications' in review:
                expectations = deepcopy(review['price_implications'])
                result['economic_review_context']['price_implications'] = expectations
                refs = {ref for row in (*expectations['rows'], *expectations['provider_rows'])
                        for ref in row['evidence_refs']}
                result['economic_review_context']['basis_evidence_refs'] = sorted(
                    set(result['economic_review_context']['basis_evidence_refs']) | refs)
        # Earlier BUSINESS_CORE inputs keep their sealed V1 arithmetic.
        elif result['candidate'] is None:
            from app.services.valuation_price_implications import VERSION, price_implications
            if bundle['inputs'].get('price_implication_review') == VERSION:
                eligible = {ref for method in bundle['inputs']['methods']
                            if method.get('state') == 'PROPOSAL_REVIEW_REQUIRED'
                            for ref in method['denominator_refs']}
                rows = price_implications(bundle['inputs']['subject'],
                    [d.model_dump(mode='json') for d in typed['denominators']],
                    eligible, review['quote_diagnostics'])
                if rows:
                    result['economic_review_context']['price_implications'] = dict(
                        version=VERSION, price_target_authority=False, rows=rows)
    return result


def projection(context, output):
    if 'valuation_method_owner' not in context:
        return None
    value = accept_selection(output['method_scenario_review'], context)
    from app.services.economic_entry_review import owned_presentation
    if (review := owned_presentation(context, value)) is not None:
        value['post_selection_review'] = review
    return value


_METHOD_REASON_LABELS = {
    'valuation_eps_factor_not_permitted': '해당 방법·기간·분모에는 조건부 EPS 계수를 사용할 수 없음',
    'valuation_eps_factor_explanation_missing': '조건부 EPS 적용 근거 미제시',
    'valuation_scenario_order_mismatch': '하단·기준·상단 산출가격 순서 불일치',
    'INPUT_MISSING': '분모 원천 자료 미확보',
    'NONPOSITIVE_METHOD_DENOMINATOR': '양의 주당 기준값 조건 미충족',
    'DENOMINATOR_AVAILABLE_AFTER_CUTOFF': '분석 기준시각 이후 자료',
    'METHOD_DENOMINATOR_KIND_MISMATCH': '이 방법의 분모 유형과 불일치',
    'ISSUER_SECURITY_CURRENCY_OR_SHARE_BASIS_MISMATCH': '발행사·증권·통화·주식 기준 일치 미확인',
    'valuation_economic_assumptions_incompatible': '요구수익률·성장률·수익 또는 배당 가정이 산식 조건을 충족하지 않음',
    'valuation_explained_method_requires_drivers_counterevidence_and_invalidators': '사업 동인·반대 근거·무효 조건의 검증 미충족',
    'DUPLICATE_METHOD_PROPOSALS': '같은 방법의 제안이 중복되어 단일 제안 미확정',
    'SOURCE_USE_RESTRICTED': '기존 근거 사용 범위 제한',
    'valuation_business_judgment_requires_boundary_rationales': '하단·기준·상단 배수별 사업 근거 미제시',
    'valuation_method_invalidator_length_exceeded': '새 방법 제안의 무효 조건 설명 길이 초과',
    'valuation_business_judgment_boundary_rationale_length_exceeded': '새 방법 제안의 배수별 설명 길이 초과',
    'valuation_reported_eps_economic_mechanism_unsupported': '보고 이익을 FY1 배당 산식에 직접 대입할 수 없음',
}


def _denominator_label(candidate):
    denominator = candidate['denominator']
    source = denominator.get('source_context') or {}
    provider = {'finnhub': 'Finnhub', 'kiwoom': 'Kiwoom'}.get(source.get('provider'))
    if candidate['method_id'] == FY1:
        label = 'FY1 EPS'
    elif candidate['method_id'] == EARNINGS:
        period = source.get('period_basis')
        label = ('TTM EPS' if period in ('TTM', 'PROVIDER_TTM') else
                 '연간 보고 EPS' if period == 'ANNUAL' else '기간 미상 보고 EPS')
    else:
        label = 'BPS' if provider else '공시 BPS'
    return (provider + ' ' if provider else '') + label


def _method_outcome_lines(value):
    from app.services.investor_display import reason_label

    result = []
    labels = {FY1: 'FY1 이익법', BOOK: '장부가법', EARNINGS: '보고 이익법'}
    selected = (value.get('candidate') or {}).get('method_id')
    for item in value['method_review_audit']:
        method, state = item['method_id'], item['state']
        if method == selected:
            continue
        if state == 'PROPOSAL_COMPILED':
            text = '계산을 통과한 후보가 있으나 이 방법의 가치 범위나 선호가격을 채택하지 않음'
        elif state in ('NOT_SUITABLE', 'INSUFFICIENT_EVIDENCE'):
            reason = '방법 부적합' if state == 'NOT_SUITABLE' else '대표성 또는 가정 근거 부족'
            text = f"모델 미제안 ({reason}) · {item['rationale']}"
        elif state in ('SOURCE_UNAVAILABLE', 'PROPOSAL_EXCLUDED', 'REVIEW_SOURCE_RESTRICTED'):
            text = {'SOURCE_UNAVAILABLE': '적격 주당 분모 미확보',
                    'PROPOSAL_EXCLUDED': '제안이 계산·근거 검증에서 제외됨',
                    'REVIEW_SOURCE_RESTRICTED': '검토 설명의 근거 사용 제한'}[state]
            reasons = [_METHOD_REASON_LABELS[code] if code in _METHOD_REASON_LABELS else reason_label(code)
                       for code in item.get('reasons', ())]
            if reasons:
                text += ' · ' + ' / '.join(dict.fromkeys(reasons))
        else:
            continue
        result.append(f'{labels[method]}: {text}')
    return result


def _selected_stress(value):
    candidate = value.get('candidate')
    if (not candidate or not value.get('method_review_audit')
            or value.get('state') not in ('VALUE_RANGE_ONLY', 'CONDITIONAL_PREFERRED')
            or value['comparison']['state'] != 'CURRENT_PRICE_COMPARISON_QUALIFIED'):
        return None
    diagnostics = value.get('economic_review_context', {})
    for row in diagnostics.get('assumption_diagnostics', ()):
        if ('fixed_multiple_change_pct' in row and row['candidate_id'] == candidate['candidate_id']
                and row['denominator_ref'] == candidate['denominator']['ref_id']):
            quote = next((q for q in diagnostics['quote_diagnostics']
                          if q['denominator_ref'] == row['denominator_ref']), {})
            from app.services.economic_review_context import multiple_stress
            if row != multiple_stress(candidate, quote):
                raise ValueError('fixed_multiple_diagnostic_mismatch')
            return row['fixed_multiple_change_pct']


def _denominator_lines(review):
    if not review:
        return []
    lines = []
    if review['depositary']:
        if not (review['earnings'] or review['book'] or review['direct_fy1']):
            lines.append('예탁증권 기준 주당가치 미확정 · 원주와의 교환 비율만으로 이익·자본 귀속과 거래통화 환산을 확정할 수 없습니다.')
    else:
        for metric, label in [('PER', '공시 EPS'), ('PBR', '공시 BPS')]:
            reasons = review['filing_limits'].get(metric, ())
            if reasons:
                lines.append(label + ' 제한 · ' + ' / '.join(_FILING_LIMITATIONS[c] for c in reasons))
        for metric in review.get('nonpositive_provider_metrics', ()):
            label = 'EPS' if metric == 'PER' else 'BPS'
            lines.append(f'공급자 {label}가 양수가 아니어서 해당 값으로 배수를 적용할 수 없습니다.')
        earnings = review['earnings']
        if 'PROVIDER_TTM' in earnings:
            if 'FILING_ANNUAL' in earnings:
                lines.append('공시 연간 EPS와 공급자 TTM EPS는 기준 기간이 다를 수 있어 별도로 검토합니다.')
            elif 'FILING_TTM' in earnings:
                lines.append('공시 TTM EPS와 공급자 TTM EPS의 산정 기준은 다를 수 있습니다.')
            else:
                lines.append('공급자 TTM EPS는 조건부 검토용입니다. 이 평가에는 공시로 검증한 연간·연속 분기 EPS가 연결되지 않았습니다.')
        if any('PROVIDER_SENSITIVITY_ONLY' in review[k] for k in ('earnings', 'book')):
            lines.append('기간이 확인되지 않은 공급자 주당값은 민감도 비교에만 사용합니다.')
    if review['forward_multiple_without_estimate']:
        lines.append('공급자 예상 PER는 배수 관측입니다. 적격 FY1 EPS가 없어 예상 이익을 역산하지 않았습니다.')
    if review['own_ohlc_rejected']:
        lines.append('완료장 일봉의 시가·고가·저가·종가 정합성 검증 실패로 종가 비교를 보류했습니다. 독립 가치 산출 가능 여부는 별도로 판단합니다.')
    return lines


def presentation_lines(value, *, compact=False, explain_outcome=False):
    if value is None:
        return []
    candidate = value['candidate']
    diagnostics = value.get('economic_review_context', {}).get('quote_diagnostics', ())
    source_review = value.get('economic_review_context', {}).get('denominator_review')
    basis_lines = _denominator_lines(source_review) if not compact else []
    if not compact:
        for q in diagnostics:
            if 'reported_yield_pct' in q:
                source = '공급자 보고' if q['reported_period'] == 'PROVIDER_TTM' else '공시 기준'
                basis_lines.append(f"{source} 최근 12개월 EPS ÷ 가치평가 종가 · 이익수익률 {q['reported_yield_pct']:.2f}%. "
                                   "이익의 지속성과 현금 전환을 따로 확인해야 합니다. 배당률·예상수익률로 사용할 수 없습니다.")
    for row in value.get('economic_review_context', {}).get('assumption_diagnostics', ()):
        if row.get('growth_funding_question') == 'FULL_PAYOUT_POSITIVE_GROWTH_REQUIRES_SEPARATE_SUPPORT' and not compact:
            basis_lines.append('모델 가정 점검 · 전액 배당 가정과 양의 성장률은 별도의 성장 재원 근거가 필요합니다.')
        if row.get('exceeds_one') and row.get('implied_parameter') == 'PAYOUT_FRACTION' and not compact:
            basis_lines.append('모델 가정 점검 · 기준 요구수익률·성장률에서 현재 가치평가용 가격을 설명하려면 '
                '추정 이익 전액을 초과하는 배당 가정이 필요합니다. 실제 배당 예측은 아닙니다.')
    if not compact and any(r['chart_relationship'] == 'DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED' for r in diagnostics):
        basis_lines.append('가격 기준 제한 · 가치평가용 적격 종가와 차트 가격이 다릅니다. '
            '세션·조정 기준 동등성은 이 진단으로 확인되지 않으므로 이 수치만으로 직접 결합할 수 없습니다.')
    if not compact and (next_eps := value.get('economic_review_context', {}).get('following_eps')):
        from decimal import Decimal
        basis_lines.append(f"KIS 단일 증권사 추정({next_eps['estdate']}) · FY2 {next_eps['period']} "
                           f"EPS {Decimal(next_eps['value']):,f}원. 전망 비교용이며 시장 합의치나 "
                           "정상화 이익, 채택한 평가 분모가 아닙니다.")
    if not compact and (changes := _selected_stress(value)):
        metric = 'BPS' if candidate['method_id'] == BOOK else 'EPS'
        change = ' / '.join(f'{changes[k]:+.2f}%' for k in ('low', 'base', 'high'))
        basis_lines.append(f'하단·기준·상단 배수를 각각 고정할 때 가치평가용 종가와 같아지는 '
                           f'{metric} 변화율(위 분모 대비) {change}. 실적 전망이나 매매 기준은 아닙니다.')
    if not compact:
        from app.services.valuation_price_implications import EXPECTATION_VERSION, implication_lines
        if (candidate is None or value.get('economic_review_context', {}).get(
                'price_implications', {}).get('version') == EXPECTATION_VERSION):
            basis_lines.extend(implication_lines(value))
    if candidate is None:
        if not value.get('method_review_audit'):
            return ['독립 가치 시나리오 미선택 · 근거·가정 적합성 검토 보류']
        lines = ['독립 가치 시나리오 미선택 · ' + value['selection']['rationale']]
        if compact and source_review:
            if source_review['depositary'] and not (source_review['earnings'] or source_review['book']
                                                    or source_review['direct_fy1']):
                lines[0] += ' · 예탁증권 주당 기준 미확정'
            if source_review['own_ohlc_rejected']:
                lines[0] += ' · 일봉 정합성 오류로 종가 비교 보류'
        if explain_outcome and not compact:
            return lines + _method_outcome_lines(value) + basis_lines
        if not compact:
            labels = {FY1: 'FY1 EPS', BOOK: 'BPS' if value.get('valuation_source_policy') else '공시 BPS',
                      EARNINGS: '보고 EPS'}
            for row in value['method_review_audit']:
                if row['state'] in ('NOT_SUITABLE', 'INSUFFICIENT_EVIDENCE'):
                    label = '방법 부적합' if row['state'] == 'NOT_SUITABLE' else '가정 근거 부족'
                    lines.append(f"{labels[row['method_id']]} {label}: {row['rationale']}")
                elif row['state'] == 'SOURCE_UNAVAILABLE':
                    lines.append(f"{labels[row['method_id']]}: 이 방법에 적격인 주당 분모 미확보")
                elif row['state'] == 'PROPOSAL_EXCLUDED':
                    lines.append(f"{labels[row['method_id']]}: 제안의 근거·가정 검증 미통과")
                elif row['state'] == 'REVIEW_SOURCE_RESTRICTED':
                    lines.append(f"{labels[row['method_id']]}: 허용된 근거 범위에서 설명 재검토 필요")
        return lines + basis_lines
    from app.services.price_structure_v3_renderer_service import _price_display
    currency = candidate['subject']['currency']
    def price(v):
        return _price_display(v, currency)
    method = _denominator_label(candidate)
    state = value['state']
    label = '민감도' if state == 'SENSITIVITY_ONLY' else '조건부 가치 범위'
    low, base, high = (value['prices'][k] for k in ('low','base','high'))
    line = f'{method} {label}: {price(low)}–{price(high)}'
    revised = value.get('eps_factor_version') == EPS_FACTOR_VERSION
    if state == 'CONDITIONAL_PREFERRED':
        if revised:
            side = {'low': '하단', 'base': '기준', 'high': '상단'}[value['selection']['boundary']]
            line += f" · 경제적 선호 상한({side}) {price(value['preferred_value'])}"
        else:
            line += f" · {price(value['preferred_value'])} 이하 선호 검토"
    else:
        line += ' · 선호가 미선택'
    factors = candidate['assumptions'].get('eps_factors')
    line += ' (조건부 EPS 계수와 배수는 모델 가정)' if factors else ' (모델 가정)'
    if value['comparison']['state'] != 'CURRENT_PRICE_COMPARISON_QUALIFIED':
        line += ' · 현재가 비교 보류'
    if compact:
        return [line]
    denominator = candidate['denominator']
    source = denominator.get('source_context') or {}
    detail = [f"기준: {denominator['period']} {method} · {candidate['calculation']['formula']}"]
    if value.get('method_review_audit'):
        date_label = ('공급자료 수집일' if source.get('observed_on_basis') == 'PROVIDER_RETRIEVAL_DATE'
                      else '공시/추정 기준일')
        detail.append(f"주당 기준값: {price(denominator['value'])} · {date_label} {denominator['observed_on']}")
        if source.get('official_reproof') is False:
            detail.append('공급자 직접 제공 수치를 사용했습니다. 공식 공시 분모 검증 결과와는 별도이며, '
                '회계 기준일 미표시와 보고 이익·자본의 대표성은 조건으로 남습니다.')
        labels = dict(required_return='요구수익률', sustainable_growth='지속 성장률',
                      sustainable_roe='지속 ROE', payout_fraction='배당성향', value='배수')
        names = dict(low='하단', base='기준', high='상단')
        if factors:
            detail.append('원래 주당 기준값에 적용한 이익 가정 · ' + factors['rationale'])
        scenarios = candidate['assumptions']['scenarios']
        for boundary in (names if factors else scenarios):
            assumptions = scenarios[boundary]
            parts = []
            if factors:
                parts.extend([f"EPS 적용계수 {factors[boundary]:g}배",
                              f"조건부 EPS {price(candidate['calculation']['conditional_eps'][boundary])}"])
            for field, amount in assumptions.items():
                if field == 'unit':
                    continue
                numeric = amount if assumptions['unit'] == 'MULTIPLE_X' else amount * 100
                unit = '배' if assumptions['unit'] == 'MULTIPLE_X' else '%'
                parts.append(f'{labels[field]} {numeric:.2f}{unit}')
            detail.append(f"모델 가정({names[boundary]}): " + ' · '.join(parts))
            boundary_reason = candidate['assumptions'].get('boundary_rationales', {}).get(boundary)
            if boundary_reason:
                title = '이익과 배수 근거' if factors else '배수 근거'
                detail.append(f"{title}({names[boundary]}): {boundary_reason}")
        detail.append(f"가정별 산출값: {price(low)} / {price(base)} / {price(high)}")
    from app.services.economic_entry_review import owned_presentation_lines
    if explain_outcome:
        origin = {'REPORTED_ESTIMATE': '공개 추정치', 'DERIVED_VERIFIED_VALUE': '공시 근거로 검증한 산출치',
                  'REPORTED_VALUE': '공시 보고치', 'PROVIDER_REPORTED_VALUE': '공급자 직접 제공값'}[denominator['origin']]
        detail.append(f"분모 출처: {origin} · {candidate['subject']['currency']} / {candidate['subject']['share_class']}")
        if candidate['rationale'] != value['selection']['rationale']:
            detail.append('방법 가정의 근거와 반대 검토: ' + candidate['rationale'])
        detail.extend(_method_outcome_lines(value))
    selection_label = '채택 근거: '
    if revised:
        selection_label = {'CONDITIONAL_PREFERRED': '해당 경계를 선호하는 이유 · ',
                           'VALUE_RANGE_ONLY': '범위만 채택한 이유와 재검토 조건 · ',
                           'SENSITIVITY_ONLY': '민감도만 제시하는 이유 · '}[state]
    return [line, *detail, *basis_lines, *owned_presentation_lines(value),
        selection_label + value['selection']['rationale'],
        *(['가정 무효 조건: ' + '; '.join(candidate['invalidators'])] if candidate['invalidators'] else []),
        '현재가·기술 조건·사업 위험은 별도 판단하며 즉시 매수 권한은 부여하지 않습니다.']


def numeric_registry(value):
    candidate = value.get('candidate')
    context_keys = []
    for q in value.get('economic_review_context', {}).get('quote_diagnostics', ()):
        if 'reported_yield_pct' in q:
            context_keys.append(dict(key='reported-yield:' + q['denominator_ref'],
                value=q['reported_yield_pct'], unit='%', value_kind='DERIVED', registered=True,
                input_kind='TTM_REPORTED_AND_QUALIFIED_CLOSE', formula='100 * reported TTM EPS / qualified economic close',
                denominator_ref=q['denominator_ref'], owner_receipt_sha256=value['owner_receipt_sha256']))
    if nxt := value.get('economic_review_context', {}).get('following_eps'):
        context_keys.append(dict(key='kis-following-eps:' + nxt['fy1_receipt_sha256'],
            value=float(nxt['value']), unit='KRW_PER_SHARE', value_kind='REPORTED_ESTIMATE',
            registered=True, input_kind='KIS_HOUSE_RESEARCH_NOT_CONSENSUS',
            period=nxt['period'], observed_on=nxt['estdate'], owner_receipt_sha256=value['owner_receipt_sha256']))
    from app.services.valuation_price_implications import implication_registry
    context_keys += implication_registry(value)
    if candidate is None:
        return context_keys
    result = context_keys + [dict(key=candidate['candidate_id'] + ':calculation.prices.' + boundary,
        value=amount, unit=candidate['subject']['currency'], value_kind='DERIVED', registered=True,
        input_kind='FACT_AND_EXPLICIT_MODEL_ASSUMPTION', formula=candidate['calculation']['formula'],
        candidate_id=candidate['candidate_id'], catalog_sha256=value['catalog_sha256'],
        owner_receipt_sha256=value['owner_receipt_sha256'])
        for boundary, amount in value['prices'].items()]
    if value.get('method_review_audit'):
        denominator = candidate['denominator']
        result.append(dict(key=candidate['candidate_id'] + ':denominator.value', value=denominator['value'],
            unit=denominator['unit'], value_kind=denominator['value_kind'], registered=True,
            input_kind=denominator['origin'], evidence_refs=denominator['evidence_refs'],
            candidate_id=candidate['candidate_id'], owner_receipt_sha256=value['owner_receipt_sha256']))
        for boundary, scenario in candidate['assumptions']['scenarios'].items():
            if factors := candidate['assumptions'].get('eps_factors'):
                binding = dict(registered=True, candidate_id=candidate['candidate_id'], boundary=boundary,
                               denominator_ref=denominator['ref_id'], owner_receipt_sha256=value['owner_receipt_sha256'],
                               catalog_sha256=value['catalog_sha256'])
                result.append(dict(key=candidate['candidate_id'] + ':assumptions.eps_factors.' + boundary,
                    value=factors[boundary], raw_value=factors[boundary], unit='x', raw_unit='MULTIPLE_X',
                    value_kind='MODEL_ASSUMPTION', input_kind='EXPLICIT_MODEL_ASSUMPTION', **binding))
                result.append(dict(key=candidate['candidate_id'] + ':calculation.conditional_eps.' + boundary,
                    value=candidate['calculation']['conditional_eps'][boundary], unit=denominator['unit'],
                    value_kind='DERIVED', input_kind='FACT_AND_EXPLICIT_MODEL_ASSUMPTION',
                    formula='owned EPS * conditional EPS factor', **binding))
            for field, amount in scenario.items():
                if field == 'unit':
                    continue
                ratio = scenario['unit'] == 'DECIMAL_FRACTION'
                result.append(dict(key=candidate['candidate_id'] + ':assumptions.' + boundary + '.' + field,
                    value=amount * 100 if ratio else amount, unit='%' if ratio else 'x',
                    value_kind='MODEL_ASSUMPTION', registered=True, input_kind='EXPLICIT_MODEL_ASSUMPTION',
                    raw_value=amount, raw_unit=scenario['unit'], candidate_id=candidate['candidate_id'],
                    owner_receipt_sha256=value['owner_receipt_sha256']))
    if changes := _selected_stress(value):
        for boundary, amount in changes.items():
            result.append(dict(key=candidate['candidate_id'] + ':fixed_multiple_change_pct.' + boundary,
                value=amount, unit='%', value_kind='DERIVED', registered=True,
                input_kind='FACT_AND_EXPLICIT_MODEL_ASSUMPTION',
                formula=('100 * (qualified economic close / (owned EPS * applied multiple) - 1)'
                         if candidate['assumptions'].get('eps_factors')
                         else '100 * (qualified economic close / candidate price - 1)'),
                denominator_ref=candidate['denominator']['ref_id'], boundary=boundary,
                candidate_id=candidate['candidate_id'], catalog_sha256=value['catalog_sha256'],
                owner_receipt_sha256=value['owner_receipt_sha256']))
    from app.services.economic_entry_review import owned_numeric_registry
    derived = owned_numeric_registry(value)
    input_keys = {v['key'] for v in result}
    if any(not set(r['input_registry_keys']) <= input_keys for r in derived):
        raise ValueError('economic_entry_presentation_input_registry_missing')
    return result + derived
