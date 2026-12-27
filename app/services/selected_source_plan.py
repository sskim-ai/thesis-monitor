"""Explicit selected research Source scope; legacy Full22 plans remain unchanged.

Compilation freezes requests, not credentials or financial eligibility. A live
registration Owner and original native metadata are required before dispatch.
"""
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_serializer, model_validator

from app.macro.providers.eia import EIA_SERIES
from app.macro.providers.fred import FRED_SERIES
from app.macro.providers.market import MARKET_SYMBOLS
from app.services.bounded_financial_acquisition import make_plan
from app.services.security_identity_service import is_foreign_us_reporting_direct_share
from app.services.exact_research_admission import PURPOSE as EXACT_RESEARCH
from app.services.kiwoom_kr_market_context_service import kiwoom_market_reads
from app.services.market_session import korea_market_session, us_market_session
from app.services.scoped_source_plan import ScopedStockRead
from app.services.sealed_fresh_dispatch import RequestPlan
from app.services.unified_snapshot_contract import ContractModel, digest
from app.services.unified_stock_acquisition import ROLES, stock_read_fields

SCOPE = 'SELECTED_ORIGINAL_RESEARCH_V1'
STOCK_CONTRACT = 'selected-original-stock-plan-v1'
WIRE_CONTRACT = 'selected-original-source-request-plan-v1'
COUNTS = dict(adjusted_daily=1000,adjusted_weekly=700,adjusted_monthly=300,unadjusted_weekly_valuation=700)
# Preserve the legacy sealed plan shape. New production requests allow a latest
# incomplete month plus 300 completed months and five comparison rows. The
# provider still owns pagination, normalization and all indicator math.
CURRENT_COUNTS = dict(COUNTS, adjusted_monthly=306)

def selected_count_profile(reads):
    return any(all(r.count == profile.get(r.role) for r in reads)
               for profile in (COUNTS, CURRENT_COUNTS))
US_NIGHT_EXCLUDED = 'EXCLUDED_BEFORE_COLLECTION'
US_NIGHT_OPTIONAL = 'OPTIONAL_CURRENT_PROBE'
KIS_NIGHT_REST = 'KIS_KR_NIGHT_REST_V1'
UsNightPolicy = Literal['ORIGINAL_CURRENT_PROBE_ONLY', 'EXCLUDED_BEFORE_COLLECTION', 'OPTIONAL_CURRENT_PROBE',
                        'KIS_KR_NIGHT_REST_V1']


class SelectedConsumerPolicy(ContractModel):
    contract: Literal['selected-required-consumer-policy-v1'] = 'selected-required-consumer-policy-v1'
    kr_investor_detail: Literal['OPTIONAL_NOT_CAPTURED'] = 'OPTIONAL_NOT_CAPTURED'
    us_night: UsNightPolicy = 'ORIGINAL_CURRENT_PROBE_ONLY'
    kr_night: Literal['NOT_CONSUMED'] = 'NOT_CONSUMED'


def excluded_night_receipt(run_id):
    """An explicit omitted input, with no price or provider-failure inference."""
    return dict(state=US_NIGHT_EXCLUDED, optional=True, coverage_resolved=True,
        value=None, run_id=run_id)


def us_night_excluded(frozen):
    """Read the frozen choice; an empty input alone never authorizes exclusion."""
    candidate = frozen.get('candidate', {})
    raw = candidate.get('consumer_policy') or {}
    if raw.get('us_night') != US_NIGHT_EXCLUDED:
        return False
    SelectedConsumerPolicy.model_validate(raw)
    plan = frozen['plan']
    if (frozen.get('scope') != SCOPE or frozen.get('selected_market') != 'us'
            or candidate.get('selected_market') != 'us' or plan.get('market') != 'us'
            or candidate.get('night_query_dates') != []
            or any(d['provider'] == 'krx_night_futures' or d['consumer_role'].startswith('night:')
                   for d in plan['descriptors'])):
        raise ValueError('selected_us_night_exclusion_plan_mismatch')
    return True


