"""Install one dated NO_SEND launchd job using the existing regular entrypoint.

This is deployment glue, not a Source, model, policy or approval issuer. All
operating values are CLI inputs and are written only to private runtime files.
The installed MCP policy, four regular jobs and master release are not changed.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
# Absolute-script launch works with the existing Python isolation flags too.
# Only this reviewed checkout is added; no installed package, CWD or PYTHONPATH
# assumption is needed for the deployment helper itself.
sys.path.insert(0, str(ROOT))

from app.jobs import unified_market_snapshot as regular
from app.services.configured_regular_backfill import uses_regular_backfill
from app.services.production_source_configuration import ProtocolFile
from app.services.unified_run_artifacts import durable_bytes, durable_json
from app.services.unified_snapshot_contract import encoded

KST = ZoneInfo("Asia/Seoul")
DEFAULT_TAG = "us-20261208-1830c8a1"


def _now():
    return datetime.now(KST)


def _launchd_local(value):
    # StartCalendarInterval uses the host's civil timezone, not the timezone
    # written in our dated configuration. The full aware date is checked again
    # on execution, including wake-after-sleep and a later year's calendar match.
    return value.astimezone()


def _need(condition, reason):
    if not condition:
        raise ValueError(reason)


def _path(value):
    path = Path(value)
    _need(path.is_absolute() and ".." not in path.parts
          and not any(p.is_symlink() for p in (path, *path.parents)),
          "one_shot_deployment_plain_absolute_path_required")
    return path


def _pin(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def _private_directory(path):
    path = _path(path)
    _need(not any((p / ".git").exists() for p in (path, *path.parents)),
          "one_shot_operating_values_outside_git_required")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.stat()
    _need(path.is_dir() and info.st_uid == os.getuid() and not info.st_mode & 0o077,
          "one_shot_private_runtime_directory_required")
    return path


def _read_private(path):
    path = _path(path)
    info = path.stat()
    _need(path.is_file() and info.st_uid == os.getuid() and not info.st_mode & 0o077,
          "one_shot_private_runtime_file_required")
    return json.loads(path.read_bytes())


def _command(args):
    return subprocess.run(args, capture_output=True, timeout=20)


def _job(label, *, optional=False):
    result = _command(["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"])
    if result.returncode:
        if optional and b"Could not find service" in result.stderr:
            return None
        raise ValueError("one_shot_launchd_readback_unavailable")
    return result.stdout.decode()


def _argument(args, flag):
    _need(args.count(flag) == 1 and args.index(flag) + 1 < len(args),
          "one_shot_consumer_argument_missing")
    return args[args.index(flag) + 1]


def _loaded_arguments(shown):
    # launchctl prints each original argv item on its own line. Splitting shell
    # text would corrupt the spaces in the existing Mac checkout/config paths.
    block = re.search(r"^\s*arguments = \{\s*\n(.*?)^\s*\}", shown, re.M | re.S)
    _need(block is not None, "one_shot_loaded_consumer_arguments_unavailable")
    return [line.strip() for line in block[1].splitlines() if line.strip()]


def _regular_launch_settings(args):
    """Reuse the normal market launcher without inheriting live delivery."""
    path = _path(args.regular_plist)
    spec = plistlib.loads(path.read_bytes())
    program = spec["ProgramArguments"]
    _need(path.stat().st_uid == os.getuid() and spec["WorkingDirectory"] == str(ROOT)
          and program[0] == args.regular_python and "--local-scheduled" in program
          and _argument(program, "-m") == "app.jobs.unified_market_snapshot"
          and _argument(program, "--market") == args.market
          and _argument(program, "--configuration") == args.regular_config,
          "one_shot_existing_direct_regular_launcher_required")
    shown = _job(spec["Label"])
    _need(all(value in shown for value in (str(path), str(ROOT), args.regular_config)),
          "one_shot_regular_launcher_not_registered")
    environment = spec.get("EnvironmentVariables", {})
    _need(isinstance(environment, dict) and all(isinstance(k, str) and isinstance(v, str)
          for k, v in environment.items()), "one_shot_regular_environment_invalid")
    # No secret/environment value is logged or returned in the public receipt.
    return program[:program.index("-m")], dict(environment,
        NOTIFICATION_DRY_RUN="true", UNIFIED_SNAPSHOT_LIVE_DELIVERY_AUTHORIZED="false"), _pin(path)


def _installed_schedule(args, config):
    """Observe real installed files/process; never manufacture idle state."""
    mcp = _path(args.mcp_source)
    policy = _path(args.policy)
    plist = _path(args.consumer_plist)
    _need(plist.is_file() and plist.stat().st_uid == os.getuid(),
          "one_shot_consumer_plist_not_owned")
    spec = plistlib.loads(plist.read_bytes())
    command = spec["ProgramArguments"]
    policy_sha = _pin(policy)
    _need(spec["WorkingDirectory"] == str(mcp) and command[0] == args.mcp_python
          and "--serve" in command
          and _argument(command, "--policy") == str(policy)
          and _argument(command, "--policy-sha256") == policy_sha
          and _argument(command, "--shared-lease") == config.shared_lease_path,
          "one_shot_consumer_installed_binding_mismatch")
    shown = _job(spec["Label"])
    _need(_loaded_arguments(shown) == command, "one_shot_loaded_consumer_arguments_changed")
    pid = re.search(r"^\s*pid = (\d+)\s*$", shown, re.M)
    registered = re.search(r"^\s*path = (.+)\s*$", shown, re.M)
    _need(pid and registered and Path(registered[1].strip()) == plist
          and all(value in shown for value in (str(mcp), str(policy), policy_sha, config.shared_lease_path)),
          "one_shot_active_consumer_not_observed")
    process = _command(["/bin/ps", "-p", pid[1], "-o", "command="])
    _need(process.returncode == 0 and all(value.encode() in process.stdout
          for value in ("--serve", str(policy), policy_sha, config.shared_lease_path)),
          "one_shot_consumer_process_unavailable")
    head = _command(["/usr/bin/git", "-C", str(mcp), "rev-parse", "HEAD"])
    dirty = _command(["/usr/bin/git", "-C", str(mcp), "status", "--porcelain", "--", "app"])
    _need(head.returncode == dirty.returncode == 0 and not dirty.stdout.strip(),
          "one_shot_mcp_clean_commit_required")
    commit = head.stdout.decode().strip()
    _need(re.fullmatch(r"[a-f0-9]{40}", commit), "one_shot_mcp_commit_invalid")
    # The existing migration helper only checks that the ACTUAL policy already
    # contains the master row. No policy copy is created and no calendar/resource
    # query is made at installation time while the Daily run may still be active.
    code = ("import json,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from app.services.research_schedule_priority import with_us_listing_master_reservation; "
            "p=json.loads(Path(sys.argv[2]).read_bytes()); "
            "assert with_us_listing_master_reservation(p)==p")
    checked = _command([args.mcp_python, "-IB", "-c", code, str(mcp), str(policy)])
    _need(checked.returncode == 0 and _pin(policy) == policy_sha,
          "one_shot_installed_master_policy_required")
    observation = dict(contract="tm-consumer-runtime-observation-v1", pid=int(pid[1]),
        shared_lease_path=config.shared_lease_path, policy_path=str(policy),
        policy_sha256=policy_sha, command_sha256=sha256(process.stdout).hexdigest())
    binding = dict(source=str(mcp), commit=commit, python=args.mcp_python,
        policy=str(policy), policy_sha256=policy_sha,
        module_sha256=_pin(mcp / "app/services/research_schedule_priority.py"))
    return binding, observation


def _paths(config, slot):
    day = slot.scheduled_at.astimezone(KST).date().isoformat()
    parent = _path(_path(config.run_root) / "one-shot" / day)
    return parent / slot.tag, parent / (slot.tag + ".intent.json"), parent / (slot.tag + ".install.json")


def _reply(status, reason=None, **values):
    return dict(status=status, **({"reason": reason} if reason else {}),
                normal_messages_sent=False, **values)


def _abandon_unregistered(index, index_bytes, bundle, files, *, run, intent, label):
    """Release only this failed installation; never a consumed runtime intent."""
    try:
        if (_job(label, optional=True) is not None or run.exists() or intent.exists()
                or not index.is_file() or index.read_bytes() != index_bytes):
            return False
        present = list(bundle.iterdir()) if bundle.is_dir() else []
        if any(p.is_symlink() or not p.is_file() or p.name not in files
               or p.read_bytes() != files[p.name] for p in present):
            return False
        # An execution-attempt or unexpected log/file is not in files: preserve
        # it and the registration instead of treating it as an unused setup.
        for path in present:
            path.unlink()
        if bundle.is_dir():
            bundle.rmdir()
        index.unlink()
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _configured(config, slot):
    configured = regular.LocalScheduleConfiguration.model_validate(
        {**config.model_dump(mode="json"), "mode": "LIVE_NO_SEND", "one_shot": slot.model_dump(mode="json")})
    _need(uses_regular_backfill(configured, slot.tag), "one_shot_existing_normal_v2_source_required")
    return configured


def install(args):
    scheduled = datetime.fromisoformat(args.scheduled_at)
    deadline = datetime.fromisoformat(args.deadline_at)
    _need(scheduled.utcoffset() is not None and scheduled.second == scheduled.microsecond == 0,
          "one_shot_minute_schedule_required")
    if _now() >= scheduled:
        return _reply("NOT_STARTED", "SCHEDULED_TIME_MISSED")
    _need(_path(args.regular_source) == ROOT, "one_shot_use_actual_regular_checkout")
    config = regular.read_local_configuration(args.regular_config, args.market)
    _need(config.enabled and config.one_shot is None, "one_shot_enabled_regular_base_required")
    regular._verify_local_code_pin(config)
    _need(Path(args.regular_python).is_absolute() and os.access(args.regular_python, os.X_OK),
          "one_shot_existing_regular_python_required")
    control = _private_directory(args.control_root)
    bundle = control / args.tag
    binding_path = bundle / "schedule-binding.json"
    slot = regular.LocalUsOneShot(tag=args.tag, scheduled_at=scheduled,
        target_session=args.target_session, deadline_at=deadline,
        schedule_binding=ProtocolFile(path=str(binding_path), sha256="0" * 64, purpose="PROTOCOL_CONTROL"))
    _configured(config, slot)
    run, intent, index = _paths(config, slot)
    label = "local.thesis-monitor.one-shot." + slot.tag
    if bundle.exists() or index.exists() or intent.exists() or run.exists() or _job(label, optional=True):
        return _reply("NOT_STARTED", "ONE_SHOT_ALREADY_REGISTERED_OR_CONSUMED", label=label, tag=slot.tag)
    launch_prefix, environment, base_plist_sha = _regular_launch_settings(args)
    binding, observation = _installed_schedule(args, config)
    files = {"consumer-observation.json": encoded(observation) + b"\n"}
    binding.update(consumer_observation=str(bundle / "consumer-observation.json"),
                   consumer_observation_sha256=sha256(files["consumer-observation.json"]).hexdigest())
    files[binding_path.name] = encoded(binding) + b"\n"
    slot = slot.model_copy(update={"schedule_binding": ProtocolFile(path=str(binding_path),
        sha256=sha256(files[binding_path.name]).hexdigest(), purpose="PROTOCOL_CONTROL")})
    configured = _configured(config, slot)
    config_path = bundle / "configuration.json"
    files[config_path.name] = encoded(configured.model_dump(mode="json")) + b"\n"
    plan_path = bundle / "plan.json"
    plist_path = bundle / (label + ".plist")
    program = [*launch_prefix, str(ROOT / "scripts/install_local_one_shot.py"), "execute", "--plan", str(plan_path)]
    local = _launchd_local(scheduled)
    spec = dict(Label=label, ProgramArguments=program, WorkingDirectory=str(ROOT),
        RunAtLoad=False, KeepAlive=False, LaunchOnlyOnce=True,
        **({"EnvironmentVariables": environment} if environment else {}),
        StartCalendarInterval=dict(Month=local.month, Day=local.day, Hour=local.hour, Minute=local.minute),
        StandardOutPath=str(bundle / "launchd-stdout.log"),
        StandardErrorPath=str(bundle / "launchd-stderr.log"))
    files[plist_path.name] = plistlib.dumps(spec, sort_keys=True)
    plan = dict(tag=slot.tag, label=label, regular_source=str(ROOT), market=config.market,
        target_session=slot.target_session.isoformat(),
        code_commit=config.code_commit, configuration=str(config_path),
        run_directory=str(run), regular_plist_sha256=base_plist_sha,
        configuration_sha256=sha256(files[config_path.name]).hexdigest(), scheduled_at=scheduled.isoformat(),
        deadline_at=deadline.isoformat(), plist=str(plist_path), plist_sha256=sha256(files[plist_path.name]).hexdigest(),
        launchd_local_at=local.isoformat(), repeat=False, NO_SEND=True)
    files[plan_path.name] = encoded(plan) + b"\n"
    # Validate and prepare all bytes before claiming the installation index.
    # An invalid setting is not an execution attempt and does not consume a tag.
    if _now() >= scheduled:
        return _reply("NOT_STARTED", "SCHEDULED_TIME_MISSED", label=label, tag=slot.tag)
    index_bytes = encoded(dict(tag=slot.tag, control=str(bundle), label=label,
        scheduled_at=scheduled.isoformat(), created_at=_now().isoformat())) + b"\n"
    try:
        durable_bytes(index, index_bytes, exclusive=True)
    except FileExistsError:
        return _reply("NOT_STARTED", "ONE_SHOT_ALREADY_REGISTERED_OR_CONSUMED", label=label, tag=slot.tag)
    try:
        bundle.mkdir(mode=0o700)
        for name, raw in files.items():
            durable_bytes(bundle / name, raw, exclusive=True)
        # No kickstart, sleep, delayed schedule or automatic retry.
        if _now() >= scheduled:
            failure = "SCHEDULED_TIME_MISSED"
        else:
            boot = _command(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist_path)])
            shown = _job(label, optional=True)
            if shown is None:
                raise ValueError("LAUNCHD_REGISTRATION_FAILED")
            _need(str(plist_path) in shown and str(plan_path) in shown,
                  "one_shot_launchd_registration_readback_mismatch")
            durable_bytes(bundle / "launchd-registration.txt", shown.encode(), exclusive=True)
            result = _reply("REGISTERED", label=label, tag=slot.tag,
                scheduled_at=scheduled.isoformat(), deadline_at=deadline.isoformat(),
                configuration_sha256=plan["configuration_sha256"], plist_sha256=plan["plist_sha256"],
                registration_readback_sha256=_pin(bundle / "launchd-registration.txt"),
                bootstrap_returncode=boot.returncode)
            durable_json(bundle / "registration.json", result, exclusive=True)
            return result
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        failure = type(error).__name__
    cleared = _abandon_unregistered(index, index_bytes, bundle, files, run=run, intent=intent, label=label)
    result = _reply("NOT_STARTED" if cleared else "REGISTRATION_UNCONFIRMED",
        "INSTALLATION_FAILED_UNREGISTERED" if cleared else "INSTALLATION_STATE_PRESERVED",
        label=label, tag=slot.tag, detail=failure, registration_confirmed_absent=cleared)
    durable_json(control / (slot.tag + ".last-installation-failure.json"), result)
    return result


async def execute(plan_path):
    plan_path = _path(plan_path)
    plan = _read_private(plan_path)
    bundle = plan_path.parent
    _need(plan["regular_source"] == str(ROOT) and plan["NO_SEND"] is True and plan["repeat"] is False,
          "one_shot_registered_no_send_plan_required")
    try:
        durable_json(bundle / "execution-attempt.json", dict(started_at=_now().isoformat(),
            pid=os.getpid(), tag=plan["tag"]), exclusive=True)
    except FileExistsError:
        return _reply("NOT_STARTED", "ONE_SHOT_ALREADY_ATTEMPTED", tag=plan["tag"])
    scheduled = datetime.fromisoformat(plan["scheduled_at"])
    now = _now()
    if not scheduled <= now < scheduled + timedelta(minutes=1):
        result = _reply("NOT_STARTED", "SCHEDULED_MINUTE_MISSED", tag=plan["tag"])
    else:
        try:
            _need(_pin(plan["configuration"]) == plan["configuration_sha256"]
                  and _pin(plan["plist"]) == plan["plist_sha256"],
                  "one_shot_registered_files_changed")
            # Older deployed plans were US-only and bound the session via the config digest.
            market = plan.get("market", "us")
            config = regular.read_local_configuration(plan["configuration"], market)
            _need(config.code_commit == plan["code_commit"] and uses_regular_backfill(config, plan["tag"])
                  and config.one_shot.scheduled_at == scheduled
                  and config.one_shot.deadline_at == datetime.fromisoformat(plan["deadline_at"])
                  and (("market" not in plan and "target_session" not in plan) or
                       plan.get("target_session") == config.one_shot.target_session.isoformat()),
                  "one_shot_registered_configuration_changed")
            # Existing code owns the live shared lease, actual Stock Daily /
            # TOP100 ledger, unresolved dispatch, deadline and financial/model
            # admission. Do not pass a substituted clock or bypass its observer.
            if not scheduled <= _now() < scheduled + timedelta(minutes=1):
                result = _reply("NOT_STARTED", "SCHEDULED_MINUTE_MISSED", tag=plan["tag"])
            else:
                result = await regular.run_local_scheduled(plan["configuration"], market,
                                                           one_shot_tag=plan["tag"])
            if result.get("status") in {"NO_RUN", "DISABLED"}:
                result = {**result, "status": "NOT_STARTED"}
        except Exception as error:
            run = Path(plan["run_directory"])
            started = any((run / name).exists() for name in ("intent.json", "campaign.jsonl", "terminal.json", "STOP"))
            result = _reply("STOPPED_NO_SEND" if started else "NOT_STARTED",
                            "EXISTING_ENTRYPOINT_REFUSED_OR_STOPPED", error_type=type(error).__name__)
    durable_json(bundle / "result.json", result, exclusive=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    setup = sub.add_parser("install", help="Prepare private config and register one future launchd event")
    setup.add_argument("--market", choices=("kr", "us"), default="us")
    for key in ("regular-source", "regular-python", "regular-config", "mcp-source", "mcp-python",
                "policy", "consumer-plist", "control-root"):
        setup.add_argument("--" + key, required=True)
    setup.add_argument("--regular-plist", default=str(Path.home() / "Library/LaunchAgents" /
        "local.thesis-monitor.canonical.us.no-send.plist"))
    setup.add_argument("--tag", default=DEFAULT_TAG)
    setup.add_argument("--scheduled-at", default="2026-12-08T18:30:00+09:00")
    setup.add_argument("--deadline-at", default="2026-12-08T20:00:00+09:00")
    setup.add_argument("--target-session", default="2026-12-07")
    run = sub.add_parser("execute", help="One-attempt wrapper around the existing regular entrypoint")
    run.add_argument("--plan", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    result = install(args) if args.action == "install" else asyncio.run(execute(args.plan))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, default=str))


if __name__ == "__main__":
    main()
