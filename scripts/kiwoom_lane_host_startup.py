"""Existing local startup owner's adapter; no provider or research calls."""
from contextlib import ExitStack, closing, contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services import kiwoom_global_lane as lane
from app.services.operator_lane_epoch import _raw, reconcile_clean_boot_on_operator_startup
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest

PARTICIPANTS = ("Stock Screener", "Thesis Monitor")
SCHEMA = "existing-kiwoom-clean-boot-operator-scope-v1"
_JOURNAL_UNKNOWN = re.compile(r"HTTP_[1-5][0-9]{2}|WS_SEND_OK|RESERVED_NO_SEND")


def local_json(path):
    return json.loads(Path(path).read_bytes())


def private_declaration(path, expected_sha):
    data = _raw(path)
    if sha256(data).hexdigest() != expected_sha:
        raise ValueError("kiwoom_startup_operator_policy_changed")
    raw = json.loads(data)
    if (raw["contract"] != SCHEMA or raw["enabled"] is not True
            or tuple(raw["participants"]) != PARTICIPANTS
            or not re.fullmatch(r"[0-9a-f]{64}", raw["operator_message_sha256"])):
        raise ValueError("kiwoom_startup_operator_scope_denied")
    return raw


def _run(argv):
    return subprocess.run(argv, capture_output=True, timeout=15, check=True).stdout


def _host():
    row, = plistlib.loads(_run(["/usr/sbin/ioreg", "-a", "-rd1", "-c", "IOPlatformExpertDevice"]))
    volume = plistlib.loads(_run(["/usr/sbin/diskutil", "info", "-plist", "/System/Volumes/Data"]))
    return dict(host=sha256(row["IOPlatformUUID"].encode()).hexdigest(), volume=volume["VolumeUUID"],
                uid=os.getuid())


def _identity(path):
    s = Path(path).stat()
    if Path(path).is_symlink() or s.st_uid != os.getuid():
        raise ValueError("kiwoom_startup_file_owner_changed")
    return s.st_ino


def _credentials(paths):
    from dotenv import dotenv_values

    if set(paths) != {"regular", "research", "stock_daily", "stock_manual"}:
        raise ValueError("kiwoom_startup_account_scope_incomplete")
    identities = set()
    for path in paths.values():
        p = Path(path)
        _identity(p)
        values = dotenv_values(p, interpolate=False)
        pair = [values.get(x) for x in ("KIWOOM_APP_KEY", "KIWOOM_SECRET_KEY")]
        if not all(isinstance(v, str) and v.strip() and "${" not in v for v in pair):
            raise ValueError("kiwoom_startup_credentials_unbound")
        identities.add(digest(pair))
    if len(identities) != 1:
        raise ValueError("kiwoom_startup_accounts_differ")
    return identities.pop()


def _admission_binding(policy):
    bind = policy["binding"]
    r = lane.DEFAULT_ROOT
    if (bind["host"] != _host() or bind["lane_root"] != str(r)
            or bind["lane_lock_inode"] != _identity(r / "lane.lock")
            or bind["account_fingerprint"] != _credentials(policy["credential_paths"])):
        raise ValueError("kiwoom_startup_owner_or_account_changed")
    if any(_identity(policy["ledgers"][k]) != i for k, i in bind["ledger_inodes"].items()):
        raise ValueError("kiwoom_startup_ledger_replaced")
    for path, pin in policy["pins"].items():
        if sha256(Path(path).read_bytes()).hexdigest() != pin:
            raise ValueError("kiwoom_startup_operating_pin_changed")


def check_batch(db, *, manual):
    if manual:
        if db.execute("select stopped,standing from grant_state").fetchall() != [(0, 1)]:
            raise ValueError("kiwoom_startup_manual_grant_stopped")
        if db.execute("select 1 from requests where status='RUNNING' limit 1").fetchone():
            raise ValueError("kiwoom_startup_manual_in_flight")
        if db.execute("select 1 from attempts a where a.sent=1 and a.status is null and not exists "
                      "(select 1 from manual_generations g where g.closed_attempt_id=a.id and "
                      "g.closed_request_id=a.request_id and g.decision='CLOSED_UNCONFIRMED_NO_RETRY') limit 1").fetchone():
            raise ValueError("kiwoom_startup_manual_send_unconfirmed")
    else:
        if db.execute("select stopped from grant_state").fetchall() != [(0,)]:
            raise ValueError("kiwoom_startup_daily_grant_stopped")
        if db.execute("select 1 from slots where state in ('RUNNING','INTERRUPTED','RETRYABLE') limit 1").fetchone():
            raise ValueError("kiwoom_startup_daily_in_flight")
        if any(not _JOURNAL_UNKNOWN.fullmatch(row[0] or "") for row in
               db.execute("select outcome from charges where send_intent=1")):
            raise ValueError("kiwoom_startup_daily_send_unconfirmed")


