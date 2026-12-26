"""Disabled-by-default single-run entrypoint; no implicit legacy adapter fallback."""

from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, timedelta, timezone
from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import tempfile
import time
from typing import Literal

from pydantic import Field, model_serializer, model_validator

from app.config import get_settings
from app.services.production_model_selection import ModelSelectionConfiguration
from app.services.configured_regular_backfill import (
    uses_regular_source, uses_regular_backfill, regular_night_run_root,
    regular_report_comparison_root,
)
from app.services.scheduled_report_delivery import LIVE_REPORT_SEND, scheduled_report_destination, scheduled_report_notifier
from app.services.unified_market_run import KST, RunConfiguration, UnifiedMarketRun
from app.services.unified_run_artifacts import SECRET_KEY
from app.services.unified_snapshot_contract import ContractModel, digest
from app.services.production_source_configuration import ProtocolFile
from app.services.model_timeout_retry import (
    ALL_MODEL_STAGE_ONE_RETRY_V1, ALL_MODEL_STAGE_TWO_RETRY_V2, ALL_STAGE_POLICIES, B2_PER_TICKER_ONE_RETRY_V1, B2_US2_DIAGNOSTIC_V1,
    B2_SR5_DIAGNOSTIC_V1, roster_model_ceiling,
)
from app.services.selected_source_plan import KIS_NIGHT_REST, UsNightPolicy, US_NIGHT_EXCLUDED, US_NIGHT_OPTIONAL


LOCAL_BASIS = 'LOCAL_OPERATOR_SCHEDULED_NO_SEND'
LOCAL_PROVIDERS = {
    'us': frozenset(('kiwoom', 'sec_edgar', 'finnhub', 'google_news_rss', 'fred',
                     'krx_night_futures', 'opendart', 'eia', 'ecos')),
    'kr': frozenset(('kiwoom', 'kis', 'opendart', 'naver_news', 'ecos')),
}
# Historical full-roster one-shot authorizations.
LOCAL_CAPS = {
    'us': dict(kiwoom=552, sec_edgar=86, finnhub=28, google_news_rss=14,
        fred=13, krx_night_futures=7, opendart=6, eia=3, ecos=1),
    'kr': dict(kiwoom=190, kis=85, opendart=48, naver_news=8, ecos=3),
}
ROOT = Path(__file__).resolve().parents[2]
US2_SUBJECTS = ('GOOGL','MU')
US2_CAPS = dict(kiwoom=120,sec_edgar=8,finnhub=4,google_news_rss=2,
    fred=13,krx_night_futures=7,opendart=0,eia=3,ecos=1)
SR5_SUBJECTS = ('CRCL','HUT','SKHY','TSM','WULF')
SR5_CAPS = dict(kiwoom=228,sec_edgar=40,finnhub=10,google_news_rss=5,
    fred=13,krx_night_futures=7,opendart=6,eia=3,ecos=1)
US_FULL_20261121_SLOTS = {
    'us-20261121-0610a1b2': '2026-11-21T06:10:00+09:00',
    'us-20261121-0810c3d4': '2026-11-21T08:10:00+09:00',
    'us-20261121-c28d7e1f': '2026-11-21T11:00:00+09:00',
    'us-20261121-c29a6b3d': '2026-11-21T11:40:00+09:00',
    'us-20261121-c31a9f6e': '2026-11-21T13:25:00+09:00',
    'us-20261121-c32b8e4d': '2026-11-21T15:20:00+09:00',
    'us-20261121-c34d6a2f': '2026-11-21T17:40:00+09:00',
    'us-20261121-c36e7a4b': '2026-11-21T22:10:00+09:00',
    'us-20261124-c38f2a6d': '2026-11-24T08:10:00+09:00',
}
KR_RECOVERY_20261123_TAG = 'kr-20261123-c39a7f2d'
KR_C42_20261123_TAG = 'kr-20261123-c42b84e7a'


def _us_full_one_shot_window(tag, config=None):
    configured = getattr(config, 'one_shot', None)
    if configured is not None:
        if tag != configured.tag or config.market not in ('us', 'kr'):
            raise ValueError('local_one_shot_configuration_tag_mismatch')
        start = configured.scheduled_at.astimezone(KST)
        return start, start + timedelta(minutes=10)
    start = US_FULL_20261121_SLOTS.get(tag)
    if start is None:
        return None
    start = datetime.fromisoformat(start)
    return start, start + timedelta(minutes=10)


def _one_shot_deadline(tag, config=None):
    if tag in (KR_RECOVERY_20261123_TAG, KR_C42_20261123_TAG):
        return datetime.fromisoformat('2026-11-24T00:00:00+09:00')
    window = _us_full_one_shot_window(tag, config)
    return (window[0] + timedelta(hours=4, minutes=30) if window else
            datetime.fromisoformat('2026-11-21T00:00:00+09:00'))


def one_shot_scope(market, tag, *, config=None):
    if getattr(config, 'one_shot', None) is not None:
        if market != config.market or tag != config.one_shot.tag:
            raise ValueError('local_one_shot_configuration_tag_mismatch')
        return False
    if tag is None:
        return False
    if market == 'kr' and tag in (KR_RECOVERY_20261123_TAG, KR_C42_20261123_TAG):
        return False
    if market == 'us' and tag in US_FULL_20261121_SLOTS:
        return False
    match = re.fullmatch(r'(us|us2|us5|kr)-20261120-[a-f0-9]{8}',tag)
    if match is None or ('us' if match[1] in ('us2','us5') else match[1]) != market:
        raise ValueError('local_one_shot_tag_scope_invalid')
    return match[1] in ('us2','us5')


class LocalUsOneShot(ContractModel):
    """A single prospective full-market slot; legacy class name retained."""
    tag: str = Field(pattern=r'^(?:us|kr)-[0-9]{8}-[a-z0-9]{8}$')
    scheduled_at: datetime
    target_session: date
    # Legacy slots retain their exact serialized shape and 4h30 cap.
    deadline_at: datetime | None = None
    schedule_binding: ProtocolFile | None = None

    @model_serializer(mode='wrap')
    def legacy_slot_wire(self, handler):
        value = handler(self)
        if self.deadline_at is None:
            value.pop('deadline_at', None)
            value.pop('schedule_binding', None)
        return value

    @model_validator(mode='after')
    def dated_tag(self):
        if (self.scheduled_at.utcoffset() is None
                or self.tag.split('-')[1] != self.scheduled_at.astimezone(KST).strftime('%Y%m%d')
                or self.tag in US_FULL_20261121_SLOTS
                or self.tag in (KR_RECOVERY_20261123_TAG, KR_C42_20261123_TAG)):
            raise ValueError('local_one_shot_new_dated_slot_required')
        if (self.deadline_at is None) != (self.schedule_binding is None):
            raise ValueError('local_one_shot_shortened_window_binding_required')
        if self.deadline_at is not None:
            if self.schedule_binding.purpose != 'PROTOCOL_CONTROL':
                raise ValueError('local_one_shot_schedule_binding_purpose')
            from app.services.one_shot_window import validate_deadline
            validate_deadline(self.scheduled_at, self.deadline_at)
        return self


