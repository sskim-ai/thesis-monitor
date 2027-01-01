"""Three model stages using the existing Source and numerical owners.

The CORE/A and B/B2 objects below are derived views of a single response in
each stage. They are not separate invocations or inherited old acceptances.
"""
from copy import deepcopy
import json
from pathlib import Path

from app.services.analysis_topology import BUSINESS, DECISION
from app.services.production_monitoring_session import (
    ProductionMonitoringSession, frozen_context_prompt, verify_model_input_files,
)
from app.services import canonical_monitoring_domain as domain
from app.services import core_business_facets_wire as core_wire
from app.services.model_subject_partition import ResponseValidationError
from app.services.provider_valuation_calibration_context import require_direction_isolation
from app.services.unified_run_artifacts import durable_bytes, durable_json
from app.services.unified_snapshot_contract import digest


class IntegratedMonitoringSession(ProductionMonitoringSession):
    CORE_STAGE = BUSINESS
    # New generations opt in; saved method inputs carry their own policy marker.
    multi_source_valuation = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.integrated_valuation_inputs = {}
        self.integrated_valuation_reviews = {}
        self.integrated_decisions = {}
        self.integrated_decision_requests = {}
        self.integrated_raw = {}

    @staticmethod
    def _key(stage, request):
        return stage, (request['subjects'][0] if stage == DECISION else request['batch'])

    def state_digest(self):
        state = {name: getattr(self, name) for name in (
            'cores', 'arows', 'brows', 'markets', 'limits', 'unissued',
            'caps', 'ranges', 'entries', 'actx', 'bctx',
            'valuation_method_bundles', 'integrated_valuation_inputs', 'integrated_valuation_reviews',
            'integrated_decisions', 'integrated_decision_requests', 'integrated_raw', 'captured')}
        state['accepted_batches'] = sorted(self._accepted_batches, key=str)
        state['failed_batches'] = sorted(self._failed_batches, key=str)
        return digest(state)

    def capture(self, stage_name, spec, context, schema, prompt):
        if stage_name == 'market':
            from app.services.integrated_market_guidance import compose_market_prompt
            # Fresh integrated prose only; legacy and verified retained requests
            # preserve their exact prompt bytes. Source, schema and owners stay.
            prompt = compose_market_prompt(prompt, context,
                kis_night_policy=domain.market_owner.KIS_NIGHT_POLICY,
                retained_v1=getattr(self, 'retained_market_v1', None),
                retained_revision=getattr(self, 'retained_market_prompt_revision', None))
        return super().capture(stage_name, spec, context, schema, prompt)

    def _capture_integrated(self, stage, spec, context, schema, prompt):
        self._verify_native_source()
        if stage == BUSINESS:
            require_direction_isolation(context)
            require_direction_isolation(schema)
            wire, projection = core_wire.project_schema(schema)
            from app.services.decision_comparison_guidance import financial_guidance_for
            if guidance := financial_guidance_for(context):
                prompt += '\n' + guidance
            prompt += '\n' + core_wire.PROMPT_RULE
        elif stage == DECISION:
            wire, projection = domain.owner.project_provider_wire_schema(schema)
        else:
            raise ValueError('integrated_capture_unknown_stage')
        scan = domain.owner.scan_provider_structured_output_schema(wire)
        if scan['status'] != 'PASS':
            raise ValueError('integrated_provider_schema_invalid')
        name = stage.lower().replace('_', '-')
        key = spec['subjects'][0] if stage == DECISION else f"batch-{spec['batch']:02d}"
        destination = self.requests/name/self.market/key
        projected = context
        if stage == BUSINESS:
            from app.services.model_input_projection import project_context
            projected, _ = project_context(stage, context)
            require_direction_isolation(projected)
            from app.services.integrated_business_core import bind_magnitude_appendix
            prompt = bind_magnitude_appendix(prompt, projected, schema)
        payload = dict(prompt=frozen_context_prompt(name, prompt, projected),
                       input=deepcopy(projected), response_schema=wire)
        for label, value in (('subject-context', context), ('internal-semantic-schema', schema),
                             ('provider-wire-schema', wire), ('provider-wire-projection', projection),
                             ('provider-dialect-scan', scan)):
            durable_json(destination/(label+'.json'), value, exclusive=True)
        durable_bytes(destination/'prompt.txt', payload['prompt'].encode(), exclusive=True)
        request = dict(directory=str(destination), **spec, stage=name,
            execution_generation_id=self.gen, source_generation_id=self.source_gen,
            payload=payload, payload_sha256=digest(payload), internal_schema_sha256=digest(schema))
        if projection.get('output_projection'):
            request['output_projection'] = deepcopy(projection['output_projection'])
        if stage == BUSINESS:
            from app.services.model_input_projection import projection_receipt
            receipt = projection_receipt(name, spec['subjects'], context, payload, validation_schema=schema)
            durable_json(destination/'wire-context.json', projected, exclusive=True)
            durable_json(destination/'wire-projection.json', receipt, exclusive=True)
            request['wire_projection_sha256'] = digest(receipt)
        durable_json(destination/'request-receipt.json', request, exclusive=True)
        return request

    def _capture_core(self, spec):
        from app.services.integrated_business_core import build_request_parts
        contexts, schema, prompt = build_request_parts(self, spec)
        return self._capture_integrated(BUSINESS, spec, contexts, schema, prompt)

    def build(self, stage):
        if stage == 'MARKET':
            return super().build(stage)
        self._verify_native_source()
        if stage not in (BUSINESS, DECISION) or stage in self.captured:
            raise ValueError('integrated_request_rebuild_or_unknown_stage')
        prior = ('MARKET',) if stage == BUSINESS else ('MARKET', BUSINESS)
        settled = self._accepted_batches | self._failed_batches
        if any(name not in self.captured or any(self._key(name, r) not in settled
               for r in self.captured[name]) for name in prior):
            raise ValueError('integrated_upstream_incomplete')
        if stage == BUSINESS:
            rows = [self._capture_core(spec) for spec in self.batch_topology()]
        else:
            from app.services.integrated_investment_decision import build
            rows = []
            for ticker in self.ordinary_subjects():
                prepared = build(self, ticker)
                self.integrated_decision_requests[ticker] = deepcopy(prepared)
                request = self._capture_integrated(DECISION,
                    dict(market=self.market, batch=None, subjects=[ticker]),
                    prepared['context'], prepared['schema'], prepared['prompt'])
                durable_json(Path(request['directory'])/'backend-calculations.json', prepared['backend'], exclusive=True)
                rows.append(request)
        self.captured[stage] = deepcopy(rows)
        return rows

    def _split(self, stage, request, output, schema, *, form_failure=False):
        subjects = request['subjects']
        fail = lambda reason: {t: dict(classification=('RESPONSE_FORM_FAILURE' if form_failure
            else 'PROVIDER_SCHEMA_FAILURE'), errors=[reason]) for t in subjects}
        if form_failure or not isinstance(output, dict):
            return {}, fail('response_json_invalid' if form_failure else 'response_object_required')
        if stage == DECISION:
            if len(subjects) != 1:
                raise ValueError('integrated_decision_single_subject_required')
            errors = domain.owner.validate_json_schema(output, schema)
            return ({subjects[0]: deepcopy(output)}, {}) if not errors else ({}, fail('decision_response_schema'))
        props = schema['properties']
        if set(output) != set(props) or any(not isinstance(output[k], dict) for k in props):
            return {}, fail('business_core_response_root_scope')
        if any(set(output[k]) - set(props[k]['properties']) for k in props):
            return {}, fail('business_core_unrequested_subject')
        ready, rejected = {}, {}
        for ticker in subjects:
            partial, errors = {}, []
            for key, node in props.items():
                wanted = ticker in node['properties']
                partial[key] = {}
                if not wanted:
                    continue
                if ticker not in output[key]:
                    errors.append('missing_'+key)
                    continue
                value = output[key][ticker]
                errors.extend(domain.owner.validate_json_schema(value, node['properties'][ticker], root=schema))
                partial[key][ticker] = deepcopy(value)
            if errors:
                rejected[ticker] = dict(classification='PROVIDER_SCHEMA_FAILURE', errors=[str(e) for e in errors])
            else:
                ready[ticker] = partial
        return ready, rejected

    def accept(self, stage, request, output, *, isolate_output=False, response_form_failure=False):
        if stage == 'MARKET':
            return super().accept(stage, request, output, isolate_output=isolate_output,
                                  response_form_failure=response_form_failure)
        self._verify_native_source()
        key = self._key(stage, request)
        if (stage not in (BUSINESS, DECISION) or request not in self.captured.get(stage, ())
                or key in self._accepted_batches | self._failed_batches):
            raise ValueError('integrated_response_scope_or_duplicate')
        directory = Path(request['directory'])
        schema = json.loads((directory/'internal-semantic-schema.json').read_bytes())
        if digest(schema) != request['internal_schema_sha256'] or digest(request['payload']) != request['payload_sha256']:
            raise ValueError('integrated_request_changed')
        verify_model_input_files(directory, request, schema)
        wire_schema = core_wire.verify_request(stage, request, schema) or schema
        ready, rejected = self._split(stage, request, output, wire_schema, form_failure=response_form_failure)
        if rejected and not isolate_output:
            raise ResponseValidationError(['integrated_response_shape_invalid'])
        contexts = json.loads((directory/'subject-context.json').read_bytes())
        accepted = []
        for ticker, raw in ready.items():
            destination = self.sealed/'validated'/stage/str(self._key(stage, request)[1])/'subjects'/ticker
            try:
                if stage == BUSINESS:
                    self._accept_business(ticker, raw, contexts, request, destination)
                else:
                    self._accept_decision(ticker, raw, destination)
            except ResponseValidationError as exc:
                if not isolate_output:
                    raise
                rejected[ticker] = dict(classification='SEMANTIC_REJECT', errors=exc.errors)
                owned_outputs = (('cores', 'arows', 'integrated_valuation_reviews') if stage == BUSINESS
                    else ('brows', 'valuation_method_bundles', 'integrated_decisions', 'integrated_raw'))
                for name in owned_outputs:
                    getattr(self, name).pop(ticker, None)
                if stage == BUSINESS:
                    for rows in self.limits.values():
                        rows.pop(ticker, None)
            else:
                accepted.append(ticker)
        report = dict(contract='subject-output-validation-v1', stage=stage, batch=request['batch'],
            request_sha256=request['payload_sha256'], requested_subjects=list(request['subjects']),
            accepted_subjects=[t for t in request['subjects'] if t in accepted], rejected=rejected)
        durable_json(self.sealed/'validated'/stage/str(self._key(stage, request)[1])/'subject-validation.json',
                     report, exclusive=True)
        self._accepted_batches.add(key)
        return report if isolate_output else None

    def _accept_business(self, ticker, raw, contexts, request, destination):
        if ticker in self.limitation_subjects:
            spec = dict(market=self.market, batch=request['batch'], subjects=[ticker])
            self.validate_limits(raw, 'core', spec, destination)
            self.limits['pass-a'][ticker] = deepcopy(self.limits['core'][ticker])
            durable_json(destination/'limited-view.json', dict(derived_from_stage=BUSINESS,
                separate_classification_call=False, decision=self.limits['core'][ticker]), exclusive=True)
            return
        from app.services.integrated_business_core import materialize_subject
        expanded = raw
        if request.get('output_projection'):
            expanded, proof = core_wire.expand_output(raw, projection=request['output_projection'])
            durable_json(destination/'core-output-expansion.json', proof, exclusive=True)
        result = materialize_subject(self, ticker, expanded['cores'][ticker],
            expanded['classifications'][ticker], contexts[ticker], destination,
            valuation_reviews=expanded.get('valuation_method_reviews', {}).get(ticker))
        self.cores[ticker], self.arows[ticker] = result['core'], result['classification']
        self.actx[ticker] = result['classification_context']
        if result.get('valuation_review') is not None:
            self.integrated_valuation_reviews[ticker] = result['valuation_review']
        durable_json(destination/'accepted.json', result, exclusive=True)

    def _accept_decision(self, ticker, raw, destination):
        from app.services.integrated_investment_decision import accept, verify_derivation
        request = self.integrated_decision_requests[ticker]
        result = accept(self, ticker, raw, request, destination)
        verify_derivation(raw, request, result)
        self.brows[ticker], self.bctx[ticker] = result['b_row'], result['b_context']
        self.caps[ticker], self.ranges[ticker], self.entries[ticker] = (
            result['capability'], result['ranges'], result['entries'])
        if result['valuation_method_bundle'] is not None:
            self.valuation_method_bundles[ticker] = result['valuation_method_bundle']
        self.integrated_decisions[ticker] = result
        self.integrated_raw[ticker] = deepcopy(raw)
        durable_json(destination/'accepted.json', result, exclusive=True)

    def apply_subject_partition(self, stage, request, proof, omissions):
        if stage == DECISION:
            if (self._key(stage, request) not in self._accepted_batches
                    or proof.get('stage') != stage or proof['request_sha256'] != request['payload_sha256']
                    or set(omissions) != set(proof['rejected']) or set(omissions) & set(self.unissued)):
                raise ValueError('integrated_subject_partition_scope')
            self.unissued.update(deepcopy(omissions))
        else:
            super().apply_subject_partition(stage, request, proof, omissions)

    def b2_request(self, ticker):
        self._verify_native_source()
        return deepcopy(self.integrated_decisions[ticker]['b2_request'])