def us_night_optional(frozen):
    """Only the frozen US plan can make the bounded night probe optional."""
    candidate = frozen.get('candidate', {})
    if candidate.get('consumer_policy', {}).get('us_night') != US_NIGHT_OPTIONAL:
        return False
    SelectedConsumerPolicy.model_validate(candidate['consumer_policy'])
    at = datetime.fromisoformat(frozen['frozen_at']).astimezone(ZoneInfo('Asia/Seoul'))
    days = [(at.date()-timedelta(days=i)).isoformat() for i in range(7)]
    rows = [d for d in frozen['plan']['descriptors']
        if d['provider'] == 'krx_night_futures' or d['consumer_role'].startswith('night:')]
    if (frozen.get('scope') != SCOPE or frozen.get('selected_market') != 'us'
            or candidate.get('selected_market') != 'us' or frozen['plan'].get('market') != 'us'
            or candidate.get('night_query_dates') != days or len(rows) != len(days)
            or {d['logical_request_id'] for d in rows} != {'night:KOSPI200:'+d for d in days}
            or any(d['provider'] != 'krx_night_futures' or d['subject'] != 'KOSPI200'
                   or d['consumer_role'] != d['logical_request_id'] or d['market'] != 'kr'
                   or d['endpoint_operation'] != 'fut_bydd_trd' or d['mandatory'] is not False
                   or d['timeout_seconds'] != 20 or d['transient_retry_max'] != 0 for d in rows)):
        raise ValueError('selected_us_optional_night_plan_mismatch')
    return True


class SelectedStockPlan(ContractModel):
    contract: Literal['selected-original-stock-plan-v1'] = STOCK_CONTRACT
    market: Literal['us','kr']
    subjects: tuple[str,...] = Field(min_length=1,max_length=100)
    run_id: str
    acquisition_id: str
    frozen_at: datetime
    instruction_sha: str = Field(pattern=r'^[a-f0-9]{40}$')
    implementation_sha: str = Field(pattern=r'^[a-f0-9]{40}$')
    universe_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    reads: tuple[ScopedStockRead,...]
    owner_files: dict[str,str]
    owner_head: str | None
    settings_sha256: str | None
    request_environment_sha256: str | None
    planning_only: bool = True
    automatic_retries: Literal[0] = 0
    maximum_auth_requests: Literal[1] = 1
    routine_us_no_send_source_seconds: int | None = Field(default=None, strict=True, ge=600, le=1800)

    @model_serializer(mode='wrap')
    def original_wire_unless_routine(self, handler):
        value = handler(self)
        if self.routine_us_no_send_source_seconds is None:
            value.pop('routine_us_no_send_source_seconds', None)
        return value

    @property
    def universe(self):
        return {self.market:self.subjects}

    @model_validator(mode='after')
    def selected_complete(self):
        if self.routine_us_no_send_source_seconds is not None and self.market != 'us':
            raise ValueError('selected_routine_source_us_only')
        expected={f'{self.market}:{t}:{r}' for t in self.subjects for r in ROLES}
        if (self.frozen_at.utcoffset() is None or not self.run_id or not self.acquisition_id
                or tuple(sorted(set(self.subjects)))!=self.subjects
                or len(self.reads)!=len(expected) or {r.entry_id for r in self.reads}!=expected
                or any(r.market!=self.market for r in self.reads)
                or not selected_count_profile(self.reads)):
            raise ValueError('selected_exact_original_four_roles_required')
        for t in self.subjects:
            rows=[r for r in self.reads if r.subject==t]
            if len({(r.canonical_security_id,r.latest_completed_session) for r in rows})!=1:
                raise ValueError('selected_stock_identity_or_session_conflict')
        if not self.planning_only and (not self.owner_files or not all((self.owner_head,
                self.settings_sha256,self.request_environment_sha256))):
            raise ValueError('selected_original_native_metadata_required')
        return self


def build_stock_plan(*,market,identities,at,generation,code_sha,counts,native=None,registration_sha256=None,
                     routine_us_no_send_source_seconds=None):
    state=(us_market_session if market=='us' else korea_market_session)(at)
    names=tuple(sorted(identities))
    reads=tuple(ScopedStockRead(**stock_read_fields(subject=t,identity=identities[t],market=market,
        role=r,count=counts[r],at=at,state=state)) for t in names for r in ROLES)
    native=native or {}
    return SelectedStockPlan(market=market,subjects=names,run_id=generation,
        acquisition_id=generation+':stock',frozen_at=at,instruction_sha=code_sha,implementation_sha=code_sha,
        universe_sha256=digest(dict(market=market,subjects=names,registration_sha256=registration_sha256)),reads=reads,
        owner_files=native.get('owner_files',{}),owner_head=native.get('owner_head'),
        settings_sha256=native.get('settings_sha256'),request_environment_sha256=native.get('request_environment_sha256'),
        planning_only=not bool(native and registration_sha256),
        routine_us_no_send_source_seconds=routine_us_no_send_source_seconds)


