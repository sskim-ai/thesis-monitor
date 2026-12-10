"""Pinned model identities, separate from economic-output contracts."""
from dataclasses import dataclass


@dataclass(frozen=True)
class ExecutionProfile:
    contract: str
    model: str
    effort: str
    timeout_seconds: int = 600
    retries: int = 0

    def model_request(self):
        return dict(model=self.model,effort=self.effort,
                    timeout_seconds=self.timeout_seconds,retries=self.retries)


ASTRA_XHIGH_V1 = ExecutionProfile('ASTRA_XHIGH_EXECUTION_V1','gpt-6-astra','xhigh')
SOL_HIGH_V1 = ExecutionProfile('SOL_61_HIGH_EXECUTION_V1','gpt-6.1-sol','high')
SOL_HIGH_V2 = ExecutionProfile('SOL_61_HIGH_EXECUTION_V2','gpt-6.1-sol','high',300,0)
SOL_62_HIGH_V1 = ExecutionProfile('SOL_62_HIGH_EXECUTION_V1','gpt-6.2-sol','high',300,0)
SOL_MEDIUM_V1 = ExecutionProfile('SOL_61_MEDIUM_EXECUTION_V1','gpt-6.1-sol','medium')
SOL_HIGH_PROFILES = (SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1)
EXECUTION_PROFILES = (ASTRA_XHIGH_V1, *SOL_HIGH_PROFILES, SOL_MEDIUM_V1)


def require_profile(profile):
    if type(profile) is not ExecutionProfile or profile not in EXECUTION_PROFILES:
        raise ValueError('exact_supported_execution_profile_required')
    return profile


def profile_from_contract(contract):
    """Resolve immutable historical or current policy; never rewrite a saved request."""
    for profile in EXECUTION_PROFILES:
        if profile.contract == contract:
            return profile
    raise ValueError('exact_supported_execution_profile_required')


def exact_research_profile(maximum_attempts, *, execution_profile=None, analysis_topology=None):
    """Resolve a frozen exact scope, without inferring a new model from a cap."""
    if execution_profile is not None or analysis_topology is not None:
        from app.services.analysis_topology import INTEGRATED, model_stages
        from app.services.analysis_execution_policy import runtime_policy_for_profile
        if execution_profile != SOL_62_HIGH_V1.contract or analysis_topology != INTEGRATED:
            raise ValueError('exact_research_explicit_execution_policy_required')
        runtime = runtime_policy_for_profile(execution_profile)
        maximum = len(model_stages(analysis_topology)) * (1 + runtime.timeout_retry_limit)
        if type(maximum_attempts) is not int or maximum_attempts != maximum:
            raise ValueError('exact_research_model_attempt_policy_required')
        return runtime.profile
    if type(maximum_attempts) is not int or maximum_attempts not in (10, 15):
        raise ValueError('exact_research_model_attempt_policy_required')
    return SOL_HIGH_V2 if maximum_attempts == 15 else SOL_HIGH_V1
