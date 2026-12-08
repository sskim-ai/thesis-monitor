from datetime import date, datetime

from app.services import production_message_renderer as renderer
from app.services.kr_forward_valuation_context import KrForwardValuationView
from app.services.kr_forward_valuation_message import build_plan, render, valuation_rows
from app.services.monitoring_summary import summary_message, verify_summary_message
from app.services.preopen_base import PreopenBase
from app.services.preopen_briefing import preopen_window, render_briefing
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from scripts.kis_current_fy1_owner import current_fper
from tests.test_c44_renderer_replay import synthetic_renderer_case
from tests.test_kr_forward_valuation_integration import view
from tests.test_kis_current_fy1_owner import reseal


def test_kis_inputs_are_bound_to_detail_summary_and_next_open(monkeypatch):
    session, ticker, accepted, result, _ = synthetic_renderer_case('kr')
    forward = view().model_dump(mode='json')
    forward['native'] = session.fresh_stocks[ticker]['valuation_view']
    kis = forward['kis']
    for key in ('price','action'):
        kis[key] = reseal(kis[key], canonical_security_id=forward['native']['security_id'])
    kis['current_fper'] = current_fper(kis['eps'], kis['price'], kis['action'])
    session.source['forward_views'][ticker] = KrForwardValuationView.model_validate(forward).model_dump(mode='json')
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    detail = renderer.stock_message(session, ticker, result, execution_profile=SOL_HIGH_V1, include_summary=True)
    line = detail['summary_row']['fper_basis']
    assert line in detail['text'] and '종가 100원(2026-09-30)' in line
    assert 'FY1 EPS 30원(2026.12E, 2026-07-01 추정)' in line and 'fPER(FY1) 3.33배' in line
    row = valuation_rows(session.source['forward_views'][ticker])[0]
    assert list(row.numeric_registry_keys) == [
        f"kr-forward-valuation:{forward['native']['security_id']}:CURRENT_FY1_FPER:fields.forward_pe",
        kis['price']['receipt_sha256'] + ':fields.current_price',
        f"kr-forward-valuation:{forward['native']['security_id']}:FY1_EPS:fields.forward_eps",
    ]
    assert kis['price']['receipt_sha256'] in row.source_hashes and kis['eps']['receipt_sha256'] in row.source_hashes
    day = date(2026,11,23)
    summary = summary_message(market='kr', subjects=[ticker], omitted={}, generation=detail['generation_id'],
                              messages=[detail], completed=str(day), cutoff='2026-11-23T16:00:00+09:00')
    messages = [dict(message_id='MARKET_KR', text='시장 원문'), summary, detail]
    verify_summary_message(messages=messages, market='kr', subjects=[ticker], omitted={})
    opening = datetime.fromisoformat('2026-11-24T07:45:00+09:00')
    base = PreopenBase(day,'COMPLETE',session=day,messages=messages,subjects=[ticker],rows=summary['summary_binding']['rows'])
    opened = render_briefing('kr', preopen_window('kr',opening),base,dict(market=[],events={},coverage=[]),opening)
    assert line in summary['text'] and line in opened[2]['text']
    assert line not in opened[1]['text'] and '오늘 확인 · 장전 실제 가격 미확보' in opened[1]['text']
    assert opened[1]['base_content_sha256'] == digest(summary['text'])
    assert opened[2]['base_content_sha256'] == digest(detail['text'])
    assert opened[2]['text'].endswith(detail['text'])

    # A retained plan still checks and displays the historical row format.
    prepared = renderer.prepare_stock_message(session,ticker)
    legacy = build_plan(prepared.packet, prepared.base.base, forward, include_price_basis=False)
    old_text = render(prepared.packet, legacy).text
    assert line not in old_text and '현재가 기준 fPER(FY1): 3.33배' in old_text
