"""Offline integration checks using the caller's accepted, local evidence."""

from copy import deepcopy
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlmodel import Session, create_engine

from app.models.security import SecurityMaster
from app.services.dated_research_model import (
    AXES, build_prompt, digest, encoded, load_bound_view, reference_catalog, validate_output,
)
from app.services.stock_chart_handoff import accept_handoff, load_handoff_receipt, security_master_lookup
from scripts.stock_chart_company_research import prepare


@pytest.fixture
def evidence():
    path = os.environ.get('TM_PLUGIN_03_PRIVATE_EVIDENCE')
    if not path:
        pytest.skip('TM_PLUGIN_03_PRIVATE_EVIDENCE must point to the local replay inputs')
    return json.loads(Path(path).read_bytes())


def arguments(evidence, ticker):
    source = evidence['cases'][ticker]
    return dict(receipt_dir=Path(source['directory']), receipt=source['receipt'], ticker=ticker,
                market=source['market'], analysis_as_of=evidence['analysis_as_of'])


@pytest.mark.parametrize('ticker', ['005930', 'MU'])
def test_direct_receipt_reaches_native_research_prompt(evidence, ticker):
    args = arguments(evidence, ticker)
    record = load_handoff_receipt(args['receipt'], artifact_dir=args['receipt_dir'])
    archive = Path(evidence['company_archive'])
    archive_sha = evidence['company_archive_sha256']
    result = prepare(**args, archive=archive, archive_sha=archive_sha)
    view, binding = load_bound_view(archive, expected_zip_sha256=archive_sha, ticker=ticker)
    prompt, schema, catalog = build_prompt(view, binding, stage='BLIND', stock_chart_receipt=record,
                                           analysis_as_of=args['analysis_as_of'])
    payload = json.loads(prompt.split(b'BOUND_RESEARCH_INPUT:\n')[1])
    handoff = record['handoff']
    external = payload['reference_catalog']['stock_chart']
    assert result['state'] == 'COMPANY_RESEARCH_INPUT_READY' and result['decision'] is None
    assert result['NO_SEND'] and not result['model_executed']
    assert payload['evidence'] == view and catalog['numeric_facts'] == reference_catalog(view)['numeric_facts']
    assert digest(prompt) == result['research_prompt_sha256']
    assert result['model_input'] == {'prompt': prompt.decode('utf-8'), 'output_schema': schema}
    assert schema['properties']['as_of']['const'] == external['analysis_as_of'] == args['analysis_as_of']
    assert external['company_evidence_as_of'] == view['as_of'] != handoff['source']['bar_as_of_label']
    ref = external['reference']
    assert ref['origin']['kind'] == 'USER_SYMBOL_QUERY' and not ref['current_authority']
    assert ref['source']['analysis_id'] and ref['code_decision']['rank'] is None
    for section in ('observations', 'code_decision', 'source'):
        assert ref[section] == handoff[section]
    assert 'analyst_interpretation' not in ref
    for row in handoff['evidence']:
        assert catalog['refs']['stock-chart:' + row['evidence_id']]['original_evidence'] == row
    if ticker == 'MU':
        assert ref['instrument']['currency'] == 'USD' and ref['observations']['flow'] is None
        assert ref['code_decision']['grade'] is None


def test_live_host_receipt_is_reused_in_company_intake(evidence, tmp_path):
    args = arguments(evidence, '086450')
    record = load_handoff_receipt(args['receipt'], artifact_dir=args['receipt_dir'])
    raw = (args['receipt_dir'] / 'exact-mcp-response.json').read_bytes()
    assert digest(raw) == evidence['host_export_sha256']
    assert json.loads(raw) == {'status': 'OK', 'handoff': record['handoff']}
    result = prepare(**args)
    first = accept_handoff(record['handoff'], artifact_dir=tmp_path)
    second = accept_handoff(record['handoff'], artifact_dir=tmp_path)
    assert (first['status'], second['status']) == ('STORED', 'ALREADY_STORED')
    assert first['artifact'] == second['artifact'] == args['receipt']
    assert prepare(**(args | {'receipt_dir': tmp_path})) == result
    assert result['state'] == 'COMPANY_EVIDENCE_UNAVAILABLE' and result['company_evidence_as_of'] is None
    assert result['decision'] is None and result['NO_SEND'] and not result['model_executed']
    assert result['technical_intake_packet']['ticker'] == '086450'
    assert all(row['metric_refs'] == [] and row.get('financial_context') is None
               for row in result['technical_intake_packet']['evidence'])
    ref = result['external_technical_reference']
    assert ref['origin']['kind'] == 'SCREENING_SNAPSHOT' and ref['source']['snapshot_id'] == 'nov11-evening'
    assert ref['evidence_ids'] == [row['evidence_id'] for row in record['handoff']['evidence']]