def acquisition_plan(stock,identities,*,kr_max_pages,exact_financial_owner=False,
                     auxiliary_security=None,auxiliary_identity_sha256=None,transient_retry_max=None,
                     consumer_policy=None, dart_business_report=False, sec_ttm_by_subject=None, sec_ttm_auto=False, dart_capital_disclosures=False,
                     sec_archive_auto=False):
    if (type(stock) is not SelectedStockPlan or set(identities)!=set(stock.subjects)
            or type(transient_retry_max) is not int or transient_retry_max!=0):
        raise ValueError('selected_explicit_no_retry_scope_required')
    sec_ttm_by_subject = {} if sec_ttm_by_subject is None else sec_ttm_by_subject
    if (not isinstance(sec_ttm_by_subject, dict) or sec_ttm_by_subject.keys() - identities.keys()
            or (sec_ttm_by_subject or sec_ttm_auto) and stock.market != 'us'
            or type(sec_ttm_auto) is not bool or sec_ttm_auto and sec_ttm_by_subject):
        raise ValueError('selected_ttm_subject_scope_mismatch')
    if type(sec_archive_auto) is not bool or sec_archive_auto and (stock.market != 'us' or not exact_financial_owner):
        raise ValueError('selected_sec_archive_scope_mismatch')
    from app.services.bounded_financial_acquisition import SEC_ARCHIVE_MAX
    # Direct financial ownership is generic. An issuer bridge is not guessed
    # from a ticker/CIK and cannot transfer per-share or price authority.
    financial={t:make_plan(s,market=stock.market,cutoff=stock.frozen_at,run_id=stock.run_id,
        all_subjects_fresh=True,exact_financial_owner=exact_financial_owner,maximum_retries_per_request=0,
        dart_business_report=dart_business_report, dart_capital_disclosures=dart_capital_disclosures,
        recent_interim=True, sec_ttm_accessions=sec_ttm_by_subject.get(t, ()),
        sec_ttm_slot_cap=3 if sec_ttm_auto and s.get('security_type') in {'common_stock','ordinary_shares'}
        and (s.get('issuer_type') == 'domestic_us' or is_foreign_us_reporting_direct_share(s)) else 0,
        sec_archive_slot_cap=SEC_ARCHIVE_MAX if sec_archive_auto and s.get('security_type') in {'common_stock','ordinary_shares'}
        and (s.get('issuer_type') == 'domestic_us' or is_foreign_us_reporting_direct_share(s)) else 0)
        for t,s in identities.items()}
    auxiliary = {}
    if auxiliary_security is not None or auxiliary_identity_sha256 is not None:
        if stock.market != 'us' or 'SKHY' not in identities or not exact_financial_owner or consumer_policy is None:
            raise ValueError('selected_auxiliary_issuer_scope_denied')
        from app.services.auxiliary_issuer_financial_owner import issuer_only_plan
        financial['000660'], auxiliary['000660'] = issuer_only_plan(auxiliary_security,
            stock=stock, exact_financial_owner=True, retries=0,
            official_identity_sha256=auxiliary_identity_sha256)
    kr=() if stock.market=='us' else kiwoom_market_reads(
        session_date=korea_market_session(stock.frozen_at).latest_completed_regular_session_date,
        max_pages=kr_max_pages,max_requests_per_page=1)
    day=stock.frozen_at.astimezone(ZoneInfo('Asia/Seoul')).date()
    begin=day.replace(day=1)-timedelta(days=7)
    days=[(begin+timedelta(days=i)).isoformat() for i in range((day-begin).days+1)]
    if consumer_policy is not None:
        consumer_policy=SelectedConsumerPolicy.model_validate(consumer_policy)
        if (stock.market != 'us' and consumer_policy.us_night not in
                ('ORIGINAL_CURRENT_PROBE_ONLY', KIS_NIGHT_REST)):
            raise ValueError('selected_us_night_exclusion_us_only')
        kr=tuple(r for r in kr if r.api_id!='ka10066')
        days=([(day-timedelta(days=i)).isoformat() for i in range(7)]
              if stock.market=='us' and consumer_policy.us_night not in (US_NIGHT_EXCLUDED, KIS_NIGHT_REST) else [])
    macro={'ecos':{'route':'KeyStatisticList','start':1,'end':100,'period_field':'CYCLE'}}
    if stock.market == 'kr':
        from app.macro.providers.ecos_daily_fx import DAILY_FX
        macro['ecos']['daily_fx'] = list(DAILY_FX)
    if stock.market=='us':
        macro.update(fred={'series':list(FRED_SERIES),'limit':5,'sort_order':'desc','observation_end':stock.frozen_at.date().isoformat()},
            eia={'series':list(EIA_SERIES),'length':1})
    value=dict(contract='selected-original-acquisition-plan-v1',run_id=stock.run_id,
        started_at=stock.frozen_at.isoformat(),scope=SCOPE,selected_market=stock.market,
        current_subjects=list(stock.subjects),retained_subjects=[],financial_plans=financial,
        kr_market_reads=[r.model_dump(mode='json') for r in kr],
        us_market_symbols=list(MARKET_SYMBOLS) if stock.market=='us' else [],
        night_query_dates=days,macro_queries=macro,dispatch_allowed=False,
        source_identity_sha256=digest(identities),source_use='NOT_ISSUED')
    if consumer_policy is not None:
        value['consumer_policy']=consumer_policy.model_dump(mode='json')
    if auxiliary:
        value['auxiliary_issuer_dependencies']=auxiliary
    return dict(value,plan_sha256=digest(value))


