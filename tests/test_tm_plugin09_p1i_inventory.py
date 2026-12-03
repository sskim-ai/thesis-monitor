"""Focused inventory tests using accepted artifacts and disposable database files."""

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import mkdtemp
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mcp.types import CallToolRequestParams
from sqlmodel import Session, SQLModel, create_engine

from app.models.security import SecurityMaster
from app.models.watchlist import WatchlistItem
from app.services.monitoring_inventory import monitoring_inventory, read_operating_inventory
from app.services.monitoring_registration_preview import preview_registration
from app.services.readonly_schema_startup import SchemaStartupDenied, readonly_connection
from app.services.research_jobs import ResearchJobs
from app.services.stock_chart_saved_research import read_pinned
from app.stock_chart_research_mcp import INVENTORY, _offline_only, create_server

PINS = json.loads(Path(os.environ["P1I_TEST_PINS"]).read_bytes())
TOOLS = json.loads(Path(os.environ["P1I_OLD_TOOLS"]).read_bytes())["metadata"]
CATALOG = read_pinned(PINS["catalog"])
SCRATCH = Path(os.environ["P1I_TEST_ROOT"])


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(mkdtemp(dir=SCRATCH))

    def stub(self, **kwargs):
        return monitoring_inventory(CATALOG, self.root / "not-opened.sqlite", **kwargs)

    def test_three_accepted_tickers_deduped_with_historical_shortlist(self):
        with patch("app.services.monitoring_inventory.read_operating_inventory", return_value=([], {})):
            result = self.stub()
        self.assertEqual(result["status"], "READY")
        items = {row["ticker"]:row for row in result["items"]}
        self.assertEqual(len(items), len(result["items"]))
        self.assertEqual(
            {code:item["research_reference"] for code,item in items.items() if item["category"]=="RESEARCH_ACCEPTED_NOT_ACTIVE"},
            {"016360":"MODEL_SAMSUNG_SEC_20261116_PILOT", "042700":"MODEL_RECOVERY_E2CCCEB13BFE742D",
             "086450":"MODEL_C"},
        )
        self.assertEqual(items["016360"]["candidate_origin"], ["ACCEPTED_RESEARCH_CATALOG","HISTORICAL_SHORTLIST"])
        self.assertEqual(result["sources"]["historical_shortlist"]["entries"], 6)
        self.assertTrue(all(item["registration_approved"] is False for item in items.values()))
        self.assertEqual({code for code,item in items.items() if item["category"]=="WATCH_CANDIDATE"},
                         {"010140","272210","META","JOBY","MRVL"})

    def test_db_unavailable_retains_sources_with_unknown_operating_counts(self):
        with patch("app.services.monitoring_inventory.read_operating_inventory",side_effect=sqlite3.OperationalError("database is locked")):
            mixed = self.stub()
            active = self.stub(view="ACTIVE")
        self.assertEqual(mixed["status"], "PARTIAL")
        self.assertEqual(active["status"], "OPERATING_DB_UNAVAILABLE")
        self.assertEqual(active["items"], [])
        self.assertIsNone(mixed["counts"]["operating_active"])
        self.assertIsNone(mixed["counts"]["research_accepted_not_active"])
        self.assertTrue(all(row["operating_status"]=="UNKNOWN" for row in mixed["items"]))
        self.assertFalse(any(row["category"]=="RESEARCH_ACCEPTED_NOT_ACTIVE" for row in mixed["items"]))

    def test_operating_status_overrides_unqualified_isolated_preview(self):
        row = WatchlistItem(ticker="005930", exchange="KOSPI", company_name="삼성전자")
        self.assertEqual(preview_registration(CATALOG,{"ticker":"005930"})["status"],"IDENTITY_BLOCKED")
        with patch("app.services.monitoring_inventory.read_operating_inventory",return_value=([row],{})):
            result = self.stub(view="ACTIVE")
        self.assertEqual(result["counts"]["operating_active"],1)
        self.assertEqual([(r["ticker"],r["category"],r["registration_next_step"]) for r in result["items"]],
                         [("005930","ACTIVE","ALREADY_ACTIVE")])

    def test_operating_categories_and_market_based_on_official_exchange(self):
        rows = [
            WatchlistItem(ticker="FIXTURE",company_name="Official-market fixture",exchange="KOSDAQ"),
            WatchlistItem(ticker="987654",company_name="Test US listing",exchange="NASDAQ",active=False,
                          production_eligible=False,onboarding_state="PENDING_ONBOARDING"),
            WatchlistItem(ticker="543210",company_name="Inactive",active=False,production_eligible=False,
                          monitoring_requested=False,onboarding_state="INACTIVE"),
            WatchlistItem(ticker="NOFLAG",company_name="Flags conflict",exchange="NYSE",active=False),
        ]
        official = SimpleNamespace(exchange="NASDAQ",country="US",company_name="Official US listing",
                       identity_quality="verified",identity_provider="official_exchange_identity",canonical_security_id="NASDAQ:987654")
        with patch("app.services.monitoring_inventory.read_operating_inventory",return_value=(rows,{"987654":official})):
            result = self.stub()
            us = self.stub(market="US",view="PENDING",limit=1)
        by_ticker = {row["ticker"]:row for row in result["items"]}
        self.assertEqual(by_ticker["FIXTURE"]["market"],"KR")
        self.assertEqual(by_ticker["543210"]["category"],"INACTIVE")
        self.assertIsNone(by_ticker["543210"]["market"])
        self.assertEqual(by_ticker["NOFLAG"]["operating_status"],"ACTIVE_FLAGS_CONFLICT")
        self.assertEqual(us["items"][0]["company_name"],"Official US listing")
        self.assertEqual(us["items"][0]["operating_status"],"PENDING_ONBOARDING")
        self.assertEqual(us["counts"]["operating_active"],0)

    def test_readonly_session_and_authorizer_reject_writes_and_other_tables(self):
        database = self.root/"fixture.sqlite"
        engine = create_engine(f"sqlite:///{database}")
        try:
            SQLModel.metadata.create_all(engine,tables=[WatchlistItem.__table__,SecurityMaster.__table__])
            with Session(engine) as session:
                session.add(WatchlistItem(ticker="ACT",exchange="NYSE",company_name="Fixture"))
                session.add(SecurityMaster(ticker="ACT",company_name="Fixture",country="US",exchange="NYSE",
                                           canonical_company_id="CIK:FIXTURE",canonical_security_id="NYSE:ACT"))
                session.commit()
        finally:
            engine.dispose()
        before = sha256(database.read_bytes()).hexdigest()
        rows, names = read_operating_inventory(database,{"ACT"})
        self.assertEqual([row.ticker for row in rows],["ACT"])
        self.assertEqual(names["ACT"].country,"US")
        connection = readonly_connection(f"sqlite:///{database}",read_tables={"watchlistitem"})
        try:
            self.assertEqual(connection.execute("PRAGMA query_only").fetchone(),(1,))
            for stmt in ("UPDATE watchlistitem SET active=0","SELECT * FROM securitymaster",
                         "PRAGMA query_only=OFF","ATTACH DATABASE ':memory:' AS scratch","CREATE TABLE never(a)"):
                with self.subTest(sql=stmt), self.assertRaises(sqlite3.DatabaseError):
                    connection.execute(stmt)
        finally:
            connection.close()
        self.assertEqual(sha256(database.read_bytes()).hexdigest(),before)
        self.assertFalse(Path(str(database)+"-journal").exists())

    def test_missing_target_and_audit_denial_do_not_create_a_db(self):
        database = self.root/"missing.sqlite"
        with self.assertRaises((SchemaStartupDenied,OSError)):
            read_operating_inventory(database,set())
        self.assertFalse(database.exists())
        for event, args in (
            ("sqlite3.connect",(database.as_uri()+"?mode=ro",)),("socket.connect",(None,)),
            ("subprocess.Popen",(None,)),("open",("/tmp/.env",)),
        ):
            with self.subTest(event=event), self.assertRaises(RuntimeError):
                _offline_only(event,args)

    def test_added_tool_contract_and_invalid_arguments_stop_before_operating_access(self):
        artifacts = self.root/"artifacts"
        artifacts.mkdir(mode=0o700)
        jobs = ResearchJobs(self.root/"jobs",base_catalog=PINS["catalog"],policy={})
        server = create_server(artifacts,archive=Path(PINS["archive"]["path"]),archive_sha=PINS["archive"]["sha256"],
                               research_catalog=CATALOG,enable_ticker_research=True,jobs=jobs,
                               inventory_database=self.root/"not-opened.sqlite")
        listing = server.get_request_handler("tools/list").handler
        actual = [tool.model_dump(mode="json",by_alias=True,exclude_none=True)
                  for tool in asyncio.run(listing(None,None)).tools]
        for current, previous in zip(actual[:8], TOOLS, strict=True):
            if current["name"] == "request_ticker_research":
                self.assertIn("TM_RESEARCH_CONTEXT_V1", current["description"])
                current["description"] = previous["description"]
                self.assertEqual(current["inputSchema"]["properties"].pop("context_json")["type"], "string")
            if current["name"] in {"request_ticker_research", "get_research_job_status"}:
                properties = current["outputSchema"]["oneOf"][0]["properties"]
                for field in ("analysis_as_of", "phase", "model_executed", "research_context"):
                    self.assertIn(field, properties)
                    del properties[field]
        self.assertEqual(actual[:8],TOOLS)
        tool, = actual[8:]
        self.assertEqual(tool["name"],INVENTORY)
        self.assertEqual(tool["inputSchema"]["required"],[])
        self.assertEqual(tool["annotations"],dict(readOnlyHint=True,destructiveHint=False,idempotentHint=True,openWorldHint=False))
        calling = server.get_request_handler("tools/call").handler
        for args in ({"limit":0},{"limit":101},{"market":"ALL","approved":True},{"view":"INVALID"}):
            with self.subTest(args=args), patch("app.stock_chart_research_mcp.monitoring_inventory") as lookup:
                error = asyncio.run(calling(None,CallToolRequestParams(name=INVENTORY,arguments=args)))
                self.assertTrue(error.is_error)
                lookup.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
