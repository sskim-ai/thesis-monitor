"""Opening membership projection must not change the frozen prior generation."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services.preopen_roster import current_membership_rows
from app.services.preopen_briefing import PREOPEN_COMPACT_V3, preopen_window, render_briefing, effective_view
from app.services.investor_report_integration import opening_report_context
from app.services.investor_report_data import build_report_document
from test_batch4_render_compact import AT, fixture

@pytest.mark.parametrize("roster", [(), ("NEWX",), ("NEWX","A")])
def test_opening_scope_does_not_reintroduce_removed_members(roster):
    base,sources=fixture()
    ticker=base.rows[0]["ticker"]
    if "A" in roster:
        roster=tuple(ticker if t=="A" else t for t in roster)
    base.query_rows=lambda: ({"ticker":ticker},)
    base.omitted={}
    base.terminal={}
    base.subjects=(ticker,)
    base.messages[1]["summary_binding"]={}
    original=deepcopy(base.messages)
    original_rows=deepcopy(base.rows)
    lookup,display=current_membership_rows(base,roster)
    assert [r["ticker"] for r in lookup]==[t for t in roster if t==ticker]
    window=preopen_window("us",AT)
    effective=effective_view("us",base,{})
    messages=render_briefing("us",window,base,sources,AT,effective=effective,roster=display,
        monitoring_roster_status="CURRENT_OPERATING_ROSTER",presentation_version=PREOPEN_COMPACT_V3)
    assert [m["message_id"] for m in messages]==["MARKET_US","SUMMARY_US",*roster]
    context=opening_report_context("us",window,base,sources,AT,effective,current_monitoring_subjects=roster)
    report=build_report_document(messages,report_context=context)
    assert {s["ticker"] for s in report["stocks"]}==set(roster)
    for stock in report["stocks"]:
        if stock["ticker"]=="NEWX":
            assert stock["status"]!="COMPLETE"
    assert base.messages==original and base.rows==original_rows
    assert all(m["message_id"]!="SUMMARY_US" for m in report["regular_original_messages"])


@pytest.mark.parametrize("effect",["resume","edit","same","missing","remove"])
def test_latest_watchlist_thesis_and_real_html(tmp_path,effect):
    from datetime import datetime
    from app.services.investor_report_html import render_report_html
    from app.services.selected_source_registration import current_monitoring_subjects
    from tests.test_minimal_class_c_export import database
    import sqlite3
    src=database(tmp_path,[("AAA","us")])
    cut=datetime.fromisoformat("2026-12-04T22:00:00+00:00")
    with sqlite3.connect(src.database) as db:
        if effect=="resume":
            db.execute("UPDATE watchlistitem SET activated_at='2026-12-05 04:00:00'")
        if effect=="edit":
            db.execute("UPDATE investmentthesis SET created_at='2026-12-05 04:00:00' WHERE version=2")
        if effect=="missing":
            db.execute("UPDATE investmentthesis SET status='inactive'")
        if effect=="remove":
            db.execute("UPDATE watchlistitem SET monitoring_requested=0,active=0,onboarding_state='INACTIVE'")
    active,unbased=current_monitoring_subjects(src.database,device=src.device,inode=src.inode,
        market="us",opening=True,base_cutoff=cut)
    assert active==(() if effect=="remove" else ("AAA",))
    assert unbased==(("AAA",) if effect in {"resume","edit","missing"} else ())
    base,sources=fixture()
    base.query_rows=lambda: ({"ticker":"AAA"},)
    base.omitted={};base.terminal={};base.subjects=("AAA",)
    base.cutoff=cut
    base.messages[1]["summary_binding"]={"regular_context":{"stocks":{"AAA":{"overall_reason":"OLD_BASIS"}}}}
    before=deepcopy(base.messages)
    lookup,display=current_membership_rows(base,active,unbased=unbased)
    assert len(lookup)==int(effect=="same")
    window=preopen_window("us",AT)
    view=effective_view("us",base,{})
    messages=render_briefing("us",window,base,sources,AT,effective=view,roster=display,
        monitoring_roster_status="CURRENT_OPERATING_ROSTER",presentation_version=PREOPEN_COMPACT_V3)
    context=opening_report_context("us",window,base,sources,AT,view,current_monitoring_subjects=active,unbased=unbased)
    report=build_report_document(messages,report_context=context)
    html=render_report_html(report)
    assert base.messages==before
    if effect=="same":
        assert report["stocks"][0]["status"]=="COMPLETE"
        assert "기존 상세 요약" in html
    else:
        assert "기존 상세 요약" not in html and "OLD_BASIS" not in html
        assert "회수 위험을 함께 확인한다" not in html
        if effect=="remove":
            assert not report["stocks"] and len(messages)==2
        else:
            stock=report["stocks"][0]
            assert stock["status"]=="NO_BASE_ANALYSIS" and not stock["decision_basis_session"]
            assert "base_content_sha256" not in messages[-1]
            assert "첫 정규 분석 대기" in html and "정규 판단 재사용 · 진입 행동" not in html
            assert "기존 판단 · 종합 BUY" not in messages[-1]["text"]
