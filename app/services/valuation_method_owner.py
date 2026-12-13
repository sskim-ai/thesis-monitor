"""Source-bound B proposals and deterministic B2 valuation method ownership.

No collection or dispatch occurs here. A B proposal can introduce a labelled
assumption; it cannot introduce a denominator, source fact, or executable trade.
"""
from copy import deepcopy
from datetime import date

from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import (
    BOOK, FY1, Denominator, Evidence, MarketPrice, Proposal, Selection, Subject,
    accept_method_selection, compile_method_catalog, method_registry, proposal_schema,
)

CONTRACT = 'production-economic-method-owner-v1'
REVIEW_VERSION = 2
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
        share_basis='CURRENT_TRADED_DEPOSITARY_SHARE' if security.get('security_type') in {'adr', 'ads'}
                    else 'CURRENT_TRADED_COMMON_SHARE', currency=view.currency,
        assessment_date=assessment_date, completed_session=view.price_session, source_generation=view.run_id)


def _book(subject, view):
    scope, basis = view.denominator_scope_receipt or {}, view.security_basis_receipt
    row = (view.official_per_share or {}).get('PBR') or {}
    inventory = view.denominator_candidate_inventory
    if view.independent_filing_denominators is not None:
        from app.services.security_valuation_basis import SecurityValuationBasisReceipt
        independent = view.independent_filing_denominators
        _verify(independent)
        scope, row = independent['scope'], independent['methods'].get('PBR') or {}
        basis = SecurityValuationBasisReceipt.model_validate(independent['basis'])
        inventory = independent['inventory']
    if not row.get('qualified') or basis is None:
        return None, None
    _verify(scope)
    raw = scope.get('raw_source_projection') or {}
    selected = {r['occurrence_id']: r for r in inventory if r['selected']}
    refs = row.get('occurrence_ids') or []
    scoped = scope.get('metrics', {}).get('PBR', {})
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
    denominator = Denominator(subject=subject, ref_id='filing-bps:' + digest(row), kind='BPS',
        origin='DERIVED_VERIFIED_VALUE', value=float(row['value']), unit='CURRENCY_PER_REPORTED_COMMON_SHARE',
        period=row['period_end'], observed_on=row['publication_date'],
        owner_receipt_sha256=digest([view.model_dump(mode='json'), scope['receipt_sha256'], basis.basis_sha256]),
        evidence_refs=tuple(row['evidence_refs']))
    quote = row.get('price_basis_evidence') or {}
    comparable = (row.get('quote_basis_comparable') is True and view.price is not None
                  and quote.get('quote_session') == subject.completed_session.isoformat())
    price = MarketPrice(subject=subject, observed_on=subject.completed_session,
        status='QUALIFIED_COMPLETED_CLOSE' if comparable else 'CONFLICT' if view.price is not None else 'UNAVAILABLE',
        value=float(quote.get('numerator', view.price)) if comparable else None,
        owner_receipt_sha256=digest([row, view.price_context_sha256]))
    return denominator, price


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


def build_inputs(*, context, valuation_view, security, assessment_date, forward_view=None):
    from app.services.unavailable_price_valuation import parse_view
    from app.services.kr_forward_valuation_context import KrForwardValuationView, forward_bindings
    view = parse_view(valuation_view)
    subject = _subject(context, view, security, assessment_date)
    denominators, prices = [], {}
    book, price = _book(subject, view)
    if book is not None:
        denominators.append(book)
        prices[book.ref_id] = price.model_dump(mode='json')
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
        methods=method_registry(subject, denominators, history_status=history_status))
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
        denominators=[{k:r[k] for k in ('ref_id','kind','origin','value','unit','period','observed_on')}
                      for r in inputs['denominators']],
        evidence=[dict(ref_id=r['ref_id'], role=r['role'], source_refs=r['source_refs'])
                  for r in inputs['business_descriptions']])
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
    if review.get('scenario_guidance_version') == SCENARIO_GUIDANCE_VERSION:
        result['scenario_guidance_version'] = SCENARIO_GUIDANCE_VERSION
    return result


def _typed(inputs):
    _verify(inputs)
    return dict(subject=Subject.model_validate(inputs['subject']),
        denominators=[Denominator.model_validate(r) for r in inputs['denominators']],
        evidence=[Evidence.model_validate(r) for r in inputs['evidence']])


def schema(inputs):
    typed = _typed(inputs)
    return proposal_schema(typed['subject'], typed['denominators'])


def review_schema(inputs):
    """One keyed decision per eligible method; source-unavailable is code-owned.

    A proposal and its nonproposal explanation are mutually exclusive. There
    is no duplicated model-generated status/ID list to reconcile later.
    """
    typed = _typed(inputs)
    proposals = proposal_schema(typed['subject'], typed['denominators'])['items'].get('anyOf', [])
    props = {}
    for method in (FY1, BOOK):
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
        if name not in (FY1, BOOK):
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


