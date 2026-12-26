"""Probe the shared transport's original pre-dispatch guards without executing a worker."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services import production_model_transport as transport
from app.services import research_no_send_run
from app.services.unified_snapshot_contract import encoded


PROMPT_LIMIT = 640 * 1024
SCHEMA_LIMIT = 384 * 1024


class SizeGuardsPassed(Exception):
    """Stop immediately after input/schema checks, before call accounting or dispatch."""


def _payload(prompt_bytes, schema_bytes=None):
    context = {}
    suffix = '\nFROZEN_CONTEXT:\n{}\n'
    prompt = 'x' * (prompt_bytes - len(suffix.encode())) + suffix
    schema = {'type': 'object'}
    if schema_bytes is not None:
        schema['description'] = ''
        schema['description'] = 'x' * (schema_bytes - len(encoded(schema)))
        assert len(encoded(schema)) == schema_bytes
    assert len(prompt.encode()) == prompt_bytes
    return dict(prompt=prompt, input=context, response_schema=schema)


def _probe(monkeypatch, *, market, quality, size, schema_bytes=None, total=0,
           retry=False, frozen=True, expected='pass'):
    profile = transport.SOL_62_HIGH_V1
    item = object.__new__(transport.OfficialProductionModelTransport)
    identity = {'quality_first_attempt_cap': 3, 'quality_through_stage': 'BUSINESS_CORE'} if quality else {}
    original_identity = deepcopy(identity)
    scope = {'slot_id': 'core-1', 'market': market, 'subjects': ['T']}
    item._worker_group_stop = False
    item.observations = {}
    item.execution_profile = profile
    item.binding = SimpleNamespace(executable='not-a-real-executable')
    item.cycle = (market, 'synthetic')
    item.saved_plan = None
    item.call_budget = SimpleNamespace(
        plan=object() if frozen else None, maximum=3, timeout_retry_cap=0,
        retry_enabled=True, b2_retry_policy=None, split_core=False,
        resolve_scope=lambda *a: scope, run_ledger=SimpleNamespace(identity=identity),
        consume=lambda *a, **k: pytest.fail('must not consume an invocation'),
    )
    item.counts = {}
    item.total = total
    item.secrets = ()
    item.worker_factory = lambda *a, **k: pytest.fail('must not dispatch')

    monkeypatch.setattr(transport, 'validate_binding', lambda *a, **k: None)
    monkeypatch.setattr(research_no_send_run, 'current_stage_timer', lambda: object())

    def stop_after_size_checks(*a, **k):
        raise SizeGuardsPassed

    monkeypatch.setattr(transport.SolHighWirePolicy, 'for_profile', staticmethod(stop_after_size_checks))
    request = item._request_once_spaced(_payload(size, schema_bytes), model=profile.model,
        effort=profile.effort, timeout=profile.timeout_seconds, stage='BUSINESS_CORE',
        panel='T', slot_scope=scope, retry=retry)

    if expected == 'pass':
        with pytest.raises(SizeGuardsPassed):
            asyncio.run(request)
    elif expected == 'size':
        with pytest.raises(transport.ModelPromptSizeExceeded) as rejected:
            asyncio.run(request)
        assert rejected.value.receipt['prompt_bytes'] == size
        assert rejected.value.receipt['limit_bytes'] == (PROMPT_LIMIT if frozen else SCHEMA_LIMIT)
        assert rejected.value.receipt['model_transmitted'] is False
        assert rejected.value.receipt['physical_call_consumed'] is False
    elif expected == 'schema':
        with pytest.raises(ValueError, match='schema_exceeds_384KiB'):
            asyncio.run(request)
    else:
        with pytest.raises(ValueError, match='model_call_budget_exhausted'):
            asyncio.run(request)
    assert identity == original_identity
    assert item.total == total and item.counts == {}


@pytest.mark.parametrize('market', ['kr', 'us'])
@pytest.mark.parametrize('quality', [False, True])
@pytest.mark.parametrize('size', [512*1024-1, 512*1024, 512*1024+1, 550181, PROMPT_LIMIT])
def test_shared_prompt_limit_accepts_same_bytes_without_a_call(monkeypatch, market, quality, size):
    _probe(monkeypatch, market=market, quality=quality, size=size)


@pytest.mark.parametrize('market', ['kr', 'us'])
@pytest.mark.parametrize('quality', [False, True])
def test_shared_640kib_hard_stop_remains(monkeypatch, market, quality):
    _probe(monkeypatch, market=market, quality=quality, size=PROMPT_LIMIT+1, expected='size')


@pytest.mark.parametrize('size', [549483, 550181, 549477])
def test_previous_mac_qc_overflow_lengths_reach_same_post_size_boundary(monkeypatch, size):
    # Actual retained prompt lengths, synthetic content (not a replay of the original request).
    _probe(monkeypatch, market='us', quality=True, size=size)


@pytest.mark.parametrize('quality', [False, True])
def test_schema_limit_not_changed(monkeypatch, quality):
    _probe(monkeypatch, market='us', quality=quality, size=550181, schema_bytes=SCHEMA_LIMIT)
    _probe(monkeypatch, market='us', quality=quality, size=550181, schema_bytes=SCHEMA_LIMIT+1,
           expected='schema')


@pytest.mark.parametrize('quality', [False, True])
def test_no_plan_does_not_get_new_allowance(monkeypatch, quality):
    _probe(monkeypatch, market='us', quality=quality, size=SCHEMA_LIMIT, frozen=False)
    _probe(monkeypatch, market='us', quality=quality, size=SCHEMA_LIMIT+1, frozen=False,
           expected='size')


def test_large_prompt_does_not_bypass_call_accounting_preflight(monkeypatch):
    _probe(monkeypatch, market='us', quality=True, size=550181, total=3, expected='budget')
    _probe(monkeypatch, market='us', quality=True, size=550181, retry=True, expected='budget')
