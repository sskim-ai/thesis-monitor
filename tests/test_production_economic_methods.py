"""Source-owned scenarios use existing B/B2 calls and remain conditional display authority."""
import asyncio
from copy import deepcopy
import json

import pytest

from app.services import new_buyer_base_contract as base
from app.services import new_buyer_request_owner as b2
from app.services import valuation_method_owner as methods
from app.services.production_b2_execution import authorize_b2, execute_b2, verify_authorization
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import BOOK
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests.test_newbuyer_b2_contract import instantiate
from tests.test_newbuyer_b2_v2 import inputs
from tests.test_official_current_multiple_binding import source_view
from tests.test_production_b2_execution import Transport


def request_and_auth(tmp_path, *, explained=True, reviewed=False, legacy_batch3a=False):
    data = inputs(negative=True)
    frozen, subject = data['v1_request'], data['v1_request']['subject']
    security = dict(ticker=subject['ticker'], canonical_company_id='EX', canonical_security_id=subject['security_id'],
        company_name='Example Inc.', exchange='NASDAQ', security_type='common_stock', issuer_type='domestic_us',
        cik='42', corp_code=None, country='US')
    view = source_view(tmp_path/'source', metric='PBR', security=security, run_id=subject['source_generation_id'])
    context = dict(ticker=subject['ticker'], valuation_context=dict(security_id=view.security_id, run_id=view.run_id),
        source_evidence_binding={'source_generation_id':view.run_id}, r2_policy_capability=subject['capability'],
        accepted_fundamental_claims=[dict(claim_ref=r['claim_ref'], text=r['claim']['text'],
            polarity='BULLISH' if r['claim_ref']=='business:p' else 'BEARISH', parent_source_refs=r['parent_source_refs'])
            for r in subject['frozen_business_claims']])
    owned = methods.build_inputs(context=context, valuation_view=view, security=security, assessment_date='2026-02-09')
    if legacy_batch3a:
        owned['economic_review_context'].pop('post_selection_presentation_version')
        owned['economic_review_context'].pop('scenario_guidance_version', None)
        owned.pop('receipt_sha256')
        owned['receipt_sha256'] = digest(owned)
    denominator, = owned['denominators']
    scenarios = {k:dict(unit='DECIMAL_FRACTION', required_return=.12, sustainable_growth=.02, sustainable_roe=v)
                 for k,v in zip(('low','base','high'),(.10,.12,.14))}
    if not explained:
        scenarios = {k:dict(unit='MULTIPLE_X', value=v) for k,v in zip(('low','base','high'),(.8,1.,1.2))}
    proposal = dict(method_id=BOOK, denominator_ref=denominator['ref_id'], period=denominator['period'],
        basis='ECONOMIC_MECHANISM' if explained else 'ARBITRARY_SENSITIVITY', scenarios=scenarios,
        basis_refs=[], driver_refs=['business:p'], counterevidence_refs=['business:n'],
        rationale='수익 지속성과 자본 효율의 가정을 함께 검토합니다.', invalidators=['수익성의 지속 근거가 약해질 때 재검토합니다.'])
    if reviewed:
        bundle = methods.compile_review_bundle(owned, {BOOK: {'proposal': proposal}}, accepted_b='accepted_b', context=context)
    else:
        bundle = methods.compile_bundle(owned, [proposal], accepted_b='accepted_b', context=context)
    subject['frozen_authority'] = {key:digest(key) for key in ('core','pass_a','accepted_b')}
    subject['frozen_authority']['context'] = digest(context)
    subject['valuation_method_owner'] = bundle
    frozen['output_schema'] = base.output_schema(subject)
    frozen['request_sha256'] = digest({k:v for k,v in frozen.items() if k!='request_sha256'})
    request = b2.build_request(**data, compact_wire=True)
    binding = dict(generation_id=subject['source_generation_id'], source_envelope_sha256=digest('source-envelope'),
        owner_sha256=digest('owner'),core_sha256=digest('core'),pass_a_sha256=digest('pass_a'),pass_b_sha256=digest('accepted_b'))
    return request, authorize_b2(request, **binding, execution_profile=SOL_HIGH_V1), binding


