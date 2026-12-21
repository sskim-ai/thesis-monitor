"""No launchd, credentials, mutable operating ledgers or real reboot."""
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import uuid
from unittest.mock import patch

import pytest

from app.services import kiwoom_global_lane as lane
from app.services import operator_lane_epoch as epoch
from scripts import kiwoom_lane_host_startup as startup


def test_interrupted_activation_stays_denied_on_next_boot(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "lane"
    root.mkdir(mode=0o700)
    lock = root / "lane.lock"
    lock.touch(mode=0o600)
    previous, current, following = [str(uuid.uuid4()) for _ in range(3)]
    base = dict(protocol=lane.PROTOCOL, boot_identity=previous, generation="first")
    lane._atomic(root/"activation.json",dict(base,
        implementation_sha256=sha256(Path(lane.__file__).read_bytes()).hexdigest()))
    lane._atomic(root/"state.json",dict(base, in_flight=False, halted=False, pid=1,
                                       sequence=18, last_end=4.0))
    monkeypatch.setattr(lane, "boot_identity", lambda: current)

    @contextmanager
    def approved(*_):
        yield dict(explicit_approval=True, account_exclusive_confirmed=True,
                   operator_message_sha256='a'*64, quiet_pids=[])

    def start():
        return epoch.reconcile_clean_boot_on_operator_startup(root, existing_operator_admission=approved)

    committed = start()
    done = root/"operator-epochs"/committed['new_generation'].removeprefix('operator-')/"complete.json"
    saved = done.read_bytes()
    done.unlink()  # Same disk state as the interruption after activation, before completion.
    monkeypatch.setattr(lane, "boot_identity", lambda: following)
    snapshot = lambda: {p:p.read_bytes() for p in root.rglob('*') if p.is_file()}
    before = snapshot()
    with pytest.raises(ValueError, match="incomplete_operator_review"):
        start()
    assert before == snapshot()
    epoch._seal(done, saved)
    original = json.loads(saved)
    # Device identifiers can change after a reboot. The inode, state and
    # sealed intent must still agree with the committed proof.
    done.write_text(json.dumps(dict(original, new_sequence=17)))
    with pytest.raises(ValueError, match="receipt_unverified"):
        start()
    done.write_bytes(saved)
    assert start()['new_sequence'] == 18
    assert start()['status'] == 'CURRENT_BOOT_NO_OP'


def test_missing_campaign_root_does_not_certify_idle(tmp_path):
    declaration = dict(locks={k:k for k in ("worker","stock","pair")},ledgers={},campaign_roots=[str(tmp_path/'missing')],
                       operator_message_sha256='a'*64)
    with patch.object(startup, 'private_declaration',return_value=declaration), patch.multiple(
        startup,_lock=lambda *_:None, _admission_binding=lambda *_:None, _quiet=lambda *_:None, _mcp_idle=lambda *_:set()):
        with pytest.raises((ValueError,OSError)):
            with startup.owner_admission(tmp_path,"f"*64)(tmp_path,{}):
                pytest.fail('absent journal root admitted')


def test_owner_retries_only_busy_observation(monkeypatch):
    events = iter([ValueError("epoch_live_lock_busy"), dict(status="CURRENT_BOOT_NO_OP")])
    def observe(*args, **kw):
        event = next(events)
        if isinstance(event, Exception):
            raise event
        return event
    monkeypatch.setattr(startup,"reconcile_clean_boot_on_operator_startup",observe)
    monkeypatch.setattr(startup.time,"sleep",lambda _:None)
    assert startup.start("owner",None,None)["status"] == "CURRENT_BOOT_NO_OP"
    events = iter([ValueError("epoch_startup_lane_not_clean")])
    with pytest.raises(ValueError,match="not_clean"):
        startup.start("owner",None,None)


@pytest.mark.parametrize("case,allowed", [
    ("waiting", True), ("queued", True), ("claimed", False), ("active", False),
    ("unknown", False), ("bad_ref", False), ("missing",False),("running", False), ("unverified", False), ("wrong_key", False), ("not_indexed",False)])
def test_mcp_guard_retains_only_unclaimed_work(tmp_path,monkeypatch,case,allowed):
    """Run the actual isolated guard with filesystem fixtures and no MCP connection."""
    import sys
    root = tmp_path.resolve()
    for folder in ("app", "scripts", "app/services", "runs", "states", "requests", "publications"):
        (root / folder).mkdir()
        if folder in ("app", "scripts", "app/services"):
            (root / folder / "__init__.py").touch()
    (root / "scripts/research_consumer_modules.py").write_text("def bind(path): pass\n")
    (root / "app/services/research_schedule_priority.py").write_text("_calendar = None\n")
    (root / "app/services/research_jobs.py").write_text("""
from pathlib import Path
class ResearchJobs:
    def __init__(self, root, policy):
        self.policy = policy
        self.states, self.runs = Path(root)/"states", Path(root)/"runs"
    def request_record(self, k):
        return dict(selection=dict(request_id=k),execution=dict(run_id="RUN",request_id=k))
    def read_state(self, record):
        from scripts.research_job_worker import case
        return dict(status="UNKNOWN" if case=="unknown" else "QUEUED",
                    research_reference="OTHER" if case=="bad_ref" else "RUN")
""")
    (root / "scripts/research_job_worker.py").write_text(f"case = {case!r}\n"+"""
import re
REFERENCE = re.compile('RUN')
def _active_dispatch(j): return case == "active"
def _needs_reconciliation(s): return case == "unverified"
def _waiting_for_cutoff(r, s): return case == "waiting"
def _queued_jobs(j):
    if case == "not_indexed": return []
    record = j.request_record("X" if case == "wrong_key" else "R")
    if case == "waiting": record.pop("execution")
    return [(case != 'running', None,'R',record,j.read_state(record))]
""")
    (root / 'states/R.json').write_text('{}')
    if case=='missing':
        (root/'requests').rmdir()
    if case=='claimed':
        (root/'runs/RUN').mkdir()
    config=root/"policy.json"
    config.write_text(json.dumps(dict(protected_calendar=[],protected_windows=[])))
    policy=dict(mcp=dict(python=sys.executable,source=str(root),commit='pin',
                         job_root=str(root),policy=str(config),job_args={}))
    monkeypatch.setattr(startup,'_run',lambda args:b'pin')
    inventory = lambda: {p:p.read_bytes() for p in root.rglob('*') if p.is_file()}
    before=inventory()
    if allowed:
        assert startup._mcp_idle(policy)==frozenset()
    else:
        with pytest.raises(ValueError, match="kiwoom_startup_research_"):
            startup._mcp_idle(policy)
    assert before==inventory()


def test_crash_before_state_cannot_disappear_with_another_boot(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "lane"
    root.mkdir(mode=0o700)
    lock = root / "lane.lock"
    lock.touch(mode=0o600)
    first, second, third = (str(uuid.uuid4()) for _ in range(3))
    base = dict(protocol=lane.PROTOCOL, boot_identity=first, generation="first")
    lane._atomic(root / "activation.json", dict(base,
        implementation_sha256=sha256(Path(lane.__file__).read_bytes()).hexdigest()))
    lane._atomic(root / "state.json", dict(base, in_flight=False, halted=False, pid=1,
                                        sequence=18, last_end=4.0))
    monkeypatch.setattr(lane, "boot_identity", lambda: second)
    observed = epoch._startup_epoch_observation(root)
    with pytest.raises(RuntimeError, match="before_state"):
        epoch.acknowledge_clean_boot_restart(root,
            **{k: observed[k] for k in ("operation_id", "expected_activation_sha256",
                                      "expected_state_sha256", "expected_lock_identity")},
            operator_message_sha256="b"*64, account_exclusive_confirmed=True,
            quiet_pids=[], explicit_approval=True, _crash_at="before_state")
    monkeypatch.setattr(lane, "boot_identity", lambda: third)
    with pytest.raises(ValueError, match="incomplete_operator_review"):
        epoch.reconcile_clean_boot_on_operator_startup(root)
    assert json.loads((root / "activation.json").read_bytes())["boot_identity"] == first
    assert lock.stat().st_ino == observed["expected_lock_identity"][1]


@pytest.mark.parametrize("fault", ["missing_dispatch_tail", "out_of_order", "duplicate", "unknown", "bad_http", "no_dispatch", "unknown_without_dispatch"])
def test_unconfirmed_campaign_cannot_be_hidden_by_the_terminal(tmp_path, fault):
    events = [("PHYSICAL_INTENT", dict(attempt_id="q", provider="kiwoom")),
              ("PHYSICAL_DISPATCH", dict(attempt_id="q")),
              ("PHYSICAL_RESULT", dict(attempt_id="q", status=200, outcome="HTTP_RESPONSE"))]
    if fault == "out_of_order":
        events[1], events[2] = events[2], events[1]
    elif fault == "duplicate":
        events.append(events[1])
    elif fault == "unknown":
        events[2][1]["outcome"] = "UNKNOWN"
    elif fault in {"no_dispatch", "unknown_without_dispatch"}:
        events.pop(1)
        if fault == "unknown_without_dispatch":
            events[-1][1].update(outcome="TRANSPORT_UNKNOWN", status=None)
    elif fault == "bad_http":
        events[2][1]["status"] = 700
    else:
        events.pop()
    path = tmp_path / "campaign.jsonl"
    (tmp_path / "terminal.json").write_text('{"status":"RENDER_VERIFIED_NO_SEND"}')
    previous = None
    with path.open("w") as target:
        for number, (stage, value) in enumerate(events):
            row = dict(sequence=number, previous=previous, event=stage, value=value)
            previous = row["sha256"] = startup.digest(row)
            print(json.dumps(row), file=target)
    with pytest.raises(ValueError, match="attempt_unverified|send_unconfirmed"):
        startup.check_campaign(path)


@pytest.mark.parametrize("status", [None, "RUNNING", "UNKNOWN", "IN_PROGRESS", "NEW_UNRESOLVED", "ALREADY_RUNNING", "WAITING", " "])
def test_unfinished_terminal_cannot_clear_a_campaign(tmp_path, status):
    path = tmp_path / "campaign.jsonl"
    row = dict(sequence=0, previous=None, event="PHYSICAL_INTENT",
               value=dict(attempt_id="q", provider="kiwoom"))
    row["sha256"] = startup.digest(row)
    path.write_text(json.dumps(row) + "\n")
    (tmp_path / "terminal.json").write_text(json.dumps(dict(status=status)))
    with pytest.raises(ValueError, match="terminal_unverified"):
        startup.check_campaign(path)

@pytest.mark.parametrize("status", [
    "RENDER_VERIFIED_NO_SEND", "RENDER_VERIFIED_PARTIAL_NO_SEND", "FAILED_NO_SEND", "STOPPED_NO_SEND",
])
def test_confirmed_http_with_closed_terminal_preserves_record(tmp_path, status):
    path = tmp_path / "campaign.jsonl"
    terminal = tmp_path / "terminal.json"
    terminal.write_text(json.dumps(dict(status=status)))
    prev = None
    with path.open("w") as f:
        for n, (stage, meta) in enumerate((
            ("PHYSICAL_INTENT", dict(provider="kiwoom")),
            ("PHYSICAL_DISPATCH", {}),
            ("PHYSICAL_RESULT", dict(status=500, outcome="HTTP_RESPONSE")),
        )):
            entry = dict(sequence=n, previous=prev, event=stage, value=dict(meta, attempt_id="q"))
            entry["sha256"] = prev = startup.digest(entry)
            print(json.dumps(entry), file=f)
    saved = path.read_bytes(), terminal.read_bytes()
    startup.check_campaign(path)
    assert saved == (path.read_bytes(), terminal.read_bytes())
