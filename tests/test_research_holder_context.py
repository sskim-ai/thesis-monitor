from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.dated_research_model import AXES, build_prompt, digest, encoded, validate_output
from app.services.research_holder_context import (
    CONTEXT_ITEMS, bound_common_holder_context, bound_holder_context, holder_schema, validate_common_holder,
)
from app.services.research_personal_context import parse_personal_context, private_context_envelope
from app.services.stock_chart_handoff import accept_handoff, load_handoff_receipt
from app.services.stock_chart_saved_research import load_saved_research, read_pinned, saved_ticker_research
from app.services.unified_run_artifacts import durable_bytes
from scripts.dated_research_dispatch import prepare_bound_input, run_stages
from scripts.on_demand_research_execution import _finish_model, compile_plan
from scripts.research_job_worker import _bound_result
from test_stock_chart_handoff import payload


AS_OF = '2026-11-12T23:00:00+00:00'


def known(value):
    return dict(status='KNOWN', value=value)


@pytest.fixture
def research_case(tmp_path, payload):
    ticker, currency = payload['instrument']['symbol'], payload['instrument']['currency']
    exchange = 'NASDAQ'
    receipt_dir = tmp_path / 'input'
    receipt_dir.mkdir(mode=0o700)
    name = accept_handoff(payload, artifact_dir=receipt_dir)['artifact']
    receipt = load_handoff_receipt(name, artifact_dir=receipt_dir)
    evidence_id = payload['evidence'][0]['evidence_id']
    context = dict(version='TM_RESEARCH_CONTEXT_V1', analysis_as_of=AS_OF,
        instrument=dict(ticker=ticker, market='US', exchange=exchange, currency=currency, share_basis='TRADED_SECURITY'),
        stock=dict(receipt_reference=name, handoff_sha256=digest(encoded(payload)), evidence_ids=[evidence_id]),
        user_inputs=dict(average_cost=known('10209'), quantity=known('100'), observed_price=known('9120'),
                         comparison_price=known('8140'), available_cash=known('250000'),
                         realized_pnl=dict(status='UNKNOWN', value=None)),
        independent_analysis=dict(actor='CHART ANALYST', version='1.0.8', summary='Chart interpretation',
            positive_evidence=[dict(summary='Recovery is possible', evidence_ids=[evidence_id])],
            counter_evidence=[dict(summary='Recent structure remains weak', evidence_ids=[evidence_id])]),
        current_choices=[dict(action='HOLD', reason='Wait'), dict(action='ADD', reason='Opportunity', quantity='25'),
                         dict(action='REDUCE', reason='Exposure risk', quantity='25')],
        future_scenarios=[dict(action='ADD', assumed_price='8600', assumed_quantity='25', invalidation='8140',
            target='9800', available_cash_at_fill='250000', condition='Confirm the zone', unfilled='No add',
            failed_before_fill='Check existing risk')])
    context = private_context_envelope(parse_personal_context(json.dumps(context)))
    request = dict(ticker=ticker, exchange=exchange, market='us', run_id='MODEL_HOLDER_TEST',
                   analysis_as_of=AS_OF, stock_receipt=name, stock_receipt_dir=str(receipt_dir),
                   stock_receipt_sha256=digest(encoded(receipt)), research_personal_context=context)
    return receipt, request


def company_input(ticker):
    ref = 'source:actual-report'
    view = dict(ticker=ticker, market='us', as_of=AS_OF, NO_SEND=True, STRICT_NATIVE_STAGE_READY=False,
        ECONOMIC_REASONING_INPUT_READY=True, financial_observations=[dict(role='QUANTITATIVE_COMPARISON',
            original_ref=ref, original_fields={}, source_sha='a' * 64, original_quality={},
            lineage_group='financial:fixture', source_cutoff=AS_OF)],
        financial_numeric_catalog=[dict(ref=ref, path=path, value=value, unit='USD',
                                        as_of=period, basis='REPORTED')
            for path, value, period in [('fields.current_value', 12, '2026-09-30'),
                                        ('fields.prior_comparable_value', 10, '2025-09-30')]],
        valuation=[], technical=dict(evidence=[]), business_mechanism=dict(source_context=[]),
        dated_price_structure=None, verified_mechanism_count=0, market_expectations=dict(source_evidence=[]),
        structural_risk=dict(occurred_risk_assertion=False))
    return view, dict(research_view_sha256=digest(encoded(view)), byte_binding_verified=True)


