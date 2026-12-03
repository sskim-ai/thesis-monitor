"""Focused P1G checks using the saved live catalog and isolated test doubles."""
import asyncio
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
from tempfile import mkdtemp
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import Draft202012Validator
from mcp.types import CallToolRequestParams

from app.models.company import Company
from app.models.security import SecurityMaster
from app.models.thesis import InvestmentThesis
from app.models.watchlist import WatchlistItem
from app.schemas.thesis import MonitoringItemCreate
from app.services.dated_research_model import digest, encoded
from app.services.monitoring_registration_preview import request_registration
from app.services.monitoring_service import register_monitoring_item
from app.services.research_jobs import ResearchJobs
from app.stock_chart_research_mcp import MONITOR_CHANGE, _offline_only, create_server
from scripts.research_job_worker import run_registration


IN = json.loads(Path(os.environ["P1G_TEST_PINS"]).read_bytes())
ROOT = Path(os.environ["P1G_TEST_ROOT"])
REPORT = Path(os.environ["P1G_TEST_REPORT"])
TICKER = IN["subject"]["ticker"]
REF = IN["subject"]["reference"]
ID = "p1g-isolated-register-01"
USER_THESIS = "격리 검증용 Thesis. 신규 장비 수주와 반복 매출을 분리해 점검."
TRIGGERS = ["격리 검증용. 다음 공시에서 TC 본더 수주와 검수 일정을 확인."]
SUBJECT = dict(ticker=TICKER,market="KR",exchange="KOSPI",request_id=ID)
COMPLETE = dict(**SUBJECT,action="REGISTER",research_reference=REF,monitoring_thesis=USER_THESIS,triggers=TRIGGERS)
BLOCKED_IO = []


def guard(event,args):
    try:
        _offline_only(event,args)
    except RuntimeError:
        BLOCKED_IO.append(event)
        raise
    if event == "open" and not isinstance(args[0], int) and args[2] & 3:
        path = Path(str(args[0]))
        if not (path.is_relative_to(ROOT) or path.is_relative_to(REPORT)):
            BLOCKED_IO.append(event)
            raise RuntimeError("p1g_isolated_writes_only")


class Terminal(io.StringIO):
    def isatty(self):
        return True


