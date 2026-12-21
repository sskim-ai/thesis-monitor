import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.services.unified_snapshot_contract import digest
from scripts import kiwoom_lane_host_startup as startup


class HostStartup(unittest.TestCase):
    def test_clean_and_uncertain_campaign(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "campaign.jsonl"
            (p.parent / "terminal.json").write_text('{"status":"RENDER_VERIFIED_NO_SEND"}')
            rows = [
                ("PHYSICAL_INTENT", dict(attempt_id="1", provider="kiwoom")),
                ("PHYSICAL_DISPATCH", dict(attempt_id="1")),
                ("PHYSICAL_RESULT", dict(attempt_id="1", status=200, outcome="HTTP_RESPONSE")),
            ]

            def write(events):
                previous = None
                raw = io.StringIO()
                for sequence, (event, value) in enumerate(events):
                    row = dict(sequence=sequence, previous=previous, event=event, value=value)
                    row["sha256"] = previous = digest(row)
                    raw.write(json.dumps(row) + "\n")
                p.write_text(raw.getvalue())

            write(rows)
            startup.check_campaign(p)
            (p.parent / "terminal.json").unlink()
            with self.assertRaisesRegex(ValueError, "terminal_unavailable"):
                startup.check_campaign(p)
            startup.check_campaign(p, closed_research={p.parent})
            write(rows[:2])
            with self.assertRaisesRegex(ValueError, "send_unconfirmed"):
                startup.check_campaign(p, closed_research={p.parent})
            write(rows[:2] + [("PHYSICAL_RESULT", dict(attempt_id="1", status=None, outcome="TRANSPORT_UNKNOWN"))])
            with self.assertRaisesRegex(ValueError, "send_unconfirmed"):
                startup.check_campaign(p)

    def test_running_and_stopped_daily_cannot_auto_recover(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("create table grant_state(stopped); insert into grant_state values(0);"
                "create table slots(state);create table charges(outcome,send_intent);"
                "insert into slots values('STOP');insert into charges values('HTTP_500',1);")
            startup.check_batch(db, manual=False)
            db.execute("update grant_state set stopped=1")
            with self.assertRaisesRegex(ValueError, "daily_grant_stopped"):
                startup.check_batch(db, manual=False)
            db.executescript("update grant_state set stopped=0; update slots set state='RUNNING';")
            with self.assertRaisesRegex(ValueError, "daily_in_flight"):
                startup.check_batch(db, manual=False)

    def test_manual_closure_is_bound_to_exact_send_and_request(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("create table grant_state(stopped,standing); insert into grant_state values(0,1);"
                "create table requests(status);create table attempts(id,request_id,sent,status);"
                "create table manual_generations(closed_attempt_id,closed_request_id,decision);"
                "insert into attempts values(410,'one',1,null);")
            with self.assertRaisesRegex(ValueError, "manual_send_unconfirmed"):
                startup.check_batch(db, manual=True)
            db.execute("insert into manual_generations values(410,'one','CLOSED_UNCONFIRMED_NO_RETRY')")
            startup.check_batch(db, manual=True)
            db.execute("update attempts set request_id='other'")
            with self.assertRaisesRegex(ValueError, "manual_send_unconfirmed"):
                startup.check_batch(db, manual=True)

    def test_read_only_follower_never_gets_authority(self):
        with patch.object(startup, "owner_admission") as admit, patch.object(
                startup, "reconcile_clean_boot_on_operator_startup", return_value={"status": "CURRENT_BOOT_NO_OP"}) as hook:
            self.assertEqual(startup.start("check", Path("not-used"), ""), {"status": "CURRENT_BOOT_NO_OP"})
            admit.assert_not_called()
            self.assertEqual(hook.call_args.kwargs, {})

    def test_owner_preserves_declaration_binding_while_checking_ledgers(self):
        declaration = Path("local-scope.json")
        policy = {
            "locks": {name: name for name in ("worker", "stock", "pair")},
            "ledgers": {"manual": "manual.sqlite", "daily": "daily.sqlite"},
            "campaign_roots": ["regular", "research"],
            "operator_message_sha256": "operator",
        }
        with patch.multiple(startup, _lock=unittest.mock.DEFAULT,
                            _admission_binding=unittest.mock.DEFAULT, _quiet=unittest.mock.DEFAULT,
                            _mcp_idle=unittest.mock.DEFAULT, _read_db=unittest.mock.DEFAULT,
                            _campaign_journals=unittest.mock.DEFAULT,
                            check_batch=unittest.mock.DEFAULT) as intercepted, patch.object(
                startup, "private_declaration", return_value=policy) as load:
            with startup.owner_admission(declaration, "pin")(Path("lane"), {}) as admitted:
                self.assertTrue(admitted["account_exclusive_confirmed"])
                self.assertEqual(admitted["operator_message_sha256"], "operator")
            load.assert_called_once_with(declaration, "pin")
            self.assertEqual([call.args[0] for call in intercepted["_campaign_journals"].call_args_list],
                             ["regular", "research"])
            self.assertEqual([call.args[0] for call in intercepted["_read_db"].call_args_list],
                             ["manual.sqlite", "daily.sqlite"])

    def test_different_credentials_fail_without_exposing_values(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = {}
            for tag in ("regular","research","stock_daily","stock_manual"):
                p = Path(directory) / tag
                p.write_text("KIWOOM_APP_KEY=test-value\nKIWOOM_SECRET_KEY=test-secret\n")
                paths[tag] = p
            self.assertEqual(len(startup._credentials(paths)), 64)
            paths["research"].write_text("KIWOOM_APP_KEY=different\nKIWOOM_SECRET_KEY=test-secret\n")
            with self.assertRaisesRegex(ValueError, "accounts_differ"):
                startup._credentials(paths)