def parse_prompt(prompt):
    return json.loads(prompt.split(b'BOUND_RESEARCH_INPUT:\n')[1])


def model_reply(prompt, schema):
    payload = parse_prompt(prompt)
    fields = schema['properties']
    if holder := payload.get('personal_holder_context'):
        result = deepcopy(payload['accepted_blind'])
        result.update(stage='ADJUDICATION', adjudication_change_reason='PERSONAL_HOLDER_CONTEXT_SEPARATE',
            personal_holder=dict(context_sha256=holder['sha256'], state='REDUCE',
                statement='최근 약화와 노출 부담을 확인하고 축소를 검토합니다.', conditions=['미체결이면 보유 위험을 먼저 평가합니다.'],
                uses=[dict(item=item, state='CONDITIONAL', reason='사용자 자료에 근거한 가정입니다.')
                      for item in ('user_inputs', 'independent_analysis', 'current_choices', 'future_scenarios')]))
        return encoded(result)
    result = {key: fields[key]['const'] for key in
              ('ticker', 'input_digest', 'as_of', 'NO_SEND', 'Strict_NATIVE_STAGE_READY')}
    catalog = payload['reference_catalog']
    ref = 'source:actual-report'
    states = ('HOLD', 'WAIT', 'HOLDABLE', 'HYPOTHESIS', 'UNKNOWN', 'POTENTIAL_EXPOSURE', 'UNKNOWN', 'MIXED')
    result.update({key: dict(state=state, confidence='MEDIUM', statement='격리 시험 근거입니다.', refs=[ref])
                   for key, state in zip(AXES, states, strict=True)})
    result.update(stage='BLIND', thesis_comparison='NOT_COMPARED_TO_REGISTERED_THESIS',
        what_changes_mind=['후속 실적'], uncertainty=['산정 기간'], adjudication_change_reason='NOT_APPLICABLE_BLIND',
        citations=[dict(axis='overall', **fact) for fact in catalog['numeric_facts']])
    return encoded(result)


def test_personal_context_does_not_change_blind_and_adjudication_rejects_wrong_authority(research_case):
    receipt, request = research_case
    view, binding = company_input(request['ticker'])
    projection = bound_holder_context(request, receipt)
    args = dict(receipt=receipt, as_of=AS_OF)
    baseline = prepare_bound_input(view, binding, **args)
    prepared = prepare_bound_input(view, binding, personal_context=projection, **args)
    assert (baseline.prompt, baseline.schema, baseline.catalog) == (prepared.prompt, prepared.schema, prepared.catalog)
    assert 'personal_holder_context' not in parse_prompt(prepared.prompt)

    blind = json.loads(model_reply(prepared.prompt, prepared.schema))
    chart_args = dict(stock_chart_receipt=receipt, analysis_as_of=AS_OF)
    prompt, schema, catalog = build_prompt(view, binding, stage='ADJUDICATION', prior=blind,
                                            personal_context=projection, **chart_args)
    assert catalog == baseline.catalog
    response = json.loads(model_reply(prompt, schema))
    validate = dict(view=view, binding=binding, stage='ADJUDICATION', catalog=catalog,
                    personal_context=projection, prior=blind)
    assert validate_output(encoded(response), **validate) == response
    better_company = deepcopy(response)
    better_company['valuation']['state'] = 'ATTRACTIVE'
    assert validate_output(encoded(better_company), **validate)['valuation']['state'] == 'ATTRACTIVE'
    better_company['valuation']['refs'] = ['personal:average_cost']
    with pytest.raises(ValueError, match='unknown_reference:valuation'):
        validate_output(encoded(better_company), **validate)
    response['personal_holder']['context_sha256'] = 'f' * 64
    with pytest.raises(ValueError, match='personal_holder_context_binding_or_action_invalid'):
        validate_output(encoded(response), **validate)