def _b2_catalog(bundle, model_input):
    """Apply the existing B2 exact source restrictions to each independent method."""
    typed = verify_bundle(bundle, authority=model_input['authority_digests'])
    claims = {r['claim_ref'] for r in model_input.get('business_context', ())}
    claims.update(r['claim_ref'] for r in model_input.get('active_risk_context', ()))
    observations = {r['ref_id'] for r in model_input.get('economic_context', {}).get('observations', ())}
    descriptions = {r['ref_id']: r for r in bundle['inputs']['business_descriptions']}
    integrated_source = (bundle['inputs'].get('assumption_stage') == 'BUSINESS_CORE'
        and bundle['inputs'].get('source_business_evidence_version') == 'business-source-observations-v1')
    typed['evidence'] = [row for row in typed['evidence'] if row.ref_id in claims or (
        (row.ref_id.startswith('economic-assessment:')
         or integrated_source and row.ref_id.startswith('source-business:'))
        and row.ref_id in descriptions and set(descriptions[row.ref_id]['source_refs']) <= observations)]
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


def _visible_economic_review(bundle, typed, catalog):
    from app.services.economic_review_context import assumption_diagnostics
    review = _quote_review(bundle['inputs'], [r.model_dump(mode='json') for r in typed['denominators']])
    if review is None:
        return None
    rows = review['quote_diagnostics']
    quotes = {r['denominator_ref']: r for r in rows}
    scenarios = []
    for candidate in catalog['candidates']:
        result = assumption_diagnostics(candidate, quotes.get(candidate['denominator']['ref_id'], {}))
        if result is not None:
            scenarios.append(result)
    result = dict(version=review['version'], quote_diagnostics=rows, assumption_diagnostics=scenarios)
    if 'scenario_guidance_version' in review:
        result['scenario_guidance_version'] = review['scenario_guidance_version']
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
    if (review := _visible_economic_review(bundle, typed, catalog)) is not None:
        catalog['economic_review_diagnostics'] = review
    model_input['prompt_version'] += '-economic-method-v1'
    model_input['schema_version'] += '-economic-method-v1'


def verify_semantic(model_input):
    bundle = model_input['valuation_method_owner']
    typed, catalog = _b2_catalog(bundle, model_input)
    if bundle.get('method_review_version') == REVIEW_VERSION:
        catalog['method_review_audit'] = _visible_review_audit(bundle, typed, catalog)
    if (review := _visible_economic_review(bundle, typed, catalog)) is not None:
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
    if bundle.get('method_review_version') == REVIEW_VERSION:
        result['method_review_audit'] = deepcopy(model_input['valuation_method_catalog']['method_review_audit'])
    review = model_input['valuation_method_catalog'].get('economic_review_diagnostics')
    if review is not None:
        different = {r['denominator_ref'] for r in review['quote_diagnostics']
                     if r['chart_relationship'] == 'DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED'}
        result['economic_review_context'] = dict(version=review['version'],
            quote_diagnostics=deepcopy(review['quote_diagnostics']),
            basis_evidence_refs=sorted({ref for r in typed['denominators'] if r.ref_id in different
                                        for ref in r.evidence_refs}),
            assumption_diagnostics=[deepcopy(r) for r in review['assumption_diagnostics']
                                    if result['candidate'] and r['candidate_id'] == selected.candidate_id])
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
    'INPUT_MISSING': '분모 원천 자료 미확보',
    'NONPOSITIVE_METHOD_DENOMINATOR': '양의 주당 기준값 조건 미충족',
    'DENOMINATOR_AVAILABLE_AFTER_CUTOFF': '분석 기준시각 이후 자료',
    'METHOD_DENOMINATOR_KIND_MISMATCH': '이 방법의 분모 유형과 불일치',
    'ISSUER_SECURITY_CURRENCY_OR_SHARE_BASIS_MISMATCH': '발행사·증권·통화·주식 기준 일치 미확인',
    'valuation_economic_assumptions_incompatible': '요구수익률·성장률·수익 또는 배당 가정이 산식 조건을 충족하지 않음',
    'valuation_explained_method_requires_drivers_counterevidence_and_invalidators': '사업 동인·반대 근거·무효 조건의 검증 미충족',
    'DUPLICATE_METHOD_PROPOSALS': '같은 방법의 제안이 중복되어 단일 제안 미확정',
    'SOURCE_USE_RESTRICTED': '기존 근거 사용 범위 제한',
}


def _method_outcome_lines(value):
    from app.services.investor_display import reason_label

    result = []
    labels = {FY1: 'FY1 이익법', BOOK: '장부가법'}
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


