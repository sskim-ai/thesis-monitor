"""No real DB, network, model, or MCP terminal required."""
from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager
import json
import os

import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from app.models import company, security, thesis, watchlist
from app.services import monitoring_management as mm
from app.services.dated_research_model import digest, encoded
from app.services.research_jobs import ResearchJobs
from app.services.onboarding_readiness_service import canonical_registration_eligibility
from scripts.research_job_worker import drain_queue_once

UTC = timezone.utc

class Lease:
    def __init__(self, allowed=True):
        self.allowed=allowed
    @contextmanager
    def acquire(self):
        yield self.allowed

@pytest.fixture
def owned(tmp_path):
    db = tmp_path/"operating.db"
    engine=create_engine("sqlite:///"+str(db))
    SQLModel.metadata.create_all(engine)
    root=tmp_path/"jobs"; root.mkdir(mode=0o700)
    catalog={}
    retained=os.getenv("TM_MONITORING_RETAINED")
    if retained:
        for path in Path(retained).glob("*/CATALOG.json"):
            catalog.update(json.loads(path.read_text())["research"])
    catalog_path=tmp_path/"catalog.json"
    raw=encoded(dict(research=catalog));catalog_path.write_bytes(raw)
    jobs=ResearchJobs(root,base_catalog=dict(path=str(catalog_path),sha256=digest(raw)),policy={})
    yield db,engine,jobs,tmp_path
    engine.dispose()

def args(t="NVDA",m="US",e="NASDAQ",a="REGISTER",rid="r1",**fields):
    return dict(ticker=t,market=m,exchange=e,action=a,request_id=rid,**fields)

def send(owned, value, *, allowed=True):
    db,engine,jobs,root=owned
    answer=mm.request_change(jobs,value,authenticated=True,database=db)
    if answer["status"]==mm.QUEUED:
        result=drain_queue_once(jobs,shared_lease=Lease(allowed),monitoring_database=db,monitoring_data_dir=root)
        if allowed:
            assert result is not None,answer
            return result
    return answer

def seed(owned,ticker="NVDA",exchange="NASDAQ",market="US"):
    db,engine,jobs,root=owned
    with Session(engine) as s:
        now=datetime(2026,1,1,tzinfo=UTC)
        sec=security.SecurityMaster(ticker=ticker,exchange=exchange,country=market,company_name="Fixture",
            canonical_company_id="CIK:0000000100" if market=="US" else "DART:00000100",
            canonical_security_id=f"{exchange}:{ticker}",cik="0000000100" if market=="US" else None,
            corp_code="00000100" if market=="KR" else None,identity_provider="sec_official_identity" if market=="US" else "opendart",
            identity_quality="verified",issuer_type="domestic_us" if market=="US" else "domestic_kr",updated_at=now)
        item=watchlist.WatchlistItem(ticker=ticker,exchange=exchange,company_name="Fixture",created_at=now,
            registration_requested_at=now,activated_at=now,onboarding_ready_at=now)
        co=company.Company(ticker=ticker,exchange=exchange,company_name="Fixture",created_at=now)
        th=thesis.InvestmentThesis(ticker=ticker,version=1,core_thesis="Prior thesis",validation_metrics='["Cash"]',
                                  thesis_drivers='["Keep me"]',created_at=now)
        s.add_all([sec,item,co,th]);s.commit()

