"""Offline deployment checks: no launchd, financial or model operation is run."""
import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
from types import SimpleNamespace
import subprocess
import sys

import pytest

from scripts import install_local_one_shot as deploy


def test_absolute_script_imports_with_isolated_python_without_dispatch(tmp_path):
    result = subprocess.run([sys.executable, "-I", "-B", deploy.__file__, "--help"],
        cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "install" in result.stdout and "execute" in result.stdout


@pytest.fixture
def installation(tmp_path, monkeypatch):
    source = tmp_path / "regular"
    source.mkdir()
    mcp = tmp_path / "mcp"
    module = mcp / "app/services/research_schedule_priority.py"
    module.parent.mkdir(parents=True)
    module.write_text("# Existing installed MCP module fixture\n")
    policy = tmp_path / "HOST_POLICY.json"
    policy.write_text(json.dumps({"protected_calendar": [dict(kind="us_listing_master",
        timezone="Asia/Seoul", weekdays=list(range(7)), hour=4, minute=0, reservation_seconds=665),
        dict(kind="us_provider_master", timezone="Asia/Seoul", weekdays=list(range(5)), hour=0,
             minute=10, reservation_seconds=665)]}))
    root = tmp_path / "runs/us"
    root.mkdir(parents=True)
    lease = tmp_path / "pair.lease"
    lease.touch()
    protocol = dict(path=str(tmp_path / "original-protocol.json"), sha256="a" * 64,
                    purpose="PROTOCOL_CONTROL")
    original = dict(enabled=True, market="us", code_commit="c" * 40,
        run_root=str(root), settings_env_file=str(tmp_path / "settings.env"),
        shared_lease_path=str(lease), source_configuration=protocol, model_binding=protocol,
        endpoint_rules=protocol, all_stage_timeout_retry=True,
        model_execution_policy="ALL_MODEL_STAGE_TWO_RETRY_V2", core_timeout_retry_mode="SPLIT_SINGLETON_V2")
    config = tmp_path / "regular.json"
    config.write_text(json.dumps(original))
    config.chmod(0o600)
    python = os.path.abspath(os.sys.executable)
    base_plist = tmp_path / "regular.plist"
    base_spec = dict(Label="local.thesis-monitor.canonical.us.no-send", WorkingDirectory=str(source),
        ProgramArguments=[python, "-B", "-m", "app.jobs.unified_market_snapshot", "--market", "us",
                          "--local-scheduled", "--configuration", str(config)],
        EnvironmentVariables={"EXISTING_RUNTIME_SETTING": "private-value"})
    base_plist.write_bytes(plistlib.dumps(base_spec))
    consumer = tmp_path / "consumer.plist"
    consumer_spec = dict(Label="local.thesis-monitor.fundamental-research.consumer", WorkingDirectory=str(mcp),
        ProgramArguments=[python, "-m", "scripts.research_job_worker", "--serve", "--policy", str(policy),
                          "--policy-sha256", sha256(policy.read_bytes()).hexdigest(), "--shared-lease", str(lease)])
    consumer.write_bytes(plistlib.dumps(consumer_spec))
    args = SimpleNamespace(market="us", regular_source=str(source), regular_python=python, regular_config=str(config),
        regular_plist=str(base_plist), mcp_source=str(mcp), mcp_python=python, policy=str(policy),
        consumer_plist=str(consumer), control_root=str(tmp_path / "private-control"), tag=deploy.DEFAULT_TAG,
        scheduled_at="2026-12-08T18:30:00+09:00", deadline_at="2026-12-08T20:00:00+09:00",
        target_session="2026-12-07")
    clock = [datetime.fromisoformat("2026-12-08T18:00:00+09:00")]
    monkeypatch.setattr(deploy, "ROOT", source)
    monkeypatch.setattr(deploy, "_now", lambda: clock[0])
    # Git/source identity, actual Mac launchd and process observations are test
    # seams. Private file writes, schemas, hashes and O_EXCL are real local IO.
    monkeypatch.setattr(deploy.regular, "_verify_local_code_pin", lambda config: config.code_commit)
    monkeypatch.setattr(deploy, "_launchd_local", lambda at: at.astimezone(timezone.utc))
    commands, jobs = [], {}

    def command(argv):
        commands.append(list(argv))
        out, error, code = b"", b"", 0
        if argv[:2] == ["/bin/launchctl", "print"]:
            label = argv[-1].split("/")[-1]
            if label == consumer_spec["Label"]:
                out = (f"path = {consumer}\npid = 4242\nworking directory = {mcp}\n" +
                       "arguments = {\n" + "\n".join(consumer_spec["ProgramArguments"]) + "\n}\n").encode()
            elif label == base_spec["Label"]:
                out = f"path = {base_plist}\nworking directory = {source}\n{config}\n".encode()
            elif label in jobs:
                plist = jobs[label]
                spec = plistlib.loads(plist.read_bytes())
                out = (f"path = {plist}\narguments = {{\n" + "\n".join(spec["ProgramArguments"]) + "\n}\n").encode()
            else:
                code, error = 3, b"Could not find service"
        elif argv[:2] == ["/bin/launchctl", "bootstrap"]:
            plist = Path(argv[-1])
            jobs[plistlib.loads(plist.read_bytes())["Label"]] = plist
        elif argv[0] == "/bin/ps":
            out = (" ".join(consumer_spec["ProgramArguments"]) + "\n").encode()
        elif argv[0] == "/usr/bin/git":
            out = b"b" * 40 + b"\n" if "rev-parse" in argv else b""
        else:
            assert argv[:3] == [python, "-IB", "-c"]
        return subprocess.CompletedProcess(argv, code, out, error)

    monkeypatch.setattr(deploy, "_command", command)
    return SimpleNamespace(args=args, original=original, clock=clock, commands=commands, jobs=jobs,
        config=config, base_plist=base_plist, base_spec=base_spec, consumer=consumer,
        consumer_command=(" ".join(consumer_spec["ProgramArguments"]) + "\n").encode(), tmp=tmp_path)


def test_install_preserves_actual_base_and_binds_observed_consumer(installation):
    f = installation
    before = {p: p.read_bytes() for p in (f.config, f.base_plist, f.consumer, Path(f.args.policy))}
    result = deploy.install(f.args)
    assert result["status"] == "REGISTERED" and result["normal_messages_sent"] is False
    bundle = Path(f.args.control_root) / f.args.tag
    plan = json.loads((bundle / "plan.json").read_bytes())
    base = deploy.regular.read_local_configuration(f.config, "us").model_dump(mode="json")
    configured = deploy.regular.read_local_configuration(plan["configuration"], "us").model_dump(mode="json")
    assert {k: v for k, v in configured.items() if k != "one_shot"} == base
    binding = json.loads((bundle / "schedule-binding.json").read_bytes())
    observed = json.loads(Path(binding["consumer_observation"]).read_bytes())
    assert observed["pid"] == 4242 and "idle" not in observed
    assert observed["command_sha256"] == sha256(f.consumer_command).hexdigest()
    assert binding["policy"] == f.args.policy
    spec = plistlib.loads(Path(plan["plist"]).read_bytes())
    assert spec["StartCalendarInterval"] == dict(Month=12, Day=8, Hour=9, Minute=30)
    assert spec["LaunchOnlyOnce"] is True and spec["KeepAlive"] is False and spec["RunAtLoad"] is False
    assert spec["EnvironmentVariables"] == dict(f.base_spec["EnvironmentVariables"],
        NOTIFICATION_DRY_RUN="true", UNIFIED_SNAPSHOT_LIVE_DELIVERY_AUTHORIZED="false")
    assert "private-value" not in json.dumps(result)
    assert all(p.read_bytes() == raw for p, raw in before.items())
    assert len([c for c in f.commands if c[:2] == ["/bin/launchctl", "bootstrap"]]) == 1


@pytest.mark.parametrize("market", ["kr", "us"])
def test_live_base_private_no_send_only(installation, monkeypatch, market):
    f = installation
    f.args.market = market
    if market == "kr":
        f.args.tag = "kr" + f.args.tag[2:]
        f.args.target_session = "2026-12-08"
    f.original.update(market=market, mode="LIVE_REPORT_SEND", analysis_topology="INTEGRATED_ANALYSIS_V1",
                      execution_profile="SOL_62_HIGH_EXECUTION_V1")
    f.config.write_text(json.dumps(f.original))
    argv = f.base_spec["ProgramArguments"]
    argv[argv.index("--market")+1] = market
    f.base_spec["EnvironmentVariables"].update(NOTIFICATION_DRY_RUN="false",
        UNIFIED_SNAPSHOT_LIVE_DELIVERY_AUTHORIZED="true", KIS_SHARED_TOKEN_CACHE_DIR="/private/cache")
    f.base_plist.write_bytes(plistlib.dumps(f.base_spec))
    before = [p.read_bytes() for p in (f.config, f.base_plist)]
    assert deploy.install(f.args)["status"] == "REGISTERED"
    path = Path(f.args.control_root) / f.args.tag / "plan.json"
    plan = json.loads(path.read_bytes())
    assert plan["market"] == market and plan["target_session"] == f.args.target_session
    env = plistlib.loads(Path(plan["plist"]).read_bytes())["EnvironmentVariables"]
    assert env == dict(f.base_spec["EnvironmentVariables"], NOTIFICATION_DRY_RUN="true",
                       UNIFIED_SNAPSHOT_LIVE_DELIVERY_AUTHORIZED="false")
    assert deploy.regular.read_local_configuration(plan["configuration"], market).mode == "LIVE_NO_SEND"
    assert before == [p.read_bytes() for p in (f.config, f.base_plist)]
    f.clock[0] = datetime.fromisoformat(f.args.scheduled_at)
    async def run(config, actual, **kwargs):
        assert actual == market and kwargs["one_shot_tag"] == f.args.tag
        return {"status":"SYNTHETIC"}
    monkeypatch.setattr(deploy.regular, "run_local_scheduled", run)
    assert asyncio.run(deploy.execute(path))["status"] == "SYNTHETIC"


@pytest.mark.parametrize("change", [dict(market="kr"), dict(target_session="2026-12-03")])
def test_plan_cannot_switch_market_or_session(installation, monkeypatch, change):
    f = installation
    deploy.install(f.args)
    path = Path(f.args.control_root) / f.args.tag / "plan.json"
    path.write_text(json.dumps(json.loads(path.read_bytes()) | change))
    f.clock[0] = datetime.fromisoformat(f.args.scheduled_at)
    monkeypatch.setattr(deploy.regular, "run_local_scheduled", lambda *a, **k: pytest.fail("unexpected call"))
    assert asyncio.run(deploy.execute(path))["status"] == "NOT_STARTED"


def test_same_tag_cannot_register_from_another_control_directory(installation):
    f = installation
    deploy.install(f.args)
    f.jobs.clear()  # Even loss of the OS registration cannot bypass the durable index.
    f.args.control_root = str(f.tmp / "another-private-control")
    result = deploy.install(f.args)
    assert result["reason"] == "ONE_SHOT_ALREADY_REGISTERED_OR_CONSUMED"
    assert len([c for c in f.commands if c[:2] == ["/bin/launchctl", "bootstrap"]]) == 1


def test_missed_installation_does_not_register_or_move_the_time(installation):
    f = installation
    f.clock[0] = datetime.fromisoformat(f.args.scheduled_at)
    result = deploy.install(f.args)
    assert result["status"] == "NOT_STARTED" and result["reason"] == "SCHEDULED_TIME_MISSED"
    assert not f.commands and not Path(f.args.control_root).exists()


def test_installed_consumer_policy_mismatch_never_registers(installation):
    f = installation
    spec = plistlib.loads(f.consumer.read_bytes())
    pos = spec["ProgramArguments"].index("--policy-sha256") + 1
    spec["ProgramArguments"][pos] = "0" * 64
    f.consumer.write_bytes(plistlib.dumps(spec))
    with pytest.raises(ValueError, match="consumer_installed_binding_mismatch"):
        deploy.install(f.args)
    assert not any(c[:2] == ["/bin/launchctl", "bootstrap"] for c in f.commands)


def test_changed_plist_cannot_bind_an_old_live_consumer_policy(installation):
    f = installation
    # Disk policy/plist now agree, while the OS-loaded argv/process still use
    # the preceding digest. A fresh observation must not legitimize that PID.
    policy = Path(f.args.policy)
    policy.write_bytes(policy.read_bytes() + b"\n")
    spec = plistlib.loads(f.consumer.read_bytes())
    spec["ProgramArguments"][spec["ProgramArguments"].index("--policy-sha256") + 1] = sha256(policy.read_bytes()).hexdigest()
    f.consumer.write_bytes(plistlib.dumps(spec))
    with pytest.raises(ValueError, match="loaded_consumer_arguments_changed"):
        deploy.install(f.args)
    assert not any(c[:2] == ["/bin/launchctl", "bootstrap"] for c in f.commands)


def test_invalid_settings_do_not_consume_registration(installation):
    f = installation
    original = f.config.read_bytes()
    broken = json.loads(original)
    broken["all_stage_timeout_retry"] = False
    f.config.write_text(json.dumps(broken))
    with pytest.raises(ValueError):
        deploy.install(f.args)
    f.config.write_bytes(original)
    assert deploy.install(f.args)["status"] == "REGISTERED"


def test_failed_bootstrap_with_confirmed_absence_can_be_installed_normally(installation, monkeypatch):
    f = installation
    actual = deploy._command
    def failure(argv):
        if argv[:2] == ["/bin/launchctl", "bootstrap"]:
            return subprocess.CompletedProcess(argv, 5, b"", b"fixture registration failed")
        return actual(argv)
    monkeypatch.setattr(deploy, "_command", failure)
    result = deploy.install(f.args)
    assert result["status"] == "NOT_STARTED" and result["registration_confirmed_absent"] is True
    assert not (Path(f.args.control_root) / f.args.tag).exists()
    monkeypatch.setattr(deploy, "_command", actual)
    assert deploy.install(f.args)["status"] == "REGISTERED"


def test_ambiguous_bootstrap_keeps_registration_and_never_resubmits(installation, monkeypatch):
    f = installation
    actual = deploy._command
    def interrupted(argv):
        reply = actual(argv)
        if argv[:2] == ["/bin/launchctl", "bootstrap"]:
            raise subprocess.TimeoutExpired(argv, 20)
        return reply
    monkeypatch.setattr(deploy, "_command", interrupted)
    result = deploy.install(f.args)
    assert result["status"] == "REGISTRATION_UNCONFIRMED" and result["registration_confirmed_absent"] is False
    assert (Path(f.args.control_root) / f.args.tag / "plan.json").exists()
    assert deploy.install(f.args)["reason"] == "ONE_SHOT_ALREADY_REGISTERED_OR_CONSUMED"
    assert len([c for c in f.commands if c[:2] == ["/bin/launchctl", "bootstrap"]]) == 1


@pytest.mark.parametrize("offset", [-1, 60, 365 * 86400])
def test_execute_rejects_early_late_and_later_year_without_entrypoint(installation, monkeypatch, offset):
    f = installation
    deploy.install(f.args)
    f.clock[0] = datetime.fromisoformat(f.args.scheduled_at) + timedelta(seconds=offset)
    async def forbidden(*args, **kwargs):
        pytest.fail("missed scheduled minute entered the regular runtime")
    monkeypatch.setattr(deploy.regular, "run_local_scheduled", forbidden)
    result = asyncio.run(deploy.execute(Path(f.args.control_root) / f.args.tag / "plan.json"))
    assert result["status"] == "NOT_STARTED" and result["reason"] == "SCHEDULED_MINUTE_MISSED"


@pytest.mark.parametrize("gate", ["idle", "busy", "blocked"])
def test_only_one_attempt_reaches_existing_gate_without_a_substituted_clock(installation, monkeypatch, gate):
    f = installation
    deploy.install(f.args)
    f.clock[0] = datetime.fromisoformat(f.args.scheduled_at) + timedelta(seconds=2)
    calls = []
    async def existing(configuration, market, **kwargs):
        calls.append((configuration, market, kwargs))
        assert "now" not in kwargs and kwargs == {"one_shot_tag": f.args.tag}
        if gate == "blocked":
            raise ValueError("one_shot_initial_safe_window_unavailable")
        return dict(status="RENDER_VERIFIED_NO_SEND" if gate == "idle" else "NO_RUN",
                    reason="NO_RUN_LOCK_BUSY" if gate == "busy" else "fixture", normal_messages_sent=False)
    monkeypatch.setattr(deploy.regular, "run_local_scheduled", existing)
    plan = Path(f.args.control_root) / f.args.tag / "plan.json"
    result = asyncio.run(deploy.execute(plan))
    assert result["status"] == ("RENDER_VERIFIED_NO_SEND" if gate == "idle" else "NOT_STARTED")
    assert asyncio.run(deploy.execute(plan))["reason"] == "ONE_SHOT_ALREADY_ATTEMPTED"
    assert len(calls) == 1


def test_changed_config_stops_before_the_existing_runtime(installation, monkeypatch):
    f = installation
    deploy.install(f.args)
    f.clock[0] = datetime.fromisoformat(f.args.scheduled_at) + timedelta(seconds=1)
    bundle = Path(f.args.control_root) / f.args.tag
    (bundle / "configuration.json").write_text("corrupted")
    async def forbidden(*args, **kwargs):
        pytest.fail("modified configuration entered runtime")
    monkeypatch.setattr(deploy.regular, "run_local_scheduled", forbidden)
    result = asyncio.run(deploy.execute(bundle / "plan.json"))
    assert result["status"] == "NOT_STARTED" and result["error_type"] == "ValueError"
