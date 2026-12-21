"""Apply the dated staged configuration with the original operator rollback."""
from contextlib import ExitStack
from datetime import timedelta
from getpass import GetPassWarning, getpass
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import time
import warnings
import yaml

from kiwoom_integrated_cutover_20261221 import (
    ROOT, RESEARCH, LIVE, REGULATOR, READY, OUT, DEST, DOMAIN, CONSUMER,
    SEED, PIN, boot, checked, durable_json, git, label_pid, launch, now, pin, put, read, runtime,
)


def apply():
    assert sys.stdin.isatty() and sys.stdout.isatty()
    plan = read(DEST / PIN)
    checked(plan["cutover_driver"])
    old, _, marker, old_console = runtime()
    assert old == plan["before"] and marker == plan["old_marker"] and old_console == plan["old_console"]
    new, rows = plan["new_stage"], plan["rows"]
    assert git(ROOT) == plan["pins"]["regular"] and git(RESEARCH) == plan["pins"]["research"]
    reg = runpy.run_path(str(REGULATOR))
    # The isolated launcher has its own regular adapter and the MCP's existing
    # operator wrapper. Give the latter its actual pinned package namespace.
    for name in tuple(sys.modules):
        if name.split(".", 1)[0] in {"app", "scripts"}:
            del sys.modules[name]
    sys.path.insert(0, old["mcp_path"])
    original = runpy.run_path(str(checked(old["wrapper_after"])), init_globals={"CONSUMER_CHECKOUT":old["mcp_path"]})
    tunnel = original["tunnel"]
    base = read(checked(old["base_deploy"]))
    jobs = original["queue"](dict(base, policy=old["policy"]))
    updated = original["queue"](dict(base, policy=new["policy"]))
    broker = runpy.run_path(str(LIVE/"final_release.py"))
    boundary = runpy.run_path(str(Path(old["mcp_path"])/"app/services/research_schedule_priority.py"))["protected_boundary"]
    lease = Path(old["lease"]["path"])
    tunnel.state = DEST/"tunnel-run"

    def protect(held=False):
        at = now()
        assert at.date().isoformat() == "2026-12-21" and (21,0) < (at.hour,at.minute) < (22,5), "LIVE_PROTECTED_WINDOW"
        reg["assert_quiet"]()
        end = at+timedelta(minutes=15)
        for candidate in (jobs.policy, updated.policy):
            policy = candidate
            if held:
                # The ordinary Stock gate was freshly verified before holding
                # the same flock, which is kept through this short change.
                policy = {**candidate,"protected_calendar":[x for x in candidate["protected_calendar"] if x["kind"] != "stock_screener"]}
            assert boundary(policy, starts=at, ends=end) == end, "LIVE_PROTECTED_BOUNDARY"
        return original["idle"](jobs, stock_lease_held=held)

    def intact():
        assert read(READY)==marker and label_pid(CONSUMER)==old_console["pid"]
        assert pin(plan["active_launcher"])==new["live_launcher"]
        assert all(Path(x["path"]).read_bytes()==checked(x["before"]).read_bytes() for x in rows.values())
        assert tunnel.matching_tunnels()=={marker["tunnel_pid"]}
        assert tunnel.stdio_children(marker["tunnel_pid"])=={marker["stdio_pid"]}
        assert tunnel.health()=={"healthz":200,"readyz":200}

    protect()
    intact()
    put(OUT,"TERMINAL_READY.json",dict(at=now().isoformat(),operating_changes=0))
    with warnings.catch_warnings():
        warnings.simplefilter("error",GetPassWarning)
        key = getpass("Fundamental MCP existing tunnel key (hidden): ").strip()
    assert key.startswith("sk-") and not any(c.isspace() for c in key), "EXISTING_TUNNEL_KEY_INVALID"
    seed = read(SEED)
    profile = yaml.safe_load(Path(seed["profile"]).read_bytes())
    assert profile["control_plane"]["api_key"] == "env:CONTROL_PLANE_API_KEY"
    env = {**{k:os.environ[k] for k in ("HOME","TMPDIR") if k in os.environ},
           "PATH":"/usr/bin:/bin","CONTROL_PLANE_API_KEY":key}
    auth = subprocess.run([seed["client"],"admin","tunnels","get",profile["control_plane"]["tunnel_id"],"--json"],
        env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=25)
    assert auth.returncode == 0, "EXISTING_TUNNEL_AUTH_DENIED"
    protect()
    tunnel.state.mkdir(mode=0o700)

    def unload(label):
        launch("bootout", f"{DOMAIN}/{label}")

    def replace(label, ref, suffix):
        row = rows[label]
        reg["replace_plist"](Path(row["path"]),checked(ref).read_bytes(),suffix)
        launch("bootstrap",DOMAIN,row["path"])

    active = next_marker = None
    phase = "LOCKS"
    unloaded = old_stopped = launcher_replaced = False
    changed = []
    with ExitStack() as locks:
        for path in (jobs.root/"worker.lock", original["STOCK_LOCK"], lease):
            locks.enter_context(reg["existing_lock"](path))
        assert lease.stat().st_ino==old["lease"]["inode"]
        protect(held=True)
        intact()
        assert boot.start("owner",Path(plan["local_policy"]["path"]),plan["local_policy"]["sha256"])["status"] == "CURRENT_BOOT_NO_OP"
        snapshot = broker["monitoring_snapshot"](old["monitoring"])
        prior_catalog = jobs.catalog_snapshot(strict=True)
        assert prior_catalog == updated.catalog_snapshot(strict=True)
        protected = {k:v for k,v in tunnel.listeners().items() if k!="54499"}
        try:
            phase = "CONNECT_CANDIDATE"
            unload(CONSUMER)
            unloaded = True
            READY.unlink()
            os.kill(marker["tunnel_pid"], signal.SIGTERM)
            old_stopped = True
            assert tunnel.await_condition(lambda: tunnel.endpoint_free() and not tunnel.matching_tunnels()
                and not tunnel.running(marker["stdio_pid"]), 25), "OLD_TUNNEL_DID_NOT_CLOSE"
            tunnel.replace_launcher(plan["active_launcher"], expected_sha256=new["live_launcher"]["sha256"], replacement=new["clean"])
            launcher_replaced = True
            active = tunnel.begin("candidate", seed, key)
            live = tunnel.await_condition(lambda: original["confirm_tunnel"](active,protected,Path(marker["cwd"])),40)
            assert live
            phase = "VERIFY_EXISTING_SAVED_RESULT"
            issued = time.time()
            pending = put(OUT,"LIVE_PROBE_PENDING.json",dict(tunnel=live, issued_at=issued, deadline=issued+160,
                ticker="042700", research_reference="MODEL_RECOVERY_E2CCCEB13BFE742D"))
            proofpath = OUT/"LIVE_PROBE_READBACK.json"
            print("Candidate connected. Waiting for the saved-result readback.",flush=True)
            result = tunnel.await_condition(lambda:read(proofpath) if proofpath.is_file() else None,160)
            assert result and result["pending_sha256"] == pending["sha256"] and issued <= result["checked_at"] <= issued+160
            assert result["status"]=="RESEARCH_RESULT_READY" and result["NO_SEND"] and result["model_executed"] is False
            assert original["confirm_tunnel"](active,protected,Path(marker["cwd"]))==live
            phase = "SWITCH_EXISTING_LAUNCHERS"
            protect(held=True)
            for label,row in rows.items():
                if label != CONSUMER:
                    unload(label)
                    changed.append(label)
                    replace(label,row["after"],".kiwoom-next")
            assert tunnel.await_condition(lambda:tunnel.listeners().get("8765") and
                tunnel.listeners()["8765"]!=protected["8765"] and tunnel.listeners().get("18765")==protected.get("18765"),25)
            assert boot.start("owner",Path(plan["local_policy"]["path"]),plan["local_policy"]["sha256"])["status"]=="CURRENT_BOOT_NO_OP"
            for label,row in rows.items():
                if "market" not in row:
                    continue
                actual=reg["readback"](label,Path(row["path"]),ROOT,row["market"],DEST)
                assert actual["no_send"] is False and actual["config_sha256"]==plan["configs"][row["market"]]["sha256"]
            phase = "START_SINGLE_CONSUMER"
            next_marker = dict(live,policy=new["policy"],mcp_commit=new["mcp_commit"])
            durable_json(READY,next_marker,exclusive=True)
            changed.append(CONSUMER)
            replace(CONSUMER,rows[CONSUMER]["after"],".kiwoom-next")
            receipt = DEST/"operator/evidence/research-tunnel/CONSUMER_POLICY.json"
            observed = tunnel.await_condition(lambda:read(receipt) if receipt.is_file() else None,25)
            assert observed and observed["pid"]==label_pid(CONSUMER)
            assert observed=={**{k:v for k,v in plan["candidate_proof"].items() if k!="status"},"pid":observed["pid"]}
            assert all(pin(row["path"])["sha256"]==row["after"]["sha256"] for row in rows.values())
            assert broker["monitoring_snapshot"](old["monitoring"])==snapshot
            assert original["_active_dispatch"](updated) is None and not original["_queued_jobs"](updated)
            assert updated.catalog_snapshot(strict=True)==prior_catalog
            put(OUT,"OPERATING_READBACK.json",dict(status="OPERATING_CUTOVER_PASS",at=now().isoformat(),
                pins=plan["pins"],host_policy=new["policy"],startup_noop=True,consumer=observed,saved_lookup=result,
                NO_SEND=True,scheduled_delivery_unchanged=True,stock_manual_original_pre_http_lane=True,
                finance=0,models=0,sends=0))
        except BaseException as exc:
            put(OUT,"CUTOVER_FAILED.json",dict(phase=phase,error=type(exc).__name__))
            if CONSUMER in changed:
                launch("bootout",f"{DOMAIN}/{CONSUMER}",check=False)
                changed.remove(CONSUMER)
            if next_marker and READY.exists():
                assert read(READY)==next_marker
                READY.unlink()
            for label in reversed(changed):
                launch("bootout",f"{DOMAIN}/{label}",check=False)
                replace(label,rows[label]["before"],".kiwoom-restore")
            if active:
                tunnel.stop_child(active)
                active=None
            if launcher_replaced:
                tunnel.replace_launcher(plan["active_launcher"],expected_sha256=new["clean"]["sha256"],replacement=new["before_launcher"])
            restored=marker
            if old_stopped:
                protected={k:v for k,v in tunnel.listeners().items() if k!="54499"}
                active=tunnel.begin("rollback",seed,key)
                found=tunnel.await_condition(lambda:original["confirm_tunnel"](active,protected,Path(marker["cwd"])),40)
                assert found,"OLD_TUNNEL_RESTORE_UNPROVEN"
                restored={**marker,**found}
            if not READY.exists():
                durable_json(READY,restored,exclusive=True)
            if unloaded:
                replace(CONSUMER,rows[CONSUMER]["before"],".kiwoom-restore")
            put(OUT,"ROLLED_BACK.json",dict(status="PRIOR_PINS_RESTORED",phase=phase,policy=marker["policy"]))
    del key
    if active:
        print("Keep this Terminal open to keep the existing Fundamental tunnel connected.",flush=True)
        active.wait()


if __name__ == "__main__":
    os.umask(0o077)
    apply()