def test_management_lifecycle_serialized_history_preserved(owned):
    seed(owned)
    db,engine,jobs,root=owned
    remove=args(a="REMOVE")
    assert mm.request_change(jobs,remove,authenticated=False,database=db)["status"]=="BLOCKED"
    assert not list(jobs.requests.iterdir())
    assert send(owned,remove,allowed=False)["status"]==mm.QUEUED
    with Session(engine) as s:
        assert s.exec(select(watchlist.WatchlistItem)).one().active
    result=drain_queue_once(jobs,shared_lease=Lease(),monitoring_database=db,monitoring_data_dir=root)
    assert result["onboarding_state"]=="INACTIVE" and result["executed"]
    assert mm.request_change(jobs,remove,authenticated=True,database=db)==result
    assert mm.request_change(jobs,{**remove,"action":"RESUME"},authenticated=True,database=db)["status"]=="REQUEST_CONFLICT"
    with Session(engine) as s:
        assert s.exec(select(thesis.InvestmentThesis)).one().core_thesis=="Prior thesis"
    resumed=send(owned,args(a="RESUME",rid="r2"))
    assert resumed["active"] and resumed["production_eligible"]
    amended=send(owned,args(a="UPDATE_THESIS",rid="r3",monitoring_thesis="New exact thesis"))
    assert amended["active"] and amended["thesis_version"]==2 and not amended["production_eligible"]
    assert amended["thesis_export_status"]=="EXPORTED"
    with Session(engine) as s:
        versions=s.exec(select(thesis.InvestmentThesis).order_by(thesis.InvestmentThesis.version)).all()
        assert [t.status for t in versions]==["superseded","active"]
        assert versions[1].thesis_drivers=='["Keep me"]'
        assert versions[1].validation_metrics=='["Cash"]'
        i,sec,co,t=mm._rows(s,"NVDA")
        from datetime import timedelta
        cutoff=datetime.now(UTC)+timedelta(days=3)
        assert canonical_registration_eligibility(ticker="NVDA",item=i,security=sec,thesis=t,company=co,
            cutoff=cutoff,monitoring_only=True)["canonical_eligible"]
        assert not canonical_registration_eligibility(ticker="NVDA",item=i,security=sec,thesis=t,company=co,
            cutoff=cutoff)["canonical_eligible"]
    assert send(owned,args(a="PAUSE",rid="r4"))["onboarding_state"]=="PAUSED"
    assert send(owned,args(a="UPDATE_THESIS",rid="r5",triggers=["New cash"]))["active"] is False
    assert send(owned,args(a="RESUME",rid="r6"))["active"]
    assert send(owned,args(a="REMOVE",rid="r7",e="NYSE"))["status"]=="BLOCKED"


@pytest.mark.parametrize("ticker,market,exchange",[("005930","KR","KOSPI"),("125490","KR","KOSDAQ"),("067990","KR","KOSDAQ"),("NVDA","US","NASDAQ")])
def test_retained_canonical_enrollment_without_recollection(owned,ticker,market,exchange):
    db,engine,jobs,root=owned
    research=jobs.base["research"].get(ticker)
    if not research: pytest.skip("retained catalog not provided")
    ref=next(iter(research))
    value=args(t=ticker,m=market,e=exchange,rid="real",research_reference=ref,
               monitoring_thesis="User-proposed monitoring thesis",triggers=["Review official earnings"])
    report=send(owned,value)
    assert report["status"]=="MONITORING_APPLIED",report
    assert report["active"] and not report["production_eligible"]
    with Session(engine) as s:
        from datetime import timedelta
        i,sec,co,t=mm._rows(s,ticker)
        assert canonical_registration_eligibility(ticker=ticker,item=i,security=sec,thesis=t,company=co,
            cutoff=datetime.now(UTC)+timedelta(days=3),monitoring_only=True)["canonical_eligible"]
        assert mm.readiness(i)[mm.KEY]["research"]["reference"]==ref
    # Readback with exact same request is not a second registration.
    assert send(owned,value)==report


def test_exact_mcp_command_and_inventory(owned):
    import asyncio
    import zipfile
    from mcp.types import CallToolRequestParams
    from jsonschema import Draft202012Validator
    from app.stock_chart_research_mcp import create_server, MONITOR_CHANGE, INVENTORY
    db,engine,jobs,root=owned
    seed(owned)
    artifacts=root/"artifacts";artifacts.mkdir(mode=0o700)
    archive=root/"archive.zip"
    with zipfile.ZipFile(archive,"w") as f:
        f.writestr("fixture.txt","NOT A SOURCE; TOOL METADATA ONLY")
    def server(auth):
        return create_server(artifacts,archive=archive,archive_sha=digest(archive.read_bytes()),
             research_catalog=jobs.base,enable_ticker_research=True,jobs=jobs,
             inventory_database=db,authenticated_research_ingress=auth)
    def call(s,name,arguments):
        output=asyncio.run(s.get_request_handler("tools/call").handler(None,CallToolRequestParams(name=name,arguments=arguments)))
        assert not output.is_error, output
        return output.structured_content
    public=server(False)
    val=args(a="REMOVE")
    assert call(public,MONITOR_CHANGE,val)["status"]=="FEATURE_DISABLED"
    assert not list(jobs.requests.iterdir())
    owned_server=server(True)
    schema=next(t for t in asyncio.run(owned_server.get_request_handler("tools/list").handler(None,None)).tools if t.name==MONITOR_CHANGE)
    queued=call(owned_server,MONITOR_CHANGE,val)
    Draft202012Validator(schema.output_schema).validate(queued)
    assert queued["status"]==mm.QUEUED
    with Session(engine) as s:
        assert s.exec(select(watchlist.WatchlistItem)).one().active  # read-only MCP
    drain_queue_once(jobs,shared_lease=Lease(),monitoring_database=db,monitoring_data_dir=root)
    result=call(owned_server,MONITOR_CHANGE,val)
    Draft202012Validator(schema.output_schema).validate(result)
    assert result["status"]=="MONITORING_APPLIED"
    inv=call(owned_server,INVENTORY,dict(market="US",view="INACTIVE",limit=100))
    assert [i["ticker"] for i in inv["items"]]==["NVDA"]
    assert call(owned_server,INVENTORY,dict(market="US",view="INACTIVE",ticker="NVDA",limit=1))["items"]==inv["items"]
    assert call(owned_server,INVENTORY,dict(market="US",view="INACTIVE",ticker="IBM",limit=1))["items"]==[]


