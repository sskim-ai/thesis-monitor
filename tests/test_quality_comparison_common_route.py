"""Regular-comparable bounded QC; no provider/model/operating DB calls."""
from copy import deepcopy
from types import SimpleNamespace
import socket
import sqlite3

import pytest

from app.services import quality_comparison_run as qc
from app.services.analysis_topology import INTEGRATED, LEGACY
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.production_model_profile import SolHighCallBudget
from tests import test_quality_comparison_admission as fixture


@pytest.fixture(autouse=True)
def no_external_calls(monkeypatch):
    def denied(*a, **kw):
        raise AssertionError('no external calls')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def _cfg(**kw):
    return dict(dict(mode='STAGE', through_stage='BUSINESS_CORE', first_attempt_cap=3), **kw)


def test_current_topology_is_default_and_not_silently_overridden():
    config = SimpleNamespace(analysis_topology=INTEGRATED)
    assert qc._regular_qc_topology(config) == INTEGRATED
    assert qc._regular_qc_topology(config, INTEGRATED) == INTEGRATED
    with pytest.raises(ValueError, match='topology_mismatch'):
        qc._regular_qc_topology(config, LEGACY)
    assert qc._regular_qc_topology(SimpleNamespace()) == LEGACY


@pytest.mark.parametrize('bad', [
    {'first_attempt_cap': 0}, {'first_attempt_cap': True}, {'first_attempt_cap': '3'},
    {'mode': 'FULL'}, {'quality_resume': {'old': True}},
    {'execution_override': {'old': True}}, {'through_stage': None},
])
def test_invalid_bounded_scope_is_denied(bad):
    with pytest.raises(ValueError, match='bounded_regular_stage_only'):
        qc._validate_first_attempt_scope(_cfg(**bad))


def test_prefix_is_exact_and_excludes_decision_and_recovery_slots():
    plan = SimpleNamespace(topology=INTEGRATED, slots=[
        SimpleNamespace(stage=s) for s in ('MARKET','BUSINESS_CORE','BUSINESS_CORE','INVESTMENT_DECISION')],
        core_recovery_slots=[SimpleNamespace(stage='BUSINESS_CORE')])
    assert qc._first_attempt_prefix(_cfg(), plan) == ['MARKET','BUSINESS_CORE','BUSINESS_CORE']
    for cap in (2, 4):
        with pytest.raises(ValueError, match='count_mismatch'):
            qc._first_attempt_prefix(_cfg(first_attempt_cap=cap), plan)


@pytest.mark.parametrize('ordinal,slot,total,stage,reason', [
    (2, 'core-1', 1, 'BUSINESS_CORE', 'first_attempt_cap_or_retry'),
    (1, 'recovery-1', 1, 'BUSINESS_CORE', 'first_attempt_cap_or_retry'),
    (1, 'core-2', 3, 'BUSINESS_CORE', 'first_attempt_cap_or_retry'),
    (1, 'decision', 1, 'INVESTMENT_DECISION', 'later_stage_call'),
])
def test_bounded_intent_rejects_before_mutation(ordinal, slot, total, stage, reason):
    ledger = object.__new__(SelectedRunLedger)
    ledger.identity = dict(children={'kr':{}}, staged_markets=True, quality_source={'market':'kr'},
        quality_first_attempt_cap=3, quality_through_stage='BUSINESS_CORE', analysis_topology=INTEGRATED)
    state = dict(active_markets=['kr'], model_total=total, models={'kr':{'slot_ids':['market','core-1','core-2','decision']}})
    before = deepcopy(state)
    with pytest.raises(ValueError, match=reason):
        ledger._apply(state, 'INTENT', dict(kind='MODEL', market='kr', stage=stage, slot=slot,
            attempt=dict(ordinal=ordinal)))
    assert state == before