def selected_wire(request, state='CONDITIONAL_PREFERRED'):
    from app.services.new_buyer_compact_output import split_branch
    branch = deepcopy(request['output_schema']['anyOf'][0])
    review_schema = branch['properties'].pop('method_scenario_review')
    branch['required'].remove('method_scenario_review')
    wire = instantiate(split_branch(branch)[0])
    candidate = b2.semantic_input(request)['valuation_method_catalog']['candidates'][0]
    wire['method_scenario_review'] = dict(state=state, candidate_id=candidate['candidate_id'],
        boundary='low' if state=='CONDITIONAL_PREFERRED' else None,
        rationale='지속 수익 가정을 보수적으로 검토하며 위험 근거를 함께 반영합니다.',
        counterevidence_refs=candidate['counterevidence_refs'])
    return {'new_buyer_shadow':wire}


def test_production_arithmetic_acceptance_render_summary_preopen_and_a5(tmp_path):
    from app.services.detailed_stock_message_v2 import _method_scenario_row
    from app.services.regular_summary_presentation import _value_line
    from scripts.regular_review_indexes import economic_method_provenance
    request, auth, binding = request_and_auth(tmp_path)
    wire = selected_wire(request)
    folder = tmp_path/'results/case/b2/SYN_A'
    transport = Transport([json.dumps(wire,ensure_ascii=False).encode()])
    accepted = asyncio.run(execute_b2(request,auth,current_binding=binding,transport=transport,directory=folder))
    context, output = b2.semantic_input(request), accepted['output']['new_buyer_shadow']
    value = methods.projection(context,output)
    assert value['prices']=={'low':3.2,'base':4.0,'high':4.8} and value['preferred_value']==3.2
    assert value['production_authorized'] and not value['action_authority']
    row = _method_scenario_row(context,output)
    assert '모델 가정' in row.text and '공시 BPS' in row.text
    assert value['catalog_sha256'] in row.source_hashes and len(row.numeric_registry_keys)==3
    assert '모델 가정' in _value_line({'economic_method':value}, {})
    assert methods.presentation_lines(value,compact=True)[0] in _value_line({'economic_method':value}, {})
    indexed, = economic_method_provenance(tmp_path)['rows']
    assert indexed['status']=='B2_ACCEPTED' and indexed['selected']['preferred_value']==3.2
    assert len(indexed['numeric_registry'])==3 and len(transport.calls)==1
    assert 'valuation_method_owner' not in b2.provider_payload(request,expected_request_sha256=request['request_sha256'])['input']


@pytest.mark.parametrize('mutation',['catalog','owner','old_validator'])
def test_new_authority_is_revalidated_and_cannot_borrow_archived_validator(tmp_path,mutation):
    request,auth,binding=request_and_auth(tmp_path)
    if mutation=='old_validator':
        from app.services.production_b2_execution import _LEGACY_COMPACT_VALIDATOR_SHA256
        old=auth.model_copy(update={'validator_sha256':next(iter(_LEGACY_COMPACT_VALIDATOR_SHA256))
            if not isinstance(_LEGACY_COMPACT_VALIDATOR_SHA256,str) else _LEGACY_COMPACT_VALIDATOR_SHA256})
        with pytest.raises(ValueError): verify_authorization(request,old,**binding,archived=True)
        return
    context=b2.semantic_input(request)
    if mutation=='catalog':context['valuation_method_catalog']['candidates'][0]['calculation']['prices']['low']=.01
    else:context['valuation_method_owner']['inputs']['denominators'][0]['value']=100.
    with pytest.raises(ValueError):methods.verify_semantic(context)


def test_arbitrary_multiple_cannot_acquire_preferred_price_authority(tmp_path):
    request,_,_=request_and_auth(tmp_path,explained=False)
    verdict=b2.validate_result(selected_wire(request),request,expected_request_sha256=request['request_sha256'])
    assert verdict['status']=='FAIL'
    verdict=b2.validate_result(selected_wire(request,'SENSITIVITY_ONLY'),request,expected_request_sha256=request['request_sha256'])
    assert verdict['status']=='PASS'


