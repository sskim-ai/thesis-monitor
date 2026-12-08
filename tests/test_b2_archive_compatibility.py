"""Reviewed archive validators can be read or bounded-supplemented, never reused as live authority."""
import asyncio
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json

import pytest

from app.services import new_buyer_request_owner as owner
from app.services import new_buyer_compact_output as compact
from app.services import production_b2_execution as execution
from app.services import production_model_transport as wire
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests.test_b2_compact_output import _wire, request_and_auth
from tests.test_c22bf_timeout import FixtureWorker
from tests.test_c22y_sol_high_contract import installation  # noqa: F401 -- pytest fixture registration
from tests.test_production_b2_execution import Transport


def archived(request, auth):
    return auth.model_copy(update={'validator_sha256': execution._LEGACY_COMPACT_VALIDATOR_SHA256})


@pytest.mark.parametrize('field', ['request_sha256', 'prompt_sha256', 'schema_sha256', 'policy_sha256',
    'authority_sha256', 'generation_id', 'source_generation_id', 'owner_sha256', 'core_sha256',
    'pass_a_sha256', 'pass_b_sha256', 'source_envelope_sha256', 'validator_sha256'])
def test_compatibility_changes_only_known_validator_pin(field):
    request, auth, binding = request_and_auth(compact_wire_contract=compact.LEGACY_CONTRACT)
    old = archived(request, auth)
    execution.verify_authorization(request, old, **binding, archived=True)
    damaged = old.model_copy(update={field: digest('unrelated')})
    with pytest.raises(ValueError, match='authority_mismatch|authorization_drift'):
        execution.verify_authorization(request, damaged, **binding, archived=True)
    with pytest.raises(ValueError, match='authorization_drift'):
        execution.verify_authorization(request, old, **binding)


def test_ordinary_dispatch_refuses_archived_pin_before_any_model_call(tmp_path):
    request, auth, binding = request_and_auth(compact_wire_contract=compact.LEGACY_CONTRACT)
    raw = json.dumps(_wire(request['output_schema']['anyOf'][0])).encode()
    transport = Transport([raw])
    with pytest.raises(ValueError, match='authorization_drift'):
        asyncio.run(execution.execute_b2(request, archived(request, auth), current_binding=binding,
            transport=transport, directory=tmp_path/'regular'))
    assert transport.calls == [] and not (tmp_path/'regular').exists()


def test_approved_saved_plan_uses_exact_archived_wire_once(installation, tmp_path):  # noqa: F811 -- injected fixture
    request, auth, binding = request_and_auth(compact_wire_contract=compact.LEGACY_CONTRACT)
    old = archived(request, auth)
    original = deepcopy(request)
    raw = json.dumps(_wire(request['output_schema']['anyOf'][0])).encode()
    transport = wire.saved_b2_transport(binding=json.loads(json.dumps(asdict(installation[1]), default=str)),
        runtime_root=tmp_path/'runtime', market='us', opening_session='2026-12-04',
        invocation_run_id='archived-compact-supplement', base_terminal_sha256=digest('retained-base-terminal'),
        candidates=[(request, old, binding)], collection_end=datetime.now(timezone.utc)+timedelta(seconds=900))
    calls = []

    async def worker(*args, **kwargs):
        return FixtureWorker(raw, calls)

    transport.worker_factory = worker
    directory = tmp_path/'saved'
    result = asyncio.run(execution.execute_b2(request, old, current_binding=binding,
        transport=transport, directory=directory))
    assert request == original
    assert len(calls) == transport.total == 1 and result['status'] == 'PASS'
    assert calls[0]['maximum'] == 1
    assert execution.verify_accepted_artifact(directory, result, old.model_dump(mode='json'), archived=True) == request
    with pytest.raises(ValueError, match='authorization_drift'):
        execution.verify_accepted_artifact(directory, result, old.model_dump(mode='json'))
    assert execution.recover_saved_b2(request, old, current_binding=binding, directory=directory) == result
    (directory/'attempt-1/response.raw').write_bytes(raw + b' ')
    with pytest.raises(ValueError, match='artifact_drift'):
        execution.verify_accepted_artifact(directory, result, old.model_dump(mode='json'), archived=True)


def test_new_personal_context_requires_current_validator_modules(monkeypatch):
    from app.services.exact_research_holder_review import build_context
    from app.services.new_buyer_base_contract import output_schema
    from tests.test_exact_research_runtime import transport
    from tests.test_newbuyer_b2_v2 import inputs

    data = inputs()
    frozen, binding = data['v1_request'], request_and_auth()[2]
    sub = frozen['subject']
    sub['frozen_authority'] = {key: digest(key) for key in ('core', 'pass_a', 'accepted_b', 'context')}
    frozen['output_schema'] = output_schema(sub)
    frozen['request_sha256'] = digest({k: v for k, v in frozen.items() if k != 'request_sha256'})
    frame = transport(ticker=sub['ticker'], with_holder=True)
    context = build_context(frame['holder_context'], frame['stock_reference'], ticker=sub['ticker'],
        completed_session='2026-12-03', analysis_as_of=frame['request_scope']['analysis_as_of'])
    request = owner.build_request(**data, compact_wire=True, personal_holder_context=context)
    auth = execution.authorize_b2(request, **binding, execution_profile=SOL_HIGH_V1)
    execution.verify_authorization(request, auth, **binding)
    with pytest.raises(ValueError, match='authorization_drift'):
        execution.verify_authorization(request, archived(request, auth), **binding, archived=True)
    original_sha = execution.file_sha
    monkeypatch.setattr(execution, 'file_sha', lambda module: digest('changed-private-validator')
        if module.__name__.endswith('.exact_research_holder_review') else original_sha(module))
    with pytest.raises(ValueError, match='authorization_drift'):
        execution.verify_authorization(request, auth, **binding)


def test_new_single_evidence_wire_cannot_borrow_an_archived_validator():
    request, auth, binding = request_and_auth()
    assert request['contract'] == compact.CONTRACT
    for pin in (execution._LEGACY_COMPACT_VALIDATOR_SHA256,
                execution._HANDOFF_VALIDATOR_PINS[(True, False, False)]):
        with pytest.raises(ValueError, match='authorization_drift'):
            execution.verify_authorization(request, auth.model_copy(update={'validator_sha256': pin}),
                **binding, archived=True)


def test_handoff_original_wire_reads_without_granting_new_dispatch():
    request, auth, binding = request_and_auth(compact_wire_contract=compact.LEGACY_CONTRACT)
    old = auth.model_copy(update={'validator_sha256': execution._HANDOFF_VALIDATOR_PINS[(True, False, False)]})
    execution.verify_authorization(request, old, **binding, archived=True)
    with pytest.raises(ValueError, match='authorization_drift'):
        execution.verify_authorization(request, old, **binding)