def test_holder_arithmetic_keeps_hypothetical_exposure_and_risk_separate(research_case):
    receipt, request = research_case
    result = bound_holder_context(request, receipt)
    assert set(result['allowed_states']) == {'HOLD', 'ADD', 'REDUCE', 'REVIEW'}
    calculation = result['calculations']
    assert calculation['price_authority'] == 'USER_SUPPLIED_SCENARIO_ONLY'
    hold, add, reduce = calculation['current']
    assert hold['starting_capital'] == add['starting_capital'] == reduce['starting_capital'] == '1162000'
    assert add['change_from_start'] == '-122500' and reduce['change_from_start'] == '-73500'
    assert hold['historical_realized'] is None
    future, = calculation['future']
    assert future['unfilled_comparison'] == future['failed_before_fill_comparison'] == {
        key: hold[key] for key in future['unfilled_comparison']}
    path = future['assumed_fill']['path_at_invalidation']
    assert (path['current_to_fill'], path['fill_to_invalidation'], path['current_forward_change'],
            path['total_pnl_at_invalidation'], path['new_average_cost']) == (
                '-52000', '-57500', '-109500', '-218400', '9887.2')
    payload = deepcopy(request['research_personal_context']['payload'])
    payload['user_inputs']['available_cash']['status'] = 'EXAMPLE'
    request['research_personal_context'] = private_context_envelope(parse_personal_context(json.dumps(payload)))
    limited = bound_holder_context(request, receipt)
    assert set(limited['allowed_states']) == {'HOLD', 'REDUCE', 'REVIEW'}
    assert limited['calculations']['current'][1]['state'] == 'AVAILABLE_CASH_UNKNOWN'
    payload['user_inputs']['available_cash'] = known('250000')
    payload['future_scenarios'][0]['assumed_price'] = '9500'
    request['research_personal_context'] = private_context_envelope(parse_personal_context(json.dumps(payload)))
    rising = bound_holder_context(request, receipt)['calculations']['future'][0]['assumed_fill']
    assert rising['path_at_invalidation']['current_to_fill'] == '38000'


def test_future_cash_at_fill_is_separate_from_present_wallet(research_case):
    receipt, request = research_case
    payload = deepcopy(request['research_personal_context']['payload'])
    payload['user_inputs'].update(available_cash=known('10'), observed_price=known('9'), comparison_price=known('7'))
    payload['current_choices'][1]['quantity'] = '10'
    payload['future_scenarios'][0].update(assumed_price='8', assumed_quantity='10', available_cash_at_fill='100',
                                          invalidation='7', target='12')
    request['research_personal_context'] = private_context_envelope(parse_personal_context(json.dumps(payload)))
    projection = bound_holder_context(request, receipt)
    assert 'ADD' not in projection['allowed_states']
    assert projection['calculations']['current'][1]['state'] == 'INSUFFICIENT_CASH'
    filled = projection['calculations']['future'][0]['assumed_fill']
    assert filled['state'] == 'ASSUMED_FILL'
    assert filled['path_at_invalidation']['incremental_cash'] == '80'
    assert filled['same_capital_comparison'] == 'UNKNOWN_FUNDING_CHANGE'
    assert filled['starting_capital'] == '910' and filled['change_from_start'] is None


def update_private_context(request, change):
    payload = deepcopy(request['research_personal_context']['payload'])
    change(payload)
    return dict(request, research_personal_context=private_context_envelope(parse_personal_context(json.dumps(payload))))


def holder_finding(projection, *, state, conditions):
    return dict(context_sha256=projection['sha256'], state=state,
                statement='최근 약화와 보유 비중을 확인해 선제 축소를 검토합니다.', conditions=conditions,
                uses=[dict(item=item, state='NOT_USED' if not projection['context'][item] else 'CONDITIONAL',
                           reason='격리 자료를 기준으로 합니다.') for item in CONTEXT_ITEMS])


def test_common_holder_can_consider_reducing_without_quantities_or_cash(research_case):
    receipt, request = research_case

    def hide_amounts(payload):
        payload['user_inputs'].update(quantity=dict(status='UNKNOWN', value=None),
                                      available_cash=dict(status='UNKNOWN', value=None))
        payload['current_choices'] = [dict(action='HOLD', reason='기존 의견은 유지입니다.')]

    absent = update_private_context(request, hide_amounts)
    new = bound_common_holder_context(absent, receipt)
    assert new['calculations']['current_scope'] == 'KNOWN_INPUTS_ONLY'
    assert 'example' not in new['calculations']
    assert new['calculations']['current'][0]['position_quantity_before'] is None
    assert new['calculations']['current'][0]['cash_before'] is None
    assert set(holder_schema(new)['properties']['state']['enum']) == {'ADD', 'REDUCE', 'HOLD', 'REVIEW'}
    outcome = holder_finding(new, state='REDUCE', conditions=['비중과 감수할 수 있는 손실을 먼저 확인합니다.'])
    assert validate_common_holder(outcome, new) == outcome
    with pytest.raises(ValueError, match='personal_holder_action_requires_conditions'):
        validate_common_holder(dict(outcome, conditions=[]), new)
    assert set(bound_holder_context(absent, receipt)['allowed_states']) == {'HOLD', 'REVIEW'}


