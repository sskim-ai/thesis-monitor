"""Exercise the startup hook without a real boot, approval, or provider."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from app.services import kiwoom_global_lane as lane
from app.services import operator_lane_epoch as epoch


class Startup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "lane"
        self.root.mkdir(mode=0o700)
        self.lock = self.root / "lane.lock"
        self.lock.touch(mode=0o600)
        self.a, self.s = self.root / "activation.json", self.root / "state.json"
        self.old_boot, self.boot = map(str, (uuid.uuid4(), uuid.uuid4()))
        self.activation = dict(protocol=lane.PROTOCOL, generation="old",
            boot_identity=self.old_boot, implementation_sha256=hashlib.sha256(
                Path(lane.__file__).read_bytes()).hexdigest())
        self.state = dict(protocol=lane.PROTOCOL, generation="old", boot_identity=self.old_boot,
            last_end=2222.0, halted=False, in_flight=False, sequence=5467, pid=1)
        self.write()
        switch = patch.object(lane, "boot_identity", lambda: self.boot)
        switch.start()
        self.addCleanup(switch.stop)

    def write(self):
        lane._atomic(self.a, self.activation)
        lane._atomic(self.s, self.state)

    def files(self):
        return self.a.read_bytes(), self.s.read_bytes(), self.lock.stat().st_ino

    def run_startup(self, admission=None):
        return epoch.reconcile_clean_boot_on_operator_startup(self.root, existing_operator_admission=admission)

    @staticmethod
    @contextmanager
    def authorized(root, observed):
        yield dict(explicit_approval=True, account_exclusive_confirmed=True,
            operator_message_sha256="b" * 64, quiet_pids=[])

    def check_denied(self, reason, admission=None):
        before = self.files()
        with self.assertRaisesRegex((ValueError, lane.GlobalLaneStop), reason):
            self.run_startup(admission)
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / "operator-epochs").exists())

    def test_same_boot_no_op_without_admission_or_write(self):
        self.boot = self.old_boot
        before = self.files()
        self.assertEqual(self.run_startup(lambda *_: self.fail("not needed"))["status"], "CURRENT_BOOT_NO_OP")
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / "operator-epochs").exists())

    def test_later_start_does_not_run_recovery_twice(self):
        before = self.files()
        result = self.run_startup(self.authorized)
        self.assertEqual(result["status"], "NEW_BOOT_EPOCH_COMMITTED")
        self.assertEqual(result["new_sequence"], self.state["sequence"])
        journal = self.root / "operator-epochs" / result["new_generation"].removeprefix("operator-")
        self.assertEqual((journal / "activation.json").read_bytes(), before[0])
        self.assertEqual((journal / "state.json").read_bytes(), before[1])
        self.assertEqual(self.lock.stat().st_ino, before[2])
        committed = self.files()
        self.assertEqual(self.run_startup()["status"], "CURRENT_BOOT_NO_OP")
        self.assertEqual(self.files(), committed)

    def test_other_startup_wins_while_waiting_for_existing_owner(self):
        @contextmanager
        def racing(root, observed):
            self.assertEqual(self.run_startup(self.authorized)["status"], "NEW_BOOT_EPOCH_COMMITTED")
            yield None

        self.assertEqual(self.run_startup(racing)["status"], "CURRENT_BOOT_NO_OP")
        self.assertEqual(len(list((self.root / "operator-epochs").iterdir())), 1)

    def test_account_absent_never_inferred_from_idle_local_host(self):
        self.check_denied("epoch_startup_existing_admission_unavailable")

    def test_owner_does_not_vouch_for_remote_account_exclusion(self):
        @contextmanager
        def unconfirmed(root, observed):
            yield dict(explicit_approval=True, account_exclusive_confirmed=False)

        self.check_denied("epoch_startup_existing_admission_unavailable", unconfirmed)

    def test_existing_ledger_guard_can_deny_an_uncertain_send(self):
        @contextmanager
        def unresolved(root, observed):
            raise ValueError("existing_ledger_unresolved_financial_request")
            yield

        self.check_denied("existing_ledger_unresolved_financial_request", unresolved)

    def test_dirty_or_halted_lane_rejected_before_admission(self):
        for flag in ("in_flight", "halted"):
            with self.subTest(flag=flag):
                self.state[flag] = True
                self.write()
                self.check_denied("epoch_startup_lane_not_clean",self.authorized)
                self.state[flag] = False

    def test_other_implementation_rejected(self):
        self.activation["implementation_sha256"] = "0" * 64
        self.write()
        self.check_denied("epoch_startup_activation_unverified",self.authorized)

    def test_existing_flock_busy_does_not_take_over(self):
        with self.lock.open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.check_denied("epoch_live_lock_busy",self.authorized)

    def test_state_drift_inside_admission_not_refrozen(self):
        @contextmanager
        def changing(root, observed):
            self.state["sequence"] += 1
            self.write()
            with self.authorized(root,observed) as approval:
                yield approval

        with self.assertRaisesRegex(ValueError, "epoch_startup_observation_changed"):
            self.run_startup(changing)
        self.assertEqual(json.loads(self.s.read_bytes())["sequence"],self.state["sequence"])
        self.assertFalse((self.root / "operator-epochs").exists())

    def test_missing_completion_not_silently_treated_as_current_ready(self):
        result = self.run_startup(self.authorized)
        journal = self.root / "operator-epochs" / result["new_generation"].removeprefix("operator-")
        (journal / "complete.json").unlink()
        before = self.files()
        with self.assertRaisesRegex(ValueError, "epoch_startup_incomplete_operator_review"):
            self.run_startup()
        self.assertEqual(self.files(), before)


if __name__ == "__main__":
    unittest.main()