def check_campaign(path, *, closed_research=frozenset()):
    raw = path.read_bytes()
    if not raw.endswith(b"\n"):
        raise ValueError("kiwoom_startup_torn_campaign")
    prior, intent, dispatched, completed = None, set(), set(), set()
    for index, line in enumerate(raw.splitlines()):
        row = json.loads(line)
        seal = row.pop("sha256")
        if (row["sequence"] != index or row["previous"] != prior or digest(row) != seal):
            raise ValueError("kiwoom_startup_campaign_chain_changed")
        prior = seal
        value, stage = row["value"], row["event"]
        attempt = value.get("attempt_id")
        if stage == "PHYSICAL_INTENT" and value.get("provider") == "kiwoom":
            intent.add(attempt)
        elif stage == "PHYSICAL_DISPATCH":
            if attempt in intent:
                dispatched.add(attempt)
        elif stage == "PHYSICAL_RESULT" and attempt in intent:
            if value.get("outcome") != "TRANSPORT_UNKNOWN" and type(value.get("status")) is int:
                completed.add(attempt)
            elif attempt in dispatched:
                raise ValueError("kiwoom_startup_campaign_send_unconfirmed")
    if dispatched - completed:
        raise ValueError("kiwoom_startup_campaign_send_unconfirmed")
    if intent and not (path.parent / "terminal.json").is_file() and path.parent not in closed_research:
        raise ValueError("kiwoom_startup_campaign_terminal_unavailable")


def _lock(path, stack):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    st = os.fstat(fd)
    if st.st_ino != _identity(path) or st.st_dev != Path(path).stat().st_dev:
        raise ValueError("kiwoom_startup_existing_lock_changed")


def _read_db(path, stack):
    uri = Path(path).as_uri() + "?mode=rw"
    db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=2)))
    stack.callback(db.rollback)
    # Guard manual/scheduled admission through the existing SQLite writer
    # lock, without writing or changing the ledger (connection always rolls back).
    db.execute("BEGIN IMMEDIATE")
    db.execute("PRAGMA query_only=ON")
    return db


def _quiet(policy):
    for label in policy["scheduled_labels"]:
        completed = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
            text=True, capture_output=True, timeout=8)
        if completed.returncode == 0 and "state = not running" in completed.stdout:
            continue
        if label.endswith("top100") and "Could not find service" in completed.stderr:
            continue
        raise ValueError("kiwoom_startup_schedule_not_idle")
    text = _run(["/bin/ps", "-axww", "-o", "command="]).decode()
    if re.search(r"stock_screener\.kiwoom\.scheduled_batch|stock_screener\.cli|"
        r"-m app\.jobs\.(?:unified_market_snapshot|preopen_briefing|exact_research)|"
        r"scripts/(?:current_scoped_source_worker|unified_stock_source_worker)\.py|"
        r"provider_maintenance\.py .*--scheduled|/codex exec .*--output-schema", text):
        raise ValueError("kiwoom_startup_worker_active")


