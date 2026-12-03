from datetime import datetime, timedelta, timezone

import pytest

from app.services.production_model_selection import ModelSelectionConfiguration, resolve_model_selection
from app.services.production_source_configuration import ProtocolFile
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import encoded
from app.services.vnext_execution_profile import SOL_HIGH_V1


NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)
BINDING = {'version': 'codex-cli 0.167.0', 'qualification_sha256': 'a' * 64}
ACCOUNT_PROVIDER = 'b' * 64


def _model(name=SOL_HIGH_V1.model, *, effort='high', modalities=('text',)):
    return dict(model=name, isDefault=True, hidden=False, inputModalities=modalities,
                supportedReasoningEfforts=[{'reasoningEffort': effort}])


def _configuration(tmp_path, *, models=None, scope=ACCOUNT_PROVIDER, cli_version=BINDING['version'],
                   source='APP_SERVER_MODEL_LIST', expires_at=NOW + timedelta(minutes=5), cursor=None):
    path = tmp_path / 'model-catalog.json'
    raw = encoded(dict(contract='reviewed-codex-model-catalog-v1', source=source,
                       account_provider_sha256=scope, cli_version=cli_version,
                       observed_at=(NOW - timedelta(minutes=10)).isoformat(),
                       expires_at=expires_at.isoformat() if expires_at else None,
                       result=dict(data=[_model()] if models is None else models, nextCursor=cursor)))
    path.write_bytes(raw)
    return ModelSelectionConfiguration(policy='FOLLOW_RECOMMENDED_AT_RUN_START',
        account_provider_sha256=ACCOUNT_PROVIDER, catalog=ProtocolFile(path=str(path),
            sha256=sha256_bytes(raw), purpose='PROTOCOL_CONTROL'))


def test_pinned_profile_does_not_read_catalog(tmp_path, monkeypatch):
    configuration = _configuration(tmp_path).model_copy(update={'policy': 'PINNED'})

    def unexpected_catalog_read(*args):
        pytest.fail('A pinned run attempted to read the model catalog.')

    monkeypatch.setattr(ProtocolFile, 'read', unexpected_catalog_read)
    default = resolve_model_selection('regular-us', BINDING, now=NOW)
    explicit = resolve_model_selection('regular-us', BINDING, now=NOW, configuration=configuration)
    for receipt in (default, explicit):
        assert receipt.selection_policy == 'PINNED'
        assert (receipt.effective_requested_model, receipt.reasoning_effort) == (SOL_HIGH_V1.model, 'high')
        assert receipt.catalog_sha256 is receipt.catalog_candidate is receipt.fallback_reason is None
        assert receipt.provider_resolved_model == 'UNOBSERVED'


def test_scheduled_configuration_preserves_unconfigured_wire_and_accepts_pin(tmp_path):
    from app.jobs.unified_market_snapshot import LocalScheduleConfiguration
    from tests.test_local_launchd_entry import configuration

    _, raw = configuration(tmp_path)
    default = LocalScheduleConfiguration.model_validate(raw)
    assert 'model_selection' not in default.model_dump(mode='json')
    explicit = LocalScheduleConfiguration.model_validate(dict(raw, model_selection={'policy': 'PINNED'}))
    assert explicit.model_selection.policy == 'PINNED'
    assert resolve_model_selection('regular-kr', BINDING, now=NOW, configuration=explicit.model_selection).effective_requested_model == SOL_HIGH_V1.model


def test_changing_default_is_only_observed_at_next_run_start(tmp_path):
    configuration = _configuration(tmp_path)
    first = resolve_model_selection('regular-us', BINDING, now=NOW, configuration=configuration)
    frozen = first.model_dump(mode='json')
    assert first.catalog_candidate == SOL_HIGH_V1.model
    assert first.capability_check == 'RECOMMENDED_AND_QUALIFIED_HIGH_STRICT_SCHEMA'
    assert first.fallback_reason is None

    configuration = _configuration(tmp_path, models=[_model('gpt-6.2-sol')])
    second = resolve_model_selection('regular-kr', BINDING, now=NOW, configuration=configuration)
    assert first.model_dump(mode='json') == frozen
    assert second.catalog_candidate == 'gpt-6.2-sol'
    assert second.effective_requested_model == SOL_HIGH_V1.model
    assert second.fallback_reason == 'RECOMMENDED_MODEL_NATIVE_QUALIFICATION_MISSING'
    assert first.run_binding_sha256 != second.run_binding_sha256