def security(**overrides):
    fields = dict(ticker=TICKER, country="KR", exchange="KOSPI", company_name="한미반도체",
                  canonical_company_id="DART:00161383", canonical_security_id="KOSPI:"+TICKER, corp_code="00161383",
                  identity_quality="verified", identity_provider="official_exchange_identity",issuer_type="krx")
    return SecurityMaster(**(fields | overrides))


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(mkdtemp(prefix="registration-",dir=ROOT))
        self.jobs = self.new_jobs(IN["catalog"])
        self.artifacts = self.temp/"artifacts"
        self.artifacts.mkdir(mode=0o700)

    def tearDown(self):
        self.assertEqual(BLOCKED_IO,[])

    def new_jobs(self,pin):
        return ResearchJobs(self.temp/f"jobs-{len(list(self.temp.iterdir()))}",base_catalog=pin,policy={})

    def pinned(self, value, name):
        path=self.temp/name
        body=encoded(value)
        path.write_bytes(body)
        return dict(path=str(path),sha256=digest(body))

    def server(self, jobs=None):
        with patch("app.stock_chart_research_mcp.Server",side_effect=lambda _name,**kw:SimpleNamespace(**kw)):
            return create_server(self.artifacts,archive=Path(IN["archive"]["path"]),archive_sha=IN["archive"]["sha256"],
                                 research_catalog=(jobs or self.jobs).base,enable_ticker_research=True,jobs=jobs or self.jobs)

    def call(self, arguments, *, name=MONITOR_CHANGE, jobs=None):
        server=self.server(jobs)
        req=CallToolRequestParams(name=name,arguments=arguments)
        result=asyncio.run(server.on_call_tool(None,req))
        tool=next(t for t in asyncio.run(server.on_list_tools(None,None)).tools if t.name==name)
        if tool.output_schema:
            Draft202012Validator(tool.output_schema).validate(result.structured_content)
        return result.structured_content

    def fake_session(self, rows):
        def fetch(statement):
            model=statement.column_descriptions[0]["entity"]
            return SimpleNamespace(first=lambda:rows.get(model))
        session=Mock()
        session.exec.side_effect=fetch
        return session

    def approved(self, factory, *, enter_sha=True):
        plan=self.jobs.request_record(ID)["monitoring_registration"]
        approval=f"APPROVE {digest(encoded(plan))}" if enter_sha else "APPROVE unrelated"
        with patch("sys.stdin",Terminal()),patch("sys.stdout",Terminal()),patch("builtins.input",return_value=approval):
            return run_registration(self.jobs,ID,session_scope=factory)

    def active_snapshot(self):
        records={}
        ticker=TICKER
        row=WatchlistItem(ticker=ticker,company_name="한미반도체",exchange="KOSPI",active=True,onboarding_state="ACTIVE")
        for key,value in (("item",row),("security",security())):
            records[key]=value.model_dump(mode="json")
        snapshot=dict(**records,ticker=ticker,scope="ISOLATED_REGISTRATION_SNAPSHOT",
                      duplicate_check=True,as_of=datetime.now(timezone.utc).isoformat())
        catalog=deepcopy(self.jobs.base)
        catalog["registration_preview"][ticker]=self.pinned(snapshot,"active-snapshot.json")
        return self.new_jobs(self.pinned(catalog,"active-catalog.json"))

    def test_read_only_preview_has_actual_archived_identity_and_missing_user_fields(self):
        out=self.call(dict(ticker=TICKER,exchange="KOSPI"),name="preview_monitoring_registration")
        self.assertEqual(out["status"],"MISSING_INPUT")
        self.assertEqual(out["identity_status"],"VERIFIED_RESEARCH_OR_ISOLATED_IDENTITY")
        self.assertEqual(set(out["missing"]),{"EXPLICIT_REGISTRATION_INTENT","USER_MONITORING_THESIS",
                                             "USER_MONITORING_TRIGGER","ISOLATED_DUPLICATE_CHECK"})
        self.assertEqual(list(self.jobs.requests.iterdir()),[])
        self.assertFalse(out["database_modified"])
        with (REPORT/"READ_ONLY_PREVIEW.json").open("x") as stream:
            json.dump(out,stream,ensure_ascii=False,indent=2)

    def test_missing_reference_thesis_and_trigger_are_reported(self):
        out=self.call(dict(**SUBJECT,action="REGISTER",monitoring_thesis=" ",triggers=[" "]))
        self.assertEqual(out["status"],"MISSING_INPUT")
        self.assertEqual(set(out["missing"]),{"RESEARCH_REFERENCE","USER_MONITORING_THESIS","USER_MONITORING_TRIGGER"})
        self.assertFalse(out["executed"])

    def test_research_reference_subject_market_and_listing_mismatch_block(self):
        for updates in (dict(research_reference="MODEL_NONEXISTENT"),dict(ticker="005930"),
                        dict(exchange="KOSDAQ"),dict(ticker="JOBY",market="US",exchange="NYSE")):
            with self.subTest(updates=updates):
                out=self.call(COMPLETE | updates)
                self.assertIn(out["status"],{"BLOCKED","NOT_READY"})
                self.assertFalse(out["executed"])
        self.assertEqual(list(self.jobs.requests.iterdir()),[])

    def test_pinned_research_modification_blocks(self):
        catalog=deepcopy(self.jobs.base)
        catalog["research"][TICKER][REF]["accepted"]["sha256"]="0"*64
        jobs=self.new_jobs(self.pinned(catalog,"bad-catalog.json"))
        self.assertEqual(self.call(COMPLETE,jobs=jobs)["status"],"BLOCKED")
        self.assertEqual(list(jobs.requests.iterdir()),[])

    def test_exact_plan_idempotent_and_conflicting_reuse_has_no_write(self):
        first=self.call(COMPLETE)
        self.assertEqual(first["status"],"APPROVAL_REQUIRED")
        stored=self.jobs.requests/(ID+".json")
        before=stored.read_bytes()
        self.assertEqual(self.call(COMPLETE),first)
        for changes in (dict(triggers=["다른 입력"]),dict(monitoring_thesis="다른 Thesis"),
                        dict(ticker="005930"),dict(research_reference="MODEL_OTHER")):
            self.assertEqual(self.call(COMPLETE | changes)["status"],"REQUEST_CONFLICT")
        self.assertEqual(stored.read_bytes(),before)
        self.assertEqual(self.call(SUBJECT,name="get_research_job_status")["status"],"NOT_FOUND")
        with (REPORT/"REGISTRATION_PLAN_MOCK_INPUT.json").open("x") as stream:
            json.dump(self.jobs.request_record(ID),stream,ensure_ascii=False,indent=2)

    def test_other_actions_disabled_and_caller_cannot_attach_approval(self):
        for action in ("UPDATE_THESIS","PAUSE","RESUME","REMOVE"):
            self.assertEqual(self.call(COMPLETE | {"action":action})["status"],"FEATURE_DISABLED")
        out=self.call(COMPLETE | {"approved":True})
        self.assertEqual(out["error_code"],"INVALID_TOOL_ARGUMENTS")
        self.assertEqual(list(self.jobs.requests.iterdir()),[])

    def test_isolated_already_active_snapshot_is_not_rewritten(self):
        jobs=self.active_snapshot()
        self.assertEqual(self.call(COMPLETE,jobs=jobs)["status"],"ALREADY_ACTIVE")
        self.assertEqual(list(jobs.requests.iterdir()),[])

    def test_unconfirmed_tty_does_not_open_session(self):
        request_registration(self.jobs,COMPLETE)
        scope=Mock(side_effect=AssertionError("session must never open without approval"))
        with self.assertRaisesRegex(ValueError,"exact_operator_plan_approval_required"):
            self.approved(scope,enter_sha=False)
        scope.assert_not_called()
        self.assertFalse((self.jobs.states/(ID+".json")).exists())

    def test_authorized_duplicate_and_unverified_issuer_never_call_writer(self):
        request_registration(self.jobs,COMPLETE)
        with patch("app.services.monitoring_service.register_monitoring_item") as writer:
            for row,security_row,expected in (
                (None,security(corp_code="00161999"),"BLOCKED"),
                (None,security(identity_provider="local"),"BLOCKED"),
                (WatchlistItem(ticker=TICKER,exchange="KOSPI",company_name="한미반도체",active=True),"unused","ALREADY_ACTIVE"),
            ):
                with self.subTest(expected=expected):
                    session=self.fake_session({WatchlistItem:row,SecurityMaster:security_row})
                    result=self.approved(lambda:nullcontext(session))
                    self.assertEqual(result["status"],expected)
                    if row is not None:
                        self.assertEqual(session.exec.call_count,1)
                    writer.assert_not_called()

    def test_one_approved_mock_writer_call_and_exact_pending_readback(self):
        request_registration(self.jobs,COMPLETE)
        row=security()
        session=self.fake_session({SecurityMaster:row})
        scope=Mock(return_value=nullcontext(session))
        result=SimpleNamespace(ticker=TICKER,exchange="KOSPI",active=False,production_eligible=False,
            monitoring_requested=True,onboarding_state="PENDING_ONBOARDING",thesis=SimpleNamespace(
                 core_thesis=USER_THESIS, validation_metrics=TRIGGERS))
        with patch("app.services.monitoring_service.register_monitoring_item") as writer, \
                patch("app.services.monitoring_service.get_monitoring_item",return_value=result) as reader:
            out=self.approved(scope)
            self.assertEqual(out["status"],"REGISTERED_PENDING_ONBOARDING")
            self.assertTrue(out["executed"])
            self.assertFalse(self.approved(scope)["executed"])
            self.assertFalse(self.call(COMPLETE)["executed"])
            writer.assert_called_once()
            reader.assert_called_once_with(session,TICKER)
            scope.assert_called_once()
            self.assertIs(writer.call_args.args[0],session)
            self.assertIs(writer.call_args.kwargs["registration_security"],row)
            payload=writer.call_args.args[1]
            self.assertEqual((payload.ticker,payload.exchange,payload.company_name),(TICKER,"KOSPI",row.company_name))
            self.assertEqual(payload.core_thesis,USER_THESIS)
            self.assertEqual(payload.validation_metrics,TRIGGERS)
            self.assertIsNone(payload.price_rules)
            self.assertIsNone(payload.valuation_framework)
            with (REPORT/"MOCK_WRITER_RECEIPT.json").open("x") as stream:
                json.dump(dict(result=out,mock_calls=1,payload=payload.model_dump(mode="json"),
                               official_ticker=row.ticker,official_issuer=row.corp_code,operating_db_opens=0,
                               registration_executed_in_production=False,NO_SEND=True),stream,ensure_ascii=False,indent=2)

    def test_existing_writer_pending_mode_keeps_authoritative_adr_attributes(self):
        row=security(ticker="XYZ",country="US",exchange="NYSE",corp_code=None,company_name="Isolated ADR",
                     issuer_type="adr",ordinary_share_identifier="XYZ-O",adr_ratio=2,adr_identifier="XYZ",
                     adr_ratio_source="official-filing")
        payload=MonitoringItemCreate(ticker="XYZ",exchange="NYSE",company_name="Isolated ADR",
                                     core_thesis=USER_THESIS,validation_metrics=TRIGGERS)
        session=self.fake_session({})
        before=row.model_dump()
        with patch("app.services.monitoring_service.reconcile_onboarding") as reconcile, \
                patch("app.services.monitoring_service.export_thesis") as export, \
                patch("app.services.monitoring_service._monitoring_item_read"):
            register_monitoring_item(session,payload,registration_security=row)
            reconcile.assert_not_called()
            export.assert_called_once()
        item,=[args.args[0] for args in session.add.call_args_list if isinstance(args.args[0],WatchlistItem)]
        self.assertFalse(item.active)
        self.assertFalse(item.production_eligible)
        self.assertEqual(item.onboarding_state,"PENDING_ONBOARDING")
        self.assertEqual((item.issuer_type,item.ordinary_share_identifier,item.adr_ratio),("adr","XYZ-O",2))
        self.assertEqual(row.model_dump(),before)

    def test_pending_writer_rejects_existing_thesis_before_any_write(self):
        row = security()
        payload = MonitoringItemCreate(ticker=TICKER, exchange="KOSPI", company_name=row.company_name,
                                       core_thesis=USER_THESIS, validation_metrics=TRIGGERS)
        existing = InvestmentThesis(ticker=TICKER, core_thesis="archived", status="superseded")
        session = self.fake_session({InvestmentThesis: existing})
        with self.assertRaisesRegex(ValueError, "monitoring_registration_existing_thesis"):
            register_monitoring_item(session, payload, registration_security=row)
        session.add.assert_not_called()
        session.flush.assert_not_called()
        session.commit.assert_not_called()

    def test_public_tool_input_annotations_match_existing_eight(self):
        expected=IN["tool_metadata"]
        tools=asyncio.run(self.server().on_list_tools(None,None)).tools
        stable=lambda t:dict(name=t.name,inputSchema=t.input_schema,
                             annotations=t.annotations.model_dump(mode="json",by_alias=True,exclude_none=True))
        self.assertEqual([stable(t) for t in tools],
                         [{k:t[k] for k in ("name","inputSchema","annotations")} for t in expected])
        for i,t in enumerate(tools[:-1]):
            self.assertEqual(t.description,expected[i]["description"])
        changed={k for k in tools[-1].output_schema["oneOf"][0]["properties"]["status"]["enum"] if k!="FEATURE_DISABLED"}
        self.assertIn("APPROVAL_REQUIRED",changed)
        with (REPORT/"MCP_TOOL_COMPATIBILITY.json").open("x") as stream:
            json.dump(dict(names=[tool.name for tool in tools],input_schema_delta=0,annotations_delta=0,
                           description_delta=[MONITOR_CHANGE],response_status_delta=sorted(changed),
                           actual_account_calls=0),stream,indent=2)


if __name__ == "__main__":
    sys.addaudithook(guard)
    unittest.main(verbosity=2)

