"""New-policy prompt sizes over retained sources; never a new model acceptance.

The harness invokes the real pure builders, not Source admission or transport.
Retained business claims/classifications are size-context inputs. New method
reviews are explicitly synthetic declines and are never merged into originals.
"""
from copy import deepcopy
from hashlib import sha256
import json
import argparse
from pathlib import Path
import socket
import sqlite3
from types import SimpleNamespace

from app.services import canonical_monitoring_domain as domain
from app.services import core_business_facets_wire as core_wire
from app.services import integrated_business_core as business
from app.services import integrated_investment_decision as decision
from app.services import valuation_method_owner as methods
from app.services.decision_comparison_guidance import financial_guidance_for
from app.services.model_input_projection import project_context
from app.services.production_model_transport import render_prompt
from app.services.production_monitoring_session import frozen_context_prompt
from app.services.unified_snapshot_contract import digest, encoded


LIMIT = 512*1024


def forbidden(*args, **kwargs):
    raise AssertionError('prompt measurement forbids external work')


class BudgetInputs(SimpleNamespace):
    """Data-only adapter for pure builders; no session or transport authority."""
    chain = domain.CanonicalMonitoringDomain.chain
    limit_context = domain.CanonicalMonitoringDomain.limit_context

    def valuation_context(self, ticker):
        return deepcopy(self.source['valuation_contexts'][ticker])


def source_for(retained_root, cohort):
    directory = retained_root / cohort
    request_path = next(path for path in sorted(directory.rglob('request.json'))
                        if path.parent.name == 'business_core')
    request = json.loads(request_path.read_bytes())
    path = request_path.parent.parent / request['snapshot_ref']
    raw = path.read_bytes()
    snapshot = json.loads(raw)
    return directory, request_path.parent.parent, snapshot['collection']['monitoring_input'], dict(
        snapshot_path=str(path.relative_to(directory)), snapshot_sha256=sha256(raw).hexdigest(),
        expected_logical_snapshot_sha256=request['header']['snapshot_sha256'],
        actual_logical_snapshot_sha256=digest(snapshot),
        logical_snapshot_binding_matches=digest(snapshot) == request['header']['snapshot_sha256'],
        source_sha256=digest(snapshot['collection']['monitoring_input']),
        source_generation=request['scope']['source_generation'],
        execution_generation=request['header']['run_id'], market=request['scope']['market'])


def load_saved(path):
    raw = path.read_bytes()
    return json.loads(raw), dict(path=str(path), sha256=sha256(raw).hexdigest())


def payload_measure(stage, context, schema, prompt, *, old_prompt=None):
    payload = dict(prompt=frozen_context_prompt(stage.lower().replace('_', '-'), prompt, context),
                   input=deepcopy(context), response_schema=schema)
    raw = render_prompt(payload, stage)
    instructions, frozen = raw.rsplit(b'\nFROZEN_CONTEXT:\n', 1)
    return dict(stage=stage, prompt_bytes=len(raw), instruction_bytes=len(instructions),
        frozen_context_bytes=len(frozen), provider_schema_bytes=len(encoded(schema)),
        prompt_sha256=sha256(raw).hexdigest(), input_sha256=digest(context),
        provider_schema_sha256=digest(schema), design_limit_bytes=LIMIT,
        design_headroom_bytes=LIMIT-len(raw), design_pass=len(raw)<=LIMIT,
        existing_transport_limit_bytes=640*1024,
        old_prompt_bytes=len(old_prompt) if old_prompt is not None else None,
        change_from_original_bytes=len(raw)-len(old_prompt) if old_prompt is not None else None,
        model_transmitted=False, actual_model_quality_verified=False)


