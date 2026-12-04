"""Original synthetic Kiwoom pages → retained seal → actual MARKET context, with no live calls."""

from copy import deepcopy
from datetime import timedelta
import json
import shutil
import socket

import pytest

from app.services.canonical_market_projection import _project_market_context
from app.services.production_source_seal import corpus_index, verify_collection_seal
from app.services.retained_kr_completed_market import (
    DIRECTORY, freeze_retained_kr_completed_market, read_retained_kr_completed_market,
)
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from app.services.unified_source_policy import UnifiedSourcePolicy
from tests.test_kiwoom_rest_market_context import OBSERVED_AT, SESSION_DATE
from tests.test_post_r22_ng08_market_root import captured_market as original_captured_market
from tests.test_r2b_r5_market_adapter import fixture as market_fixture


POLICY = UnifiedSourcePolicy(frozenset({'kiwoom_rest'}))


@pytest.fixture
def captured_market(tmp_path, monkeypatch):
    return original_captured_market.__wrapped__(tmp_path, monkeypatch)


def _seal(source, frozen):
    value = dict(contract='production-source-collection-seal-v1', generation_id=frozen['generation_id'],
        source_plan_sha256=digest(frozen), slot_dispositions={'status': 'PASS'}, files=corpus_index(source))
    value['receipt_sha256'] = digest(value)
    durable_json(source.parent / 'source-seal.json', value)
    return value


def regular_archive(tmp_path, captured_market):
    native, expected = captured_market(continuing=True)
    archive = tmp_path / 'regular-archive'
    source = archive / ('kr-' + str(SESSION_DATE)) / 'source'
    shutil.copytree(native['root'], source / 'markets/kr')
    reads = json.loads((native['root'] / 'plan.json').read_bytes())['reads']
    frozen = dict(generation_id=native['run_id'], selected_market='kr', sessions={'kr': str(SESSION_DATE)},
        frozen_at=native['start'].isoformat(), candidate={'kr_market_reads': reads}, kr_local_cap=5)
    durable_json(source / 'production-frozen-source-plan.json', frozen)
    durable_json(source / 'acquisition-outcome.json', dict(completed_at=native['cutoff'].isoformat()))
    durable_json(source / 'markets/kr-query.json', dict(observed_at=OBSERVED_AT.isoformat()))
    seal = _seal(source, frozen)
    current = dict(scope='SELECTED_ORIGINAL_RESEARCH_V1', execution_purpose='EXACT_RESEARCH_NO_SEND',
        generation_id='SYNTHETIC-EXACT', selected_market='kr', sessions={'kr': str(SESSION_DATE)},
        frozen_at=(OBSERVED_AT + timedelta(hours=14)).isoformat(), research_kr_archive_root=str(archive))
    return source, current, expected, seal


def test_same_session_original_pages_are_replayed_before_current_seal(tmp_path, captured_market, monkeypatch):
    source, frozen, expected, original_seal = regular_archive(tmp_path, captured_market)

    def no_network(*args, **kwargs):
        pytest.fail('retained market replay must not collect')

    monkeypatch.setattr(socket.socket, 'connect', no_network)
    root = tmp_path / 'research/source'
    result = freeze_retained_kr_completed_market(root, frozen, policy=POLICY)
    assert result['status'] == 'AVAILABLE_SAME_COMPLETED_SESSION'
    assert result['value']['sectors'] == expected['sectors']
    assert result['value']['breadth'] == expected['breadth']
    assert set(result['value']) == {'sectors', 'breadth', 'breadth_by_scope'}
    assert result['original_source_time'] == OBSERVED_AT.isoformat()
    assert result['original_source_seal_sha256'] == original_seal['receipt_sha256']
    assert result['new_financial_http'] == result['new_model_calls'] == 0
    assert result['aggregate_flows']['value']['economic_use'] is False
    assert not result['current_price_replaced']
    assert read_retained_kr_completed_market(root, frozen, policy=POLICY) == result
    assert corpus_index(source) == original_seal['files']
    # A new collection's ordinary corpus seal binds every copied original byte.
    seal = _seal(root, frozen)
    verify_collection_seal(root, seal, frozen)
    assert DIRECTORY + '/receipt.json' in seal['files']
    copied = next((root / DIRECTORY / 'source/markets/kr').glob('*.body'))
    copied.write_bytes(copied.read_bytes() + b' ')
    with pytest.raises(ValueError, match='production_source_seal_changed'):
        verify_collection_seal(root, seal, frozen)
    with pytest.raises(ValueError, match='original_hash_mismatch'):
        read_retained_kr_completed_market(root, frozen, policy=POLICY)


def test_missing_or_not_yet_available_archive_is_explicit_unavailable(tmp_path, captured_market):
    source, frozen, _, _ = regular_archive(tmp_path, captured_market)
    missing = dict(frozen, research_kr_archive_root=str(tmp_path / 'absent'))
    result = freeze_retained_kr_completed_market(tmp_path / 'missing/source', missing, policy=POLICY)
    assert result['status'] == 'OPTIONAL_UNAVAILABLE' and result['value'] is None
    assert result['reason'] == 'NO_SEALED_REGULAR_SOURCE_FOR_COMPLETED_SESSION'
    assert read_retained_kr_completed_market(tmp_path / 'missing/source', missing, policy=POLICY) == result
    before = dict(frozen, frozen_at=OBSERVED_AT.isoformat())
    future = freeze_retained_kr_completed_market(tmp_path / 'early/source', before, policy=POLICY)
    assert future['status'] == 'OPTIONAL_UNAVAILABLE'
    assert future['reason'] == 'REGULAR_SOURCE_NOT_AVAILABLE_AT_RESEARCH_CUTOFF'
    assert not (tmp_path / 'early/source' / DIRECTORY / 'source').exists()


