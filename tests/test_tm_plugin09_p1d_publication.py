"""P1D protocol + approved worker + atomic Catalog tests without provider/model I/O."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from threading import Event
from tempfile import mkdtemp
from unittest.mock import patch
from zipfile import ZipFile

import httpx
from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from app.config import get_settings
from app.services import kiwoom_global_lane
from app.services import on_demand_research_sources as sources
from app.services.dated_research_model import digest, encoded, load_bound_view
from app.services.research_jobs import ResearchJobs, _issuer_index
from app.services.unified_run_artifacts import durable_bytes, durable_json
from scripts import research_job_worker as worker
from scripts.on_demand_research_execution import execute
from scripts.research_execution_request import MODEL_COST_CONFIRMATION

root = Path(__file__).resolve().parents[2]
repo = root / "thesis"
fixture = json.loads((root / "private/P1D_FIXTURES.json").read_bytes())
helper = importlib.util.spec_from_file_location("synthetic_model", repo / "tests/test_tm_plugin09_p1b_execution.py")
synthetic = importlib.util.module_from_spec(helper)
helper.loader.exec_module(synthetic)
calls_blocked = []


def audit(event, args):
    if (event in {"socket.connect","socket.getaddrinfo","sqlite3.connect","os.system"}
            or event=="subprocess.Popen" and "app.stock_chart_research_mcp" not in args[1]):
        calls_blocked.append(event)
        raise RuntimeError("P1D_TEST_EXTERNAL_OPERATION_DENIED")


class Terminal(io.StringIO):
    def isatty(self):
        return True


@contextmanager
def tty(record, *, accepted=True):
    phrase = "APPROVE " + record["public"]["approval_plan"]["plan_sha256"]
    if accepted:
        phrase += " " + MODEL_COST_CONFIRMATION
    with patch("sys.stdin",Terminal()),patch("sys.stdout",Terminal()),patch("builtins.input",return_value=phrase):
        yield


async def main():
    test = Path(mkdtemp(prefix="isolated-run-",dir=root / "private"))
    intake = test / "intake"
    intake.mkdir(mode=0o700)
    empty = test / "empty-archive.zip"
    with ZipFile(empty,"x") as file:
        file.writestr("MANIFEST.json",'{"files":{}}')
    empty_pin = {"path":str(empty),"sha256":digest(empty.read_bytes())}
    policy = {"retained_dart_issuer_map":fixture["issuer_map"],"model_binary":synthetic._binary(),"protected_windows":[]}
    policy_file = test / "policy.json"
    durable_json(policy_file,policy,exclusive=True)
    jobs = ResearchJobs(test / "jobs", base_catalog=fixture["catalog"],policy=policy,
                        receipt_dir=intake,archive=empty_pin)
    params=StdioServerParameters(command=sys.executable,cwd=repo,args=[
        "-B","-m","app.stock_chart_research_mcp","--artifact-dir",str(intake),
        "--research-catalog",fixture["catalog"]["path"],"--research-catalog-sha256",fixture["catalog"]["sha256"],
        "--company-archive",empty_pin["path"],"--company-archive-sha256",empty_pin["sha256"],
        "--enable-ticker-research-preview","--job-root",str(jobs.root),"--job-policy",str(policy_file),
        "--job-policy-sha256",digest(policy_file.read_bytes())],
        env={"THESIS_MONITOR_ENV_FILE":"","PYTHONDONTWRITEBYTECODE":"1"})
    fixtures_ticker="005930"
    public_base={"ticker":fixtures_ticker,"market":"KR","exchange":"KOSPI"}
    new={**public_base,"request_id":"p1d-mock-e2e"}
    old_view, binding=load_bound_view(Path(fixture["archive"]["path"]),
          expected_zip_sha256=fixture["archive"]["sha256"],ticker=fixtures_ticker)
    mock_http=[]
    model_calls=[]
    entered, release = Event(), Event()
    capture = sources.capture_dart_identity
    issuer_map=fixture["issuer_map"]
    map_index=_issuer_index(issuer_map["path"],issuer_map["sha256"])
    issuer,=map_index[fixtures_ticker]

    async def mock_identity(request, plan, directory, **kwargs):
        expected = request["expected_issuer"]
        company = sources.retained_dart_issuer(request)
        profile = json.loads(Path(fixture["identity_profile"]["path"]).read_bytes())
        profile.update(corp_code=expected, stock_code=fixtures_ticker, corp_name=company.corp_name,
                       stock_name=company.corp_name, corp_cls="Y")
        def wire(message):
            assert message.url.host=="opendart.fss.or.kr" and message.url.path=="/api/company.json"
            assert message.url.params["corp_code"]==expected==issuer
            mock_http.append(expected)
            return httpx.Response(200,json=profile)
        return await capture(request,plan,directory,inner=httpx.MockTransport(wire),**kwargs)

    async def mock_sources(request, plan, directory, preserved):
        assert request["identity_provider_physical_http"]=={"OpenDART":1}
        sec, profile = sources.official_identity(request)
        assert sec["canonical_security_id"]=="KOSPI:"+fixtures_ticker
        result = sources.dated_input(request, {"business":[profile]}, (old_view,binding))
        assert result[0]["ECONOMIC_REASONING_INPUT_READY"]
        return result, {"financial_http":1,"physical_count_unconfirmed":[],"provider_physical_http":{"OpenDART":1}}

    def executor(*, pause=False, invalid=False):
        def run(request, **approval):
            model=synthetic.replay_model(model_calls,invalid=invalid,entered=entered if pause else None,
                                         release=release if pause else None)
            return execute(request,source_runner=mock_sources,model_runner=model,**approval)
        return run

    async with stdio_client(params) as (reader,writer):
        async with ClientSession(reader,writer,read_timeout_seconds=30) as client:
            hello=await client.initialize()
            tools=(await client.list_tools()).tools
            old=json.loads(Path(fixture["old_tools_path"]).read_bytes())["tool_metadata"]
            meta=[dict(name=t.name,description=t.description,inputSchema=t.input_schema,
                    annotations=t.annotations.model_dump(mode="json",by_alias=True,exclude_none=True)) for t in tools]
            assert meta[:5]==old
            assert [t.name for t in tools[5:]]==["request_ticker_research","get_research_job_status","request_monitoring_change"]
            subject={"ticker","market","exchange","request_id"}
            new_fields=[subject|{"analysis_as_of","intent","stock_receipt_reference","reuse_existing","request_fresh"},
                        subject,subject|{"action","research_reference","monitoring_thesis","triggers","change_reason"}]
            for i,(t,fields) in enumerate(zip(tools[5:],new_fields,strict=True)):
                assert set(t.input_schema["properties"])==fields
                assert set(t.input_schema["required"])==subject|({"action"} if i==2 else set())
                assert t.input_schema["additionalProperties"] is False
                assert t.input_schema["properties"]["market"]["enum"]==["KR","US"]
                assert t.annotations.read_only_hint==(i==1) and t.annotations.destructive_hint==(i==2)
                assert t.annotations.idempotent_hint is True
                Draft202012Validator.check_schema(t.output_schema)
            assert tools[5].input_schema["properties"]["intent"]["enum"]==["PLAN","EXECUTE_APPROVED"]

            async def call(name,arguments,expected=None):
                r=await client.call_tool(name,arguments)
                value=r.structured_content
                assert value["NO_SEND"] is True
                if expected:
                    assert value["status"]==expected, value
                if name in [x.name for x in tools[5:]]:
                    contract=next(x.output_schema for x in tools if x.name==name)
                    Draft202012Validator(contract).validate(value)
                return value

            def ref(identity, research_reference):
                return {"ticker":identity,"research_reference":research_reference}

            saved=[]
            for ident,exchange,count in ((fixture["samsung"],"KOSPI",6),(fixture["dongkook"],"KOSDAQ",12)):
                got=await call("get_ticker_research_result",ref(ident["ticker"],ident["research_reference"]),"RESEARCH_RESULT_READY")
                assert got["original_model_sha256"]==ident["entry"]["accepted"]["sha256"]
                assert len(got["original_model"]["citations"])==count and got["model_executed_during_this_call"] is False
                args=dict(ticker=ident["ticker"],market="KR",exchange=exchange,request_id="saved-"+ident["ticker"])
                exact=await call("request_ticker_research",args,"READY")
                assert exact["research_reference"]==ident["research_reference"]
                assert await call("request_ticker_research",dict(args,intent="EXECUTE_APPROVED"),"READY")==exact
                saved.append({"ticker":ident["ticker"],"sha256":got["original_model_sha256"],"citations":count})

            files_before=set(jobs.requests.iterdir())
            await call("get_research_job_status",new,"NOT_FOUND")
            for action in ("REGISTER","UPDATE_THESIS","PAUSE","RESUME","REMOVE"):
                stub=await call("request_monitoring_change",dict(new,action=action),"FEATURE_DISABLED")
                assert stub["executed"] is False
            assert set(jobs.requests.iterdir())==files_before
            draft=await call("request_ticker_research",new,"APPROVAL_REQUIRED")
            assert await call("request_ticker_research",dict(new,intent="EXECUTE_APPROVED"),"APPROVAL_REQUIRED")==draft
            assert await call("request_ticker_research",dict(new,approved=True),"ERROR")
            await call("request_ticker_research",dict(new,request_fresh=True),"REQUEST_CONFLICT")
            await call("get_research_job_status",dict(new,ticker="035420"),"REQUEST_CONFLICT")
            await call("get_research_job_status",dict(new,exchange="KOSDAQ"),"REQUEST_CONFLICT")
            await call("get_research_job_status",dict(new,market="US",exchange="NYSE"),"REQUEST_CONFLICT")
            assert (await call("get_research_job_status",new,"APPROVAL_REQUIRED"))["research_reference"]==draft["research_reference"]
            us=await call("request_ticker_research",dict(ticker="JOBY",market="US",exchange="NYSE",request_id="us-missing"),"UNSUPPORTED")
            assert "US_OFFICIAL_IDENTITY_AND_SEC_ARCHIVE" in us["missing"]
            assert draft["approval_plan"]["maximum_provider_physical_http"]=={"OpenDART":7,"DART public":2,"Kiwoom":51}
            assert draft["approval_plan"]["shared_kiwoom"]==51 and draft["approval_plan"]["stock_latest_mcp"]==0
            assert draft["approval_plan"]["model_stages"]==["BLIND","ADJUDICATION"]
            await call("get_ticker_research_result",ref(fixtures_ticker,draft["research_reference"]),"RESEARCH_NOT_READY")
            assert not mock_http and not model_calls and not jobs.index.exists()

            with patch.object(sources,"capture_dart_identity",mock_identity),patch.object(get_settings(),"opendart_api_key","offline-placeholder"), \
                 patch.object(kiwoom_global_lane,"configured_lane",lambda: type("Lane",(),{"_state":lambda self:{"sequence":111}})()):
                record=jobs.request_record(new["request_id"])
                with tty(record,accepted=False):
                    try:
                        await asyncio.to_thread(worker.run_one,jobs,new["request_id"],executor=executor())
                    except ValueError as exc:
                        assert str(exc)=="exact_operator_plan_approval_required"
                    else:
                        raise AssertionError("missing local consent was accepted")
                assert not mock_http and not model_calls
                with tty(record):
                    running=asyncio.create_task(asyncio.to_thread(worker.run_one,jobs,new["request_id"],executor=executor(pause=True)))
                    try:
                        assert await asyncio.to_thread(entered.wait,15)
                        await call("get_research_job_status",new,"RUNNING")
                        await call("request_ticker_research",dict(new,intent="EXECUTE_APPROVED"),"RUNNING")
                        try:
                            await asyncio.to_thread(worker.run_one,jobs,new["request_id"],executor=executor())
                        except ValueError as exc:
                            assert str(exc)=="one_research_job_already_running"
                        else:
                            raise AssertionError("second worker admitted")
                    finally:
                        release.set()
                    assert (await running)["status"]=="READY"
                assert [x["stage"] for x in model_calls]==["BLIND","ADJUDICATION"] and len(mock_http)==1
                fresh=await call("get_ticker_research_result",ref(fixtures_ticker,draft["research_reference"]),"RESEARCH_RESULT_READY")
                assert fresh["original_model"]["stage"]=="ADJUDICATION" and len(fresh["original_model"]["citations"])==2
                await call("get_research_job_status",new,"READY")
                assert (await call("request_ticker_research",dict(new,request_id="reuse-published"),"READY"))["research_reference"]==draft["research_reference"]
                original = jobs.index.read_bytes()
                admitted_path=jobs.runs/draft["research_reference"]/"model/ADJUDICATION/response.json"
                preserved=admitted_path.read_bytes()
                durable_bytes(admitted_path,b"{}")
                try:
                    worker.publish_result(jobs,record,draft["approval_plan"]["plan_sha256"])
                except ValueError as exc:
                    assert str(exc) in {"research_artifact_integrity_mismatch","accepted_research_original_model_bytes_changed"}
                else:
                    raise AssertionError("tampered publication admitted")
                durable_bytes(admitted_path,preserved)
                assert jobs.index.read_bytes()==original

                red=dict(new,request_id="reject-blind",request_fresh=True)
                await call("request_ticker_research",red,"APPROVAL_REQUIRED")
                with tty(jobs.request_record(red["request_id"])):
                    failed=await asyncio.to_thread(worker.run_one,jobs,red["request_id"],executor=executor(invalid=True))
                assert failed["status"]=="FAILED" and jobs.index.read_bytes()==original
                assert [x["stage"] for x in model_calls][-1:]==["BLIND"]

                broken=dict(new,request_id="interrupt-publish",request_fresh=True)
                pending=await call("request_ticker_research",broken,"APPROVAL_REQUIRED")
                def fail_promotion(path,data):
                    assert path==jobs.index
                    raise OSError("simulated atomic switch failure")
                with patch.object(worker,"durable_bytes",fail_promotion),tty(jobs.request_record(broken["request_id"])):
                    failed=await asyncio.to_thread(worker.run_one,jobs,broken["request_id"],executor=executor())
                assert failed["status"]=="FAILED" and jobs.index.read_bytes()==original
                await call("get_ticker_research_result",ref(fixtures_ticker,pending["research_reference"]),"RESEARCH_NOT_READY")
                for row in saved:
                    known=fixture["samsung"] if row["ticker"]==fixture["samsung"]["ticker"] else fixture["dongkook"]
                    assert (await call("get_ticker_research_result",ref(row["ticker"],known["research_reference"]),"RESEARCH_RESULT_READY")
                            )["original_model_sha256"]==row["sha256"]
                before=len(model_calls),len(mock_http)
                assert (await asyncio.to_thread(worker.run_one,jobs,broken["request_id"]))["status"]=="READY"
                assert (len(model_calls),len(mock_http))==before
                await call("get_ticker_research_result",ref(fixtures_ticker,pending["research_reference"]),"RESEARCH_RESULT_READY")
    assert not calls_blocked
    report=root/"report"
    durable_json(report/"OFFLINE_MCP_PROOF.json",dict(status="PASS",
       one_stdio_session=True,mcp_protocol=hello.protocol_version,legacy_metadata_exact=True,metadata=meta,
       new_output_schemas={t.name:t.output_schema for t in tools[5:]},actual_stored_readbacks=saved,
       simulated_publication=dict(research_reference=fresh["research_reference"],original_sha256=fresh["original_model_sha256"],
          citation_count=len(fresh["original_model"]["citations"]),readiness="RESEARCH_RESULT_READY",runtime_restart=0),
       status_checks=["NOT_FOUND","APPROVAL_REQUIRED","REQUEST_CONFLICT","RUNNING","READY","FAILED"],
       feature_disabled_actions=["REGISTER","UPDATE_THESIS","PAUSE","RESUME","REMOVE"],
       mock_provider_http=len(mock_http),mock_model_stages=[p["stage"] for p in model_calls],
       unauthorized_approval_denied=True,unique_worker=True,retained_on_failed_publish=True,corrupt_original_denied=True,
       invalid_blind_denied=True,publication_retry_only=True,
       real_financial_http=0,stock_live_queries=0,real_model_cli=0,operating_db=0,NO_SEND=True),exclusive=True)
    print("P1D foreground runner + same-stdio atomic publication: PASS")


if __name__=="__main__":
    os.umask(0o077)
    sys.addaudithook(audit)
    asyncio.run(main())
