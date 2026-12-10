"""Versioned model execution declarations, frozen into each new model plan.

Historical declarations are immutable: add a new policy/profile to change a future
run. Source budgets, campaign windows and input/output byte caps are separate.
"""
from dataclasses import asdict, dataclass

from app.services.vnext_execution_profile import (
    SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1, profile_from_contract, require_profile,
)


@dataclass(frozen=True)
class AnalysisExecutionPolicy:
    contract: str
    execution_profile: str
    business_batch_size: int
    decision_batch_size: int
    timeout_retry_limit: int
    minimum_spacing_seconds: int
    worker_cleanup_seconds: int

    @property
    def profile(self):
        return profile_from_contract(self.execution_profile)

    @property
    def timeout_seconds(self):
        return self.profile.timeout_seconds

    @property
    def cli_retries(self):
        return self.profile.retries

    def to_dict(self):
        return dict(asdict(self), model=self.profile.model, effort=self.profile.effort,
                    timeout_seconds=self.timeout_seconds, cli_retries=self.cli_retries)


SOL61_HIGH_BATCH3_V1 = AnalysisExecutionPolicy(
    'SOL61_HIGH_BATCH3_V1', SOL_HIGH_V1.contract, 3, 1, 1, 0, 30)
SOL61_HIGH_BATCH3_V2 = AnalysisExecutionPolicy(
    'SOL61_HIGH_BATCH3_V2', SOL_HIGH_V2.contract, 3, 1, 2, 15, 30)
SOL62_HIGH_BATCH2_V1 = AnalysisExecutionPolicy(
    'SOL62_HIGH_BATCH2_V1', SOL_62_HIGH_V1.contract, 2, 1, 2, 15, 30)
ANALYSIS_EXECUTION_POLICIES = (
    SOL61_HIGH_BATCH3_V1, SOL61_HIGH_BATCH3_V2, SOL62_HIGH_BATCH2_V1,
)


def runtime_policy_for_profile(profile_or_contract):
    profile = (profile_from_contract(profile_or_contract) if isinstance(profile_or_contract, str)
               else require_profile(profile_or_contract))
    for policy in ANALYSIS_EXECUTION_POLICIES:
        if policy.execution_profile == profile.contract:
            return policy
    raise ValueError('analysis_execution_sol_high_profile_required')


def is_modern_sol_profile(profile_or_contract):
    """Shared pacing and two confirmed-timeout retries, without model fallback."""
    return runtime_policy_for_profile(profile_or_contract).timeout_retry_limit == 2


def validate_runtime_policy(value, execution_profile):
    expected = runtime_policy_for_profile(execution_profile)
    if type(value) is not dict or value != expected.to_dict():
        raise ValueError('analysis_execution_policy_drift')
    return expected
