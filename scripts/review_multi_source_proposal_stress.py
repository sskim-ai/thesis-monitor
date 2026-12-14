"""One BG retained-input stress with two explicitly synthetic method proposals.

Reuse the already stored decision-source projection as data. Every method owner,
buyer request, legal company/tactical template, compact schema and context-sharing
helper executes normally. This does not rerun or certify production Source.
"""
from copy import deepcopy
from hashlib import sha256
from itertools import product
import inspect
import json
import argparse
from pathlib import Path
import socket
import sqlite3
from types import SimpleNamespace

from app.services import integrated_investment_decision as decision
from app.services import valuation_method_owner as methods
from app.services.production_model_transport import render_prompt
from app.services.production_monitoring_session import frozen_context_prompt
from app.services.unified_snapshot_contract import digest, encoded


def forbidden(*args, **kwargs):
    raise AssertionError('proposal-size stress forbids external work')


def recompose_from_prepared(session, ticker, prepared):
    """The integrated builder's normal template/wire path over retained data.

    Its Source projection is intentionally not rebuilt: the old owned derivative
    is not newly issued in this process. No production gate or receipt is changed.
    """
    ctx, b_schema = prepared['context'], prepared['schema']
    choices = b_schema['properties']['tactical_choice']['enum']
    overall_branches = list({branch['properties']['overall_direction']['enum'][0]: branch
        for branch in b_schema['properties']['overall']['anyOf']}.values())
    templates, branches, profiles = [], {}, {}
    for overall, choice in product(overall_branches, choices):
        raw = decision._schema_sample(b_schema)
        raw['overall'] = decision._schema_sample(overall)
        raw['tactical_choice'] = choice
        template = decision.domain.c.schemas.normalize_decision(raw)
        bundle = decision._bind_method_bundle(session, ticker, template, ctx)
        request = decision._buyer_request(session, ticker, template, ctx, bundle)
        semantic = decision._require_buyer_scope(session, ticker, template, ctx, request)
        for branch in request['output_schema']['anyOf']:
            reduced, _ = decision.compact.split_branch(branch)
            branches[digest(reduced)] = reduced
        profile = dict(tactical_choice=choice, timing=deepcopy(semantic['timing_context']),
            selected_entry_scenario=deepcopy(semantic.get('selected_entry_scenario')),
            entry_execution_context=deepcopy(semantic.get('entry_execution_context')),
            technical_structure_context=deepcopy(semantic.get('technical_structure_context')))
        private = request['provider_request']['input'].get('personal_holder_context') or {}
        if 'quantitative_context' in private:
            profile['personal_holder_quantitative_context'] = deepcopy(private['quantitative_context'])
            previous = profiles.get(choice)
            if previous is not None and previous.get('personal_holder_quantitative_context') != profile['personal_holder_quantitative_context']:
                raise ValueError('integrated_holder_option_depends_on_company_template')
        profiles[choice] = profile
        templates.append(request)
    assert templates
    first = templates[0]
    model_input = deepcopy(first['provider_request']['input'])
    for key in ('timing_context', 'timing_state', 'timing_refs', 'selected_entry_scenario',
                'entry_execution_context', 'technical_structure_context', 'authority_digests',
                'allowed_stances', 'allowed_wait_reasons', 'stance_capability'):
        model_input.pop(key, None)
    gate = model_input.get('business_gate') or {}
    for key in ('frozen_overall', 'base_business_gate_pass', 'v2_business_gate_pass',
                'quality_invalidates_required_support', 'receipt_sha256'):
        gate.pop(key, None)
    if 'economic_context' in model_input:
        model_input['economic_context'].pop('overall_reason_class', None)
        model_input['economic_context'].pop('business_reason_refs', None)
    if isinstance((model_input.get('personal_holder_context') or {}).get('quantitative_context'), dict):
        neutral = decision._neutral_holder_wire(first)
        if any(decision._neutral_holder_wire(template) != neutral for template in templates):
            raise ValueError('integrated_holder_neutral_context_depends_on_template')
        model_input['personal_holder_context'] = neutral
        model_input['holder_quantitative_input_version'] = decision.HOLDER_OPTIONS
    model_input['tactical_options'] = list(profiles.values())
    decision.project_unselected_comparison(model_input)
    company, _ = decision._shared_company_context(ctx, model_input)
    model_input.update(integrated_contract=decision.CONTRACT, company_decision_context=company,
        input_role='UNSELECTED_ALTERNATIVES_FOR_ONE_INTEGRATED_DECISION',
        company_decision_rules='Overall SELL cannot yield economic ATTRACTIVE; active risk keeps AVOID.')
    schema = decision.domain.c.schemas.obj(dict(decision=b_schema,
        new_buyer_shadow={'anyOf': list(branches.values())}))
    schema = decision.with_reason_descriptions(schema)
    wire, _ = decision.project_provider_wire_schema(schema)
    scan = decision.domain.owner.scan_provider_structured_output_schema(wire)
    assert scan['status'] == 'PASS'
    prompt = decision._integrated_prompt(first['provider_request']['prompt']) + decision.prompt_guidance()
    if methods.multi_source(decision.b2.semantic_input(first)['valuation_method_owner']['inputs']):
        prompt += '\n' + methods.MULTI_SOURCE_PROMPT
    if ctx.get('economic_context', {}).get('reported_review_index'):
        prompt += '\n' + decision.pre.REPORTED_ECONOMIC_REVIEW_PROMPT
    if 'holder_quantitative_input_version' in model_input:
        prompt += ('\nThe root personal_holder_context contains arithmetic with no technical option selected. '
            'Each tactical_options item contains its own personal_holder_quantitative_context, calculated '
            'from that exact option. Compare the alternatives and use the arithmetic of your selected '
            'tactical_choice for personal_holder_review. Never mix one option\'s invalidation, target or '
            'position-risk calculations with another option. No option is a previous accepted choice.')
    payload = dict(input=model_input, response_schema=wire,
        prompt=frozen_context_prompt('investment-decision', prompt, model_input))
    return payload, dict(template_count=len(templates), combined_buyer_branch_count=len(branches),
        tactical_option_count=len(profiles), provider_schema_scan=scan,
        visible_candidate_count=len(model_input['valuation_method_catalog']['candidates']))


