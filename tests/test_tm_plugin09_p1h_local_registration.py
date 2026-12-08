"""Exercise the local REGISTER CLI and its recovery using isolated state and a Session double."""
import asyncio
import io
import json
import os
from pathlib import Path
import sys
from tempfile import mkdtemp
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import Draft202012Validator
from mcp.types import CallToolRequestParams

from app.models.security import SecurityMaster
from app.models.watchlist import WatchlistItem
from app.services.dated_research_model import digest, encoded
from app.services.monitoring_registration_preview import REGISTRATION_WRITE_STARTED, request_registration
from app.services.research_jobs import ResearchJobs
from app.stock_chart_research_mcp import MONITOR_CHANGE, _offline_only, create_server
from scripts import research_job_worker


PINS = json.loads(Path(os.environ["P1H_TEST_PINS"]).read_bytes())
SCRATCH = Path(os.environ["P1H_TEST_ROOT"])
SUBJECT = dict(ticker=PINS["subject"]["ticker"], market="KR", exchange="KOSPI")
COMPLETE = dict(
    **SUBJECT, request_id="p1h-isolated-registration", action="REGISTER", change_reason="",
    research_reference=PINS["subject"]["reference"],
    monitoring_thesis="격리 fixture: 사업 가설과 매출을 확인한다.",
    triggers=["격리 fixture: 다음 공시에서 가설을 검증한다."],
)


def isolate(event, args):
    _offline_only(event, args)
    if event == "open" and not isinstance(args[0], int) and args[2] & 3:
        if not Path(os.fsdecode(args[0])).resolve().is_relative_to(SCRATCH):
            raise RuntimeError("P1H_TEST_WRITES_REQUIRE_SCRATCH")


class Terminal(io.StringIO):
    def isatty(self):
        return True


class LocalRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(mkdtemp(dir=SCRATCH))
        self.jobs = ResearchJobs(self.root / "jobs", base_catalog=PINS["catalog"], policy={})
        self.policy = self.root / "policy.json"
        self.policy.write_bytes(encoded({}))
        self.db_file = self.root / "existing-target.fixture"
        self.db_file.touch()
        self.request_id = COMPLETE["request_id"]

        self.security = SecurityMaster(
            ticker=SUBJECT["ticker"], country="KR", exchange="KOSPI", company_name="한미반도체",
            canonical_company_id="DART:00161383", canonical_security_id="KOSPI:" + SUBJECT["ticker"],
            corp_code="00161383", identity_quality="verified", identity_provider="official_exchange_identity",
        )
        self.row = None
        self.events = []
        self.session = Mock(spec=["exec"])
        self.session.exec.side_effect = lambda query: SimpleNamespace(
            first=lambda: {WatchlistItem: self.row, SecurityMaster: self.security}[
                query.column_descriptions[0]["entity"]]
        )
        self.provider = ModuleType("app.database")
        self.provider.get_session = Mock(side_effect=self.session_generator)
        self.settings = Mock(side_effect=self.settings_after_approval)
        self.writer = Mock(side_effect=self.commit_fake_row)
        self.reader = Mock(side_effect=self.read_fake_row)
        self.out = Terminal()
        self.confirmed = False

    def session_generator(self):
        self.assertTrue(self.confirmed)
        self.events.append("session")
        yield self.session
        self.events.append("session_closed")

    def settings_after_approval(self):
        self.assertTrue(self.confirmed)
        self.events.append("settings")
        return SimpleNamespace(database_url=f"sqlite:///{self.db_file}")

    def commit_fake_row(self, session, payload, *, registration_security):
        self.assertEqual(self.status(), REGISTRATION_WRITE_STARTED)
        self.events.append("writer_committed")
        self.row = SimpleNamespace(
            ticker=payload.ticker, exchange=payload.exchange, active=False, production_eligible=False,
            monitoring_requested=True, onboarding_state="PENDING_ONBOARDING",
            thesis=SimpleNamespace(core_thesis=payload.core_thesis, validation_metrics=payload.validation_metrics),
        )

    def read_fake_row(self, session, ticker):
        self.events.append("readback")
        return self.row

    def prepare(self):
        self.assertEqual(request_registration(self.jobs, COMPLETE)["status"], "APPROVAL_REQUIRED")

    def status(self):
        return self.jobs.read_state(self.jobs.request_record(self.request_id))["status"]

    def invoke(self, *, approve=True, tty=True, request_id=None, extra=()):
        self.out = Terminal()
        self.confirmed = False
        chosen = request_id or self.request_id
        args = [
            "research_job_worker", "--register", "--job-root", str(self.jobs.root),
            "--policy", str(self.policy), "--policy-sha256", digest(self.policy.read_bytes()),
            "--base-catalog", PINS["catalog"]["path"], "--base-catalog-sha256", PINS["catalog"]["sha256"],
            "--request-id", chosen, *extra,
        ]

        def enter(prompt):
            self.events.append("approval")
            plan = self.jobs.request_record(chosen)["monitoring_registration"]
            exact = "APPROVE " + digest(encoded(plan))
            printed = json.loads(self.out.getvalue())
            operation = "VERIFY_PRIOR_WRITE_ONLY" if self.status() == REGISTRATION_WRITE_STARTED else "REGISTER_PENDING_ONLY"
            self.assertEqual(printed, dict(plan, operation=operation))
            self.assertEqual(printed["selection"], COMPLETE)
            self.assertIn(exact, prompt)
            self.confirmed = approve
            return exact if approve else "APPROVE different-scope"

        with (
            patch("sys.argv", args), patch("sys.stdin", Terminal() if tty else io.StringIO()),
            patch("sys.stdout", self.out), patch("sys.stderr", io.StringIO()),
            patch("builtins.input", side_effect=enter),
            patch.dict("sys.modules", {"app.database": self.provider}),
            patch("app.config.get_settings", self.settings),
            patch("app.services.monitoring_service.register_monitoring_item", self.writer),
            patch("app.services.monitoring_service.get_monitoring_item", self.reader),
        ):
            research_job_worker.main()
        return json.loads(self.out.getvalue().splitlines()[-1])

    def test_terminal_and_exact_plan_required_before_settings_or_session(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "host_operator_terminal_required"):
            self.invoke(tty=False)
        with self.assertRaisesRegex(ValueError, "exact_operator_plan_approval_required"):
            self.invoke(approve=False)
        self.assertEqual(self.events, ["approval"])
        self.assertEqual(self.status(), "APPROVAL_REQUIRED")
        self.settings.assert_not_called()
        self.provider.get_session.assert_not_called()
        self.writer.assert_not_called()

    def test_register_mode_binds_request_id_and_rejects_other_modes(self):
        self.prepare()
        with self.assertRaises(FileNotFoundError):
            self.invoke(request_id="missing")
        (self.jobs.requests / "wrong-id.json").write_bytes(
            (self.jobs.requests / (self.request_id + ".json")).read_bytes()
        )
        with self.assertRaisesRegex(ValueError, "exact_register_request_required"):
            self.invoke(request_id="wrong-id")
        (self.jobs.requests / "research-only.json").write_bytes(encoded({
            "selection": dict(SUBJECT, request_id="research-only"), "execution": {},
        }))
        with self.assertRaisesRegex(ValueError, "exact_register_request_required"):
            self.invoke(request_id="research-only")
        with self.assertRaises(SystemExit) as parser_error:
            self.invoke(extra=("--recover-from", "older"))
        self.assertEqual(parser_error.exception.code, 2)
        self.assertEqual(self.events, [])
        self.settings.assert_not_called()
        self.provider.get_session.assert_not_called()
        self.writer.assert_not_called()

    def test_missing_operating_sqlite_target_never_opens_session(self):
        self.prepare()
        self.db_file.unlink()
        with self.assertRaisesRegex(ValueError, "existing_operating_registration_database_required"):
            self.invoke()
        self.settings.assert_called_once()
        self.provider.get_session.assert_not_called()
        self.writer.assert_not_called()
        self.assertFalse(self.db_file.exists())

    def test_wrong_issuer_and_duplicate_active_never_run_writer(self):
        self.prepare()
        self.security.corp_code = "00161999"
        self.assertEqual(self.invoke()["missing"], ["OPERATING_ISSUER_OR_OFFICIAL_EVIDENCE_MISMATCH"])
        self.row = SimpleNamespace(exchange="KOSPI", active=True, onboarding_state="ACTIVE")
        self.assertEqual(self.invoke()["status"], "ALREADY_ACTIVE")
        self.assertEqual(self.status(), "ALREADY_ACTIVE")
        self.writer.assert_not_called()
        self.reader.assert_not_called()

    def test_approved_cli_writes_once_reads_exact_pending_and_replay_skips_session(self):
        self.prepare()
        outcome = self.invoke()
        self.assertEqual(self.events, ["approval", "settings", "session", "writer_committed", "readback", "session_closed"])
        self.assertEqual(outcome["status"], "REGISTERED_PENDING_ONBOARDING")
        self.assertTrue(outcome["executed"])
        self.assertTrue(outcome["NO_SEND"])
        self.writer.assert_called_once()
        self.reader.assert_called_once_with(self.session, SUBJECT["ticker"])
        session, payload = self.writer.call_args.args
        self.assertIs(session, self.session)
        self.assertIs(self.writer.call_args.kwargs["registration_security"], self.security)
        self.assertEqual((payload.ticker, payload.exchange), (SUBJECT["ticker"], SUBJECT["exchange"]))
        self.assertEqual(payload.core_thesis, COMPLETE["monitoring_thesis"])
        self.assertEqual(payload.validation_metrics, COMPLETE["triggers"])
        self.assertFalse(self.invoke()["executed"])
        self.provider.get_session.assert_called_once()

    def test_readback_failure_after_commit_recovers_with_duplicate_only(self):
        self.prepare()
        self.reader.side_effect = OSError("test readback failed")
        with self.assertRaisesRegex(OSError, "test readback failed"):
            self.invoke()
        self.assertEqual(self.status(), REGISTRATION_WRITE_STARTED)
        public = request_registration(self.jobs, COMPLETE)
        self.assertEqual((public["status"], public["missing"]), ("BLOCKED", ["VERIFY_PRIOR_WRITE_LOCALLY"]))
        self.assertFalse(public["executed"])
        result = self.invoke()
        self.assertEqual(result["status"], "ALREADY_REGISTERED")
        self.assertFalse(result["executed"])
        self.assertEqual(self.status(), "ALREADY_REGISTERED")
        self.writer.assert_called_once()
        self.reader.assert_called_once()
        self.assertEqual(self.provider.get_session.call_count, 2)

    def test_receipt_storage_failure_after_commit_recovers_with_duplicate_only(self):
        self.prepare()
        original = ResearchJobs.state

        def fail_final(jobs, record, status, **details):
            if status == "REGISTERED_PENDING_ONBOARDING":
                raise OSError("test receipt storage failed")
            return original(jobs, record, status, **details)

        with patch.object(ResearchJobs, "state", fail_final):
            with self.assertRaisesRegex(OSError, "test receipt storage failed"):
                self.invoke()
        self.assertEqual(self.status(), REGISTRATION_WRITE_STARTED)
        self.assertEqual(self.invoke()["status"], "ALREADY_REGISTERED")
        self.writer.assert_called_once()
        self.reader.assert_called_once()

    def test_writer_waits_for_durable_started_state(self):
        self.prepare()
        with patch.object(ResearchJobs, "state", side_effect=OSError("test started state storage failed")):
            with self.assertRaisesRegex(OSError, "test started state storage failed"):
                self.invoke()
        self.assertEqual(self.status(), "APPROVAL_REQUIRED")
        self.writer.assert_not_called()
        self.reader.assert_not_called()

    def test_uncertain_write_with_no_duplicate_blocks_retry(self):
        self.prepare()
        self.writer.side_effect = OSError("test writer exits without a visible row")
        with self.assertRaisesRegex(OSError, "test writer exits"):
            self.invoke()
        result = self.invoke()
        self.assertEqual((result["status"], result["missing"]), ("BLOCKED", ["PRIOR_WRITE_OUTCOME_REQUIRES_REVIEW"]))
        self.assertFalse(result["executed"])
        self.assertEqual(self.status(), REGISTRATION_WRITE_STARTED)
        self.writer.assert_called_once()
        self.reader.assert_not_called()

    def test_eight_existing_schemas_and_four_disabled_actions(self):
        directory = self.root / "artifacts"
        directory.mkdir(mode=0o700)
        server = create_server(
            directory, archive=Path(PINS["archive"]["path"]), archive_sha=PINS["archive"]["sha256"],
            research_catalog=self.jobs.base, enable_ticker_research=True, jobs=self.jobs,
        )
        tools = asyncio.run(server.get_request_handler("tools/list").handler(None, None)).tools
        expected = PINS["tool_metadata"]
        self.assertEqual(len(tools), 8)
        compared = ("name", "inputSchema", "annotations")
        metadata = [tool.model_dump(by_alias=True, mode="json", exclude_none=True) for tool in tools]
        self.assertEqual([{k: t[k] for k in compared} for t in metadata], [{k: t[k] for k in compared} for t in expected])
        self.assertEqual([t["description"] for t in metadata[:-1]], [t["description"] for t in expected[:-1]])
        self.assertEqual(tools[-1].name, MONITOR_CHANGE)
        for action in ("UPDATE_THESIS", "PAUSE", "RESUME", "REMOVE", "REGISTER"):
            with self.subTest(action=action):
                response = asyncio.run(server.get_request_handler("tools/call").handler(None, CallToolRequestParams(
                    name=MONITOR_CHANGE, arguments=dict(SUBJECT, request_id=self.request_id, action=action)
                ))).structured_content
                Draft202012Validator(tools[-1].output_schema).validate(response)
                self.assertEqual(response["status"], "MISSING_INPUT" if action == "REGISTER" else "FEATURE_DISABLED")
                self.assertFalse(response["executed"])
                self.assertTrue(response["NO_SEND"])
        self.assertEqual(list(self.jobs.requests.iterdir()), [])
        self.assertEqual(list(self.jobs.states.iterdir()), [])


if __name__ == "__main__":
    sys.addaudithook(isolate)
    unittest.main(verbosity=2)