def test_common_holder_examples_are_calculated_without_promoting_to_known(research_case):
    receipt, request = research_case

    def use_examples(payload):
        for field in ('quantity', 'available_cash'):
            payload['user_inputs'][field]['status'] = 'EXAMPLE'

    projection = bound_common_holder_context(update_private_context(request, use_examples), receipt)
    calculations = projection['calculations']
    assert calculations['input_statuses']['quantity'] == calculations['input_statuses']['available_cash'] == 'EXAMPLE'
    assert calculations['input_statuses']['average_cost'] == 'KNOWN'
    assert calculations['input_statuses']['realized_pnl'] == 'UNKNOWN'
    assert calculations['current'][1]['state'] == 'POSITION_QUANTITY_UNKNOWN'
    assert calculations['future'][0]['assumed_fill']['state'] == 'POSITION_QUANTITY_UNKNOWN'
    examples = calculations['example']
    assert examples['scope'] == 'ASSUMED_EXAMPLES_ONLY'
    assert examples['current'][1]['assumed_trade_cash_flow'] == '-228000'
    assert examples['current'][1]['position_quantity_after'] == '125'
    future = examples['future'][0]
    assert future['unfilled'] == future['failed_before_fill'] == 'NO_TRADE'
    assert future['unfilled_comparison'] == future['failed_before_fill_comparison']
    assert future['unfilled_comparison']['historical_realized'] is None
    fill = future['assumed_fill']
    assert fill['hold_share_value'] == '814000' and fill['scenario_share_value'] == '1017500'
    assert fill['hold_unrealized'] == '-206900' and fill['scenario_cost_basis_pnl'] == '-218400'
    assert fill['assumed_trade_cash_flow'] == '-215000' and fill['cash_after'] == '35000'
    path = fill['path_at_invalidation']
    assert (path['current_to_fill'], path['fill_to_invalidation'], path['total_pnl_at_invalidation']) == (
        '-52000', '-57500', '-218400')
    assert path['same_price_pnl_at_fill_before'] == path['same_price_pnl_at_fill_after'] == '-160900'
    assert Decimal(path['additional_rr']) > 2
    be = fill['break_even_at_fill']
    assert be['fill_price'] == '8600'
    assert Decimal(be['existing_required_rise_ratio']).quantize(Decimal('0.0001')) == Decimal('0.1871')
    assert Decimal(be['changed_required_rise_ratio']).quantize(Decimal('0.0001')) == Decimal('0.1497')


def test_common_holder_quantitative_checks_and_unfunded_future_stay_conditional(research_case):
    receipt, request = research_case
    funded = bound_common_holder_context(request, receipt)
    assert funded['calculations']['current'][1]['state'] == 'ASSUMED_FILL'
    assert funded['calculations']['current'][1]['cash_after'] == '22000'
    assert funded['calculations']['current'][2]['cash_after'] == '478000'
    add = holder_finding(funded, state='ADD', conditions=['체결 가능 가격과 한도 확인'])
    assert validate_common_holder(add, funded) == add

    def insufficient(payload):
        payload['user_inputs']['available_cash'] = known('10')
        payload['current_choices'][2]['quantity'] = '101'
        del payload['future_scenarios'][0]['available_cash_at_fill']
        payload['future_scenarios'].append(dict(action='ADD', condition='가격과 수량 확인', unfilled='관찰',
                                                failed_before_fill='노출 재평가'))

    limited = bound_common_holder_context(update_private_context(request, insufficient), receipt)['calculations']
    assert limited['current'][1]['state'] == 'INSUFFICIENT_CASH' and 'cash_after' not in limited['current'][1]
    assert limited['current'][2]['state'] == 'REDUCTION_EXCEEDS_POSITION' and 'cash_after' not in limited['current'][2]
    assert limited['future'][0]['assumed_fill']['state'] == 'AVAILABLE_CASH_UNKNOWN'
    assert limited['future'][0]['assumed_fill']['path_at_invalidation']['current_forward_change'] == '-109500'
    assert 'cash_after' not in limited['future'][0]['assumed_fill']
    assert limited['future'][1]['assumed_fill']['state'] == 'PRICE_OR_QUANTITY_MISSING'
    assert limited['future'][1]['failed_before_fill_comparison']['hold_unrealized'] == '-206900'