def test_original_integrity_and_wrong_session_are_not_silently_relabelled(tmp_path, captured_market):
    source, frozen, _, _ = regular_archive(tmp_path, captured_market)
    raw = next((source / 'markets/kr').glob('*.body'))
    original = raw.read_bytes()
    raw.write_bytes(original + b' ')
    with pytest.raises(ValueError, match='production_source_seal_changed'):
        freeze_retained_kr_completed_market(tmp_path / 'tamper/source', frozen, policy=POLICY)
    raw.write_bytes(original)
    original_frozen = json.loads((source / 'production-frozen-source-plan.json').read_bytes())
    original_frozen['sessions']['kr'] = '2026-08-24'
    durable_json(source / 'production-frozen-source-plan.json', original_frozen)
    _seal(source, original_frozen)
    with pytest.raises(ValueError, match='original_scope_or_time_mismatch'):
        freeze_retained_kr_completed_market(tmp_path / 'wrong-session/source', frozen, policy=POLICY)


def research_market_parts(retained, frozen):
    packet, seed, graph = market_fixture('kr', run=frozen['generation_id'])
    source = packet['market_sources']
    current = dict(indices=[dict(symbol=symbol, label=symbol, close=100 + index, return_pct=1,
        source_ref=f'kiwoom:ka20009:{symbol}:{SESSION_DATE}') for index, symbol in enumerate(('KOSPI', 'KOSDAQ'))],
        sectors=[], breadth=None, breadth_by_scope=[])
    source['component'].update(value=current, value_sha256=digest(current), session=str(SESSION_DATE),
        original_source_time=frozen['frozen_at'])
    source.update(cutoff=frozen['frozen_at'], retained_completed_context=retained,
        aggregate_flows=dict(status='OPTIONAL_UNAVAILABLE', value=None, denial='AGGREGATE_FLOW_ROWS_NOT_QUALIFIED'))
    seed.update(started_at=frozen['frozen_at'], attempt_hashes={'kr': digest(source)},
        run_acquisitions=dict(night=digest(None)))
    publications = dict(contract='fresh-publication-replay-v1', run_id=frozen['generation_id'],
        providers={}, value_sha256=digest({}))
    graph.update(markets={'kr': deepcopy(source)}, run_seed_sha256=digest(seed),
        publication_context=publications, night=None)
    packet.update(market_sources=deepcopy(source), run_seed_sha256=digest(seed), authority_graph_sha256=digest(graph),
        publication_context=publications, night_and_publication_context=None)
    return packet, seed, graph


def test_retained_fields_reach_market_input_with_original_provenance_and_flow_limits(tmp_path, captured_market):
    _, frozen, expected, _ = regular_archive(tmp_path, captured_market)
    retained = freeze_retained_kr_completed_market(tmp_path / 'research/source', frozen, policy=POLICY)
    packet, seed, graph = research_market_parts(retained, frozen)
    original = deepcopy(packet)
    result = _project_market_context(packet, seed, graph, expected_authority_sha256=digest(graph), execution_metadata={})
    facts = result['packet']['market_context']['fact_catalog']
    sectors = [row for row in facts if row['fact_type'] == 'market_cross_section_sector']
    breadth = [row for row in facts if row['fact_type'] == 'market_breadth_counts']
    assert sectors and breadth
    assert all(row['fields']['original_observed_at'] == OBSERVED_AT.isoformat() for row in sectors + breadth)
    assert all('/retained_completed_context/' in result['receipt']['source_refs'][row['fact_id']][0]
        for row in sectors + breadth)
    indices = [row for row in facts if row['fact_type'] == 'market_cross_section_index']
    assert len(indices) == 2
    assert all('/component/value/indices/' in result['receipt']['source_refs'][row['fact_id']][0] for row in indices)
    assert {row['fields']['close'] for row in indices} == {100, 101}
    context = result['context']
    assert context['retained_completed_market_reference']['used_fields'] == [
        'sectors', 'breadth', 'breadth_by_scope', 'aggregate_flows']
    assert context['retained_completed_market_reference']['original_received_at'] == retained['original_received_at']
    flows = [row for row in facts if row['fact_type'] == 'market_flow']
    assert len(flows) == 6 and not result['packet']['market_context']['adapter_context']['market_flows']
    assert all(row['fields']['renderer_only'] and not row['fields']['today_signal_eligible'] for row in flows)
    assert not context['dated_aggregate_flow_references']['directional_citation_eligible']
    from app.services.model_input_projection import project_context
    wire, _ = project_context('MARKET', context)
    assert wire['retained_completed_market_reference']['target_session'] == str(SESSION_DATE)
    assert wire['retained_completed_market_reference']['original_source_time'] == OBSERVED_AT.isoformat()
    assert packet == original