def test_existing_suspension_then_thesis_change_does_not_restore_old_decision(owned):
    seed(owned)
    assert send(owned,args(a="REMOVE"))["status"]=="MONITORING_APPLIED"
    update=send(owned,args(a="UPDATE_THESIS",rid="edit",monitoring_thesis="Changed while inactive"))
    assert not update["active"]
    resumed=send(owned,args(a="RESUME",rid="resume"))
    assert resumed["active"] and not resumed["production_eligible"]


def test_started_write_recovery_does_not_duplicate_thesis(owned, monkeypatch):
    seed(owned)
    db,engine,jobs,root=owned
    val=args(a="UPDATE_THESIS",monitoring_thesis="New thesis once")
    mm.request_change(jobs,val,authenticated=True,database=db)
    original=mm.save_state
    interrupted=False
    def fail_once(jobs,record,value):
        nonlocal interrupted
        if value["status"]=="MONITORING_APPLIED" and not interrupted:
            interrupted=True
            raise SystemExit("synthetic abrupt process exit")
        return original(jobs,record,value)
    with monkeypatch.context() as patch:
        patch.setattr(mm,"save_state",fail_once)
        with pytest.raises(SystemExit):
            drain_queue_once(jobs,shared_lease=Lease(),monitoring_database=db,monitoring_data_dir=root)
    assert jobs.read_state(jobs.request_record("r1"))["status"]==mm.STARTED
    result=drain_queue_once(jobs,shared_lease=Lease(),monitoring_database=db,monitoring_data_dir=root)
    assert result["status"]=="MONITORING_APPLIED" and result["thesis_version"]==2
    with Session(engine) as s:
        assert len(s.exec(select(thesis.InvestmentThesis)).all())==2


def test_wrong_database_binding_does_not_block_other_requests(owned):
    seed(owned)
    db,engine,jobs,root=owned
    value=args(a="REMOVE",rid="wrong-db")
    assert mm.request_change(jobs,value,authenticated=True,database=db)["status"]==mm.QUEUED
    different=root/"other.sqlite"
    different.touch()
    result=drain_queue_once(jobs,shared_lease=Lease(),monitoring_database=different,monitoring_data_dir=root)
    assert result["status"]=="BLOCKED" and result["missing"]==["MONITORING_DATABASE_BINDING_CHANGED"]
    with Session(engine) as s:
        assert s.exec(select(watchlist.WatchlistItem)).one().active
    assert send(owned,args(a="REMOVE",rid="proper-db"))["status"]=="MONITORING_APPLIED"


def test_existing_regular_capacity_is_not_exceeded(owned):
    seed(owned)
    db,engine,jobs,root=owned
    assert send(owned,args(a="PAUSE",rid="pause-cap"))["status"]=="MONITORING_APPLIED"
    with Session(engine) as session:
        for i in range(100):
            session.add(watchlist.WatchlistItem(ticker=f"TEST{i:03d}",exchange="NASDAQ",company_name="Fixture"))
        session.commit()
    result=send(owned,args(a="RESUME",rid="full"))
    assert result["missing"]==["EXISTING_MONITORING_CAPACITY_LIMIT"]
    assert not result["executed"]


