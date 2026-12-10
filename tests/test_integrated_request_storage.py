"""New topology persists a five-stage envelope, without inventing old model calls."""
from copy import deepcopy

import pytest

from app.services.analysis_topology import INTEGRATED, INTEGRATED_CONTRACT, research_stages
from app.services.research_request_storage import save_stage_request, load_stage_request, load_stage_response
from app.services.unified_run_artifacts import durable_json
from app.services.unified_runtime_v2 import StageResultV2, validate_stage_v2
from app.services.unified_snapshot_contract import digest


def test_five_new_stage_storage_roundtrip_and_topology_boundaries(tmp_path):
    run = 'integrated-storage-fixture'
    root = tmp_path/run
    snapshot = dict(child_binding=dict(run_id=run, market='kr', source_generation='source-fixture',
        cutoff='dated', analysis_topology=INTEGRATED), collection=dict(market='kr',
        production_envelope=dict(generation_id=run), monitoring_input=dict(source_generation_id='source-fixture')))
    inputs = {}
    for stage in research_stages(INTEGRATED):
        req = dict(contract=INTEGRATED_CONTRACT, run_id=run, stage=stage, snapshot_sha256=digest(snapshot),
            snapshot=snapshot, inputs=deepcopy(inputs), configuration_sha256=digest('config'))
        proof = save_stage_request(root, req)
        path = root/stage.lower()/'request.json'
        assert load_stage_request(path, expected_logical_sha256=proof['logical_request_sha256'],
            expected_storage_sha256=proof['storage_record_sha256']) == req
        result = StageResultV2(runtime_contract=INTEGRATED_CONTRACT, run_id=run, generation_id=run,
            stage=stage, snapshot_sha256=digest(snapshot), request_sha256=digest(req), status='PASS', output={})
        validate_stage_v2(result, req)
        durable_json(path.with_name('response.json'), result.model_dump(mode='json'), exclusive=True)
        assert load_stage_response(path.with_name('response.json'), req) == result.model_dump(mode='json')
        inputs[stage] = result.model_dump(mode='json')
    assert all(not (root/s).exists() for s in ('core', 'a', 'b', 'b2', 'deliver'))
    changed = deepcopy(req)
    changed['stage'] = 'B2'
    with pytest.raises(ValueError, match='logical_scope'):
        save_stage_request(root, changed)
    changed = deepcopy(req)
    changed['snapshot']['child_binding']['analysis_topology'] = 'MISSPELLED'
    with pytest.raises(ValueError, match='unknown_analysis_topology'):
        save_stage_request(root, changed)
    record = load_stage_request(root/'investment_decision/request.json')
    record['inputs']['A'] = record['inputs']['BUSINESS_CORE']
    with pytest.raises(ValueError, match='logical_scope'):
        save_stage_request(root, record)