def cli_args(description, *, baseline=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('--retained-root', type=Path, required=True,
                        help='Read-only directory containing bg6/ and kr/ retained packages')
    parser.add_argument('--output', type=Path, required=True,
                        help='New audit JSON path outside the retained directory')
    if baseline:
        parser.add_argument('--baseline-ref', required=True,
                            help='Existing local baseline Git commit/ref; never fetched')
    args = parser.parse_args()
    args.retained_root = args.retained_root.resolve(strict=True)
    if not args.retained_root.is_dir():
        parser.error('--retained-root must be a directory')
    args.output = args.output.resolve()
    if args.output == args.retained_root or args.retained_root in args.output.parents:
        parser.error('--output must be outside the read-only retained directory')
    if args.output.exists():
        parser.error('--output already exists; choose a new path to preserve prior results')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    return args


def main():
    args = cli_args('Measure one BG two-method stress at current schema text limits')
    socket.socket.connect = forbidden
    sqlite3.connect = forbidden
    directory = args.retained_root/'bg6'
    request_path = next(path for path in sorted(directory.rglob('request.json')) if path.parent.name == 'business_core')
    request = json.loads(request_path.read_bytes())
    cycle = request_path.parent.parent
    snapshot_path = cycle/request['snapshot_ref']
    snapshot_raw = snapshot_path.read_bytes()
    snapshot = json.loads(snapshot_raw)
    assert digest(snapshot) == request['header']['snapshot_sha256']
    source = snapshot['collection']['monitoring_input']
    source_digest = digest(source)
    accepted_path = next(path for path in sorted(cycle.rglob('accepted.json'))
        if '/validated/BUSINESS_CORE/' in str(path) and path.parent.name == 'BG')
    accepted_raw = accepted_path.read_bytes()
    accepted = json.loads(accepted_raw)
    derived_request_path = cycle/'investment_decision'/'BG'/'derived-request.json'
    derived_request_raw = derived_request_path.read_bytes()
    saved_buyer = json.loads(derived_request_raw)
    saved_build_path = cycle/'investment_decision'/'BG'/'integrated-build.json'
    saved_build_raw = saved_build_path.read_bytes()
    saved_build = json.loads(saved_build_raw)
    session = SimpleNamespace(source=deepcopy(source), source_gen=source['source_generation_id'],
        gen=request['header']['run_id'], market='us', prepared=deepcopy(source['prepared']),
        fresh_stocks=deepcopy(source['stocks']), projected=deepcopy(source['markets']),
        valuation_context=lambda ticker: deepcopy(source['valuation_contexts'][ticker]),
        integrated_valuation_inputs={}, integrated_valuation_reviews={}, multi_source_valuation=True,
        cores={'BG': deepcopy(accepted['core'])}, arows={'BG': deepcopy(accepted['classification'])},
        personal_holder_context=deepcopy(saved_buyer['semantic_input'].get('personal_holder_context')))
    prepared = decision.prepare_business_valuation(session, 'BG')
    session.integrated_valuation_inputs['BG'] = deepcopy(prepared['inputs'])
    refs = [row['ref_id'] for row in prepared['inputs']['evidence']]
    assert len(refs) >= 2


    def sized_test_text(label, maximum):
        text = label.replace(' ', '')+'오프라인입력크기시험의합성설명이며실제투자의견이나관측사실이아닙니다'
        return (text*20)[:maximum]


    reviews = {}
    explanation_limits = {}
    for method in prepared['schema']['properties']:
        choices = next(row['properties']['proposal']['anyOf']
                       for row in prepared['schema']['properties'][method]['anyOf']
                       if 'proposal' in row['properties'])
        branch = next(row for row in choices if row['properties']['basis'].get('const') == 'BUSINESS_JUDGMENT')
        properties = branch['properties']
        rationale_limit = properties['rationale']['maxLength']
        invalidator_limit = properties['invalidators']['items']['maxLength']
        boundary_limits = {key:properties['boundary_rationales']['properties'][key]['maxLength']
                           for key in ('low','base','high')}
        explanation_limits[method] = dict(rationale=rationale_limit,
            invalidator=invalidator_limit, boundary=boundary_limits,
            invalidator_count=properties['invalidators']['maxItems'])
        denominator_ref = properties['denominator_ref']['const']
        period = branch['properties']['period']['const']
        multiples = (0.8, 1.0, 1.2) if method == 'BOOK_VALUE_MULTIPLE' else (8.0, 10.0, 12.0)
        reviews[method] = dict(proposal=dict(method_id=method, denominator_ref=denominator_ref,
            period=period, basis='BUSINESS_JUDGMENT', basis_refs=[], driver_refs=refs[:1],
            counterevidence_refs=refs[1:2], rationale=sized_test_text('전체 가정 근거', rationale_limit),
            invalidators=[sized_test_text('무효 조건 '+label, invalidator_limit) for label in ('가','나','다','라')],
            boundary_rationales={key:sized_test_text(label, boundary_limits[key]) for key,label in
                                 (('low','하단 가정'),('base','기준 가정'),('high','상단 가정'))},
            scenarios={key:dict(unit='MULTIPLE_X',value=value) for key,value in
                       zip(('low','base','high'),multiples,strict=True)}))
    assert set(reviews) == {'BOOK_VALUE_MULTIPLE','REPORTED_EPS_MULTIPLE'}
    staged = decision.validate_business_valuation(session,'BG',reviews,
        core_output_sha256=accepted['valuation_review']['business_core_output_sha256'])
    assert len(staged['catalog']['candidates']) == 2 and not staged['catalog']['excluded']
    session.integrated_valuation_reviews['BG'] = staged
    payload, builder = recompose_from_prepared(session,'BG',deepcopy(saved_build['backend']['prepared']))
    assert builder['visible_candidate_count'] == 2
    raw = render_prompt(payload,'INVESTMENT_DECISION')
    prefix, context = raw.rsplit(b'\nFROZEN_CONTEXT:\n',1)
    catalog = payload['input']['valuation_method_catalog']
    result = dict(scope='RETAINED_PREPARED_CONTEXT_TWO_SYNTHETIC_BUSINESS_PROPOSALS_SIZE_STRESS',
        source_full_build_verified=False, model_transmitted=False, actual_model_quality_verified=False,
        original_acceptance_reissued=False, modified_originals=False,
        source_sha256=source_digest, snapshot_raw_sha256=sha256(snapshot_raw).hexdigest(),
        retained_business_sha256=sha256(accepted_raw).hexdigest(),
        retained_prepared_build_sha256=sha256(saved_build_raw).hexdigest(),
        production_builder_source_sha256=sha256(inspect.getsource(decision.build).encode()).hexdigest(),
        synthetic_proposals=reviews, synthetic_proposal_sha256=digest(reviews),
        scenario_count=1, candidates=2, explanation_contract_limits=explanation_limits,
        text_character_encoding='MAXIMUM_LENGTH_HANGUL_THREE_UTF8_BYTES_PER_CHARACTER',
        no_claim_about_all_possible_larger_model_business_outputs=True,
        prompt_bytes=len(raw), instruction_bytes=len(prefix), frozen_context_bytes=len(context),
        catalog_bytes=len(encoded(catalog)), provider_schema_bytes=len(encoded(payload['response_schema'])),
        candidate_field_bytes={candidate['method_id']:
            {key:len(encoded(value)) for key,value in candidate.items()}
            for candidate in catalog['candidates']},
        wire_repeated_subject_occurrences=sum(1 for candidate in catalog['candidates']
            for value in (candidate.get('subject'),candidate['denominator'].get('subject'),
                          *[row.get('subject') for row in candidate['evidence']])
            if value == catalog['subject']),
        backend_repeated_subject_occurrences=sum(1 for candidate in staged['catalog']['candidates']
            for value in (candidate.get('subject'),candidate['denominator'].get('subject'),
                          *[row.get('subject') for row in candidate['evidence']])
            if value == catalog['subject']),
        each_repeated_subject_bytes=len(encoded(catalog['subject'])),
        prompt_sha256=sha256(raw).hexdigest(), design_limit_bytes=512*1024,
        design_headroom_bytes=512*1024-len(raw), design_pass=len(raw)<=512*1024,
        production_transport_limit_unchanged=True, existing_transport_limit_bytes=640*1024,
        registered_candidate_prices_are_test_only=True, **builder)
    assert digest(source) == source_digest
    assert snapshot_path.read_bytes() == snapshot_raw and accepted_path.read_bytes() == accepted_raw
    assert derived_request_path.read_bytes() == derived_request_raw and saved_build_path.read_bytes() == saved_build_raw
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({key:result[key] for key in ('prompt_bytes','design_headroom_bytes','design_pass',
        'template_count','combined_buyer_branch_count','visible_candidate_count')},ensure_ascii=False))


if __name__ == '__main__':
    main()