@pytest.mark.parametrize(('inputs', 'reason'), [
    ({'models': [_model(effort='medium')]}, 'RECOMMENDED_MODEL_HIGH_UNSUPPORTED'),
    ({'models': [_model(modalities=['image'])]}, 'RECOMMENDED_MODEL_TEXT_UNSUPPORTED'),
    ({'models': [_model(), _model('gpt-6.2-sol')]}, 'RECOMMENDED_MODEL_NOT_UNIQUE'),
    ({'models': [_model(), _model()]}, 'MODEL_CATALOG_SCOPE_INCOMPLETE_OR_AMBIGUOUS'),
    ({'scope': 'c' * 64}, 'MODEL_CATALOG_ACCOUNT_PROVIDER_MISMATCH'),
    ({'cli_version': 'codex-cli 0.172.0-alpha.2'}, 'MODEL_CATALOG_CLI_VERSION_MISMATCH'),
    ({'cursor': 'next-page'}, 'MODEL_CATALOG_SCOPE_INCOMPLETE_OR_AMBIGUOUS'),
    ({'source': 'CLI_BUNDLED'}, 'ACCOUNT_RECOMMENDATION_UNCONFIRMED'),
    ({'expires_at': None}, 'MODEL_CATALOG_FRESHNESS_UNCONFIRMED'),
    ({'expires_at': NOW - timedelta(minutes=1)}, 'MODEL_CATALOG_FRESHNESS_UNCONFIRMED'),
    ({'models': [_model('latest')]}, 'CONCRETE_RECOMMENDED_MODEL_REQUIRED'),
])
def test_unqualified_recommendation_keeps_existing_policy(tmp_path, inputs, reason):
    selection = resolve_model_selection('regular-us', BINDING, now=NOW,
                                        configuration=_configuration(tmp_path, **inputs))
    assert (selection.effective_requested_model, selection.reasoning_effort) == (SOL_HIGH_V1.model, 'high')
    assert selection.fallback_reason == reason
    assert selection.catalog_sha256 is not None


def test_changed_catalog_pin_and_missing_metadata_fall_back(tmp_path):
    configuration = _configuration(tmp_path)
    _configuration(tmp_path, models=[_model('gpt-6.2-sol')])
    changed = resolve_model_selection('regular-us', BINDING, now=NOW, configuration=configuration)
    assert changed.fallback_reason == 'MODEL_CATALOG_PIN_UNREADABLE_OR_CHANGED'
    absent = resolve_model_selection('regular-us', BINDING, now=NOW,
        configuration=ModelSelectionConfiguration(policy='FOLLOW_RECOMMENDED_AT_RUN_START'))
    assert absent.fallback_reason == 'MODEL_CATALOG_UNAVAILABLE'


@pytest.mark.parametrize('source,reason', [
    ('APP_SERVER_MODEL_LIST', 'RECOMMENDED_MODEL_DEFAULT_UNOBSERVED'),
    ('CLI_DEBUG_MODELS', 'ACCOUNT_RECOMMENDATION_UNCONFIRMED'),
])
def test_priority_without_default_is_observation_only(tmp_path, source, reason):
    models = [_model('gpt-6.2-sol'), _model('gpt-6.2-astra'), _model(SOL_HIGH_V1.model)]
    for priority, row in zip((1, 2, 5), models, strict=True):
        row.pop('isDefault')
        row['priority'] = priority
    selection = resolve_model_selection('regular-us', BINDING, now=NOW,
        configuration=_configuration(tmp_path, models=models, source=source))
    assert selection.catalog_observed_order == ('gpt-6.2-sol', 'gpt-6.2-astra', SOL_HIGH_V1.model)
    assert selection.catalog_explicit_priorities == {row['model']: row['priority'] for row in models}
    assert selection.catalog_high_supported == selection.catalog_observed_order
    assert selection.catalog_default_flag_present is False
    assert selection.catalog_candidate is None
    assert selection.fallback_reason == reason
    assert selection.effective_requested_model == SOL_HIGH_V1.model
    assert selection.reasoning_effort == 'high'
    assert selection.provider_resolved_model == 'UNOBSERVED'


def test_explicit_default_is_not_overridden_by_priority_or_position(tmp_path):
    leading = dict(_model('gpt-6.2-sol'), isDefault=False, priority=1)
    qualified = dict(_model(SOL_HIGH_V1.model), priority=5)
    selection = resolve_model_selection('regular-us', BINDING, now=NOW,
        configuration=_configuration(tmp_path, models=[leading, qualified]))
    assert selection.catalog_candidate == SOL_HIGH_V1.model
    assert selection.catalog_observed_order[0] != selection.catalog_candidate
    assert selection.fallback_reason is None


def test_partial_default_flags_do_not_prove_unique_default(tmp_path):
    unknown = _model('gpt-6.2-sol')
    unknown.pop('isDefault')
    selection = resolve_model_selection('regular-us', BINDING, now=NOW,
        configuration=_configuration(tmp_path, models=[unknown, _model()]))
    assert selection.catalog_candidate is None
    assert selection.fallback_reason == 'RECOMMENDED_MODEL_DEFAULT_SCOPE_INCOMPLETE'
    assert selection.effective_requested_model == SOL_HIGH_V1.model