def retained_args(owned, ticker="NVDA",rid="saved"):
    entries=owned[2].base["research"].get(ticker)
    if not entries:
        pytest.skip("retained catalog not provided")
    ref=next(iter(entries))
    source=json.loads(Path(entries[ref]["input"]["path"]).read_text())
    scope=source["request_scope"]
    return args(t=ticker,m=scope["market"].upper(),e=scope["exchange"],rid=rid,
        research_reference=ref,monitoring_thesis="Stored issuer review",triggers=["Annual margin"])


def test_resume_legacy_deactivation_uses_prior_activation_only(owned):
    from app.services.onboarding_readiness_service import deactivate_onboarding
    seed(owned)
    db,engine,jobs,root=owned
    with Session(engine) as s:
        item,_,_,_=mm._rows(s,"NVDA")
        deactivate_onboarding(item)
        s.commit()
    resumed=send(owned,args(a="RESUME"))
    assert resumed["active"] and not resumed["production_eligible"]
    assert resumed["thesis_version"]==1
    with Session(engine) as s:
        item,_,_,_=mm._rows(s,"NVDA")
        assert mm.readiness(item)[mm.KEY]["origin"]=="EXISTING_MONITORING"
        assert len(s.exec(select(watchlist.WatchlistItem)).all())==1


def test_cannot_promote_never_activated_inactive_row(owned):
    seed(owned)
    with Session(owned[1]) as s:
        item,_,_,_=mm._rows(s,"NVDA")
        item.active=False;item.monitoring_requested=False
        item.onboarding_state="INACTIVE";item.activated_at=None
        s.commit()
    assert send(owned,args(a="RESUME"))["status"]=="NOT_READY"


def test_resume_requires_same_issuer_and_no_implicit_thesis_update(owned):
    seed(owned)
    assert send(owned,args(a="PAUSE"))["onboarding_state"]=="PAUSED"
    assert send(owned,args(a="RESUME",rid="implicit",monitoring_thesis="silent edit"))["status"]=="BLOCKED"
    assert send(owned,args(a="REGISTER",rid="implicit2",triggers=["silent edit"]))["status"]=="BLOCKED"
    with Session(owned[1]) as s:
        item,sec,_,th=mm._rows(s,"NVDA")
        sec.cik="0000000299";sec.canonical_company_id="CIK:0000000299"
        s.commit()
    result=send(owned,args(a="RESUME",rid="different"))
    assert result["status"]=="BLOCKED" and result["missing"]==["SUSPENDED_IDENTITY_CHANGED"]
    with Session(owned[1]) as s:
        item,_,_,th=mm._rows(s,"NVDA")
        assert not item.active and th.version==1


def test_retained_wrong_reference_under_same_ticker_is_rejected(owned):
    value=retained_args(owned)
    jobs=owned[2]
    catalog=jobs.base["research"]["NVDA"]
    catalog["MODEL_OTHER_ID"]=catalog[value["research_reference"]]
    value["research_reference"]="MODEL_OTHER_ID"
    r=send(owned,value)
    assert r["status"]=="BLOCKED" and r["missing"]==["RESEARCH_SCOPE_MISMATCH"]
    with Session(owned[1]) as s:
        assert mm._rows(s,"NVDA")== (None,None,None,None)


@pytest.mark.parametrize("conflict",[True,False])
def test_partial_matching_master_or_conflict(owned,conflict):
    value=retained_args(owned)
    entry=owned[2].base["research"]["NVDA"][value["research_reference"]]
    actual=json.loads(Path(entry["accepted"]["path"]).read_text())["source_proof"]["security"]
    master=security.SecurityMaster.model_validate(actual)
    master.id=None;master.identity_provider="local";master.identity_quality="partial"
    master.known_products='["Retained metadata"]'
    if conflict:master.cik="0000000001"
    with Session(owned[1]) as s:
        s.add(master);s.commit()
    answer=send(owned,value)
    with Session(owned[1]) as s:
        item,sec,_,th=mm._rows(s,"NVDA")
        assert sec.known_products=='["Retained metadata"]'
        if conflict:
            assert answer["status"]=="BLOCKED" and item is None and th is None
            assert sec.cik=="0000000001" and sec.identity_quality=="partial"
        else:
            assert answer["status"]=="MONITORING_APPLIED" and item.active
            assert sec.identity_provider==actual["identity_provider"] and sec.identity_quality=="verified"


