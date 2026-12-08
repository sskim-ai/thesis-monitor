"""Pre-model failures close truthfully without another financial/model dispatch."""

import asyncio
from datetime import datetime
import json
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.jobs import exact_research as runtime
from app.services.research_artifact_budget import FREE_GUARD
from app.services.research_failure_diagnostic import ModelRuntimeFreeSpaceError, exception_diagnostic
from tests.test_exact_research_runtime import transport


def test_low_space_is_recorded_before_financial_collection(tmp_path, monkeypatch):
    def low_space():
        raise ModelRuntimeFreeSpaceError(FREE_GUARD - 1, FREE_GUARD)

    async def source(**kwargs):
        pytest.fail('low disk must be rejected before any financial collection')

    monkeypatch.setattr(runtime, '_local_model_runtime_preflight', low_space)
    directory = tmp_path/'common'
    result = asyncio.run(runtime.run_exact_research(transport(), policy={},
        configuration_sha256='c'*64, directory=directory, settings=Settings(_env_file=None),
        source_factory=source))
    assert result['status'] == 'PARTIAL'
    assert result['missing'] == ['EXACT_RESEARCH_RUNTIME_PREFLIGHT_FAILED']
    assert result['accounting'] == dict(financial_http=0, model_invocations=0, providers={})
    saved = json.loads((directory/'first-failure.json').read_bytes())
    assert saved['stage'] == 'RUNTIME_PREFLIGHT'
    assert saved['diagnostic']['stable_error_code'] == 'local_model_runtime_free_space_guard'
    assert saved['diagnostic']['disk'] == dict(free_bytes=FREE_GUARD-1, minimum_free_bytes=FREE_GUARD)
    assert not (directory/'source').exists()


def test_adapter_failure_after_real_source_admission_has_closed_partial(tmp_path, monkeypatch):
    from app.services import prospective_class_c_owner as registration
    from tests import exact_research_fixture
    from tests.test_exact_research_source import CAPS

    frame = transport()
    scope = frame['request_scope']
    at = datetime.fromisoformat(scope['analysis_as_of'])
    scope.update(provider_caps=CAPS, max_http=sum(CAPS.values()), kiwoom_lane_start_sequence=0)
    scope['execution_window']['completed_session'] = registration.completed_clock('us', at)['target']
    calls = []

    async def source(**kwargs):
        directory = kwargs['directory']/'source'
        directory.mkdir()
        child, proof, ledger, cleanup = await asyncio.to_thread(exact_research_fixture.admitted_exact_child,
            directory, 'us', scope['ticker'], cutoff=at, transport=kwargs['transport'])

        def close():
            calls.append('cleanup')
            cleanup()

        return child, proof, ledger, close

    def adapter(**kwargs):
        calls.append('preflight')
        raise ModelRuntimeFreeSpaceError(FREE_GUARD - 1, FREE_GUARD)

    monkeypatch.setattr(runtime, 'runtime_code_identity', lambda: 'stable-test-runtime')
    directory = tmp_path/'common'
    result = asyncio.run(runtime.run_exact_research(frame, policy={},
        configuration_sha256='c'*64, directory=directory, settings=Settings(_env_file=None),
        source_factory=source, adapter_factory=adapter))
    assert calls == ['preflight', 'cleanup']
    assert result['status'] == 'PARTIAL' and result['NO_SEND']
    assert result['missing'] == ['EXACT_RESEARCH_MODEL_PREFLIGHT_FAILED']
    assert result['accounting']['model_invocations'] == 0
    assert result['first_failure']['stage'] == 'MODEL_PREFLIGHT'
    assert json.loads((directory/'RESULT.json').read_bytes()) == result
    assert not (directory/'unified-snapshot-runs').exists()


@pytest.mark.parametrize('state', [
    dict(model_total=1, pending=None, runtime={}),
    dict(model_total=0, pending={'model':'in-flight'}, runtime={}),
    dict(model_total=0, pending=None, runtime={'pending':{'physical':'in-flight'}}),
])
def test_inflight_or_consumed_work_cannot_be_called_pre_model_settled(state):
    assert not runtime._settled_before_model(SimpleNamespace(state=lambda: state))


def test_cleanup_is_secondary_and_attempts_both_owners(tmp_path):
    calls = []

    def owner_close():
        calls.append('owner')
        raise ValueError('first_cleanup_error_with_private_payload')

    def cleanup():
        calls.append('authority')
        raise OSError(5, 'second_cleanup_error_with_private_payload')

    with pytest.raises(ValueError):
        runtime._close_source(tmp_path, SimpleNamespace(owner=SimpleNamespace(close=owner_close)), cleanup)
    assert calls == ['owner', 'authority']
    raw = (tmp_path/'cleanup-failure.json').read_text()
    assert 'private_payload' not in raw
    assert [row['phase'] for row in json.loads(raw)['failures']] == [
        'SOURCE_OWNER_CLOSE', 'SOURCE_AUTHORITY_CLEANUP']


def test_generic_exception_never_exports_arguments_or_fake_details():
    error = ValueError('Bearer sensitive-value /Users/private/path source text')
    error.diagnostics = {'fields':[{'field':'overall_reason','rule':'TRADE_INSTRUCTION'}]}
    value = exception_diagnostic(error)
    assert value == dict(exception_class='ValueError', application_frames=[])
