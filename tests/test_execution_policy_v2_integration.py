"""Policy boundaries and old-result stability; no external I/O or model calls."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path

import pytest

from app.jobs.unified_market_snapshot import (
    LocalScheduleConfiguration,
    _local_model_cap,
    _local_execution_profile,
)
from app.services.model_execution_plan import (
    compile_model_plan,
    ModelExecutionPlan,
    CORE_SINGLETON_RETRY_V2,
)
from app.services.model_timeout_retry import ALL_MODEL_STAGE_TWO_RETRY_V2, b2_retry_binding
from app.services.production_model_profile import SolHighWirePolicy
from app.services.research_no_send_run import stage_deadline
from app.services import research_no_send_run as research
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, exact_research_profile
from app.services.exact_research_window import source_window
from tests.test_c22z_dynamic_model_plan import cohort
from tests.test_local_launchd_entry import configuration
from tests.test_c22aq_runtime_parity import installed as installed


@pytest.mark.parametrize("market,count,cap", [("kr", 8, 64), ("us", 14, 108), ("us", 1, 15)])
def test_configuration_model_plan_and_actual_policy_agree(tmp_path, market, count, cap):
    _, raw = configuration(tmp_path)
    raw.update(
        market=market,
        all_stage_timeout_retry=True,
        model_execution_policy=ALL_MODEL_STAGE_TWO_RETRY_V2,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2,
    )
    config = LocalScheduleConfiguration.model_validate(raw)
    frozen = cohort(count if market == "us" else 0, count if market == "kr" else 0)
    plan = compile_model_plan(
        frozen,
        topology="CANONICAL_PRODUCTION",
        batch_local_dependencies=True,
        execution_profile=_local_execution_profile(config).contract,
        core_timeout_retry_mode=config.core_timeout_retry_mode,
    )
    assert _local_model_cap(config, None, subjects=frozen.market_subjects[market]) == cap
    assert b2_retry_binding(plan, ALL_MODEL_STAGE_TWO_RETRY_V2)["maximum"] == cap
    assert ModelExecutionPlan.from_dict(plan.to_dict()) == plan
    assert all(s.execution_profile == SOL_HIGH_V2.contract for s in plan.all_slots)
    for stage in ("MARKET", "CORE", "A", "B", "B2"):
        assert stage_deadline(plan, stage)["per_call_seconds"] == 300
    assert stage_deadline(plan, "VALIDATE")["total_seconds"] == 600
    assert stage_deadline(plan, "RENDER")["total_seconds"] == 600


def test_old_wire_and_plan_stay_immutable_and_mixed_policy_is_rejected(tmp_path):
    _, raw = configuration(tmp_path)
    config = LocalScheduleConfiguration.model_validate(raw)
    assert "model_execution_policy" not in config.model_dump(mode="json")
    assert _local_execution_profile(config) == SOL_HIGH_V1
    old = compile_model_plan(cohort(1, 0), topology="CANONICAL_PRODUCTION")
    assert old.to_dict()["contract"] == "dynamic-cohort-model-execution-plan-v1"
    assert ModelExecutionPlan.from_dict(old.to_dict()).sha256 == old.sha256
    assert SolHighWirePolicy().timeout_seconds == 600
    SolHighWirePolicy().validate()
    new = SolHighWirePolicy.for_profile(SOL_HIGH_V2)
    assert (new.timeout_seconds, new.max_calls, new.retries) == (300, 1, 0)
    new.validate()
    for altered in (
        replace(new, timeout_seconds=600),
        replace(new, retries=2),
        replace(new, max_calls=3),
    ):
        with pytest.raises(ValueError):
            altered.validate()
    with pytest.raises(ValueError):
        LocalScheduleConfiguration.model_validate(
            dict(
                raw,
                all_stage_timeout_retry=True,
                model_execution_policy=ALL_MODEL_STAGE_TWO_RETRY_V2,
                core_timeout_retry_mode="SPLIT_SINGLETON_V1",
            )
        )


@pytest.mark.parametrize("stage", ["MARKET", "CORE", "A", "B", "B2"])
def test_new_policy_reserves_worker_gap_and_finalization_before_charge(monkeypatch, stage):
    timer = SimpleNamespace(
        phase="local",
        deadline=dict(stage=stage, per_call_seconds=300, overhead_seconds=30),
        loop=SimpleNamespace(time=lambda: 100),
        campaign_end=1645,
    )
    monkeypatch.setattr(research, "current_stage_timer", lambda: timer)
    assert research.core_recovery_has_time()
    timer.campaign_end -= 0.001
    assert not research.core_recovery_has_time()


@pytest.mark.parametrize("market", ["kr", "us"])
def test_exact_source_new_window_and_legacy_window_do_not_mix(market):
    now = datetime(2026, 12, 4, tzinfo=timezone.utc)
    new = source_window(now + timedelta(seconds=631), market, now=now, maximum_model_attempts=15)
    old = source_window(now + timedelta(seconds=631), market, now=now, maximum_model_attempts=10)
    assert new["minimum_model_start_seconds"] == 330 and new["source_budget_seconds"] == 301
    assert old["minimum_model_start_seconds"] == 630 and old["source_budget_seconds"] == 1
    assert new["approved_ends_at"] == old["approved_ends_at"]
    assert not new["automatic_window_extension"]
    assert exact_research_profile(15) == SOL_HIGH_V2
    assert exact_research_profile(10) == SOL_HIGH_V1
    for invalid in (True, 14, 16):
        with pytest.raises(ValueError):
            exact_research_profile(invalid)


def test_prepare_local_v2_binding_preserves_old_review_and_credentials(installed, tmp_path):
    from dataclasses import asdict
    import json
    from scripts.prepare_model_policy_v2 import prepare
    from app.services.codex_runtime_binding import (
        binding_from_json,
        parent_environment,
        validate_binding,
    )
    from app.services.unified_run_artifacts import sha256_bytes

    old, inspection, _ = installed
    previous = tmp_path / "old-binding.json"
    previous.write_text(json.dumps(asdict(old), default=str))
    old_bytes = previous.read_bytes()
    old_review = old.qualification_path.read_bytes()
    result = prepare(
        previous, expected_sha256=sha256_bytes(old_bytes), output=tmp_path / "private-new-policy"
    )
    new = binding_from_json(json.loads(Path(result["model_binding"]["path"]).read_bytes()))
    assert parent_environment(new)["PATH"] == inspection["environment"]["PATH"]
    validate_binding(new, str(new.executable), profile=SOL_HIGH_V2)
    validate_binding(old, str(old.executable), profile=SOL_HIGH_V1)
    assert previous.read_bytes() == old_bytes and old.qualification_path.read_bytes() == old_review
    assert (
        not result["installed"] and result["actual_model_calls"] == result["financial_calls"] == 0
    )
    assert new.auth_source == old.auth_source and new.executable_sha256 == old.executable_sha256
    with pytest.raises(ValueError):
        prepare(previous, expected_sha256="0" * 64, output=tmp_path / "invalid")
