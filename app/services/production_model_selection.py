"""Record one scheduled run's model selection from local, reviewed inputs."""

from datetime import datetime, timezone
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services.production_source_configuration import ProtocolFile
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import ContractModel, digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from app.services.analysis_execution_policy import runtime_policy_for_profile


SelectionPolicy = Literal['PINNED', 'FOLLOW_RECOMMENDED_AT_RUN_START']
SHA = r'^[a-f0-9]{64}$'


class ModelSelectionConfiguration(ContractModel):
    policy: SelectionPolicy = 'PINNED'
    account_provider_sha256: str | None = Field(default=None, pattern=SHA)
    catalog: ProtocolFile | None = None

    @model_validator(mode='after')
    def control_pin(self):
        if self.catalog is not None and self.catalog.purpose != 'PROTOCOL_CONTROL':
            raise ValueError('model_catalog_control_file_required')
        return self


class _ReasoningEffort(BaseModel):
    model_config = ConfigDict(frozen=True)
    reasoningEffort: str


class _CatalogModel(BaseModel):
    # App Server can add picker metadata without changing these selection fields.
    model_config = ConfigDict(frozen=True)
    model: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
    # Some installed CLI catalogs expose picker order/priority without a default
    # flag. That is valid observation metadata, not evidence of model omission.
    isDefault: bool | None = Field(default=None, strict=True)
    priority: int | None = Field(default=None, strict=True)
    hidden: bool = Field(default=False, strict=True)
    supportedReasoningEfforts: tuple[_ReasoningEffort, ...]
    # Older App Server catalog responses omit this field.
    inputModalities: tuple[str, ...] = ('text', 'image')


class _ModelList(ContractModel):
    data: tuple[_CatalogModel, ...]
    nextCursor: str | None


class _ReviewedCatalog(ContractModel):
    contract: Literal['reviewed-codex-model-catalog-v1']
    source: Literal['APP_SERVER_MODEL_LIST', 'CLI_DEBUG_MODELS', 'CLI_BUNDLED']
    account_provider_sha256: str = Field(pattern=SHA)
    cli_version: str
    observed_at: datetime
    expires_at: datetime | None = None
    result: _ModelList

    @model_validator(mode='after')
    def aware_validity_window(self):
        if (self.observed_at.utcoffset() is None or self.expires_at is not None
                and (self.expires_at.utcoffset() is None or self.expires_at < self.observed_at)):
            raise ValueError('invalid_model_catalog_validity_window')
        return self


class RunModelSelection(ContractModel):
    contract: Literal['scheduled-model-selection-v1'] = 'scheduled-model-selection-v1'
    run_id: str
    selected_at: datetime
    selection_policy: SelectionPolicy
    configured_model: str
    catalog_candidate: str | None = None
    catalog_observed_order: tuple[str, ...] = ()
    catalog_explicit_priorities: dict[str, int] = Field(default_factory=dict)
    catalog_high_supported: tuple[str, ...] = ()
    catalog_default_flag_present: bool | None = None
    effective_requested_model: str
    provider_resolved_model: Literal['UNOBSERVED'] = 'UNOBSERVED'
    reasoning_effort: str
    cli_version: str
    catalog_source: str | None = None
    catalog_observed_at: datetime | None = None
    catalog_sha256: str | None = Field(default=None, pattern=SHA)
    account_provider_sha256: str | None = Field(default=None, pattern=SHA)
    capability_check: str
    fallback_reason: str | None = None
    run_binding_sha256: str = Field(pattern=SHA)