def test_snapshot_can_join_the_same_research_builder_with_company_evidence(evidence):
    args = arguments(evidence, '086450')
    record = load_handoff_receipt(args['receipt'], artifact_dir=args['receipt_dir'])
    # Exercise wiring with fixture-only company fields. No Dongkook financial values are inferred.
    day = '2026-11-06T00:00:00+00:00'
    view = dict(ticker=args['ticker'], market='kr', as_of=day, valuation=[], financial_numeric_catalog=[],
                financial_observations=[dict(role='PRIMARY', original_fields={'fixture': True},
                                             original_ref='test-financial', source_sha='fixture',
                                             original_quality={}, lineage_group='fixture', source_cutoff=day)],
                technical={'evidence': []}, business_mechanism={'source_context': []},
                dated_price_structure={'source_sha256': 'test-sr', 'as_of': day, 'SR': {}})
    binding = dict(byte_binding_verified=True, research_view_sha256=digest(encoded(view)))
    prompt, _, catalog = build_prompt(view, binding, stage='BLIND', stock_chart_receipt=record,
                                       analysis_as_of=args['analysis_as_of'])
    assert catalog['refs']['test-financial']['fields'] == {'fixture': True}
    assert catalog['stock_chart']['reference']['origin']['kind'] == 'SCREENING_SNAPSHOT'
    assert json.loads(prompt.split(b'BOUND_RESEARCH_INPUT:\n')[1])['evidence'] == view