def _mcp_idle(policy):
    values = policy["mcp"]
    source = Path(values["source"])
    if _run(["/usr/bin/git","-C",str(source),"rev-parse","HEAD"]).decode().strip() != values["commit"]:
        raise ValueError("kiwoom_startup_mcp_pin_changed")
    cmd = """
import json,sys
from datetime import datetime,timedelta,timezone
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from scripts.research_consumer_modules import bind
bind(Path(sys.argv[1]))
from scripts.research_job_worker import _active_dispatch,_queued_jobs,_needs_reconciliation
from app.services.research_jobs import ResearchJobs
from app.services.research_schedule_priority import _calendar
d=json.loads(sys.argv[4])
policy=json.loads(Path(sys.argv[3]).read_bytes())
j=ResearchJobs(Path(sys.argv[2]),policy=policy,**d)
def guard():
    now=datetime.now(timezone.utc)
    end=now+timedelta(minutes=15)
    for row in j.policy["protected_calendar"]:
        triggers, span=_calendar(row,now)
        lead=timedelta(seconds=row.get("reservation_lead_seconds",0))
        if any(t-lead < end and t+span > now for t in triggers):
            raise ValueError("kiwoom_startup_reserved_schedule")
    for row in j.policy["protected_windows"]:
        if datetime.fromisoformat(row["starts_at"])<end and datetime.fromisoformat(row["ends_at"])>now:
            raise ValueError("kiwoom_startup_reserved_window")
    if _active_dispatch(j) or _queued_jobs(j):
        raise ValueError("kiwoom_startup_research_active")
    closed = []
    for p in j.states.glob("*.json"):
        record = j.request_record(p.stem)
        state = j.read_state(record)
        r = (record.get("execution") or {}).get("run_id")
        if (r and Path(r).name == r and r == state.get("research_reference")
                and state.get("status") in {"READY", "FAILED"}
                and state.get("NO_SEND") is True and not _needs_reconciliation(state)):
            closed.append(r)
    print(json.dumps(closed))
guard()
"""
    result = subprocess.run([values["python"], "-IB", "-c", cmd, str(source), values["job_root"],
                             values["policy"], json.dumps(values["job_args"])], check=True, timeout=20,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return frozenset(Path(values["job_root"]) / "runs" / r / "common" for r in json.loads(result.stdout))


def owner_admission(path, pin):
    @contextmanager
    def admit(root, _observed):
        policy = private_declaration(path, pin)
        _admission_binding(policy)
        with ExitStack() as guard:
            for name in ("worker", "stock", "pair"):
                _lock(policy["locks"][name], guard)
            _quiet(policy)
            closed_research = _mcp_idle(policy)
            for role, ledger_path in policy["ledgers"].items():
                check_batch(_read_db(ledger_path, guard), manual=role == "manual")
            for top in policy["campaign_roots"]:
                for journal in Path(top).rglob("campaign.jsonl"):
                    if journal.is_symlink():
                        raise ValueError("kiwoom_startup_campaign_path_changed")
                    check_campaign(journal, closed_research=closed_research)
            _admission_binding(policy)
            yield dict(explicit_approval=True, account_exclusive_confirmed=True, quiet_pids=[],
                       operator_message_sha256=policy["operator_message_sha256"])
    return admit


def start(role, path, pin):
    if role == "owner":
        return reconcile_clean_boot_on_operator_startup(
            lane.DEFAULT_ROOT, existing_operator_admission=owner_admission(path, pin))
    if role != "check":
        raise ValueError("kiwoom_startup_unexpected_role")
    # Followers never repair. Wait for the same startup owner within the
    # original Lane lock wait budget, before creating a scheduled slot.
    end = time.monotonic() + 30
    while True:
        try:
            return reconcile_clean_boot_on_operator_startup(lane.DEFAULT_ROOT)
        except ValueError as exc:
            if str(exc) not in {"epoch_live_lock_busy", "epoch_startup_existing_admission_unavailable"}:
                raise
            if time.monotonic() >= end:
                raise
            time.sleep(.1)


def main(argv):
    # Bind identity for the standing declaration through the existing
    # operator tool. The caller supplies the exact approved message digest.
    command, declaration, pin = argv[:3]
    path = Path(declaration)
    if command == "bind":
        template = local_json(path)
        assert template["contract"] == SCHEMA and template["operator_message_sha256"] == pin
        template["binding"] = dict(host=_host(), lane_root=str(lane.DEFAULT_ROOT),
            lane_lock_inode=_identity(lane.DEFAULT_ROOT / "lane.lock"),
            account_fingerprint=_credentials(template["credential_paths"]),
            ledger_inodes={k: _identity(p) for k, p in template["ledgers"].items()})
        _admission_binding(template)
        durable_json(Path(argv[3]), template, exclusive=True)
        return
    receipt = start(command, path, pin)
    print(json.dumps(dict(status=receipt["status"], HTTP=0)), flush=True)
    if argv[3:]:
        if argv[3] != "--" or not Path(argv[4]).is_absolute():
            raise ValueError("kiwoom_startup_original_launch_required")
        os.execv(argv[4], argv[4:])


if __name__ == "__main__":
    os.umask(0o077)
    def _no_provider(event, _):
        if event in {"socket.connect", "socket.sendto", "socket.getaddrinfo"}:
            raise RuntimeError("kiwoom_startup_no_network")
    sys.addaudithook(_no_provider)
    main(sys.argv[1:])
