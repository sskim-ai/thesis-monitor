"""Observed price context stays useful without inventing breadth or flow authority."""
from copy import deepcopy

import pytest

from app.services import canonical_monitoring_domain as domain
from app.services.integrated_market_guidance import (
    FRESH_MARKET_PROMPT_REVISION,
    retained_market_prompt_revision,
)
from app.services.integrated_monitoring_session import IntegratedMonitoringSession
from app.services.production_monitoring_session import ProductionMonitoringSession


def context():
    facts = {
        'index': {'kind': 'indices', 'return_pct': -2.0},
        'sector': {'kind': 'sectors', 'return_pct': -3.0},
        'style': {'kind': 'size_context', 'return_pct': -1.0},
    }
    return dict(market='US', facts=facts, suppressed_refs=['unavailable_flow'],
                packet_eligible_refs=sorted(facts), request_eligible_refs=sorted(facts),
                export_only=True, stock_feedback=False)


def session(cls, ctx):
    instance = object.__new__(cls)
    instance.market = 'us'
    instance.projected = {'us': {'context': ctx}}
    instance.captured = {}
    instance._accepted_batches = set()
    instance._failed_batches = set()
    instance._manual_source_owner = None
    instance._verify_native_source = lambda: None
    return instance


def test_integrated_market_build_adds_guidance_without_changing_input_or_schema(monkeypatch):
    ctx = context()
    frozen = deepcopy(ctx)
    schema = domain.market_owner.market_schema(ctx)
    calls = []

    def capture(self, stage_name, spec, actual_context, actual_schema, prompt):
        calls.append((stage_name, actual_context, actual_schema, prompt))
        return dict(stage=stage_name, **spec)

    monkeypatch.setattr(ProductionMonitoringSession, 'capture', capture)
    integrated = session(IntegratedMonitoringSession, ctx)
    integrated.build('MARKET')
    stage, captured_context, captured_schema, prompt = calls[-1]
    assert stage == 'market'
    assert captured_context is ctx and ctx == frozen
    assert captured_schema == schema
    assert prompt.startswith('ROLE AND EVIDENCE')
    assert 'no tools or external data' in prompt
    assert retained_market_prompt_revision(
        prompt, ctx, kis_night_policy=domain.market_owner.KIS_NIGHT_POLICY,
    ) == FRESH_MARKET_PROMPT_REVISION
    assert integrated.captured['MARKET'][0]['subjects'] == []

    # The legacy build continues to use its original prompt and eligibility.
    legacy = session(ProductionMonitoringSession, ctx)
    legacy.build('MARKET')
    assert calls[-1][3] == domain.market_owner.prompt_for(ctx)


def test_nonmarket_capture_keeps_existing_prompt_and_context(monkeypatch):
    args = []

    def capture(self, *values):
        args.append(values)
        return 'unchanged'

    monkeypatch.setattr(ProductionMonitoringSession, 'capture', capture)
    instance = object.__new__(IntegratedMonitoringSession)
    spec, ctx, schema = {}, {'source': 'preserved'}, {'properties': {}}
    assert instance.capture('pass-b', spec, ctx, schema, 'original') == 'unchanged'
    assert args == [('pass-b', spec, ctx, schema, 'original')]
    assert args[0][2] is ctx and args[0][3] is schema


@pytest.mark.parametrize('regime', ['DATA_INSUFFICIENT', 'MIXED', 'NARROW_LEADERSHIP',
                                     'BROAD_RISK_ON', 'BROAD_RISK_OFF'])
def test_price_proxies_keep_existing_regime_boundary(regime):
    ctx = context()
    row = dict(market='US', regime=regime, confidence='LOW',
               breadth_state='관찰된 지수와 업종 가격은 하락했으며 전체 종목의 등락 폭은 미확인입니다.',
               leadership='일부 관찰 업종은 지수보다 약했습니다.',
               flows_or_participation='상대 가격 성과만 관찰되며 실제 자금 흐름은 미확인입니다.',
               rates_or_macro_context='적격 거시 관측은 없습니다.',
               supporting_refs=['index', 'sector'], contradicting_refs=[])
    result = domain.market_owner.validate_market(row, ctx)
    eligible = domain.market_owner.market_schema(ctx)['properties']['regime']['enum']
    expected = regime in eligible
    assert (result['status'] == 'PASS') is expected
    if not expected:
        assert 'broad_market_verdict_without_breadth_and_indices' in result['errors']
    assert ctx['export_only'] is True and ctx['stock_feedback'] is False