def synthetic_declines(prepared):
    result = {}
    for name, branch in prepared['schema']['properties'].items():
        decline = next(item['properties']['not_proposed'] for item in branch['anyOf']
                       if 'not_proposed' in item['properties'])
        refs = decline['properties']['evidence_refs']['items']['enum']
        result[name] = dict(not_proposed=dict(reason_code='INSUFFICIENT_EVIDENCE',
            rationale='오프라인 입력 크기 검사용 합성 설명이며 실제 모델의 투자 판단이 아닙니다.',
            evidence_refs=refs[:1]))
    return result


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
    args = cli_args('Measure new method inputs with retained business and decision context')
    socket.socket.connect = forbidden
    sqlite3.connect = forbidden
    results = dict(scope='NEW_POLICY_INPUT_BUDGET_ONLY', source_admission_executed=False,
        external_work=False, actual_model_quality_verified=False, original_acceptance_reissued=False,
        design_limit_bytes=LIMIT, production_transport_limit_unchanged=True, rows=[], errors=[])

    for cohort, tickers in (('bg6', ('BG',)), ('kr', ('000660', '005930'))):
        directory, cycle, source, source_proof = source_for(args.retained_root, cohort)
        session = BudgetInputs(source=deepcopy(source), source_gen=source['source_generation_id'],
            gen=source_proof['execution_generation'], market=source_proof['market'],
            prepared=deepcopy(source['prepared']), fresh_stocks=deepcopy(source['stocks']),
            projected=deepcopy(source['markets']), chains={}, catalogs={}, subjects={},
            limitation_subjects=frozenset(), integrated_valuation_inputs={}, integrated_valuation_reviews={},
            multi_source_valuation=True, cores={}, arows={}, personal_holder_context=None)
        for ticker in tickers:
            row = dict(cohort=cohort, ticker=ticker, source=source_proof,
                       original_business_input_preserved=True,
                       synthetic_part='NEW_METHOD_REVIEWS_ONLY_REASONED_DECLINES',
                       model_quality_claim=False, messages=[])
            try:
                original_request_path = next(path for path in sorted(cycle.rglob('request-receipt.json'))
                    if '/requests/business-core/' in str(path)
                    and ticker in json.loads(path.read_bytes())['subjects'])
                original_request, request_proof = load_saved(original_request_path)
                original_business_context = json.loads((original_request_path.parent/'subject-context.json').read_bytes())
                prepared = decision.prepare_business_valuation(session, ticker)
                session.integrated_valuation_inputs[ticker] = deepcopy(prepared['inputs'])
                # Measure the new method input inside the original full batch. This
                # is a transparent data-only recomposition, not Source admission.
                contexts = deepcopy(original_business_context)
                contexts[ticker]['valuation_assumptions'] = prepared['model_context']
                schema = json.loads((original_request_path.parent/'internal-semantic-schema.json').read_bytes())
                schema['properties']['valuation_method_reviews']['properties'][ticker] = prepared['schema']
                prompt = '\n'.join((domain.c.schemas.CORE_PROMPT, domain.c.schemas.A_BUSINESS_GUIDANCE,
                    domain.c.LIMIT_PROMPT, business.PROMPT, prepared['prompt']))
                from app.services.business_quality_guidance import filing_coverage_guidance
                from app.services.reported_earnings_context import guidance_for as earnings_guidance
                if guidance := filing_coverage_guidance(contexts):
                    prompt += '\n' + guidance
                if guidance := earnings_guidance(contexts):
                    prompt += '\n' + guidance
                if any(value.get('economic_context', {}).get('reported_review_index') for value in contexts.values()):
                    prompt += '\n' + decision.pre.REPORTED_ECONOMIC_REVIEW_PROMPT
                row['original_business_request'] = request_proof
                row['business'] = dict(original_batch_subjects=original_request['subjects'],
                    measured_subjects=original_request['subjects'], new_policy_subjects=[ticker],
                    source_build='RETAINED_CONTEXT_WITH_REAL_NEW_METHOD_INPUT',
                    full_source_builder_status='NOT_EXECUTED_FOR_SIZING',
                    new_source_policy=prepared['inputs']['valuation_source_policy'],
                    denominators=[methods.denominator_projection(d, business_only=True)
                                  for d in prepared['inputs']['denominators']])
                business.require_business_input_isolation(contexts)
                wire_schema, _ = core_wire.project_schema(schema)
                if guidance := financial_guidance_for(contexts):
                    prompt += '\n' + guidance
                prompt += '\n' + core_wire.PROMPT_RULE
                wire_context, _ = project_context('BUSINESS_CORE', contexts)
                row['business'].update(payload_measure('BUSINESS_CORE', wire_context, wire_schema, prompt,
                    old_prompt=original_request['payload']['prompt'].encode()))

                accepted_path = next(path for path in sorted(cycle.rglob('accepted.json'))
                    if '/validated/BUSINESS_CORE/' in str(path) and path.parent.name == ticker)
                accepted, accepted_proof = load_saved(accepted_path)
                session.cores[ticker] = deepcopy(accepted['core'])
                session.arows[ticker] = deepcopy(accepted['classification'])
                raw_reviews = synthetic_declines(prepared)
                session.integrated_valuation_reviews[ticker] = decision.validate_business_valuation(
                    session, ticker, raw_reviews,
                    core_output_sha256=accepted['valuation_review']['business_core_output_sha256'])
                original_decision_path = cycle / 'investment_decision' / ticker / 'derived-request.json'
                original_decision, decision_proof = load_saved(original_decision_path)
                session.personal_holder_context = deepcopy(
                    original_decision['semantic_input'].get('personal_holder_context'))
                derived, derived_proof = load_saved(cycle/'investment_decision'/ticker/'derived-decision.json')
                original_build, build_proof = load_saved(cycle/'investment_decision'/ticker/'integrated-build.json')
                method_bundle = decision._bind_method_bundle(session, ticker,
                    derived['b_row'], derived['b_context'])
                new_buyer = decision._buyer_request(session, ticker,
                    derived['b_row'], derived['b_context'], method_bundle)
                decision._require_buyer_scope(session, ticker, derived['b_row'], derived['b_context'], new_buyer)
                # The retained company input and unselected technical alternatives
                # stay exact; only the real method Owner's visible catalog changes.
                new_context = deepcopy(original_build['context'])
                new_context['valuation_method_catalog'] = deepcopy(
                    new_buyer['provider_request']['input']['valuation_method_catalog'])
                # With declines and no candidates the branch structure is unchanged.
                # Prove every regenerated buyer branch already belongs to the saved
                # integrated combined schema before reusing that schema for sizing.
                old_branches = original_build['schema']['properties']['new_buyer_shadow']['anyOf']
                reduced_branches = []
                for branch in new_buyer['output_schema']['anyOf']:
                    reduced, _ = decision.compact.split_branch(branch)
                    reduced_branches.append(reduced)
                described = decision.with_reason_descriptions(dict(properties={
                    'decision': deepcopy(original_build['schema']['properties']['decision']),
                    'new_buyer_shadow': {'anyOf': reduced_branches}}))['properties']['new_buyer_shadow']['anyOf']
                def structural(value):
                    if isinstance(value, dict):
                        return {key: structural(item) for key,item in value.items() if key != 'description'}
                    if isinstance(value, list):
                        return [structural(item) for item in value]
                    return value
                row['schema_diagnostic'] = dict(
                    exact_subset=all(branch in old_branches for branch in described),
                    structural_subset=all(structural(branch) in [structural(old) for old in old_branches]
                                          for branch in described),
                    original_branch_count=len(old_branches), new_selected_branch_count=len(described))
                for reduced in described:
                    if structural(reduced) not in [structural(old) for old in old_branches]:
                        raise ValueError('new_method_buyer_branch_differs_from_retained_combined_schema')
                prompt = decision._integrated_prompt(new_buyer['provider_request']['prompt']) + decision.prompt_guidance()
                if methods.multi_source(method_bundle['inputs']):
                    prompt += '\n' + methods.MULTI_SOURCE_PROMPT
                if derived['b_context'].get('economic_context', {}).get('reported_review_index'):
                    prompt += '\n' + decision.pre.REPORTED_ECONOMIC_REVIEW_PROMPT
                if 'holder_quantitative_input_version' in new_context:
                    prompt += ('\nThe root personal_holder_context contains arithmetic with no technical option selected. '
                        'Each tactical_options item contains its own personal_holder_quantitative_context, calculated '
                        'from that exact option. Compare the alternatives and use the arithmetic of your selected '
                        'tactical_choice for personal_holder_review. Never mix one option\'s invalidation, target or '
                        'position-risk calculations with another option. No option is a previous accepted choice.')
                original_decision_request_path = next(path for path in sorted(cycle.rglob('request-receipt.json'))
                    if '/requests/investment-decision/' in str(path)
                    and json.loads(path.read_bytes())['subjects'] == [ticker])
                original_decision_request, _ = load_saved(original_decision_request_path)
                row['decision'] = dict(
                    retained_business=accepted_proof, retained_prior_decision=decision_proof,
                    retained_integrated_build=build_proof, retained_derived_decision=derived_proof,
                    source_build='RETAINED_UNSELECTED_INPUT_WITH_REAL_NEW_METHOD_CATALOG',
                    all_other_context_fields_unchanged=all(new_context[key] == value
                        for key, value in original_build['context'].items() if key != 'valuation_method_catalog'),
                    buyer_branch_subset_verified=True,
                    synthetic_reviews=raw_reviews,
                    synthetic_review_sha256=digest(raw_reviews),
                    **payload_measure('INVESTMENT_DECISION', new_context,
                        original_build['provider_schema'], prompt,
                        old_prompt=original_decision_request['payload']['prompt'].encode()))
                assert digest(source) == source_proof['source_sha256']
                row['status'] = ('RECOMPOSED_BUDGET_PASS' if row['business']['design_pass']
                                 and row['decision']['design_pass'] else 'DESIGN_LIMIT_EXCEEDED')
            except Exception as error:
                row['status'] = 'BLOCKED'
                row['error'] = dict(type=type(error).__name__, message=str(error))
                results['errors'].append(dict(cohort=cohort, ticker=ticker, **row['error']))
            results['rows'].append(row)
            print(json.dumps({key: row.get(key) for key in ('cohort','ticker','status','error')}, ensure_ascii=False))

    output = args.output
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