def test_common_holder_changed_average_is_private_to_same_chart_and_company_value(research_case):
    receipt, request = research_case
    original = bound_common_holder_context(request, receipt)

    def change_average_cost(payload):
        payload['user_inputs']['average_cost'] = known('12000')

    update = bound_common_holder_context(update_private_context(request, change_average_cost), receipt)
    assert original['sha256'] != update['sha256']
    assert original['context']['stock'] == update['context']['stock']
    assert original['calculations']['current'][0]['remaining_unrealized'] == '-206900'
    assert update['calculations']['current'][0]['remaining_unrealized'] == '-386000'
    view, binding = company_input(request['ticker'])
    args = dict(receipt=receipt, as_of=AS_OF)
    before = prepare_bound_input(view, binding, personal_context=original, **args)
    after = prepare_bound_input(view, binding, personal_context=update, **args)
    assert (before.prompt, before.schema, before.catalog) == (after.prompt, after.schema, after.catalog)


def test_existing_model_runner_and_saved_result_replay_personal_context(research_case, tmp_path):
    receipt, request = research_case
    view, binding = company_input(request['ticker'])
    root = tmp_path / request['run_id']
    root.mkdir(mode=0o700)
    seen = []

    def fake_invoke(directory, binary, prompt, schema, receipt):
        seen.append(parse_prompt(prompt))
        response = model_reply(prompt, schema)
        inputs = directory / 'input'
        inputs.mkdir(mode=0o700)
        durable_bytes(inputs / 'prompt.txt', prompt, exclusive=True)
        durable_bytes(inputs / 'schema.json', encoded(schema), exclusive=True)
        durable_bytes(directory / 'response.json', response, exclusive=True)
        receipt['wrapper_invocations'] = 1
        return response

    def fake_model_runner(prepared, **kwargs):
        return run_stages(prepared, invoke=fake_invoke, **kwargs)

    plan = compile_plan(request, output=tmp_path)
    plan_sha = digest(encoded(plan))
    result = _finish_model(request, plan, root, (view, binding), receipt, Path('/not/invoked'), dict(
        plan=plan, plan_sha256=plan_sha, ticker=request['ticker'], NO_SEND=True,
        monitoring_registration='NOT_EXECUTED', financial_http=0), fake_model_runner)
    assert [stage['stage'] for stage in seen] == ['BLIND', 'ADJUDICATION']
    assert 'personal_holder_context' not in seen[0] and 'personal_holder_context' in seen[1]
    catalog = read_pinned(result['catalog'])
    saved = saved_ticker_research(catalog, ticker=request['ticker'], research_reference=request['run_id'])
    assert saved['status'] == 'RESEARCH_RESULT_READY'
    assert saved['research_context'] == {'sha256': request['research_personal_context']['sha256'], 'state': 'CONSUMED'}
    assert set(saved['holder_research']) == {'model', 'calculations', 'scope'}
    assert '"user_inputs":' not in json.dumps(saved)
    assert saved['actual_holdings'] == 'NOT_ACCESSED' and not saved['current_price_qualified']
    assert '### 보유자 조건 비교' in (root / 'NO-SEND.md').read_text()
    entry = catalog['research'][request['ticker']][request['run_id']]
    assert _bound_result(SimpleNamespace(runs=tmp_path), dict(execution=request), plan_sha) == (result['catalog'], entry)
    source = read_pinned(entry['input'])
    source['holder_context']['calculations']['current'][0]['starting_capital'] = '1'
    raw = encoded(source)
    (root / 'BOUND_INPUT.json').write_bytes(raw)
    entry['input']['sha256'] = digest(raw)
    with pytest.raises(ValueError, match='research_holder_calculation_binding_changed'):
        load_saved_research(entry, request['ticker'])