def presentation_lines(value, *, compact=False, explain_outcome=False):
    if value is None:
        return []
    candidate = value['candidate']
    diagnostics = value.get('economic_review_context', {}).get('quote_diagnostics', ())
    basis_lines = []
    for row in value.get('economic_review_context', {}).get('assumption_diagnostics', ()):
        if row.get('growth_funding_question') == 'FULL_PAYOUT_POSITIVE_GROWTH_REQUIRES_SEPARATE_SUPPORT' and not compact:
            basis_lines.append('모델 가정 점검 · 전액 배당 가정과 양의 성장률은 별도의 성장 재원 근거가 필요합니다.')
        if row.get('exceeds_one') and row.get('implied_parameter') == 'PAYOUT_FRACTION' and not compact:
            basis_lines.append('모델 가정 점검 · 기준 요구수익률·성장률에서 현재 가치평가용 가격을 설명하려면 '
                '추정 이익 전액을 초과하는 배당 가정이 필요합니다. 실제 배당 예측은 아닙니다.')
    if not compact and any(r['chart_relationship'] == 'DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED' for r in diagnostics):
        basis_lines.append('가격 기준 제한 · 가치평가용 적격 종가와 차트 가격이 다릅니다. '
            '세션·조정 기준 동등성은 이 진단으로 확인되지 않으므로 이 수치만으로 직접 결합할 수 없습니다.')
    if candidate is None:
        if not value.get('method_review_audit'):
            return ['독립 가치 시나리오 미선택 · 근거·가정 적합성 검토 보류']
        lines = ['독립 가치 시나리오 미선택 · ' + value['selection']['rationale']]
        if explain_outcome and not compact:
            return lines + _method_outcome_lines(value) + basis_lines
        if not compact:
            labels = {FY1: 'FY1 EPS', BOOK: '공시 BPS'}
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
    method = 'FY1 EPS' if candidate['method_id'] == FY1 else '공시 BPS'
    state = value['state']
    label = '민감도' if state == 'SENSITIVITY_ONLY' else '조건부 가치 범위'
    low, base, high = (value['prices'][k] for k in ('low','base','high'))
    line = f'{method} {label}: {price(low)}–{price(high)}'
    if state == 'CONDITIONAL_PREFERRED':
        line += f" · {price(value['preferred_value'])} 이하 선호 검토"
    else:
        line += ' · 선호가 미선택'
    line += ' (모델 가정)'
    if value['comparison']['state'] != 'CURRENT_PRICE_COMPARISON_QUALIFIED':
        line += ' · 현재가 비교 보류'
    if compact:
        return [line]
    denominator = candidate['denominator']
    detail = [f"기준: {denominator['period']} {method} · {candidate['calculation']['formula']}"]
    if value.get('method_review_audit'):
        detail.append(f"주당 기준값: {price(denominator['value'])} · 공시/추정 기준일 {denominator['observed_on']}")
        labels = dict(required_return='요구수익률', sustainable_growth='지속 성장률',
                      sustainable_roe='지속 ROE', payout_fraction='배당성향', value='배수')
        names = dict(low='하단', base='기준', high='상단')
        for boundary, assumptions in candidate['assumptions']['scenarios'].items():
            parts = []
            for field, amount in assumptions.items():
                if field == 'unit':
                    continue
                numeric = amount if assumptions['unit'] == 'MULTIPLE_X' else amount * 100
                unit = '배' if assumptions['unit'] == 'MULTIPLE_X' else '%'
                parts.append(f'{labels[field]} {numeric:.2f}{unit}')
            detail.append(f"모델 가정({names[boundary]}): " + ' · '.join(parts))
        detail.append(f"가정별 산출값: {price(low)} / {price(base)} / {price(high)}")
    from app.services.economic_entry_review import owned_presentation_lines
    if explain_outcome:
        origin = {'REPORTED_ESTIMATE': '공개 추정치', 'DERIVED_VERIFIED_VALUE': '공시 근거로 검증한 산출치',
                  'REPORTED_VALUE': '공시 보고치'}[denominator['origin']]
        detail.append(f"분모 출처: {origin} · {candidate['subject']['currency']} / {candidate['subject']['share_class']}")
        if candidate['rationale'] != value['selection']['rationale']:
            detail.append('방법 가정의 근거와 반대 검토: ' + candidate['rationale'])
        detail.extend(_method_outcome_lines(value))
    return [line, *detail, *basis_lines, *owned_presentation_lines(value),
        '채택 근거: ' + value['selection']['rationale'],
        *(['가정 무효 조건: ' + '; '.join(candidate['invalidators'])] if candidate['invalidators'] else []),
        '현재가·기술 조건·사업 위험은 별도 판단하며 즉시 매수 권한은 부여하지 않습니다.']


def numeric_registry(value):
    candidate = value.get('candidate')
    if candidate is None:
        return []
    result = [dict(key=candidate['candidate_id'] + ':calculation.prices.' + boundary,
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
            for field, amount in scenario.items():
                if field == 'unit':
                    continue
                ratio = scenario['unit'] == 'DECIMAL_FRACTION'
                result.append(dict(key=candidate['candidate_id'] + ':assumptions.' + boundary + '.' + field,
                    value=amount * 100 if ratio else amount, unit='%' if ratio else 'x',
                    value_kind='MODEL_ASSUMPTION', registered=True, input_kind='EXPLICIT_MODEL_ASSUMPTION',
                    raw_value=amount, raw_unit=scenario['unit'], candidate_id=candidate['candidate_id'],
                    owner_receipt_sha256=value['owner_receipt_sha256']))
    from app.services.economic_entry_review import owned_numeric_registry
    derived = owned_numeric_registry(value)
    input_keys = {v['key'] for v in result}
    if any(not set(r['input_registry_keys']) <= input_keys for r in derived):
        raise ValueError('economic_entry_presentation_input_registry_missing')
    return result + derived