def test_stock_ref_scope_output_binding_and_temporal_guards(evidence):
    args = arguments(evidence, '005930')
    record = load_handoff_receipt(args['receipt'], artifact_dir=args['receipt_dir'])
    view, binding = load_bound_view(Path(evidence['company_archive']),
                                    expected_zip_sha256=evidence['company_archive_sha256'], ticker='005930')
    with pytest.raises(ValueError, match='stock_chart_generated_after_research_cutoff'):
        build_prompt(view, binding, stage='BLIND', stock_chart_receipt=record,
                     analysis_as_of='2026-11-12T10:00:00+00:00')
    with pytest.raises(ValueError, match='company_evidence_after_research_cutoff'):
        build_prompt(view, binding, stage='BLIND', stock_chart_receipt=record,
                     analysis_as_of='2026-11-06T15:00:00+00:00')
    with pytest.raises(ValueError, match='research_cutoff_requires_timezone'):
        build_prompt(view, binding, stage='BLIND', stock_chart_receipt=record,
                     analysis_as_of='2026-11-15T03:00:00')

    _, native_schema, native_catalog = build_prompt(view, binding, stage='BLIND')
    assert native_schema['properties']['as_of']['const'] == view['as_of']
    assert native_schema['properties']['input_digest']['const'] == binding['research_view_sha256']
    assert native_catalog == reference_catalog(view)
    _, schema, catalog = build_prompt(view, binding, stage='BLIND', stock_chart_receipt=record,
                                      analysis_as_of=args['analysis_as_of'])
    ref = next(key for key in catalog['refs'] if key.startswith('stock-chart:'))
    finance = next(key for key, row in catalog['refs'].items() if row['kind'] == 'financial')
    result = dict(ticker=view['ticker'], as_of=schema['properties']['as_of']['const'],
                  input_digest=schema['properties']['input_digest']['const'], stage='BLIND',
                  thesis_comparison='NOT_COMPARED_TO_REGISTERED_THESIS', adjudication_change_reason='NOT_APPLICABLE_BLIND',
                  what_changes_mind=['Test'], uncertainty=['Test'], citations=[], NO_SEND=True,
                  Strict_NATIVE_STAGE_READY=False)
    states = ('CONDITIONAL', 'WAIT', 'REVIEW', 'UNKNOWN', 'UNKNOWN', 'UNKNOWN', 'UNKNOWN', 'MIXED')
    for axis, state in zip(AXES, states, strict=True):
        result[axis] = dict(state=state, confidence='LOW', statement='Synthetic validation only', refs=[finance])
    for fact in catalog['numeric_facts'][:2]:
        result['overall']['refs'].append(fact['ref'])
        result['citations'].append(dict(axis='overall', **fact))
    for axis in ('technical_price_structure', 'newbuyer', 'overall'):
        result[axis]['refs'].append(ref)

    def validate(candidate):
        return validate_output(encoded(candidate), view=view, binding=binding, stage='BLIND', catalog=catalog)

    accepted = validate(result)
    build_prompt(view, binding, stage='ADJUDICATION', prior=accepted, stock_chart_receipt=record,
                 analysis_as_of=args['analysis_as_of'])
    with pytest.raises(ValueError, match='exact_output_binding_mismatch'):
        build_prompt(view, binding, stage='ADJUDICATION', prior=accepted, stock_chart_receipt=record,
                     analysis_as_of='2026-11-15T04:00:00+09:00')
    for axis in ('holder_virtual', 'business_mechanism', 'market_expectations', 'structural_risk', 'valuation'):
        altered = deepcopy(result)
        altered[axis]['refs'].append(ref)
        with pytest.raises(ValueError, match='stock_chart_reference_outside_timing_scope'):
            validate(altered)
    for axis in ('overall', 'newbuyer'):
        altered = deepcopy(result)
        altered[axis]['refs'] = [ref]
        with pytest.raises(ValueError, match='stock_chart_requires_independent_company_evidence'):
            validate(altered)
    altered = deepcopy(result)
    altered['citations'].append(dict(axis='technical_price_structure', ref=ref, path='value',
                                     value=206500, unit='KRW', period='2026-11-12', basis='TEST'))
    with pytest.raises(ValueError, match='stock_chart_numeric_citation_outside_scope'):
        validate(altered)


def test_research_identity_lookup_is_read_only_and_preserves_receipt(evidence):
    args = arguments(evidence, '086450')
    receipt_path = args['receipt_dir'] / args['receipt']
    original = receipt_path.read_bytes()
    engine = create_engine('sqlite://')
    SecurityMaster.__table__.create(engine)
    with Session(engine) as session:
        row = SecurityMaster(ticker=args['ticker'], canonical_company_id='test-company',
                             canonical_security_id='test-security', company_name='Fixture', exchange='KOSDAQ',
                             identity_provider='official_exchange_identity')
        session.add(row)
        session.commit()
    queries = []

    @event.listens_for(engine, 'before_cursor_execute')
    def count(_conn, _cursor, statement, _params, _ctx, _many):
        queries.append(statement.split()[0])

    with Session(engine) as session:
        def lookup(symbol):
            return security_master_lookup(session, symbol)

        prepared = prepare(**args, lookup=lookup)
        assert prepared['external_technical_reference']['identity']['status'] == 'IDENTITY_PENDING'
        assert lookup(args['ticker']).canonical_security_id == 'test-security'
    with pytest.raises(ValueError, match='security_master_identity_conflict'):
        prepare(**args, lookup=lambda ticker: SecurityMaster(
            ticker=ticker, canonical_company_id='wrong', canonical_security_id='wrong',
            exchange='NASDAQ', company_name='Wrong market', identity_provider='official_exchange_identity'))
    assert queries == ['SELECT', 'SELECT']
    assert receipt_path.read_bytes() == original