def test_thesis_preserves_opaque_prior_json_and_highest_version(owned):
    seed(owned)
    with Session(owned[1]) as s:
        _,_,_,th=mm._rows(s,"NVDA")
        th.price_rules='{"retained_only":"do not drop"}'
        th.source="legacy-source"
        s.add(thesis.InvestmentThesis(ticker="NVDA",version=3,core_thesis="old",status="superseded"))
        s.commit()
    change=args(a="UPDATE_THESIS",triggers=["A","B"])
    result=send(owned,change)
    assert result["thesis_version"]==4
    assert send(owned,{**change,"request_id":"noop"})["status"]=="MONITORING_NO_CHANGE"
    assert send(owned,args(a="UPDATE_THESIS",rid="other",research_reference="MODEL_OTHER_ID",
        monitoring_thesis="no"))["status"]=="BLOCKED"
    with Session(owned[1]) as s:
        _,_,_,th=mm._rows(s,"NVDA")
        assert th.version==4 and th.core_thesis=="Prior thesis" and json.loads(th.validation_metrics)==["A","B"]
        assert th.price_rules=='{"retained_only":"do not drop"}' and th.source=="legacy-source"
    written=json.loads((owned[3]/"theses/NVDA.json").read_text())
    assert written["version"]==4 and written["validation_metrics"]==["A","B"]


def test_multiple_enrollments_partial_failure_independent_readback(owned):
    from app.services.monitoring_inventory import monitoring_inventory
    from scripts.research_job_worker import SharedResearchLease
    db,engine,jobs,root=owned
    leasefile=root/"shared.lock";leasefile.touch(mode=0o600)
    lease=SharedResearchLease(leasefile)
    kr=retained_args(owned,"125490","first")
    kr2=retained_args(owned,"067990","second")
    us=retained_args(owned,rid="third")
    missing={**us,"request_id":"missing","triggers":[]}
    prior=monitoring_inventory(jobs.base,db,market="KR",view="RESEARCH_READY",ticker="125490")
    assert prior["items"][0]["registration_next_step"]=="NEEDS_THESIS_AND_TRIGGERS"
    actions=(kr,missing,kr2,us)
    for pending in actions:
        assert mm.request_change(jobs,pending,authenticated=True,database=db)["status"]==mm.QUEUED
    def drain():
        return drain_queue_once(jobs,shared_lease=lease,monitoring_database=db,monitoring_data_dir=root,
            executor=lambda *a,**k:pytest.fail("must never start research"))
    with lease.acquire() as locked:
        assert locked and drain() is None
    for _ in actions:drain()
    answers=[mm.request_change(jobs,a,authenticated=True,database=db) for a in actions]
    assert [a["status"] for a in answers]==["MONITORING_APPLIED","MISSING_INPUT","MONITORING_APPLIED","MONITORING_APPLIED"]
    assert not mm.pending_changes(jobs)
    assert jobs.status(kr)["status"]=="NOT_FOUND"
    assert jobs.request(kr)["status"]=="REQUEST_CONFLICT"
    for i,v in enumerate((kr,kr2)):
        assert send(owned,args(t=v["ticker"],m=v["market"],e=v["exchange"],a="REMOVE",rid=f"del{i}"))["executed"]
    assert send(owned,args(t="125490",m="KR",e="KOSDAQ",a="REGISTER",rid="restore"))["active"]
    users=monitoring_inventory(jobs.base,db,view="ACTIVE")
    assert {row["ticker"] for row in users["items"]}=={"125490","NVDA"}
    result=monitoring_inventory(jobs.base,db,view="INACTIVE",ticker="067990")
    assert [r["ticker"] for r in result["items"]]==["067990"]
    assert result["items"][0]["last_managed_thesis_version"]==1
    assert result["items"][0]["research_reference"]==kr2["research_reference"]
    assert len(list((root/"theses").glob("*.json")))==3


def test_pending_legacy_request_is_never_consumed(owned):
    from app.services.monitoring_registration_preview import request_registration
    val=retained_args(owned,"005930","old-approval")
    db,_,jobs,root=owned
    legacy=request_registration(jobs,val)
    assert legacy["status"]=="APPROVAL_REQUIRED"
    assert mm.request_change(jobs,val,authenticated=True,database=db)==legacy
    assert not mm.pending_changes(jobs)
    assert drain_queue_once(jobs,shared_lease=Lease(),monitoring_database=db,monitoring_data_dir=root) is None
    assert not list((root/"theses").glob("*.json"))
