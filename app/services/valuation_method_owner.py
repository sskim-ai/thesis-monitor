"""Source-bound B proposals and deterministic B2 valuation method ownership.

No collection or dispatch occurs here. A B proposal can introduce a labelled
assumption; it cannot introduce a denominator, source fact, or executable trade.
"""
from copy import deepcopy
from datetime import date, datetime

from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import (
    BOOK, FY1, Denominator, Evidence, MarketPrice, Proposal, Selection, Subject,
    accept_method_selection, compile_method_catalog, method_registry, proposal_schema,
)

CONTRACT = 'production-economic-method-owner-v1'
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
B2_PROMPT = '''Review valuation_method_catalog independently of historical ranges.
The backend owns prices and input classification. Select one candidate ID and,
only for CONDITIONAL_PREFERRED, a registered low/base/high boundary. A method
with unexplained multiples is SENSITIVITY_ONLY. VALUE_RANGE_ONLY is appropriate
when a method is useful but uncertainty precludes a preferred boundary. Reject
an unsuitable method, explain the material counterevidence and remaining conditions.
Never alter inputs, repeat prices in prose, waive active risk or infer current-price
comparability. CONDITIONAL_PREFERRED is a model assumption based review price,
not an order or a new business, current-multiple, timing, or Holder authority.'''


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
    value = dict(contract=CONTRACT, subject=subject.model_dump(mode='json'),
        denominators=[r.model_dump(mode='json') for r in denominators],
        evidence=[r.model_dump(mode='json') for r in evidence], current_prices=prices,
        source_view_sha256=digest(view.model_dump(mode='json')), security_sha256=view.security_sha256,
        security_projection_sha256=digest(security),
        context_authority_sha256=digest(context['source_evidence_binding']),
        business_descriptions=descriptions,
        methods=method_registry(subject, denominators, history_status={}))
    return _seal(value)


def model_inputs(inputs):
    _verify(inputs)
    # Reuse the evidence already visible in B; only new generated facet IDs need
    # a short explanation. This keeps the frozen B prompt below its original cap.
    return dict(contract=CONTRACT, input_receipt_sha256=inputs['receipt_sha256'],
        subject=inputs['subject'], methods=inputs['methods'],
        denominators=[{k:r[k] for k in ('ref_id','kind','origin','value','unit','period','observed_on')}
                      for r in inputs['denominators']],
        evidence=[dict(ref_id=r['ref_id'], role=r['role'], source_refs=r['source_refs'])
                  for r in inputs['business_descriptions']])


def _typed(inputs):
    _verify(inputs)
    return dict(subject=Subject.model_validate(inputs['subject']),
        denominators=[Denominator.model_validate(r) for r in inputs['denominators']],
        evidence=[Evidence.model_validate(r) for r in inputs['evidence']])


def schema(inputs):
    typed = _typed(inputs)
    return proposal_schema(typed['subject'], typed['denominators'])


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
    typed['evidence'] = [row for row in typed['evidence'] if row.ref_id in claims or (
        row.ref_id.startswith('economic-assessment:') and row.ref_id in descriptions
        and set(descriptions[row.ref_id]['source_refs']) <= observations)]
    blocked = {ref for row in model_input.get('typed_current_blockers', ())
               for ref in row.get('affected_metric_refs', ())}
    typed['denominators'] = [row for row in typed['denominators']
        if not (set(row.evidence_refs) | {row.ref_id}) & blocked]
    catalog = compile_method_catalog(**typed,
        proposals=[Proposal.model_validate(r) for r in bundle['proposals']], isolate_duplicate_methods=True)
    return typed, catalog


def attach_semantic(model_input, bundle):
    verify_bundle(bundle, authority=model_input['authority_digests'])
    if (bundle['ticker'], bundle['source_generation'], bundle['inputs']['subject']['security_id']) != (
            model_input['ticker'], model_input['source_generation'], model_input['security_id']):
        raise ValueError('valuation_method_b2_subject_changed')
    model_input['valuation_method_owner'] = deepcopy(bundle)
    model_input['valuation_method_catalog'] = _b2_catalog(bundle, model_input)[1]
    model_input['prompt_version'] += '-economic-method-v1'
    model_input['schema_version'] += '-economic-method-v1'


def verify_semantic(model_input):
    bundle = model_input['valuation_method_owner']
    typed, catalog = _b2_catalog(bundle, model_input)
    if model_input['valuation_method_catalog'] != catalog:
        raise ValueError('valuation_method_visible_catalog_changed')
    return typed


def accept_selection(selection, model_input):
    typed = verify_semantic(model_input)
    bundle = model_input['valuation_method_owner']
    selected = Selection.model_validate(selection)
    catalog = model_input['valuation_method_catalog']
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
    return result


def projection(context, output):
    if 'valuation_method_owner' not in context:
        return None
    return accept_selection(output['method_scenario_review'], context)


def presentation_lines(value, *, compact=False):
    if value is None:
        return []
    candidate = value['candidate']
    if candidate is None:
        return ['독립 가치 시나리오 미선택 · 근거·가정 적합성 검토 보류']
    from app.services.price_structure_v3_renderer_service import _price_display
    currency = candidate['subject']['currency']
    price = lambda v: _price_display(v, currency)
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
    return [line, f"기준: {denominator['period']} {method} · {candidate['calculation']['formula']}",
        '채택 근거: ' + value['selection']['rationale'],
        *(['가정 무효 조건: ' + '; '.join(candidate['invalidators'])] if candidate['invalidators'] else []),
        '현재가·기술 조건·사업 위험은 별도 판단하며 즉시 매수 권한은 부여하지 않습니다.']


def numeric_registry(value):
    candidate = value.get('candidate')
    if candidate is None:
        return []
    return [dict(key=candidate['candidate_id'] + ':calculation.prices.' + boundary,
        value=amount, unit=candidate['subject']['currency'], value_kind='DERIVED', registered=True,
        input_kind='FACT_AND_EXPLICIT_MODEL_ASSUMPTION', formula=candidate['calculation']['formula'],
        candidate_id=candidate['candidate_id'], catalog_sha256=value['catalog_sha256'],
        owner_receipt_sha256=value['owner_receipt_sha256'])
        for boundary, amount in value['prices'].items()]