class SelectedRequestPlan(RequestPlan):
    contract: Literal['selected-original-source-request-plan-v1'] = WIRE_CONTRACT
    purpose: Literal['SELECTED_ORIGINAL_RESEARCH_V1','ROUTINE_US_NO_SEND_SOURCE','EXACT_RESEARCH_NO_SEND'] = SCOPE
    market: Literal['us','kr']
    subjects: tuple[str,...]
    stock_plan_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    compiler_input_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    compiler_output_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    kis_plan_sha256: str | None = Field(default=None,pattern=r'^[a-f0-9]{64}$')
    kis_night_rest: dict | None = None
    routine_us_no_send_source_seconds: int | None = Field(default=None, strict=True, ge=600, le=1800)

    @model_serializer(mode='wrap')
    def original_wire_unless_routine(self, handler):
        value = handler(self)
        if self.routine_us_no_send_source_seconds is None:
            value.pop('routine_us_no_send_source_seconds', None)
        if self.kis_night_rest is None:
            value.pop('kis_night_rest', None)
        return value

    @model_validator(mode='after')
    def required_scope(self):
        routine = self.routine_us_no_send_source_seconds is not None
        if (routine != (self.purpose == 'ROUTINE_US_NO_SEND_SOURCE')
                or routine and self.market != 'us'):
            raise ValueError('selected_routine_source_plan_scope')
        if self.purpose == EXACT_RESEARCH and len(self.subjects) != 1:
            raise ValueError('exact_research_single_source_subject_required')
        if (not self.subjects or tuple(sorted(set(self.subjects)))!=self.subjects
                or self.unresolved_roles or any(d.transient_retry_max!=0 for d in self.descriptors)):
            raise ValueError('selected_complete_bounded_wire_required')
        for t in self.subjects:
            if any(not any(d.subject==t and d.consumer_role=='stock:'+f'{self.market}:{t}:{r}'
                    for d in self.descriptors) for r in ROLES):
                raise ValueError('selected_stock_family_missing')
            if not any(d.subject==t and d.consumer_role=='financial:'+t for d in self.descriptors):
                raise ValueError('selected_financial_family_missing')
        if self.market=='us' and {d.subject for d in self.descriptors if d.consumer_role.startswith('completed_close:')}!=set(self.subjects):
            raise ValueError('selected_original_us_completed_close_required')
        if (self.market=='kr')!=(self.kis_plan_sha256 is not None):
            raise ValueError('selected_kis_market_binding')
        if self.kis_night_rest is not None:
            from app.services.regular_kis_night import regular_night_slots
            slots = regular_night_slots(self.kis_night_rest, at=self.frozen_at)
            if set(slots) & {d.logical_request_id for d in self.descriptors}:
                raise ValueError('selected_night_rest_slot_overlap')
        return self