class LocalScheduleConfiguration(ContractModel):
    """Operator-managed local settings, not a signed grant or serialized Owner."""
    basis: Literal['LOCAL_OPERATOR_SCHEDULED_NO_SEND'] = LOCAL_BASIS
    enabled: bool = Field(default=False, strict=True)
    mode: Literal['LIVE_NO_SEND', 'LIVE_REPORT_SEND'] = 'LIVE_NO_SEND'
    market: Literal['us', 'kr']
    code_commit: str = Field(pattern=r'^[a-f0-9]{40}$')
    run_root: str
    settings_env_file: str
    shared_lease_path: str
    source_configuration: ProtocolFile
    model_binding: ProtocolFile
    # Omitted fields retain the historical schedule wire and model choice.
    analysis_topology: Literal['CANONICAL_PRODUCTION', 'INTEGRATED_ANALYSIS_V1'] | None = None
    execution_profile: Literal['SOL_61_HIGH_EXECUTION_V1', 'SOL_61_HIGH_EXECUTION_V2', 'SOL_62_HIGH_EXECUTION_V1'] | None = None
    preopen_model_bindings: dict[str, ProtocolFile] = Field(default_factory=dict)
    model_selection: ModelSelectionConfiguration | None = None
    endpoint_rules: ProtocolFile
    auxiliary_issuer: ProtocolFile | None = None
    kr_market_timeout_retry: bool = Field(default=False, strict=True)
    market_b2_timeout_retry: bool = Field(default=False, strict=True)
    all_stage_timeout_retry: bool = Field(default=False, strict=True)
    core_timeout_retry_mode: Literal['SPLIT_SINGLETON_V1', 'SPLIT_SINGLETON_V2'] | None = None
    model_execution_policy: Literal['ALL_MODEL_STAGE_ONE_RETRY_V1', 'ALL_MODEL_STAGE_TWO_RETRY_V2'] = ALL_MODEL_STAGE_ONE_RETRY_V1
    preopen_b2_completion_enabled: bool = Field(default=False, strict=True)
    us_night_policy: UsNightPolicy = 'ORIGINAL_CURRENT_PROBE_ONLY'
    one_shot: LocalUsOneShot | None = None

    @model_validator(mode='after')
    def us_optional_settings(self):
        if self.mode == LIVE_REPORT_SEND and (self.one_shot is not None
                or self.analysis_topology != 'INTEGRATED_ANALYSIS_V1'):
            raise ValueError('local_live_report_requires_natural_integrated_schedule')
        if (self.analysis_topology is None) != (self.execution_profile is None):
            raise ValueError('local_explicit_analysis_profile_and_topology_required')
        if self.execution_profile is not None:
            from app.services.analysis_execution_policy import runtime_policy_for_profile
            runtime = runtime_policy_for_profile(self.execution_profile)
            expected_policy = (ALL_MODEL_STAGE_TWO_RETRY_V2 if runtime.timeout_retry_limit == 2
                               else ALL_MODEL_STAGE_ONE_RETRY_V1)
            if not self.all_stage_timeout_retry or self.model_execution_policy != expected_policy:
                raise ValueError('local_explicit_analysis_retry_policy_mismatch')
            if self.analysis_topology == 'INTEGRATED_ANALYSIS_V1' and (
                    runtime.timeout_retry_limit != 2 or self.core_timeout_retry_mode != 'SPLIT_SINGLETON_V2'):
                raise ValueError('local_integrated_analysis_requires_split_singleton_v2')
            if self.execution_profile == 'SOL_62_HIGH_EXECUTION_V1' and self.analysis_topology != 'INTEGRATED_ANALYSIS_V1':
                raise ValueError('local_sol62_requires_integrated_analysis')
        for profile, binding in self.preopen_model_bindings.items():
            from app.services.analysis_execution_policy import runtime_policy_for_profile
            runtime_policy_for_profile(profile)
            if binding.purpose != 'PROTOCOL_CONTROL':
                raise ValueError('local_preopen_model_binding_control_required')
        if self.market != 'us' and self.us_night_policy != 'ORIGINAL_CURRENT_PROBE_ONLY':
            raise ValueError('local_schedule_us_optional_settings_scope')
        if self.one_shot is not None and not self.one_shot.tag.startswith(self.market + '-'):
            raise ValueError('local_one_shot_configuration_tag_mismatch')
        if self.core_timeout_retry_mode and not self.all_stage_timeout_retry:
            raise ValueError('local_core_singleton_requires_regular_full_retry_policy')
        if self.model_execution_policy == ALL_MODEL_STAGE_TWO_RETRY_V2 and not self.all_stage_timeout_retry:
            raise ValueError('local_new_execution_policy_requires_all_stage_retry')
        expected_core = ('SPLIT_SINGLETON_V2' if self.model_execution_policy == ALL_MODEL_STAGE_TWO_RETRY_V2
                         else 'SPLIT_SINGLETON_V1')
        if self.core_timeout_retry_mode is not None and self.core_timeout_retry_mode != expected_core:
            raise ValueError('local_core_retry_execution_policy_mismatch')
        return self

    @model_serializer(mode='wrap')
    def original_wire_unless_configured(self, handler):
        value = handler(self)
        if self.analysis_topology is None:
            value.pop('analysis_topology', None)
            value.pop('execution_profile', None)
        if not self.preopen_model_bindings:
            value.pop('preopen_model_bindings', None)
        if self.model_execution_policy == ALL_MODEL_STAGE_ONE_RETRY_V1:
            value.pop('model_execution_policy', None)
        if self.us_night_policy == 'ORIGINAL_CURRENT_PROBE_ONLY':
            value.pop('us_night_policy', None)
        if self.one_shot is None:
            value.pop('one_shot', None)
        if not self.preopen_b2_completion_enabled:
            value.pop('preopen_b2_completion_enabled', None)
        if not self.all_stage_timeout_retry:
            value.pop('all_stage_timeout_retry', None)
        if self.core_timeout_retry_mode is None:
            value.pop('core_timeout_retry_mode', None)
        if self.model_selection is None:
            value.pop('model_selection', None)
        return value


def _absolute_local_path(value):
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('local_schedule_absolute_nonsymlink_path_required')
    return path


def read_local_configuration(path, market):
    path = _absolute_local_path(path)
    st = path.stat()
    if not path.is_file() or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > 65536:
        raise ValueError('local_schedule_operator_private_configuration_required')
    config = LocalScheduleConfiguration.model_validate_json(path.read_bytes())
    if market != config.market:
        raise ValueError('local_schedule_market_scope_mismatch')
    if market!='kr' and config.kr_market_timeout_retry:
        raise ValueError('local_schedule_kr_market_retry_scope')
    for value in (config.run_root, config.settings_env_file, config.shared_lease_path):
        _absolute_local_path(value)
    return config


@contextmanager
def _local_lock(path, *, existing=False):
    flags = os.O_RDONLY if existing else os.O_RDWR | os.O_CREAT
    fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _verify_local_code_pin(config):
    head = subprocess.check_output(['/usr/bin/git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = subprocess.check_output(['/usr/bin/git', '-C', str(ROOT), 'status', '--porcelain', '--',
        'app', 'scripts', 'docs/operations'], text=True)
    if head != config.code_commit or dirty:
        raise ValueError('local_schedule_clean_code_pin_required')
    return head


def _local_execution_profile(config):
    from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, profile_from_contract
    if getattr(config, 'execution_profile', None) is not None:
        return profile_from_contract(config.execution_profile)
    return (SOL_HIGH_V2 if getattr(config, 'model_execution_policy', ALL_MODEL_STAGE_ONE_RETRY_V1)
            == ALL_MODEL_STAGE_TWO_RETRY_V2 else SOL_HIGH_V1)


def _local_analysis_topology(config):
    from app.services.analysis_topology import LEGACY
    return getattr(config, 'analysis_topology', None) or LEGACY


def _local_model_binding(config, *, execution_profile=None, model_binding=None):
    from app.services.codex_runtime_binding import binding_from_json, parent_environment, validate_binding
    binding = json.loads((config.model_binding if model_binding is None else model_binding).read())
    bound = binding_from_json(binding)
    # Use the reviewed CLI's existing environment, not launchd's default PATH.
    # Keep override variables visible so validate_binding can still reject them.
    reviewed = parent_environment(bound)
    for key in ('HOME', 'PATH', 'CODEX_HOME'):
        if key in reviewed:
            os.environ[key] = reviewed[key]
        elif key == 'CODEX_HOME':
            os.environ.pop(key, None)
    profile = _local_execution_profile(config) if execution_profile is None else execution_profile
    validate_binding(bound, str(bound.executable), profile=profile)
    return binding


def _local_model_runtime_preflight(*, existing=False):
    """Check the existing runtime owner and disk before financial acquisition."""
    from app.services.research_artifact_budget import FREE_GUARD

    uid = os.getuid()
    home = _absolute_local_path(pwd.getpwuid(uid).pw_dir)
    if not home.is_dir() or home.stat().st_uid != uid:
        raise ValueError('local_model_runtime_os_home_owner_required')
    base = _absolute_local_path(str(home/'Library/Application Support/ThesisMonitor/private-model-runtime'))
    if any((p/'.git').exists() for p in (base.resolve(), *base.resolve().parents)):
        raise ValueError('production_model_input_root_inside_repository')
    if not existing:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = base.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('local_model_runtime_private_directory_required')
    free_bytes = None
    if not existing:
        fs = os.statvfs(base)
        free_bytes = fs.f_bavail * fs.f_frsize
        if free_bytes < FREE_GUARD:
            from app.services.research_failure_diagnostic import ModelRuntimeFreeSpaceError
            raise ModelRuntimeFreeSpaceError(free_bytes, FREE_GUARD)
    return base, dict(free_bytes=free_bytes, minimum_free_bytes=FREE_GUARD)


