"""Focused synthetic tests only; no providers, live DB, queues or launchd."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from app.services import kiwoom_global_lane as lane
from app.services import operator_lane_epoch as epoch

def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()

class CleanBoot(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)/'lane'
        self.root.mkdir(mode=0o700)
        self.old_boot = str(uuid.uuid4())
        self.new_boot = str(uuid.uuid4())
        self.code = sha(Path(lane.__file__))
        self.ap = self.root/'activation.json'
        self.sp = self.root/'state.json'
        self.lp = self.root/'lane.lock'
        self.lp.touch(mode=0o600)
        self.activation = dict(protocol=lane.PROTOCOL, generation='old-generation',
                               boot_identity=self.old_boot, implementation_sha256=self.code)
        self.state = dict(protocol=lane.PROTOCOL, generation='old-generation',
                          boot_identity=self.old_boot, halted=False, in_flight=False,
                          sequence=34343, last_end=7985123.413, pid=os.getpid())
        self.write()
        self.boot = patch.object(lane, 'boot_identity', lambda: self.new_boot)
        self.boot.start()
        self.addCleanup(self.boot.stop)
        self.mono = patch.object(epoch.time, 'monotonic', lambda: 100.0)
        self.mono.start()
        self.addCleanup(self.mono.stop)

    def write(self):
        lane._atomic(self.ap, self.activation)
        lane._atomic(self.sp, self.state)

    def args(self):
        st = self.lp.stat()
        return dict(operation_id='boot-test-20261221', expected_state_sha256=sha(self.sp),
                    expected_activation_sha256=sha(self.ap), expected_lock_identity=(st.st_dev, st.st_ino),
                    operator_message_sha256='a'*64, quiet_pids=[], account_exclusive_confirmed=True,
                    explicit_approval=True)

    def run_op(self, **kw):
        args = self.args()
        args.update(kw)
        return epoch.acknowledge_clean_boot_restart(self.root, **args)

    def deny_unchanged(self, msg, **kw):
        a, s, inode = self.ap.read_bytes(), self.sp.read_bytes(), self.lp.stat().st_ino
        with self.assertRaisesRegex((ValueError, lane.GlobalLaneStop), msg):
            self.run_op(**kw)
        self.assertEqual((a,s,inode),(self.ap.read_bytes(),self.sp.read_bytes(),self.lp.stat().st_ino))

    def test_constructor_stays_fail_closed(self):
        with self.assertRaisesRegex(lane.GlobalLaneStop, 'global_lane_activation_identity_denied'):
            lane.GlobalKiwoomLane(self.root, boot=lambda:self.new_boot)

    def test_legacy_operator_still_denies_boot_mismatch(self):
        original = lane.GlobalKiwoomLane
        with patch.object(lane, 'GlobalKiwoomLane', lambda root: original(root, boot=lambda:self.new_boot)):
            with self.assertRaisesRegex(lane.GlobalLaneStop, 'global_lane_activation_identity_denied'):
                epoch.acknowledge_cold_restart(self.root, **self.args())

    def test_clean_rebind_preserves_archives_inode_sequence_and_pacing(self):
        args = self.args()
        old_a, old_s = self.ap.read_bytes(), self.sp.read_bytes()
        result = epoch.acknowledge_clean_boot_restart(self.root, **args)
        self.assertEqual(result['status'], 'NEW_BOOT_EPOCH_COMMITTED')
        self.assertEqual(result['old_sequence'], result['new_sequence'])
        self.assertEqual(result['new_sequence'], 34343)
        self.assertEqual(result['old_last_end'], self.state['last_end'])
        self.assertEqual(result['new_last_end'], 100)
        self.assertEqual(self.lp.stat().st_ino, args['expected_lock_identity'][1])
        journal=self.root/'operator-epochs'/args['operation_id']
        self.assertEqual((journal/'activation.json').read_bytes(), old_a)
        self.assertEqual((journal/'state.json').read_bytes(), old_s)
        self.assertEqual(sha(Path(lane.__file__)), self.code)
        active=lane.GlobalKiwoomLane(self.root, boot=lambda:self.new_boot, clock=lambda:100)
        state=active._state()
        self.assertEqual(active._delay(state),1.5)
        self.assertEqual(state['sequence'],34343)
        with self.assertRaisesRegex(lane.GlobalLaneStop,'global_lane_activation_identity_denied'):
            lane.GlobalKiwoomLane(self.root,boot=lambda:self.old_boot)

    def test_halted_denied(self):
        self.state['halted']=True; self.write()
        self.deny_unchanged('epoch_prior_boot_not_clean')

    def test_in_flight_denied(self):
        self.state['in_flight']=True; self.write()
        self.deny_unchanged('epoch_prior_boot_not_clean')

    def test_same_boot_denied(self):
        self.new_boot=self.old_boot
        self.deny_unchanged('epoch_not_verified_prior_boot')

    def test_code_mismatch_denied(self):
        self.activation['implementation_sha256']='0'*64; self.write()
        self.deny_unchanged('epoch_not_verified_prior_boot')

    def test_generation_mismatch_denied(self):
        self.state['generation']='bad'; self.write()
        self.deny_unchanged('epoch_prior_boot_not_clean')

    def test_prior_state_boot_mismatch_denied(self):
        self.state['boot_identity']=self.new_boot; self.write()
        self.deny_unchanged('epoch_prior_boot_not_clean')

    def test_nonfinite_or_invalid_old_clock_denied(self):
        self.state['last_end']=-1; self.write()
        self.deny_unchanged('epoch_prior_boot_not_clean')

    def test_live_flock_denied(self):
        with open(self.lp,'rb+') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.deny_unchanged('epoch_live_lock_busy')

    def test_changed_lock_identity_denied(self):
        self.deny_unchanged('epoch_lock_changed',expected_lock_identity=(0,0))

    def test_stale_state_sha_denied(self):
        self.deny_unchanged('epoch_stop_hash_mismatch', expected_state_sha256='0'*64)

    def test_missing_operator_admission_denied(self):
        self.deny_unchanged('epoch_explicit_operator_admission_required',explicit_approval=False)

    def test_account_not_exclusive_denied(self):
        self.deny_unchanged('epoch_explicit_operator_admission_required',account_exclusive_confirmed=False)

    def test_current_pid_denied_old_recycled_pid_not_used(self):
        self.deny_unchanged('epoch_current_process_live_or_unknown',quiet_pids=[os.getpid()])
        # Archived PID equals today's PID: it is not itself proof of active prior work.
        self.assertEqual(self.run_op()['status'],'NEW_BOOT_EPOCH_COMMITTED')

    def test_same_intent_recovers_interrupted_commit(self):
        args=self.args()
        with self.assertRaisesRegex(RuntimeError,'epoch_injected_crash_after_state'):
            epoch.acknowledge_clean_boot_restart(self.root,**args,_crash_at='after_state')
        with self.assertRaises(lane.GlobalLaneStop):
            lane.GlobalKiwoomLane(self.root,boot=lambda:self.new_boot)
        result=epoch.acknowledge_clean_boot_restart(self.root,**args)
        self.assertEqual(result['status'],'NEW_BOOT_EPOCH_COMMITTED')
        self.assertEqual(epoch.acknowledge_clean_boot_restart(self.root,**args),result)

    def test_same_intent_after_activation_can_complete_receipt(self):
        args=self.args()
        with self.assertRaisesRegex(RuntimeError,'epoch_injected_crash_after_activation'):
            epoch.acknowledge_clean_boot_restart(self.root,**args,_crash_at='after_activation')
        before=(self.ap.read_bytes(),self.sp.read_bytes())
        result=epoch.acknowledge_clean_boot_restart(self.root,**args)
        self.assertEqual(result['status'],'NEW_BOOT_EPOCH_COMMITTED')
        self.assertEqual((self.ap.read_bytes(),self.sp.read_bytes()),before)

    def test_after_progress_never_rolls_back(self):
        args=self.args()
        epoch.acknowledge_clean_boot_restart(self.root,**args)
        current=json.loads(self.sp.read_bytes())
        current['sequence']+=1; lane._atomic(self.sp,current)
        before=self.sp.read_bytes()
        with self.assertRaisesRegex(ValueError,'epoch_interrupted_state_unknown'):
            epoch.acknowledge_clean_boot_restart(self.root,**args)
        self.assertEqual(self.sp.read_bytes(),before)

    def test_second_reboot_during_intent_denied(self):
        args=self.args()
        with self.assertRaisesRegex(RuntimeError,'epoch_injected_crash_after_state'):
            epoch.acknowledge_clean_boot_restart(self.root,**args,_crash_at='after_state')
        self.new_boot=str(uuid.uuid4())
        before=(self.ap.read_bytes(),self.sp.read_bytes())
        with self.assertRaisesRegex(ValueError,'epoch_intent_identity_changed'):
            epoch.acknowledge_clean_boot_restart(self.root,**args)
        self.assertEqual((self.ap.read_bytes(),self.sp.read_bytes()),before)

if __name__=='__main__':
    unittest.main()