def test_confirmed_timeout_is_recorded_before_bounded_stop():
    budget = object.__new__(SolHighCallBudget)
    calls = []
    attempt, proof = {'ordinal':1}, {'proof':'synthetic'}
    budget._verify_plan = lambda: None
    budget.retry_enabled = True
    budget.active_attempts = {'s':attempt}
    budget.attempts = {'s':[attempt]}
    budget.run_intents = {'s':'intent'}
    budget._journal_state = lambda event, **kw: calls.append((event,kw))
    budget.run_ledger = SimpleNamespace(identity={'quality_first_attempt_cap':3},
        model_confirmed_timeout=lambda *a: calls.append(('ledger',a)))
    budget.stop = lambda: calls.append(('stop',None))
    with pytest.raises(ValueError, match='confirmed_timeout_no_retry'):
        budget.confirmed_timeout('s',proof)
    assert calls == [('TIMEOUT_CONFIRMED',{'slot_id':'s','proof':proof}), ('ledger',('intent',proof)), ('stop',None)]


def test_real_ledger_prefix_completes_only_approved_physical_calls(tmp_path):
    # Existing durable QC fixture, with exact bounded prefix and common budget.
    _, _, _, plan, ledger, budget = fixture._accounting(tmp_path, market='kr', through='MARKET', first_attempt_cap=1)
    fixture._accept(budget, plan.slots[0], 1)
    from app.services.selected_run_lifecycle import _quality_prefix_accounting
    a = _quality_prefix_accounting(ledger.state(),ledger.identity,'kr','MARKET')
    assert a['model_invocations'] == 1 and a['accepted_slots'] == [plan.slots[0].slot_id]
    ledger._event('QUALITY_STAGE_COMPLETE', market='kr',stage='MARKET',plan_sha256=plan.sha256,
        accounting=a,result_sha256='0'*64)
    assert ledger.state()['state'] == 'QUALITY_STAGE_COMPLETE_NO_SEND'


def test_real_ledger_refuses_wrong_prefix_at_admission(tmp_path):
    with pytest.raises(ValueError, match='first_attempt_count_mismatch'):
        fixture._accounting(tmp_path, market='kr', through='MARKET', first_attempt_cap=2)


def test_read_real_regular_report_configuration_without_enabling_delivery(monkeypatch, tmp_path):
    from app.jobs import unified_market_snapshot as regular
    config = SimpleNamespace(analysis_topology=INTEGRATED, one_shot=None, enabled=True,
        mode='LIVE_REPORT_SEND', all_stage_timeout_retry=True, model_execution_policy='ALL_MODEL_STAGE_TWO_RETRY_V2',
        core_timeout_retry_mode='SPLIT_SINGLETON_V2', run_root=tmp_path/'operating')
    cfg = dict(contract=qc.CONTRACT, enabled=True, mode='STAGE', through_stage='BUSINESS_CORE',
        first_attempt_cap=3, analysis_topology=INTEGRATED, manifest='manifest', manifest_sha256='pin',
        test_id='qc-common-route', regular_configuration='regular', regular_configuration_sha256='pin',
        candidate={'commit':'candidate'}, output_root=tmp_path/'trial', not_before='unused', deadline='unused',
        selected_subjects=['000660','005490','086280'], schedule={}, queue={'job_root':tmp_path/'queue'}, NO_SEND=True)
    manifest = {'origin':{'market':'kr','subjects':cfg['selected_subjects']},'original':{}}
    monkeypatch.setattr(regular,'read_local_configuration',lambda *a: config)
    monkeypatch.setattr(qc,'_private',lambda *a: deepcopy(cfg))
    monkeypatch.setattr(qc,'_pin',lambda *a:'pin')
    monkeypatch.setattr(qc,'_git_identity',lambda :cfg['candidate'])
    monkeypatch.setattr(qc,'_json',lambda *a:manifest)
    monkeypatch.setattr(qc,'_execution_choice',lambda *a:None)
    monkeypatch.setattr(qc,'_original_roots',lambda *a:())
    monkeypatch.setattr(qc,'_isolation',lambda *a,**kw:None)
    assert qc._read_live('trial-config','pin')[1] is config
    assert config.mode == 'LIVE_REPORT_SEND'
    config.one_shot = object()
    with pytest.raises(ValueError,match='current_local_model_policy_required'):
        qc._read_live('trial-config','pin')
    config.one_shot = None
    cfg.pop('analysis_topology')
    cfg.update(through_stage='CORE')
    with pytest.raises(ValueError,match='topology_mismatch'):
        qc._read_live('trial-config','pin')