def _local_model_runtime(execution, *, reuse_invocation=False, existing=False):
    """Private generation scratch outside Git, independent of launchd HOME."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,159}', execution):
        raise ValueError('local_model_runtime_generation_invalid')
    if existing and not reuse_invocation:
        raise ValueError('local_model_runtime_existing_invocation_required')
    base, _ = _local_model_runtime_preflight(existing=existing)
    uid = os.getuid()
    if reuse_invocation:
        runtime = _absolute_local_path(str(base / execution))
        if not existing:
            runtime.mkdir(mode=0o700, exist_ok=True)
    else:
        runtime = Path(tempfile.mkdtemp(prefix=execution+'-', dir=base))
    info = runtime.lstat()
    if (not stat.S_ISDIR(info.st_mode) or runtime.is_symlink() or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700
            or any((p/'.git').exists() for p in (runtime.resolve(), *runtime.resolve().parents))):
        if not reuse_invocation:
            runtime.rmdir()
        raise ValueError('local_model_runtime_private_directory_required')
    return runtime


def _record_local_failure(directory, exc, *, config, session, generation=None, before_owner_cleanup=False):
    """Keep the first bounded code-only diagnostic; cleanup cannot overwrite it."""
    from app.services.unified_run_artifacts import durable_json, sha256_bytes

    try:
        from app.services.fresh_financial_stock_owner import BusinessMandatorySourceIncomplete
        from app.services.kis_night_collection import KisNightCustodyError

        source_failure = type(exc) is BusinessMandatorySourceIncomplete
        kis_custody = isinstance(exc, KisNightCustodyError)
        frames = []
        source_frame = False
        trace = exc.__traceback__
        while trace is not None:
            code = trace.tb_frame.f_code
            filename = Path(code.co_filename).resolve()
            if filename.is_relative_to(ROOT) and filename.relative_to(ROOT).parts[0] in ('app', 'scripts'):
                frames.append(dict(basename=filename.name, function=code.co_name, line=trace.tb_lineno))
                source_frame |= filename.name == 'production_source_backend.py' and code.co_name == 'prepare_registered'
            trace = trace.tb_next
        allowed_codes = {
            'production_registered_selected_plan_required', 'production_source_seal_changed',
            'production_source_systemic_stop', 'event_carrier_current_eligibility_window',
            'production_kis_token_expired',
            'selected_whole_original_stock_incomplete', 'selected_registration_frozen_receipt_drift',
            'selected_original_coverage_required_cells_incomplete', 'selected_forward_coverage_context_drift',
            'selected_original_issuer_projection_denied', 'scoped_research_registered_source_coverage',
            'scoped_research_inconsistent_stock_cutoffs',
            'registered_runtime_code_changed',
        }
        error_code = exc.args[0] if len(exc.args) == 1 and type(exc.args[0]) is str else None
        stage = 'SOURCE_PREPARATION_OR_COLLECTION' if source_frame else 'LOCAL_REGISTERED_CYCLE'
        marker = directory/'source-time-result.json'
        if source_frame and marker.is_file() and marker.stat().st_size <= 4096:
            if json.loads(marker.read_bytes()).get('status') == 'COLLECTOR_RETURNED_REQUIRES_SOURCE_ADMISSION':
                stage = 'SOURCE_POST_COLLECTION'
        seal = directory/'source-seal.json'
        seal_sha = sha256_bytes(seal.read_bytes()) if seal.is_file() and seal.stat().st_size <= 65536 else None
        path = directory/'failure-diagnostic.json'
        durable_json(path, dict(exception_class=type(exc).__name__,
            last_application_frame=frames[-1] if frames else None, application_frames=frames[-8:],
            stable_error_code=(exc.receipt['code'] if kis_custody else BusinessMandatorySourceIncomplete.code if source_failure
                else error_code if error_code in allowed_codes else None), stage=stage, NO_SEND=True,
            market=config.market, target_session=session, source_generation=generation,
            code_commit=config.code_commit, runtime_module_sha256=sha256_bytes(Path(__file__).read_bytes()),
            source_seal_file_sha256=seal_sha, recorded_before_owner_cleanup=before_owner_cleanup,
            **(dict(source_context=exc.source_context) if source_failure else {}),
            **(dict(source_custody=exc.receipt) if kis_custody else {})), exclusive=True)
        body = path.read_bytes()
        durable_json(directory/'failure-diagnostic-sha256.json', dict(
            file=path.name, bytes=len(body), sha256=sha256_bytes(body)), exclusive=True)
    except Exception:
        pass  # Diagnostic failure must not replace the original STOP.


def _local_model_cap(config, one_shot_tag, *, subjects=None):
    diagnostic = one_shot_scope(config.market, one_shot_tag, config=config)
    if getattr(config, 'all_stage_timeout_retry', False):
        if (diagnostic or config.market_b2_timeout_retry or config.kr_market_timeout_retry
                or one_shot_tag in US_FULL_20261121_SLOTS
                or one_shot_tag in (KR_RECOVERY_20261123_TAG, KR_C42_20261123_TAG)):
            raise ValueError('local_schedule_all_stage_retry_conflict')
        mode = getattr(config, 'core_timeout_retry_mode', None)
        if (one_shot_tag is not None and not uses_regular_backfill(config, one_shot_tag)
                and (mode or getattr(config, 'model_execution_policy', None) == ALL_MODEL_STAGE_TWO_RETRY_V2)):
            raise ValueError('local_core_singleton_requires_regular_full_retry_policy')
        return None if subjects is None else roster_model_ceiling(subjects, core_timeout_retry_mode=mode,
            retry_policy=getattr(config, 'model_execution_policy', ALL_MODEL_STAGE_ONE_RETRY_V1),
            topology=_local_analysis_topology(config), execution_profile=_local_execution_profile(config).contract)
    if config.market_b2_timeout_retry:
        if diagnostic or config.kr_market_timeout_retry or (
                config.market == 'us' and one_shot_tag in US_FULL_20261121_SLOTS):
            raise ValueError('local_schedule_combined_retry_flag_or_diagnostic_conflict')
        return 43 if config.market == 'us' else 27
    if diagnostic:
        return 15 if one_shot_tag.startswith('us5-') else 8
    return 42 if config.market == 'us' else 18


def _local_monitoring_subjects(config, *, opening=False, base_cutoff=None):
    from app.config import Settings
    from app.services.production_source_configuration import ProductionSourceConfiguration
    from app.services.selected_source_registration import database_target, current_monitoring_subjects

    settings = Settings(_env_file=config.settings_env_file)
    target,device,inode = database_target(settings,runtime_directory=Path(config.settings_env_file).parent)
    source_config = ProductionSourceConfiguration.model_validate_json(config.source_configuration.read())
    if str(target)!=source_config.database_path:
        raise ValueError('local_schedule_active_database_mismatch')
    return current_monitoring_subjects(target,device=device,inode=inode,market=config.market,
        regular_day=None if opening else datetime.now(KST).date(),
        opening=opening, base_cutoff=base_cutoff)


async def _local_registered_cycle(config, directory, session, *, one_shot_tag=None, registered_subjects=None, effective_deadline=None):
    from app.config import Settings
    from app.macro.providers.market import MARKET_SYMBOLS
    from app.services import prospective_class_c_owner as registration
    from app.services.kiwoom_global_lane import configured_lane
    from app.services.kis_night_collection import KisNightCustodyError, kis_night_artifact_roots, kis_night_cache_path
    from app.services.production_source_configuration import ProductionSourceConfiguration
    from app.services.production_source_backend import runtime_code_identity
    from app.services.production_source_context import POLICY, credential_binding, inspect_native
    from app.services.production_model_selection import resolve_model_selection
    from app.services.research_artifact_budget import ResearchArtifactBudget, artifact_scope
    from app.services.selected_run_lifecycle import SelectedRunLedger
    from app.services.selected_source_context import freeze_registered_child
    from app.services.selected_source_plan import SelectedConsumerPolicy, SelectedRequestPlan, request_budget
    from app.services.selected_source_registration import capture_approved_markets, database_target
    from app.services.unified_run_artifacts import durable_json, sha256_bytes
    from app.services.unified_stock_acquisition import UNIVERSE

    # Automatic content identity for this run, not a reviewed-code allowlist or
    # a claim that the acquired data is current. The scheduler keeps its Git pin.
    initial_code_identity = runtime_code_identity()
    market = config.market
    diagnostic = one_shot_scope(market,one_shot_tag,config=config)
    consumer_policy = SelectedConsumerPolicy(us_night=getattr(config, 'us_night_policy', 'ORIGINAL_CURRENT_PROBE_ONLY'))
    sr5 = bool(one_shot_tag and one_shot_tag.startswith('us5-'))
    all_stage_retry = getattr(config, 'all_stage_timeout_retry', False)
    core_retry = getattr(config, 'core_timeout_retry_mode', None)
    subjects = (tuple(registered_subjects) if all_stage_retry else
        SR5_SUBJECTS if sr5 else US2_SUBJECTS if diagnostic else UNIVERSE[market])
    regular_source = uses_regular_source(config, one_shot_tag)
    caps = {} if regular_source else (SR5_CAPS if sr5 else US2_CAPS if diagnostic else LOCAL_CAPS[market])
    max_models = (_local_model_cap(config, one_shot_tag, subjects=subjects) if all_stage_retry
        else _local_model_cap(config, one_shot_tag))
    combined_retry = config.market_b2_timeout_retry
    if combined_retry:
        from app.services.canonical_monitoring_helpers import _batch_topology
        # A refusal-only forecast from the existing registered topology, not Source admission.
        # The actual frozen ModelPlan is checked again by the existing ledger/budget.
        batches=[r for r in _batch_topology() if r['market']==market]
        if sorted(t for r in batches for t in r['subjects'])!=sorted(subjects):
            raise ValueError('local_schedule_retry_forecast_topology_drift')
        ordinary=set(subjects)-({'SKHY'} if market=='us' else set())
        base=1+2*len(batches)+sum(bool(set(r['subjects']) & ordinary) for r in batches)+len(ordinary)
        required=base+1+len(ordinary)
        if max_models<required:
            raise ValueError('MODEL_RETRY_BUDGET_APPROVAL_REQUIRED:required='+str(required)+':approved='+str(max_models))
    kr_market_retry = bool(market=='kr' and config.kr_market_timeout_retry)
    if kr_market_retry and max_models < 19:
        raise ValueError('KR_MARKET_RETRY_BUDGET_APPROVAL_REQUIRED')
    retry_policy = (getattr(config, 'model_execution_policy', ALL_MODEL_STAGE_ONE_RETRY_V1) if all_stage_retry else B2_SR5_DIAGNOSTIC_V1 if sr5
        else B2_US2_DIAGNOSTIC_V1 if diagnostic else B2_PER_TICKER_ONE_RETRY_V1 if market=='us' or combined_retry else None)
    market_retry_cap=int(kr_market_retry or combined_retry)
    master = 'local-' + market + '-' + session
    if one_shot_tag is not None:
        master += '-once-' + one_shot_tag
    generation, execution = master+'-source', master+'-consumer'
    runtime = _local_model_runtime(execution)
    regular_night = regular_source
    night_run_root = regular_night_run_root(config, directory, one_shot_tag)
    settings = Settings(_env_file=config.settings_env_file, notification_dry_run=True,
        unified_snapshot_enabled=True, unified_snapshot_adapter_version='production-v1',
        unified_snapshot_runtime_contract='unified-query-time-snapshot-v2',
        unified_snapshot_live_delivery_authorized=False, data_dir=str(directory/'results'),
        us_price_structure_v3_enabled=True, kr_price_structure_v3_enabled=True)
    cache = kis_night_cache_path({'kr': night_run_root}, settings) if regular_night else None
    artifacts = ResearchArtifactBudget(roots=kis_night_artifact_roots(
        {directory:'source', directory/'results':'result', runtime:'scratch'}, cache))
    durable_json(directory/'model-runtime-preflight.json', dict(
        execution=execution, runtime_root=str(runtime), uid=runtime.stat().st_uid,
        runtime_state_retention='REMOVE_AFTER_WORKER_GROUP_EXIT',
        initial_code_identity=initial_code_identity,
        mode=stat.S_IMODE(runtime.stat().st_mode), git_markers=[],
        journal_path=str(runtime/'invocation-ledger'/execution/'events.jsonl'),
        artifact_roots={str(path):role for path, role in artifacts.roots.items()},
        max_models=max_models,market_timeout_retry_cap=market_retry_cap,b2_retry_policy=retry_policy,
        **(dict(core_timeout_retry_mode=core_retry) if core_retry else {}),
        before_registration_and_financial_HTTP=True), exclusive=True)
    source_config = ProductionSourceConfiguration.model_validate_json(config.source_configuration.read())
    binding = _local_model_binding(config)
    selection = resolve_model_selection(execution, binding, now=datetime.now(timezone.utc),
        configuration=getattr(config, 'model_selection', None), execution_profile=_local_execution_profile(config))
    durable_json(directory/'model-selection.json', selection.model_dump(mode='json'), exclusive=True)
    os.environ['KIWOOM_GLOBAL_LANE_REQUIRED'] = '1'
    endpoints = json.loads(config.endpoint_rules.read())
    required_providers = LOCAL_PROVIDERS[market]
    if regular_night:
        # Older US launch files still list the retired night-only KRX route.
        if market == 'us':
            endpoints.pop('krx_night_futures', None)
            required_providers = required_providers - {'krx_night_futures'}
        consumer_policy = SelectedConsumerPolicy(us_night=KIS_NIGHT_REST)
    if set(endpoints) != required_providers:
        raise ValueError('local_schedule_original_provider_scope_required')
    source_policy = POLICY
    if regular_night:
        from app.services.regular_kis_night import night_source_policy, regular_night_endpoints
        endpoints.update(regular_night_endpoints())
        source_policy = night_source_policy(POLICY)
    runtime_db_root = Path(config.settings_env_file).parent
    target, device, inode = database_target(settings, runtime_directory=runtime_db_root)
    if str(target) != source_config.database_path:
        raise ValueError('local_schedule_active_database_mismatch')
    lane = configured_lane()
    if lane is None:
        raise ValueError('local_schedule_existing_global_lane_required')
    # Read under the original lock; never recover/reset an unavailable Lane.
    with os.fdopen(lane._open(), 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lane._state()
    source_root = directory/'source'
    protocols = source_config.seal_protocols(source_root, market)
    native = inspect_native(source_config, source_root, settings_env_file=config.settings_env_file, settings=settings)
    credentials = credential_binding(settings, market, consumer_policy=consumer_policy)
    now = datetime.now(timezone.utc)
    children = {m: dict(generation=generation if m == market else master+'-reference',
        execution_generation=execution, subjects=list(subjects if all_stage_retry else UNIVERSE[m]))
        for m in ((market,) if all_stage_retry else ('us',) if market == 'us' else ('kr', 'us'))}
    approval = ledger = None
    owners = {}
    if effective_deadline is not None and (not one_shot_tag or effective_deadline <= now
            or effective_deadline > _one_shot_deadline(one_shot_tag, config)):
        raise ValueError('local_one_shot_effective_deadline_outside_window')
    try:
        approval = registration.record_backend_approval(registration.ApprovalDecision(
            event_id=master, approved=True, user_message_sha256=digest(config.model_dump(mode='json')),
            effective_at=now, expires_at=min(now+timedelta(hours=4, minutes=30),
                (effective_deadline or _one_shot_deadline(one_shot_tag, config))) if one_shot_tag else now+timedelta(hours=4,minutes=30),
            subjects=tuple(t for child in children.values() for t in child['subjects']),
            **(dict(routine_us_no_send_source_seconds=1800) if market == 'us' else {})))
        ledger = SelectedRunLedger(path=directory/'campaign.jsonl', approval=approval, master_id=master,
            children=children, provider_caps=caps, max_http=sum(caps.values()),
            **(dict(plan_http_market=market) if regular_source else {}),
            max_models=max_models, staged_markets=True,
            timeout_retry_cap=market_retry_cap, timeout_retry_market=market if combined_retry or all_stage_retry else 'kr' if kr_market_retry else 'us',
            b2_retry_policy=retry_policy, wallclock_seconds_max=16200,
            **(dict(analysis_topology=_local_analysis_topology(config),
                    execution_profile=_local_execution_profile(config).contract)
               if getattr(config, 'execution_profile', None) is not None else {}),
            **(dict(core_timeout_retry_mode=core_retry) if core_retry else {}),
            database_identity=dict(path=str(target), device=device, inode=inode),
            capture_max_private_export_bytes=64*1024**2,
            runtime_cap=dict(endpoints=endpoints, market_subjects={'us':[*MARKET_SYMBOLS,*(('000660',) if not diagnostic or 'SKHY' in subjects else ())], 'kr':[]},
                stop_on_first_external_failure=True,
                **(dict(optional_night='SELECTED_US_OPTIONAL_NIGHT_V1')
                   if market == 'us' and consumer_policy.us_night == US_NIGHT_OPTIONAL else {}),
                **(dict(optional_regular_kis_night=True) if regular_night else {}),
                **(dict(optional_news_429='SELECTED_US_OPTIONAL_NEWS_429_V1') if market == 'us' else {})))
        _, owners, _ = capture_approved_markets(settings=settings, runtime_directory=runtime_db_root,
            approval=approval, generations={market:generation}, policy=source_policy, ledger=ledger,
            enabled=True, monitoring_only=True, subject_limits={market:len(subjects)},
            priority_subjects={market:subjects}, **(dict(source_subjects={market:subjects}) if diagnostic else {}),
            **(dict(audit_path=directory/'registration-eligibility.json') if all_stage_retry else {}))
        _, receipt = registration._state(owners[market])
        if (receipt['calendar']['target'] != session
                or (not set(receipt['bindings']) <= set(subjects) if all_stage_retry
                    else set(receipt['bindings']) != set(subjects))):
            raise ValueError('local_schedule_completed_session_or_roster_drift')
        if all_stage_retry:
            subjects = tuple(sorted(receipt['bindings']))
        listing = json.loads((source_root/'static/kr-list-routing.json').read_bytes())['list'] if market == 'kr' else []
        official = json.loads((source_root/'static/official-security-identity.json').read_bytes())
        auxiliary = (dict(security=json.loads(config.auxiliary_issuer.read()), official_identity_sha256=digest(official))
            if market == 'us' and 'SKHY' in subjects and config.auxiliary_issuer else None)
        frozen, compiler, kis, private_seed = freeze_registered_child(registration_owner=owners[market],
            policy=source_policy, code_sha=config.code_commit, native=native, native_owner_root=source_config.native_owner_root,
            config_identities={p:digest(v) for p,v in credentials.items()},
            configured_kr_pages=settings.kiwoom_rest_max_pages, listing_rows=listing,
            kis_static_hashes={n:p.sha256 for n,p in source_config.kis_protocols.items()},
            completed_close_documentation=(dict(path='static/completed-close-documentation.json',
                sha256=source_config.completed_close.sha256) if market == 'us' else None),
            consumer_policy=consumer_policy, master_id=master,
            ohlcv_source_url=settings.ohlcv_base_url.rstrip('/')+'/ohlcv', run_ledger=ledger, enabled=True,
            include_kr_stock_flow=market == 'kr', kr_stock_chart_v3=market == 'kr',
            us_runtime_settings=settings if market == 'us' else None, issuer_auxiliary=auxiliary,
            enrich_financial_context=not one_shot_tag,
            **(dict(kis_night_settings=settings, kis_night_run_root=night_run_root) if regular_night else {}))
        plan = SelectedRequestPlan.model_validate(frozen['plan'])
        if regular_night and (plan.kis_night_rest or {}).get('cache_directory') != str(cache):
            raise KisNightCustodyError('KIS_NIGHT_FROZEN_CACHE_PATH_DRIFT', 'CACHE_ROOT')
        if market == 'kr':
            from app.services.selected_kis_sources import validate_plan, require_persisted_plan
            if kis is None or digest(kis) != plan.kis_plan_sha256 or validate_plan(kis) != plan.subjects:
                raise ValueError('local_schedule_kis_plan_binding_gap')
            durable_json(source_root/'kis-plan.json', kis, exclusive=True)
            require_persisted_plan(source_root, kis, plan)
        budget = request_budget({'plan':plan}, kis)
        if not regular_source and (budget['total'] > ledger.identity['max_http'] or any(
                n > caps.get(p, 0) for p,n in budget['providers'].items())):
            raise ValueError('local_schedule_frozen_plan_exceeds_original_caps')
        frozen.update(protocol_inputs=protocols, private_export_limit_bytes=64*1024**2,
            available_evidence_policy='FIELD_LOCAL_DATED_USE_V1',
            protected_input_hashes={str(p.relative_to(source_root)):sha256_bytes(p.read_bytes())
                for p in (source_root/'static').rglob('*') if p.is_file()})
        durable_json(source_root/'production-frozen-source-plan.json', frozen, exclusive=True)
        ledger.bind_source_plan(market, plan, **(dict(kis_plan=kis) if regular_source else {}))
        if diagnostic:
            financial_subjects=set(subjects)|({'000660'} if auxiliary else set())
            if (tuple(plan.subjects)!=subjects or tuple(compiler['stock'].subjects)!=subjects
                    or set(frozen['candidate']['financial_plans'])!=financial_subjects
                    or {d.subject for d in plan.descriptors if d.consumer_role.startswith('events:')}!=set(subjects)):
                raise ValueError('local_diagnostic_frozen_scope_before_HTTP')
            durable_json(directory/('us5-before-http.json' if sr5 else 'us2-before-http.json'),dict(subjects=list(subjects),
                stock_plan_sha256=digest(frozen['stock_plan']),request_plan_sha256=plan.plan_sha256,
                financial_subjects=sorted(frozen['candidate']['financial_plans']),
                actual_plan_budget=budget,defensive_caps=caps,max_HTTP=sum(caps.values()),
                expected_base_model_slots=11 if sr5 else 6,
                expected_B2_subjects=[t for t in subjects if not sr5 or t!='SKHY'],max_models=max_models,
                financial_HTTP_before_this_receipt=0),exclusive=True)
        source = dict(registration_owner=owners[market], run_ledger=ledger, root=source_root,
            frozen=frozen, compiler=compiler, kis_plan=kis, credentials=credentials, policy=source_policy,
            deadline=time.monotonic()+min(1800 if market == 'us' else 600,
                max(0, (effective_deadline-datetime.now(timezone.utc)).total_seconds())
                if effective_deadline is not None else 1800 if market == 'us' else 600),
            execution_generation=execution, mixed_limitations=market == 'us', native_settings=settings)
        model = dict(binding=binding, runtime_root=runtime,
            journal_path=runtime/'invocation-ledger'/execution/'events.jsonl', run_ledger=ledger,
            approved_max_invocations=ledger.identity['max_models'],
            timeout_retry_cap=market_retry_cap,
            b2_retry_policy=retry_policy,
            artifact_budget=artifacts)
        with artifact_scope(artifacts):
            return await run_registered(settings, source=source, model=model, mode='LIVE_NO_SEND',
                record_market_terminal=True,
                initial_code_identity=initial_code_identity,
                regular_report_run_root=regular_report_comparison_root(config, one_shot_tag),
                **(dict(configured_us_one_shot=config.one_shot)
                   if market == 'us' and getattr(config, 'one_shot', None) and one_shot_tag == config.one_shot.tag else {}),
                **(dict(routine_us_no_send_source_seconds=1800) if market == 'us' else {}))
    except BaseException as exc:
        _record_local_failure(directory, exc, config=config, session=session,
            generation=generation, before_owner_cleanup=True)
        raise
    finally:
        for owner in owners.values():
            registration.revoke_prospective_owner(owner)
        if ledger is not None and ledger.state()['state'] not in {'STOPPED_NO_SEND', 'RENDERED_NO_SEND'}:
            ledger.stop('LOCAL_SCHEDULE_CYCLE_CLOSED_NO_REPLAY')
        if approval is not None:
            registration.revoke_approval(approval)
        for values in credentials.values():
            values.clear()
        try:
            runtime.rmdir()
        except OSError:
            pass  # Retain prompt/output/receipts; each finished worker retires its own CLI state.


def latest_one_shot_us_session(now, *, one_shot_tag=None, config=None):
    from app.services.market_session import us_market_session, _exchange_session_close, NEW_YORK, is_exchange_session_date
    from app.services.unified_market_run import target_session

    if getattr(config, 'one_shot', None) is not None:
        one_shot_scope('us', one_shot_tag, config=config)
    window = _us_full_one_shot_window(one_shot_tag, config)
    if window:
        local_date = window[0].astimezone(KST).date().isoformat()
        # Preserve the closed Nov21 audit windows; new slots use the official calendar.
        if getattr(config, 'one_shot', None) is not None:
            target = config.one_shot.target_session.isoformat()
            planned = us_market_session(window[0]).latest_completed_regular_session_date
            if planned.isoformat() != target:
                return None
        elif local_date == '2026-11-21':
            target = '2026-11-20'
        else:
            expected = target_session('us', window[0])
            if expected is None:
                return None
            target = expected.isoformat()
    else:
        local_date, target = '2026-11-20', '2026-11-19'
    if now.utcoffset() is None or now.astimezone(KST).date().isoformat() != local_date:
        return None
    session = us_market_session(now).latest_completed_regular_session_date
    close = _exchange_session_close('XNYS', session, NEW_YORK)
    if session.isoformat() != target or not is_exchange_session_date('XNYS', session) or close is None or close > now:
        return None
    return session


def latest_one_shot_session(market,now, *, one_shot_tag=None, config=None):
    if market=='us':
        return latest_one_shot_us_session(now, one_shot_tag=one_shot_tag, config=config)
    if market == 'kr' and getattr(config, 'one_shot', None) is not None:
        from app.services.unified_market_run import target_session
        one_shot_scope(market, one_shot_tag, config=config)
        start, _ = _us_full_one_shot_window(one_shot_tag, config)
        if now.utcoffset() is None or now.astimezone(KST).date() != start.date():
            return None
        target = config.one_shot.target_session
        return target if target_session('kr', start) == target_session('kr', now) == target else None
    if market=='kr' and one_shot_tag in (KR_RECOVERY_20261123_TAG, KR_C42_20261123_TAG):
        from app.services.unified_market_run import target_session
        if now.utcoffset() is None or now.astimezone(KST).date().isoformat()!='2026-11-23':
            return None
        session=target_session('kr',now)
        return session if session is not None and session.isoformat()=='2026-11-23' else None
    from app.services.market_session import korea_market_session, _exchange_session_close, SEOUL, is_exchange_session_date
    if now.utcoffset() is None or now.astimezone(KST).date().isoformat()!='2026-11-20':
        return None
    session=korea_market_session(now).latest_completed_regular_session_date
    close=_exchange_session_close('XKRX',session,SEOUL)
    return session if (session.isoformat()=='2026-11-20' and is_exchange_session_date('XKRX',session)
        and close is not None and close<=now) else None


async def _deliver_completed_local_report(directory, *, market, session, notifier=None):
    """Consume a scheduled terminal, never an isolated render or QC result."""
    from app.services.analysis_topology import INTEGRATED, INTEGRATED_CONTRACT, research_stages
    from app.services.investor_report_integration import verify_terminal_report
    from app.services.production_delivery import ProductionDelivery, destination_fingerprint
    from app.services.research_artifact_budget import plain_path
    from app.services.research_no_send_run import TERMINAL
    from app.services.unified_run_artifacts import load_json
    from app.services.unified_runtime_v2 import StageResultV2

    if market not in ('kr', 'us') or directory.name != f'{market}-{session}':
        raise ValueError('regular_report_schedule_path_mismatch')
    generation = f'local-{directory.name}-consumer'
    cycle = directory / 'results' / 'unified-snapshot-runs' / generation
    intent = load_json(plain_path(directory / 'intent.json'))
    terminal = load_json(plain_path(directory / 'terminal.json'))
    child = load_json(plain_path(cycle / 'terminal.json'))
    binding = child['child_binding']
    receipt = child['investor_report']
    messages = child['messages']
    stages = child['stage_receipts']
    if (intent.get('basis') != LOCAL_BASIS or intent.get('one_shot_tag') is not None
            or intent.get('market') != market or intent.get('session') != session
            or intent.get('normal_messages_sent') is not False
            or child.get('status') != TERMINAL or child.get('unissued')
            or child.get('normal_messages_sent') is not False
            or child.get('failure_notifications_sent') is not False
            or any(terminal.get(key) != value for key, value in child.items())
            or load_json(plain_path(cycle / 'intent.json'))['child_binding'] != binding
            or binding.get('market') != market or binding.get('run_id') != generation
            or binding.get('source_generation') != f'local-{directory.name}-source'
            or binding.get('analysis_topology') != INTEGRATED
            or binding.get('include_summary') is not True
            or [row['stage'] for row in stages] != list(research_stages(INTEGRATED))
            or any(row['status'] != 'PASS' for row in stages)
            or digest(messages) != child['messages_sha256']
            or sorted(row['message_id'] for row in messages) != sorted(binding['message_ids'])
            or any(row.get('generation_id') != generation or row.get('NO_SEND') is not True for row in messages)
            or (receipt.get('kind'), receipt.get('market'), receipt.get('generation')) != ('regular', market, generation)):
        raise ValueError('regular_report_completed_terminal_binding_required')
    render = load_json(plain_path(cycle / 'render' / 'response.json'))
    response = StageResultV2.model_validate(render)
    if (response.runtime_contract != INTEGRATED_CONTRACT
            or response.stage != 'RENDER' or response.status != 'PASS'
            or response.generation_id != generation or response.run_id != generation
            or digest(render) != stages[-1]['response_sha256'] or response.output['messages'] != messages):
        raise ValueError('regular_report_render_binding_changed')
    verify_terminal_report(cycle, child, response.output, messages)

    dry_run = notifier is None
    fingerprint = digest('local-scheduled-regular-report-no-send')
    if not dry_run:
        from app.services.production_runtime_preflight import verify_production_delivery_authority
        settings = notifier.settings
        verify_production_delivery_authority(settings)
        fingerprint = destination_fingerprint(recipient=settings.telegram_chat_id, token=settings.telegram_bot_token)
        if (intent.get('report_delivery_mode') != LIVE_REPORT_SEND
                or intent.get('report_destination_fingerprint') != fingerprint):
            raise ValueError('regular_report_live_intent_or_destination_mismatch')
    delivery = ProductionDelivery(root=plain_path(directory / 'report-delivery'), fingerprint=fingerprint,
        dry_run=dry_run, live_authorized=not dry_run, notifier=notifier)
    from app.services.production_delivery import ReportTelegramFailure, record_channel_status
    try:
        result = await delivery.deliver_report(run_id=generation, generation_id=generation,
            bundle_root=cycle / 'render' / 'investor-report', receipt=receipt, canonical_messages=messages,
            single_brief=not dry_run, capture_transport_failure=not dry_run)
    except ReportTelegramFailure as exc:
        if dry_run:
            raise
        result = dict(telegram_failure=exc.detail)
    if not dry_run:
        from app.services.gmail_report_delivery import optional_gmail_report
        result['gmail_delivery'] = await optional_gmail_report(root=directory/'gmail-delivery',
            run_id=generation, generation_id=generation, bundle_root=cycle/'render'/'investor-report',
            receipt=receipt, canonical_messages=messages, settings=notifier.settings, live_report=True)
        record_channel_status(directory, result.get('telegram_failure') or dict(status='COMPLETE'),
                              result['gmail_delivery'])
    return result


async def run_local_scheduled(configuration, market, *, now=None, one_shot_tag=None):
    """One market/session through original ports. This function installs nothing."""
    from app.services.unified_market_run import target_session
    from app.services.unified_run_artifacts import durable_json

    config = read_local_configuration(configuration, market)
    if not config.enabled:
        return dict(status='DISABLED', basis=LOCAL_BASIS, normal_messages_sent=False)
    live_report = config.mode == LIVE_REPORT_SEND
    if live_report and (one_shot_tag is not None or now is not None):
        raise ValueError('local_live_report_requires_natural_integrated_schedule')
    max_models = _local_model_cap(config, one_shot_tag)
    now = now or datetime.now(KST)
    if now.utcoffset() is None:
        raise ValueError('local_schedule_timezone_required')
    window = None
    if one_shot_tag is not None:
        diagnostic=one_shot_scope(market,one_shot_tag,config=config)
        window = _us_full_one_shot_window(one_shot_tag, config)
        local_date = ('2026-11-23' if market=='kr' and one_shot_tag in (KR_RECOVERY_20261123_TAG, KR_C42_20261123_TAG)
            else window[0].date().isoformat() if window else '2026-11-20')
        if now.astimezone(KST).date().isoformat() != local_date:
            return dict(status='NO_RUN', reason='ONE_SHOT_DATE_CLOSED', normal_messages_sent=False)
        if window and not window[0] <= now < window[1]:
            return dict(status='NO_RUN', reason='ONE_SHOT_SLOT_CLOSED', normal_messages_sent=False)
        if one_shot_tag==KR_C42_20261123_TAG and now+timedelta(seconds=16200)>_one_shot_deadline(one_shot_tag):
            return dict(status='NO_RUN',reason='ONE_SHOT_FULL_CAMPAIGN_WINDOW_CLOSED',normal_messages_sent=False)
    else:
        diagnostic=False
        if market == 'us':
            from app.services.monitoring_schedule import natural_us_regular_window
            if not natural_us_regular_window(now):
                return dict(status='NO_RUN', reason='US_REGULAR_OTHER_CLOCK_SLOT', normal_messages_sent=False)
    sr5=bool(one_shot_tag and one_shot_tag.startswith('us5-'))
    session = latest_one_shot_session(market,now,one_shot_tag=one_shot_tag,config=config) if one_shot_tag is not None else target_session(market, now)
    if session is None:
        return dict(status='NO_RUN', reason='SESSION_NOT_COMPLETED_OR_CLOSED', normal_messages_sent=False)
    expected_fixed = ('2026-11-23' if market == 'kr' and one_shot_tag in (KR_RECOVERY_20261123_TAG, KR_C42_20261123_TAG)
        else '2026-11-19' if market == 'us' else '2026-11-20')
    if one_shot_tag is not None and window is None and session.isoformat() != expected_fixed:
        return dict(status='NO_RUN', reason='ONE_SHOT_SESSION_MISMATCH', normal_messages_sent=False)
    head = _verify_local_code_pin(config)
    os.umask(0o077)
    relative = Path(market+'-'+session.isoformat()) if one_shot_tag is None else Path('one-shot')/local_date/one_shot_tag
    directory = _absolute_local_path(str(Path(config.run_root)/relative))
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    locks = ExitStack()
    try:
        shared_lease_fd = locks.enter_context(_local_lock(config.shared_lease_path, existing=True))
        locks.enter_context(_local_lock(directory/'cycle.lock'))
    except BlockingIOError:
        locks.close()
        return dict(status='NO_RUN', reason='NO_RUN_LOCK_BUSY' if window or one_shot_tag==KR_C42_20261123_TAG else 'EXISTING_SHARED_OR_SESSION_LOCK_BUSY', normal_messages_sent=False)
    except BaseException:
        locks.close()
        raise
    def publish_view():
        # Never put the optional inventory reader on the critical path
        # to the financial run or to the scheduled notification.
        try:
            from app.services.monitoring_regular_projection import publish
            if not one_shot_tag or re.fullmatch(rf'{market}-[0-9]{{8}}-[a-z0-9]{{8}}', one_shot_tag):
                publish(config.run_root, market, session)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning('monitoring_view_unavailable %s %s %s',
                                                market, session, type(exc).__name__)

    with ExitStack() as finished, locks:
        # Same durable intent/terminal conventions as the canonical cycle.
        # Any interrupted/failed attempt is consumed, not a retry invitation.
        if any((directory/name).exists() for name in ('intent.json', 'terminal.json', 'campaign.jsonl', 'STOP')):
            return dict(status='NO_RUN', reason='SESSION_ALREADY_CONSUMED', normal_messages_sent=False)
        fingerprint = scheduled_report_destination(config)[1] if live_report else None
        registered_subjects = None
        if getattr(config,'all_stage_timeout_retry',False):
            registered_subjects = _local_monitoring_subjects(config)
            if not registered_subjects:
                return dict(status='NO_RUN',reason='NO_ACTIVE_MONITORING_SUBJECTS',normal_messages_sent=False)
            max_models = _local_model_cap(config,one_shot_tag,subjects=registered_subjects)
        effective_deadline = None
        window_receipt = None
        slot = config.one_shot
        if one_shot_tag and slot is not None and slot.deadline_at is not None:
            # Reuse the existing descriptor inheritance already supported by
            # the model worker and CLI. A surviving local worker must retain
            # this same lease if cancellation outlives the parent's cleanup.
            from app.services.exact_research_lease import inherited_schedule_lease
            locks.enter_context(inherited_schedule_lease(shared_lease_fd, config.shared_lease_path))
            # Inside the existing TM shared lease, before either intent or
            # any Source/model authority. Read actual installed schedule.
            from app.services.one_shot_window import observe_boundary, effective_window
            started = datetime.now(KST)
            if not window[0] <= started < window[1]:
                return dict(status='NO_RUN', reason='ONE_SHOT_SLOT_CLOSED', normal_messages_sent=False)
            schedule = observe_boundary(json.loads(slot.schedule_binding.read()), started, slot.deadline_at,
                shared_lease=config.shared_lease_path)
            effective_deadline = effective_window(scheduled=slot.scheduled_at, requested=slot.deadline_at,
                observed=schedule, now=datetime.now(KST), market=market,
                model_seconds=_local_execution_profile(config).timeout_seconds)
            window_receipt = dict(schedule=schedule, effective_deadline=effective_deadline.isoformat(),
                cleanup_seconds=30, max_seconds=16200)
        if one_shot_tag:
            once_intent = directory.parent/(one_shot_tag+'.intent.json' if window or one_shot_tag==KR_C42_20261123_TAG else 'intent.json')
            if once_intent.exists():
                return dict(status='NO_RUN', reason='ONE_SHOT_ALREADY_CONSUMED', normal_messages_sent=False)
            durable_json(once_intent, dict(one_shot_tag=one_shot_tag, session=session.isoformat(),
                date=local_date, code_commit=head, normal_messages_sent=False,
                **(dict(shortened_window=window_receipt) if window_receipt is not None else {})), exclusive=True)
        durable_json(directory/'intent.json', dict(basis=LOCAL_BASIS, market=market,
            session=session.isoformat(), code_commit=head, configuration_sha256=digest(config.model_dump(mode='json')),
            consent_basis='LOCAL_USER_MANAGED_CONFIGURATION_NOT_EXTERNAL_OR_DAILY_HUMAN_SIGNATURE',
            **(dict(shortened_window=window_receipt) if window_receipt is not None else {}),
            source_seconds=1800 if market == 'us' else 600, model_per_call_seconds=_local_execution_profile(config).timeout_seconds,
            **(dict(model_execution_policy=config.model_execution_policy, model_inter_call_seconds=15,
                    model_maximum_attempts_per_context=3)
               if config.model_execution_policy == ALL_MODEL_STAGE_TWO_RETRY_V2 else {}),
            **(dict(max_http=sum((SR5_CAPS if sr5 else US2_CAPS if diagnostic else LOCAL_CAPS[market]).values()))
               if not uses_regular_source(config, one_shot_tag)
               else dict(max_http=None, max_http_basis='PENDING_FROZEN_SOURCE_PLAN')),
            max_models=max_models,
            market_timeout_retry_cap=int(config.market_b2_timeout_retry or market=='kr' and config.kr_market_timeout_retry),
            b2_retry_policy=(getattr(config, 'model_execution_policy', ALL_MODEL_STAGE_ONE_RETRY_V1) if getattr(config,'all_stage_timeout_retry',False)
                else B2_SR5_DIAGNOSTIC_V1 if sr5 else B2_US2_DIAGNOSTIC_V1 if diagnostic
                else B2_PER_TICKER_ONE_RETRY_V1 if market == 'us' or config.market_b2_timeout_retry else None),
            **(dict(core_timeout_retry_mode=config.core_timeout_retry_mode)
               if getattr(config,'core_timeout_retry_mode',None) else {}),
            **(dict(roster_subject_count=len(registered_subjects), model_cap_basis=(
                    'CURRENT_ROSTER_UPPER_BOUND_THEN_FROZEN_CORE_SINGLETON_PLAN'
                    if getattr(config,'core_timeout_retry_mode',None) else 'CURRENT_ROSTER_UPPER_BOUND_THEN_TWICE_ACTUAL_PLAN'))
               if registered_subjects is not None else {}),
            normal_messages_sent=False,
            **(dict(report_delivery_mode=LIVE_REPORT_SEND, report_destination_fingerprint=fingerprint)
               if live_report else {}),
            **(dict(us_night_policy=config.us_night_policy)
               if config.us_night_policy != 'ORIGINAL_CURRENT_PROBE_ONLY' else {}),
            **(dict(one_shot_tag=one_shot_tag,one_shot_date=local_date) if one_shot_tag else {})), exclusive=True)
        try:
            remaining=((effective_deadline or _one_shot_deadline(one_shot_tag, config))-datetime.now(KST)).total_seconds() if one_shot_tag else 16200
            async with asyncio.timeout(min(16200,remaining)):
                result = await _local_registered_cycle(config, directory, session.isoformat(),
                    **(dict(one_shot_tag=one_shot_tag) if one_shot_tag else {}),
                    **(dict(effective_deadline=effective_deadline) if effective_deadline is not None else {}),
                    **(dict(registered_subjects=registered_subjects) if registered_subjects is not None else {}))
        except BaseException as exc:
            _record_local_failure(directory, exc, config=config, session=session.isoformat())
            failure = dict(status='STOPPED_NO_SEND', error_type=type(exc).__name__, normal_messages_sent=False)
            if one_shot_tag is None and isinstance(exc, Exception):
                # The optional identity reference cannot turn a failed run into a
                # completed Source, issue a decision, or replace the original error.
                try:
                    from app.services.preopen_backfill import failed_identity_reference
                    reference = failed_identity_reference(directory, market, session, head)
                    if reference:
                        failure.update(opening_identity=reference, failure_notifications_sent=False,
                                       completed_at=datetime.now(timezone.utc).isoformat())
                except Exception as diagnostic:
                    failure['opening_identity_unavailable'] = type(diagnostic).__name__
            durable_json(directory/'terminal.json', failure, exclusive=True)
            finished.callback(publish_view)
            raise
        durable_json(directory/'terminal.json', result, exclusive=True)
    try:
        # Transmitting never owns the Source/model lease or mutates the analysis terminal.
        from app.services.research_no_send_run import TERMINAL
        if one_shot_tag is None and result.get('status') == TERMINAL and result.get('investor_report') is not None:
            try:
                notifier = scheduled_report_notifier(config, expected_fingerprint=fingerprint) if live_report else None
                delivery = await _deliver_completed_local_report(directory, market=market, session=session.isoformat(),
                                                                notifier=notifier)
            except Exception as exc:
                failure = dict(status='REPORT_DELIVERY_FAILED_NO_AUTOMATIC_RETRY', error_type=type(exc).__name__,
                               normal_messages_sent=None if live_report else False)
                durable_json(directory/'report-delivery-failure.json', failure, exclusive=True)
                if live_report:
                    return dict(result, report_delivery=failure)
            else:
                if live_report and 'telegram_failure' in delivery:
                    failure = delivery['telegram_failure']
                    durable_json(directory/'report-delivery-failure.json', failure, exclusive=True)
                    return dict(result, report_delivery=failure, gmail_delivery=delivery['gmail_delivery'])
                if live_report:
                    return dict(result, report_delivery=dict(status='COMPLETE', normal_messages_sent=True,
                                                            physical_count=delivery['physical_count']),
                                gmail_delivery=delivery['gmail_delivery'])
        elif live_report:
            return dict(result, report_delivery=dict(status='REPORT_DELIVERY_NOT_ELIGIBLE',
                                                    normal_messages_sent=False))
        return result
    finally:
        publish_view()


class UnqualifiedAdapter:
    async def policy(self, market, session, run_id):
        raise RuntimeError("unified_production_adapter_not_qualified")

    async def collect(self, request, directory):
        raise RuntimeError("unified_production_adapter_not_qualified")

    async def stage(self, request, directory):
        raise RuntimeError("unified_production_adapter_not_qualified")

    async def notify_failure(self, payload):
        from app.services.notification_service import TelegramNotifier

        # Existing production recipient contract. No recipient literal or investment AI.
        text = "[MONITORING OPERATIONAL FAILURE]\n" + "\n".join(
            f"{key}: {value}" for key, value in payload.items() if key != "kind")
        result = await TelegramNotifier().send({"text": text, "use_llm": False})
        return {"status": result}


def load_adapter(settings, **prepared):
    if settings.unified_snapshot_adapter_version == "production-v1":
        from app.services.production_adapter_factory import build_production_adapter
        return build_production_adapter(settings, **prepared)
    if prepared:
        raise ValueError('prepared_cycle_production_registry_required')
    return UnqualifiedAdapter()


def build_engine(settings, adapter, *, repo_commit, adapter_fingerprint, clock=None):
    config = RunConfiguration(
        root=Path(settings.data_dir) / "unified-snapshot-runs",
        debug_destination=(Path(settings.unified_snapshot_debug_destination)
                           if settings.unified_snapshot_debug_destination else None),
        repo_commit=repo_commit, scheduler_identity="unified-runtime",
        adapter_fingerprint=adapter_fingerprint,
        runtime_contract=settings.unified_snapshot_runtime_contract,
        stage_timeout_seconds=600 if settings.unified_snapshot_runtime_contract.endswith("-v2") else 1200,
        collection_timeout_seconds=600 if settings.unified_snapshot_runtime_contract.endswith("-v2") else 1200,
        secrets=tuple(value.get_secret_value() if hasattr(value, "get_secret_value") else str(value)
                      for key, value in settings.model_dump().items() if value and SECRET_KEY.search(key)),
    )
    return UnifiedMarketRun(config, adapter, clock=clock)


async def run_selected(market, engine, day):
    results = []
    for selected in ("us", "kr") if market == "all" else (market,):
        results.append(await engine.run(selected, day))
    return results


async def run_registered(settings, *, source, model=None, mode='SOURCE_ONLY', clock=None,
                         manual_source_seconds=None, routine_us_no_send_source_seconds=None,
                         record_market_terminal=False, initial_code_identity=None, configured_us_one_shot=None,
                         regular_report_run_root=None):
    """Explicit registered cycle for manual and future scheduler callers.

    Callers supply the original approval/Owner/ledger and already frozen plan;
    neither settings nor this entry issues permissions or installs a trigger.
    """
    from app.services.production_source_backend import CanonicalProductionSourceBackend, runtime_code_identity
    from app.services.unified_snapshot_contract import digest

    if mode not in {'SOURCE_ONLY', 'LIVE_NO_SEND'} or mode == 'SOURCE_ONLY' and model is not None:
        raise ValueError('registered_cycle_source_only_or_explicit_no_send_required')
    if mode == 'LIVE_NO_SEND' and (not model or model.get('run_ledger') is not source.get('run_ledger')):
        raise ValueError('registered_cycle_same_source_model_ledger_required')
    if type(record_market_terminal) is not bool or record_market_terminal and mode != 'LIVE_NO_SEND':
        raise ValueError('registered_market_terminal_requires_no_send')
    if manual_source_seconds is not None and mode != 'LIVE_NO_SEND':
        raise ValueError('registered_manual_source_budget_requires_no_send')
    if manual_source_seconds is not None and routine_us_no_send_source_seconds is not None:
        raise ValueError('registered_manual_and_routine_source_budget_exclusive')
    if {'manual_source_seconds', 'manual_no_send', 'routine_us_no_send_source_seconds'} & source.keys():
        raise ValueError('registered_manual_source_budget_requires_explicit_entry_argument')
    options = {} if manual_source_seconds is None else dict(
        manual_no_send=True, manual_source_seconds=manual_source_seconds)
    if routine_us_no_send_source_seconds is not None:
        options['routine_us_no_send_source_seconds'] = routine_us_no_send_source_seconds
    # Local scheduling freezes this before registration; other callers freeze
    # here. Neither value reviews code nor establishes source freshness.
    current_code_identity = runtime_code_identity()
    if initial_code_identity is None:
        initial_code_identity = current_code_identity
    if current_code_identity != initial_code_identity:
        raise ValueError('registered_runtime_code_changed')
    if configured_us_one_shot is not None:
        from app.services.unified_market_run import prepared_session_for_day
        slot = configured_us_one_shot
        if type(slot) is not LocalUsOneShot or not slot.tag.startswith('us-') or mode != 'LIVE_NO_SEND':
            raise ValueError('configured_us_one_shot_requires_prepared_no_send')
        frozen = source['frozen']
        target = slot.target_session
        cutoff = datetime.fromisoformat(frozen['frozen_at'])
        master = f'local-us-{target}-once-{slot.tag}'
        if (frozen['selected_market'] != 'us' or frozen['master_id'] != master
                or source['run_ledger'].identity['master_id'] != master
                or frozen['generation_id'] != master+'-source' or source['execution_generation'] != master+'-consumer'
                or frozen['sessions'] != {'us':target.isoformat()} or cutoff < slot.scheduled_at):
            raise ValueError('configured_us_one_shot_frozen_source_mismatch')
        # Reject a closed-date disagreement before the first physical request.
        prepared_session_for_day('us', cutoff.astimezone(KST).date(), cutoff=cutoff, configured_us_session=target)
    child, proof = await CanonicalProductionSourceBackend.prepare_registered(settings=settings, **source, **options)
    failed = False
    try:
        if runtime_code_identity() != initial_code_identity:
            raise ValueError('registered_runtime_code_changed')
        child.verify()
        if mode == 'SOURCE_ONLY':
            return dict(status='SOURCE_ADMISSION_PASS', market=child.market,
                model_plan_sha256=child.plan.sha256, model_slots=len(child.plan.slots),
                source_acceptance_sha256=digest(child.owner.acceptance()), normal_messages_sent=False)
        model_options = dict(model)
        if model_options.get('b2_retry_policy') in ALL_STAGE_POLICIES:
            # Source limitations can remove B/B2 slots; never dispatch against the roster forecast.
            from app.services.model_timeout_retry import b2_retry_binding

            model_options['approved_max_invocations'] = b2_retry_binding(
                child.plan, model_options['b2_retry_policy'])['maximum']
        model_options.setdefault('approved_plan_sha256', child.plan.sha256)
        adapter = load_adapter(settings, child=child, clock=clock, **model_options)
        if record_market_terminal and regular_report_run_root is not None:
            adapter.regular_report_run_root = regular_report_run_root
        source['run_ledger'].bind_model_plan(child)
        engine = build_engine(settings, adapter, repo_commit=source['frozen']['stock_plan']['implementation_sha'],
            adapter_fingerprint=digest(child.binding()), clock=clock)
        result = await engine.run(child.market, datetime.fromisoformat(child.plan.cohort.cutoff).astimezone(KST).date(),
            **(dict(configured_us_one_shot=configured_us_one_shot) if configured_us_one_shot is not None else {}))
        failed = result.get('status') == 'FAILED_NO_SEND'
        if not failed and runtime_code_identity() != initial_code_identity:
            raise ValueError('registered_runtime_code_changed')
        if record_market_terminal:
            ledger = source['run_ledger']
            if getattr(ledger, 'identity', {}).get('plan_http_market') == child.market:
                if child.market == 'kr' and proof.get('kr_multiple_observations_sha256'):
                    result['kr_multiple_observations_sha256'] = proof['kr_multiple_observations_sha256']
                state = ledger.state()
                budget = state['runtime']['http_budget']
                result['source_http'] = dict(request_plan_sha256=state['plans'][child.market], max_http=budget['total'],
                    provider_caps=budget['providers'], attempted=state['http_total'], providers=state['http'])
            if result.get('status') == 'FAILED_NO_SEND':
                try:
                    source['run_ledger'].stop(result.get('first_failure', {}).get('code', 'RESEARCH_STAGE_FAILED'))
                except Exception as exc:
                    result.setdefault('ledger_failure', UnifiedMarketRun._error(exc))
                return result
            source['run_ledger'].rendered_market(child, result)
        return result
    except BaseException:
        failed = True
        raise
    finally:
        try:
            child.owner.close()
        except BaseException:
            if not failed:
                raise
            # Keep the original STOP when retiring a failed child also fails.


async def main():
    parser = argparse.ArgumentParser(description="Run one immutable market snapshot cycle")
    parser.add_argument("--market", choices=("us", "kr", "all"), required=True)
    parser.add_argument('--local-scheduled', action='store_true')
    parser.add_argument('--configuration')
    parser.add_argument('--one-shot-tag')
    args = parser.parse_args()
    if args.local_scheduled:
        try:
            if not args.configuration or args.market == 'all':
                raise ValueError('local_schedule_one_market_configuration_required')
            result = await run_local_scheduled(args.configuration, args.market, one_shot_tag=args.one_shot_tag)
            print(json.dumps({k:result[k] for k in ('status', 'reason', 'normal_messages_sent', 'report_delivery')
                              if k in result}))
            return
        except Exception as exc:
            print(json.dumps(dict(status='STOPPED_NO_SEND', error_type=type(exc).__name__, normal_messages_sent=False)))
            raise SystemExit(1)
    if args.configuration:
        parser.error('--configuration requires --local-scheduled')
    if args.one_shot_tag:
        parser.error('--one-shot-tag requires --local-scheduled')
    settings = get_settings()
    if not settings.unified_snapshot_enabled:
        print(json.dumps({"status": "DISABLED", "mutations": 0}))
        return
    adapter = load_adapter(settings)
    engine = build_engine(settings, adapter, repo_commit=getattr(adapter, "repository_commit", "UNQUALIFIED"),
                          adapter_fingerprint=getattr(adapter, "adapter_fingerprint", "UNQUALIFIED"))
    result = await run_selected(args.market, engine,
                                datetime.now(KST).date())
    print(json.dumps([{"run_id": r["run_id"], "status": r["status"]} for r in result]))
    if any(r["status"] == "FAILED" for r in result):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