def test_existing_business_restrictions_apply_to_each_new_method(tmp_path):
    request,_,_=request_and_auth(tmp_path)
    context=deepcopy(b2.semantic_input(request))
    context['business_context']=[r for r in context['business_context'] if r['claim_ref']!='business:p']
    methods.attach_semantic(context,context['valuation_method_owner'])
    assert not context['valuation_method_catalog']['candidates']
    assert context['valuation_method_catalog']['excluded'][0]['reason']=='valuation_method_evidence_not_owned'
    assert 'legacy:c' not in json.dumps(context['valuation_method_catalog'])


def test_duplicate_proposals_exclude_the_method_without_discarding_originals(tmp_path):
    request,_,_=request_and_auth(tmp_path)
    context=deepcopy(b2.semantic_input(request))
    original=context['valuation_method_owner']
    duplicate=deepcopy(original['proposals'][0])
    duplicate['scenarios']['low']['sustainable_roe']=.09
    proposed=[deepcopy(original['proposals'][0]),duplicate]
    rebuilt=methods.compile_bundle(original['inputs'],proposed,accepted_b='accepted_b',context={})
    assert rebuilt['proposals']==proposed and not rebuilt['catalog']['candidates']
    assert rebuilt['catalog']['excluded']==[dict(method_id=BOOK,state='UNAVAILABLE',reason='DUPLICATE_METHOD_PROPOSALS')]
    methods.verify_bundle(rebuilt)
    context['authority_digests']['context']=digest({})
    methods.attach_semantic(context,rebuilt)
    value=methods.accept_selection(dict(state='METHOD_REJECTED',candidate_id=None,boundary=None,
        rationale='중복된 방법 가정의 의미가 모호해 해당 방법을 보류합니다.',counterevidence_refs=[]),context)
    assert value['prices'] is None and not value['action_authority']


def test_primary_book_denominator_survives_missing_close_without_inventing_price(tmp_path):
    from tests.test_completed_price_state import project
    from app.services.completed_price_state import project_state
    from tests.test_official_current_multiple_binding import _sec_documents
    from app.services.unavailable_price_valuation import derive
    args,_=project('missing')
    state=project_state(**args)
    security=dict(args['security'],cik='42',issuer_type='domestic_us',security_type='common_stock')
    day=state.target_session.isoformat()
    plan=dict(ticker=security['ticker'],issuer='42',provider='sec_edgar',market='us',
        cutoff=day+'T23:00:00+00:00',security=security,run_id=state.source_generation)
    acquisition,receipts=_sec_documents(tmp_path,plan,'PBR')
    quote=dict(contract='current-price-context-v2',current_price=None,currency='USD',
        price_basis='UNAVAILABLE_COMPLETED_CLOSE',price_state=state.model_dump(mode='json'))
    projection=dict(fields=[],snapshots=[],quality_bundles=[dict(source_generation_id=state.source_generation,
        source_inputs={'ticker':state.ticker})])
    view=derive(ticker=state.ticker,run_id=state.source_generation,security=security,price=quote,
        projection=projection,price_state=state,native_input=None,
        denominator_source_inputs=dict(plan=plan,acquisition=acquisition,directory=tmp_path,receipts=receipts))
    assert view.price is None and all(m.value is None for m in view.metrics)
    assert view.independent_filing_denominators['methods']['PBR']['value']==4.
    context=dict(ticker=state.ticker,valuation_context=dict(security_id=state.security_id,run_id=state.source_generation),
        source_evidence_binding={'ticker':state.ticker},current_price=None)
    owned=methods.build_inputs(context=context,valuation_view=view,security=security,assessment_date=day)
    denominator,=owned['denominators']
    assert denominator['kind']=='BPS' and owned['current_prices'][denominator['ref_id']]['status']=='UNAVAILABLE'
    bundle=methods.compile_bundle(owned,[],accepted_b={},context=context)
    adapted=dict(context,current_price=dict(value=None,currency='USD',basis=view.price_basis,as_of=None,
        ref_id=None,price_state_ref=state.receipt_sha256,availability=state.state))
    rebound=methods.bind_request_context(bundle,adapted,view)
    methods.verify_bundle(rebound,authority={'accepted_b':digest({}),'context':digest(adapted)})
    assert bundle['context_sha256']!=rebound['context_sha256']
    with pytest.raises(ValueError):methods.bind_request_context(bundle,dict(adapted,ticker='OTHER'),view)
