"""Pure migration planning, not scheduler installation or activation."""

from pathlib import Path


RETIRED_AUTOMATIONS = (
    "thesis-monitor-ai-review-us-primary", "thesis-monitor-ai-review-us-backup",
    "thesis-monitor-ai-review-kr-primary", "thesis-monitor-ai-review-kr-backup",
)
RETIRED_AGENTS = (
    "com.seungsoo.thesis-monitor.daily", "com.seungsoo.thesis-monitor.kr-close",
    "com.seungsoo.thesis-monitor.ai-review-fallback",
    "com.seungsoo.thesis-monitor.ai-review-delivery-retry",
)


def migration_plan(operating: Path, python: Path, *, host_timezone: str, runtime_version: int = 1) -> dict:
    if host_timezone != "Asia/Seoul":
        raise ValueError("launchd_schedule_requires_verified_kst_host")
    if runtime_version not in {1, 2}:
        raise ValueError("unsupported_scheduler_runtime_version")
    from app.services.monitoring_schedule import us_regular_launch_calendar
    agents = []
    for market, hour, minute in (("us", 8, 10), ("kr", 16, 10 if runtime_version == 2 else 0)):
        label = "com.seungsoo.thesis-monitor.unified-" + market
        agents.append({
            "Label": label, "Disabled": True,
            "ProgramArguments": [str(python), "-m", "app.jobs.unified_market_snapshot", "--market", market],
            "WorkingDirectory": str(operating),
            "StartCalendarInterval": (us_regular_launch_calendar() if market == "us" else {"Hour": hour, "Minute": minute}),
            "StandardOutPath": str(operating / "logs" / (label + ".out.log")),
            "StandardErrorPath": str(operating / "logs" / (label + ".err.log")),
        })
    return {"contract": f"unified-scheduler-migration-plan-v{runtime_version}", "status": "NOT_APPLIED",
            "activation_allowed": False, "disable_app_automations": list(RETIRED_AUTOMATIONS),
            "bootout_and_disable_launch_agents": list(RETIRED_AGENTS), "new_agents": agents,
            "preserve": ["api_service", "onboarding_reconciler", "krx_telemetry", "night_publication_observer"],
            "required_gates": ["concrete_production_adapter_qualified", "full_regression_pass",
                               "promotion_authorized", "old_jobs_durably_disabled",
                               "icloud_destination_verified", "single_entry_after_inventory"],
            "rollback": "disable both new jobs before restoring any prior topology; no concurrent paths"}