def compile_selected_plan(*,compiler_args,kis_plan=None):
    from app.services.canonical_source_plan import compile_slots
    from app.services.production_source_plan import _compiler_identity
    compiler_args = dict(compiler_args)
    exact = compiler_args.pop('exact_research', False)
    if type(exact) is not bool:
        raise ValueError('exact_research_compiler_purpose')
    stock=compiler_args['stock']
    if stock.market == 'kr':
        from app.services.selected_kis_sources import validate_plan
        if (kis_plan is None or validate_plan(kis_plan)!=stock.subjects
                or kis_plan['generation_id']!=stock.run_id
                or datetime.fromisoformat(kis_plan['as_of'])!=stock.frozen_at
                or kis_plan['securities']!={t:dict(s,currency='KRW') for t,s in compiler_args['identities'].items()}):
            raise ValueError('selected_kis_same_generation_required')
    elif kis_plan is not None:
        raise ValueError('selected_us_kis_scope_denied')
    settings = compiler_args.get('selected_consumer_policy')
    policy = SelectedConsumerPolicy.model_validate(settings) if settings is not None else None
    night_rest = compiler_args.get('kis_night_rest')
    if (night_rest is not None) != (policy is not None and policy.us_night == KIS_NIGHT_REST):
        raise ValueError('selected_night_rest_plan_policy_mismatch')
    result=compile_slots(**{k:v for k,v in compiler_args.items() if k != 'kis_night_rest'},selected_research_v1=True)
    if night_rest is not None:
        from app.services.regular_kis_night import regular_night_slots
        for slot, provider in regular_night_slots(night_rest, at=stock.frozen_at).items():
            result['role_coverage'][slot] = dict(mandatory=False, descriptor_ids=[],
                physical_slot=slot, provider=provider, classification='OPTIONAL_EXACT_KR_NIGHT_REST')
    raw=result['plan'].model_dump()
    result['plan']=SelectedRequestPlan(**raw,market=stock.market,subjects=stock.subjects,
        purpose=(EXACT_RESEARCH if exact else 'ROUTINE_US_NO_SEND_SOURCE'
            if stock.routine_us_no_send_source_seconds is not None else SCOPE),
        routine_us_no_send_source_seconds=stock.routine_us_no_send_source_seconds,
        stock_plan_sha256=digest(stock.model_dump(mode='json')),
        compiler_input_sha256=_compiler_identity(compiler_args),
        compiler_output_sha256=digest({k:v for k,v in result.items() if k!='plan'}),
        kis_plan_sha256=digest(kis_plan) if kis_plan is not None else None, kis_night_rest=night_rest)
    aux=result['candidate'].get('auxiliary_issuer_dependencies',{})
    if aux:
        require_issuer_descriptors(result['plan'],result['candidate'])
    return result


def require_issuer_descriptors(plan, candidate):
    from app.services.auxiliary_issuer_financial_owner import AuxiliaryIssuerDependency
    dependencies=candidate.get('auxiliary_issuer_dependencies',{})
    if set(dependencies)!={'000660'} or set(candidate['financial_plans'])!=set(plan.subjects)|{'000660'}:
        raise ValueError('PLAN_INCOMPLETE:us:issuer_auxiliary')
    dependency=AuxiliaryIssuerDependency.model_validate(dependencies['000660'])
    financial=candidate['financial_plans']['000660']
    descriptors=[d for d in plan.descriptors if d.subject=='000660']
    if (plan.market!='us' or 'SKHY' not in plan.subjects or '000660' in plan.subjects
            or dependency.run_id!=plan.generation_id or dependency.source_plan_sha256!=digest(financial)
            or dependency.cutoff.isoformat()!=financial['cutoff'] or not descriptors
            or any(d.provider!='opendart' or d.consumer_role!='financial:000660'
                   or d.transient_retry_max!=0 for d in descriptors)):
        raise ValueError('PLAN_INCOMPLETE:us:issuer_auxiliary')
    return dependency


def decode_stock_plan(frozen):
    if frozen.get('scope')==SCOPE:
        return SelectedStockPlan.model_validate(frozen['stock_plan'])
    from app.services.unified_stock_acquisition import StockPlan
    return StockPlan.model_validate(frozen['stock_plan'])


def request_budget(compiled, kis_plan=None):
    """Physical ceilings, including auth and every possible continuation slot."""
    budget = {}
    for d in compiled['plan'].descriptors:
        budget[d.provider] = budget.get(d.provider,0)+d.max_transport_attempts
    if kis_plan is not None:
        from app.services.selected_kis_sources import validate_plan
        validate_plan(kis_plan)
        budget['kis'] = kis_plan['maximum_physical_HTTP']
    for provider in request_http_slots(compiled['plan'], supplemental_only=True).values():
        budget[provider] = budget.get(provider, 0) + 1
    return dict(providers=budget,total=sum(budget.values()),retries=0,
        interpretation='UPPER_BOUND_NOT_MINIMUM_OR_ACTUAL_COUNT')


def request_http_slots(plan, *, supplemental_only=False):
    slots = {} if supplemental_only else {d.logical_request_id: d.provider for d in plan.descriptors}
    if plan.kis_night_rest is not None:
        from app.services.regular_kis_night import regular_night_slots
        slots.update(regular_night_slots(plan.kis_night_rest, at=plan.frozen_at))
    return slots
