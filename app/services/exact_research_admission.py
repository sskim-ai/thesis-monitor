"""Process-local exact research authority, independent of monitoring membership."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import os
import re
from typing import Literal
from weakref import WeakKeyDictionary

from pydantic import AwareDatetime, Field, model_validator, model_serializer

from app.models.security import SecurityMaster
from app.services.market_session import KR_EXCHANGES, US_EXCHANGES
from app.services.prospective_class_c_owner import _approval, completed_clock
from app.services.unified_snapshot_contract import ContractModel, digest

PURPOSE = 'EXACT_RESEARCH_NO_SEND'
SEED = 'exact-research-identity-seed-v1'
SHA = r'^[0-9a-f]{64}$'
_OWNERS = WeakKeyDictionary()


class ExactResearchScope(ContractModel):
    request_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
    run_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$')
    ticker: str = Field(pattern=r'^(?:[0-9]{6}|[A-Z][A-Z0-9.\-]{0,11})$')
    market: Literal['kr', 'us']
    exchange: str
    analysis_as_of: AwareDatetime
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    approval_plan_sha256: str = Field(pattern=SHA)
    request_sha256: str = Field(pattern=SHA)
    configuration_sha256: str = Field(pattern=SHA)
    stock_receipt_sha256: str | None = Field(default=None, pattern=SHA)
    context_sha256: str | None = Field(default=None, pattern=SHA)
    provider_caps: dict[str, int | None]
    max_http: int | None = Field(ge=1, strict=True)
    max_model_attempts: int = Field(ge=1, strict=True)
    execution_profile: str | None = None
    analysis_topology: str | None = None
    identity_discovery: bool = Field(default=False, strict=True)
    kiwoom_lane_start_sequence: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode='after')
    def exact_scope(self):
        supported = KR_EXCHANGES if self.market == 'kr' else US_EXCHANGES
        from app.services.vnext_execution_profile import exact_research_profile
        exact_research_profile(self.max_model_attempts, execution_profile=self.execution_profile,
                               analysis_topology=self.analysis_topology)
        if (self.exchange not in supported or (self.market == 'kr') != self.ticker.isdigit()
                or not self.starts_at <= self.analysis_as_of < self.ends_at
                or not valid_provider_scope(self.provider_caps, self.max_http)
                or bool({'kiwoom', 'ohlcv_analyst'} & self.provider_caps.keys()) != (self.kiwoom_lane_start_sequence is not None)
):
            raise ValueError('exact_research_scope_incomplete')
        return self

    @model_serializer(mode='wrap')
    def original_wire_unless_configured(self, handler):
        wire = handler(self)
        if self.execution_profile is None and self.analysis_topology is None:
            wire.pop('execution_profile', None)
            wire.pop('analysis_topology', None)
        return wire


def valid_provider_scope(providers, maximum):
    if not isinstance(providers, dict) or not providers:
        return False
    if maximum is None:
        # Null counts denote permission to use a named provider, not a physical limit.
        return all(value is None for value in providers.values())
    return (type(maximum) is int and all(type(value) is int and value > 0 for value in providers.values())
            and maximum == sum(providers.values()))


class ExactResearchAdmission:
    __slots__ = ('__weakref__',)


@dataclass(frozen=True)
class _State:
    approval: object
    pid: int
    receipt: dict
    document: dict


def issue(*, approval, scope, security, official_receipt, source_generation, policy):
    """Admit only a backend-pinned, independently verified official listing."""
    if type(scope) is not ExactResearchScope or type(security) is not SecurityMaster:
        raise ValueError('exact_research_backend_scope_and_identity_required')
    decision = _approval(approval)
    # The trusted MCP adapter creates the original operator capability only
    # after reading the local approval of these exact plan bytes.
    if (decision.subjects != (scope.ticker,) or decision.user_message_sha256 != scope.approval_plan_sha256
            or decision.effective_at < scope.starts_at or decision.expires_at != scope.ends_at
            or decision.routine_us_no_send_source_seconds is not None
            or decision.manual_no_send_source_seconds is not None
            or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,120}', source_generation)):
        raise ValueError('exact_research_approval_binding_changed')
    from app.services.security_identity_service import IDENTITY_CONFLICT, IDENTITY_UNKNOWN, resolve_security_identity
    policy.require(security.identity_provider)
    direction = resolve_security_identity(company_name=security.company_name, security_master=security)
    market_currency = 'KRW' if scope.market == 'kr' else 'USD'
    received = datetime.fromisoformat(official_receipt['received_at'])
    identity = security.model_dump(mode='json')
    identity_http = official_receipt.get('identity_http', {})
    submissions_receipt = official_receipt.get('submissions_discovery_receipt_sha256')
    identity_counts = {'opendart': 1} if scope.market == 'kr' else {'sec_edgar': 1}
    if submissions_receipt is not None:
        if (scope.market != 'us' or not isinstance(submissions_receipt, str)
                or not re.fullmatch(SHA, submissions_receipt) or 'sec_edgar' not in scope.provider_caps
                or scope.max_http is not None and scope.provider_caps['sec_edgar'] < 3
                or identity_http != {'sec_edgar': 2}):
            raise ValueError('exact_research_identity_http_not_approved')
        identity_counts = {'sec_edgar': 2}
    if identity_http and (not scope.identity_discovery or identity_http != identity_counts
                         or set(identity_http) - scope.provider_caps.keys()
                         or any(type(value) is not int for value in identity_http.values())):
        raise ValueError('exact_research_identity_http_not_approved')
    if not (security.ticker == scope.ticker and security.exchange == scope.exchange
            and security.country == scope.market.upper() and security.canonical_security_id
            and security.canonical_company_id and security.company_name
            and re.fullmatch(r'[0-9]{8}' if scope.market == 'kr' else r'[0-9]{10}',
                             (security.corp_code if scope.market == 'kr' else security.cik) or '')
            and security.identity_quality in {'verified','full'}
            and direction['identity_state'] not in {IDENTITY_CONFLICT, IDENTITY_UNKNOWN}
            and received.utcoffset() is not None and received <= scope.analysis_as_of
            and official_receipt['identity_sha256'] == digest(identity)
            and official_receipt['currency'] == market_currency
            and official_receipt['provider'] in ({'opendart', 'kiwoom', 'official_exchange_identity'} if scope.market == 'kr'
                                               else {'sec_official_identity', 'official_exchange_identity'})
            and all(re.fullmatch(SHA, official_receipt[key]) for key in ('raw_sha256', 'owner_receipt_sha256'))):
        raise ValueError('exact_research_official_identity_unqualified')
    calendar = completed_clock(scope.market, scope.analysis_as_of)
    policy_sha = digest(sorted(policy.allowed_providers))
    receipt = dict(contract='exact-research-source-admission-v1', purpose=PURPOSE,
        market=scope.market, generation_id=source_generation, source_generation_id=source_generation,
        cutoff=scope.analysis_as_of.isoformat(), expires_at=scope.ends_at.isoformat(), calendar=calendar,
        bindings={scope.ticker: dict(security_id=security.canonical_security_id, exchange=scope.exchange,
            issuer_id=security.canonical_company_id, currency=market_currency, security_type=security.security_type,
            share_class=security.share_class, identity_sha256=digest(identity))},
        scope=scope.model_dump(mode='json'), source_policy_sha256=policy_sha,
        approval_sha256=digest(decision.model_dump(mode='json')), official_receipt=deepcopy(official_receipt))
    row = dict(table='securitymaster', record_id=str(identity['id']), record=identity, original_record_sha256=digest(identity))
    document = dict(contract=SEED, market=scope.market, session=calendar['target'], cutoff=receipt['cutoff'],
        roles={'security_identity': dict(provider='canonical_local', eligible=True, records=[row], version=digest([row]))},
        exact_research_owner_sha256=digest(receipt))
    handle = ExactResearchAdmission()
    _OWNERS[handle] = _State(approval, os.getpid(), receipt, document)
    return handle


def data(owner, *, generation=None, policy=None):
    if type(owner) is not ExactResearchAdmission or owner not in _OWNERS:
        raise ValueError('exact_research_live_source_admission_required')
    state = _OWNERS[owner]
    receipt = state.receipt
    if (state.pid != os.getpid() or digest(_approval(state.approval).model_dump(mode='json')) != receipt['approval_sha256']
            or generation is not None and generation != receipt['generation_id']
            or policy is not None and digest(sorted(policy.allowed_providers)) != receipt['source_policy_sha256']):
        raise ValueError('exact_research_source_admission_drift')
    return deepcopy(state.document), deepcopy(receipt)


def close(owner):
    _OWNERS.pop(owner, None)


def source_state(owner):
    """Selected source stages share data checks, but issue different authorities."""
    if type(owner) is ExactResearchAdmission:
        return data(owner)
    from app.services.prospective_class_c_owner import _state
    return _state(owner)


def require_source_generation(owner, generation, *, purpose):
    if purpose == PURPOSE:
        data(owner, generation=generation)
        return
    from app.services.prospective_class_c_owner import require_generation
    require_generation(owner, generation, purpose=purpose)


def source_document(owner, *, stock, policy):
    document, receipt = data(owner, generation=stock.run_id, policy=policy)
    if (stock.market != receipt['market'] or tuple(receipt['bindings']) != stock.subjects
            or {r.latest_completed_session for r in stock.reads} != {document['session']}
            or stock.frozen_at != datetime.fromisoformat(document['cutoff'])
            or stock.universe_sha256 != digest(dict(market=stock.market, subjects=stock.subjects,
                                                registration_sha256=digest(receipt)))):
        raise ValueError('exact_research_stock_source_scope_changed')
    return document


def seed_identity(document):
    """Validate the public audit shape without granting access from this shape."""
    if set(document) != {'contract','market','session','cutoff','roles','exact_research_owner_sha256'}:
        raise ValueError('exact_research_identity_seed_shape')
    if (document['contract'] != SEED or document['market'] not in {'kr','us'}
            or not re.fullmatch(SHA, document['exact_research_owner_sha256'])
            or set(document['roles']) != {'security_identity'}):
        raise ValueError('exact_research_identity_seed_scope')
    role = document['roles']['security_identity']
    records = role['records']
    if role['provider'] != 'canonical_local' or role['eligible'] is not True or len(records) != 1 or role['version'] != digest(records):
        raise ValueError('exact_research_identity_seed_role')
    row, = records
    identity = row['record']
    if (row['table'] != 'securitymaster' or row['record_id'] != str(identity['id'])
            or row['original_record_sha256'] != digest(identity)):
        raise ValueError('exact_research_identity_seed_record')
    return identity