def _inspect_recommended(configuration, *, cli_version, now, execution_profile=SOL_HIGH_V1):
    catalog_pin = configuration.catalog
    if catalog_pin is None:
        return {}, 'MODEL_CATALOG_UNAVAILABLE'
    try:
        raw = catalog_pin.read()
    except (OSError, ValueError):
        return {}, 'MODEL_CATALOG_PIN_UNREADABLE_OR_CHANGED'
    observed = {'catalog_sha256': sha256_bytes(raw)}
    try:
        catalog = _ReviewedCatalog.model_validate_json(raw)
    except ValueError:
        return observed, 'MODEL_CATALOG_SHAPE_UNSUPPORTED'
    observed.update(catalog_source=catalog.source, catalog_observed_at=catalog.observed_at)
    models = catalog.result.data
    observed.update(catalog_observed_order=tuple(row.model for row in models),
        catalog_explicit_priorities={row.model: row.priority for row in models if row.priority is not None},
        catalog_high_supported=tuple(row.model for row in models if execution_profile.effort in {
            effort.reasoningEffort for effort in row.supportedReasoningEfforts}),
        catalog_default_flag_present=any(row.isDefault is not None for row in models))
    if catalog.source != 'APP_SERVER_MODEL_LIST':
        return observed, 'ACCOUNT_RECOMMENDATION_UNCONFIRMED'
    if (configuration.account_provider_sha256 is None
            or configuration.account_provider_sha256 != catalog.account_provider_sha256):
        return observed, 'MODEL_CATALOG_ACCOUNT_PROVIDER_MISMATCH'
    if catalog.cli_version != cli_version:
        return observed, 'MODEL_CATALOG_CLI_VERSION_MISMATCH'
    if catalog.expires_at is None or not catalog.observed_at <= now <= catalog.expires_at:
        return observed, 'MODEL_CATALOG_FRESHNESS_UNCONFIRMED'
    if catalog.result.nextCursor is not None or len({row.model for row in models}) != len(models):
        return observed, 'MODEL_CATALOG_SCOPE_INCOMPLETE_OR_AMBIGUOUS'
    if models and all(row.isDefault is None for row in models):
        return observed, 'RECOMMENDED_MODEL_DEFAULT_UNOBSERVED'
    if any(row.isDefault is None for row in models):
        return observed, 'RECOMMENDED_MODEL_DEFAULT_SCOPE_INCOMPLETE'
    defaults = [row for row in models if row.isDefault]
    if len(defaults) != 1 or defaults[0].hidden:
        return observed, 'RECOMMENDED_MODEL_NOT_UNIQUE'
    recommended, = defaults
    if recommended.model == 'latest':
        return observed, 'CONCRETE_RECOMMENDED_MODEL_REQUIRED'
    observed['catalog_candidate'] = recommended.model
    if execution_profile.effort not in {effort.reasoningEffort for effort in recommended.supportedReasoningEfforts}:
        return observed, 'RECOMMENDED_MODEL_HIGH_UNSUPPORTED'
    if 'text' not in recommended.inputModalities:
        return observed, 'RECOMMENDED_MODEL_TEXT_UNSUPPORTED'
    # model/list doesn't qualify strict JSON Schema or the specific CLI worker.
    if recommended.model != execution_profile.model:
        return observed, 'RECOMMENDED_MODEL_NATIVE_QUALIFICATION_MISSING'
    return observed, None


def resolve_model_selection(run_id, binding, *, now, configuration=None, execution_profile=SOL_HIGH_V1):
    """Use the existing validated worker binding and issue no model or metadata request."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}', run_id) or now.utcoffset() is None:
        raise ValueError('model_selection_run_scope_invalid')
    now = now.astimezone(timezone.utc)
    execution_profile = runtime_policy_for_profile(execution_profile).profile
    configuration = configuration or ModelSelectionConfiguration()
    cli_version = binding['version']
    if not isinstance(cli_version, str) or not cli_version.strip():
        raise ValueError('reviewed_cli_version_required_for_model_selection')
    observed, fallback_reason = {}, None
    capability = 'QUALIFIED_PINNED_HIGH_STRICT_SCHEMA'
    if configuration.policy == 'FOLLOW_RECOMMENDED_AT_RUN_START':
        observed, fallback_reason = _inspect_recommended(configuration, cli_version=cli_version, now=now,
                                                        execution_profile=execution_profile)
        if fallback_reason is None:
            capability = 'RECOMMENDED_AND_QUALIFIED_HIGH_STRICT_SCHEMA'
    values = dict(run_id=run_id, selected_at=now, selection_policy=configuration.policy,
                  configured_model=execution_profile.model, effective_requested_model=execution_profile.model,
                  reasoning_effort=execution_profile.effort, cli_version=cli_version, capability_check=capability,
                  account_provider_sha256=configuration.account_provider_sha256, fallback_reason=fallback_reason,
                  **observed)
    binding_sha256 = digest(binding)
    receipt = RunModelSelection(run_binding_sha256=binding_sha256, **values)
    selected = receipt.model_dump(mode='json', exclude={'run_binding_sha256'})
    return RunModelSelection(run_binding_sha256=digest(dict(binding_sha256=binding_sha256, selection=selected)),
                             **values)
