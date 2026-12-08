"""Regression at the accepted-plan renderer boundary, not a Source/model replay.

Use real authorization classes and the real renderer/finish entrypoints. Only
already-validated plan construction, row text, summary, and private projection
are isolated. Full stored-run recovery remains a separate integration check.
"""
from types import SimpleNamespace

import pytest

from app.services.production_b2_execution import (
    ProductionB2ExecutionAuthorizationV1 as V1,
    ProductionB2ExecutionAuthorizationV2 as V2,
    ProductionB2ExecutionAuthorizationV3 as V3,
)
from app.services.unified_snapshot_contract import digest


class UnknownAuthorization(V3):
    """An unreviewed subclass must not gain the render flag."""


@pytest.fixture
def render_modules():
    from app.services import detailed_stock_message_v2 as detail
    from app.services import production_message_renderer as production
    return detail, production


def authorization(cls):
    hashes = {k: digest(k) for k in cls.model_fields if k.endswith('_sha256')}
    return cls(generation_id='fixture-generation', source_generation_id='fixture-source',
        ticker='123456', security_id='fixture-security', **hashes)


def fixture_plan(monkeypatch, modules, cls):
    detail, production = modules
    from app.services import exact_research_holder, monitoring_summary
    auth = authorization(cls)
    before = auth.model_dump(mode='json')
    base = SimpleNamespace(execution_generation_id=auth.generation_id,
        source_stock={'packet': {'generated_at': '2026-12-06T12:00:00+00:00'}})
    request = {'fixture': 'accepted request'}
    result = {'fixture': 'accepted result'}
    plan = SimpleNamespace(base=base, authorization=auth, b2_request=request,
        b2_result=result, rows=(), acceptance_sha256=digest('fixture-plan'))
    packet = SimpleNamespace(ticker=auth.ticker, company_name='Fixture', market='kr')
    prepared = SimpleNamespace(packet=packet, base=base, entry_context={}, market_guard={})
    monkeypatch.setattr(detail, 'build_detailed_plan_v2', lambda **kw: plan)
    monkeypatch.setattr(production, 'build_detailed_plan_v2', lambda **kw: plan)
    monkeypatch.setattr(detail, '_completed_price_session', lambda *a: '2026-12-04')
    monkeypatch.setattr(detail, '_render_rows', lambda *a, **kw: 'fixture rendered text')
    monkeypatch.setattr(detail.canonical, 'semantic_input', lambda req: {'step2_quality_version': 1})
    monkeypatch.setattr(monitoring_summary, 'accepted_stock_summary', lambda *a: {'fixture': True})
    seen = []
    holder = ({'fixture': 'private projection'}, {'fixture': 'stock receipt'})
    def projected(projection, stock, **kwargs):
        seen.append((projection, stock, kwargs))
        return {'state': 'CONSUMED', 'company_text_sha256': kwargs['company_text_sha256']}
    monkeypatch.setattr(exact_research_holder, 'project_holder', projected)
    return SimpleNamespace(detail=detail, production=production, auth=auth, before=before,
        packet=packet, prepared=prepared, plan=plan, request=request, result=result, holder=holder, seen=seen)


@pytest.mark.parametrize('cls,expected', [(V1, False), (V2, True), (V3, True), (UnknownAuthorization, False)])
def test_reviewed_authorization_flags_only(monkeypatch, render_modules, cls, expected):
    f = fixture_plan(monkeypatch, render_modules, cls)
    message = f.detail.render_detailed_v2(f.packet, f.plan, entry_context={})
    assert (message.get('NO_SEND') is True) == expected
    assert ('NO_SEND' in message) == expected
    assert message['status'] == 'PASS'
    assert message['content_sha256'] == digest(message['text'])
    assert f.auth.model_dump(mode='json') == f.before


@pytest.mark.parametrize('cls,summary,allowed', [
    (V1, False, False), (V2, False, True), (V3, False, True),
    (UnknownAuthorization, False, False), (V2, True, False), (V3, True, False),
])
def test_private_context_guard_preserved(monkeypatch, render_modules, cls, summary, allowed):
    f = fixture_plan(monkeypatch, render_modules, cls)
    def finish():
        return f.production.finish_stock_message(f.prepared, f.request, f.auth, f.result,
            include_summary=summary, private_holder=f.holder)
    if not allowed:
        with pytest.raises(ValueError, match='private_holder_requires_exact_no_send_render'):
            finish()
        assert f.seen == []
    else:
        message = finish()
        assert message['NO_SEND'] is True and 'summary_row' not in message
        assert message['personal_holder'] == {'state': 'CONSUMED',
            'company_text_sha256': message['content_sha256']}
        projection, stock, kwargs = f.seen[0]
        assert len(f.seen) == 1 and (projection, stock) == f.holder
        assert kwargs['plan'] is f.plan and kwargs['packet'] is f.packet
        assert kwargs['company_text_sha256'] == digest(message['text'])
    assert f.auth.model_dump(mode='json') == f.before
    assert f.request == {'fixture': 'accepted request'} and f.result == {'fixture': 'accepted result'}


def test_plan_rebuild_drift_still_rejected(monkeypatch, render_modules):
    f = fixture_plan(monkeypatch, render_modules, V3)
    monkeypatch.setattr(f.detail, 'build_detailed_plan_v2', lambda **kw: object())
    with pytest.raises(ValueError, match='detailed_v2_plan_changed'):
        f.detail.render_detailed_v2(f.packet, f.plan, entry_context={})
