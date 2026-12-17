"""The exact research Source entry to the original selected canonical pipeline."""
import asyncio
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import time
from traceback import extract_tb
from zoneinfo import ZoneInfo

from app.models.security import SecurityMaster
from app.services import exact_research_admission as exact
from app.services import prospective_class_c_owner as registration
from app.services.model_timeout_retry import ALL_MODEL_STAGE_ONE_RETRY_V1, ALL_MODEL_STAGE_TWO_RETRY_V2
from app.services.production_source_backend import CanonicalProductionSourceBackend, runtime_code_identity
from app.services.production_source_configuration import ProductionSourceConfiguration
from app.services.production_source_context import POLICY, credential_binding, inspect_native
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.selected_source_context import freeze_exact_child
from app.services.selected_source_plan import KIS_NIGHT_REST, SelectedConsumerPolicy, SelectedRequestPlan
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest


class ExactResearchSourceRefusal(ValueError):
    """Confirmed source limitation with a settled attempt ledger."""
    def __init__(self, code, provider_http=None):
        self.code = code
        usage = dict(provider_http or {})
        self.accounting = {'physical_http': sum(usage.values()), 'provider_http': usage}
        super().__init__(code)


def _record_source_validation_failure(directory, error):
    """Keep the first existing diagnostic; a write failure cannot replace STOP."""
    try:
        from app.services.fresh_financial_stock_owner import BusinessMandatorySourceIncomplete
        from app.services.selected_source_preparation import SelectedSourceCoverageIncomplete
        repo = Path(__file__).resolve().parents[2]
        frames = [dict(file=str(Path(frame.filename).relative_to(repo)), line=frame.lineno, function=frame.name)
                  for frame in extract_tb(error.__traceback__) if Path(frame.filename).is_relative_to(repo/'app')]
        detail = str(error)
        durable_json(Path(directory)/'source-validation-failure.json', dict(
            error_type=type(error).__name__,
            code=detail if re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_:-]{1,99}', detail) else None,
            origin=frames[-1] if frames else None,
            **(dict(source_context=error.source_context)
                if isinstance(error, (BusinessMandatorySourceIncomplete, SelectedSourceCoverageIncomplete)) else {})),
            exclusive=True)
    except Exception:
        # Do not retry, overwrite a prior receipt, or obscure the original
        # collection error with a diagnostic-storage or serialization error.
        error.add_note('source_validation_diagnostic_write_failed')
        return False
    return True


def _raw(pin):
    path = Path(pin['path'])
    if (not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents))
            or not path.is_file() or not 0 < path.stat().st_size <= 32 * 1024**2):
        raise ValueError('exact_research_source_pin_path_or_size')
    raw = path.read_bytes()
    if sha256_bytes(raw) != pin['sha256']:
        raise ValueError('exact_research_source_pin_hash_changed')
    return raw


def official_identity(scope, profile):
    """Replay an operator-pinned owner export against its original public bytes."""
    pin = profile.get('official_identities', {}).get(scope.ticker)
    if pin is None:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING')
    document = json.loads(_raw(pin))
    raw = _raw(document['raw'])
    security = SecurityMaster.model_validate(document['security'])
    receipt = document['receipt']
    if 'identity_http' in receipt or receipt['raw_sha256'] != sha256_bytes(raw):
        raise ValueError('exact_research_original_official_body_binding')
    if scope.market == 'kr':
        row = json.loads(raw)
        exchange = {'Y':'KOSPI', 'K':'KOSDAQ'}.get(row.get('corp_cls'))
        if (row.get('status') != '000' or (row.get('stock_code'), row.get('corp_code'), exchange) != (
                security.ticker, security.corp_code, security.exchange)
                or security.company_name not in {row.get('corp_name'), row.get('stock_name')}):
            raise ValueError('exact_research_original_opendart_listing_mismatch')
    else:
        from app.services.official_security_identity_service import parse_sec_cover_page_identity
        filing = document['filing']
        cik = security.cik
        accession, primary = filing['accessionNumber'], filing['primaryDocument']
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{primary}"
        if (not re.fullmatch(r'\d{10}-\d{2}-\d{6}', accession)
                or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', primary)
                or datetime.fromisoformat(filing['filingDate']).date() > scope.analysis_as_of.astimezone(
                    ZoneInfo('America/New_York')).date()):
            raise ValueError('exact_research_original_sec_cover_scope')
        row = parse_sec_cover_page_identity(raw.decode(), ticker=scope.ticker, source_url=url,
            filing_accession=accession, filing_date=filing['filingDate'], cik=cik, source_form=filing['form'])
        if (str(row.cik).zfill(10), row.exchange, row.security_type, row.share_class) != (
                cik, security.exchange, security.security_type, security.share_class):
            raise ValueError('exact_research_original_sec_cover_mismatch')
    return security, receipt


def _routing_pin(pin, cutoff):
    captured = datetime.fromisoformat(pin['captured_at'])
    if captured.utcoffset() is None or captured > cutoff:
        raise ValueError('exact_research_shared_routing_after_cutoff')
    return _raw(pin)


def _retained_submissions(root, cik, cutoff):
    """Read the provider owner's current retained pair, then freeze exact bytes.

    The shared root is operator configured.  A request supplies neither paths
    nor CIK.  The official ticker catalog resolves CIK and the original receipt
    must prove the exact SEC request, successful status, body and capture time.
    A new retained issuer therefore needs no per-ticker engine-policy edit.
    """
    root = Path(root)
    if (not root.is_absolute() or not root.is_dir()
            or any(p.is_symlink() for p in (root, *root.parents))
            or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022):
        raise ValueError('exact_research_shared_sec_root_unqualified')
    body, proof = root/('CIK'+cik+'.json'), root/('CIK'+cik+'.receipt.json')
    for path in (body, proof):
        if (path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid()
                or path.stat().st_nlink != 1 or path.stat().st_mode & 0o022
                or not 0 < path.stat().st_size <= 32 * 1024**2):
            raise ValueError('exact_research_retained_submissions_pair_missing')
    raw, receipt_raw = body.read_bytes(), proof.read_bytes()
    receipt = json.loads(receipt_raw)
    captured = datetime.fromisoformat(receipt['captured_at'])
    request = receipt['request']
    if (receipt.get('provider') != 'sec_edgar' or receipt.get('status') != 200
            or request != {'method':'GET', 'url':f'https://data.sec.gov/submissions/CIK{cik}.json'}
            or receipt.get('raw_sha256') != sha256_bytes(raw)
            or captured.utcoffset() is None or captured > cutoff):
        raise ValueError('exact_research_retained_submissions_provenance_mismatch')
    return dict(path=str(body), sha256=sha256_bytes(raw), captured_at=captured.isoformat(),
                original_receipt=dict(path=str(proof), sha256=sha256_bytes(receipt_raw)))


def shared_identity_route(scope, policy):
    """Resolve an unseen ticker from common official maps, without request authority."""
    catalog = policy.get('identity_routing')
    if not isinstance(catalog, dict) or catalog.get('contract') != 'tm-shared-identity-routing-v1':
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_SHARED_IDENTITY_ROUTING_MISSING')
    if scope.market == 'kr':
        from app.providers.opendart_corp_codes import _parse_corp_code_zip

        source = catalog['kr']
        corp_pin, listing_pin = source['dart_corp_code_map'], source['listing_catalog']
        issuers = [row for row in _parse_corp_code_zip(_routing_pin(corp_pin, scope.analysis_as_of))
                   if row.stock_code == scope.ticker]
        listing = json.loads(_routing_pin(listing_pin, scope.analysis_as_of))
        if listing.get('contract') != 'official-security-routing-catalog-v1':
            raise ValueError('exact_research_shared_listing_contract')
        rows = [row for row in listing['securities'] if row.get('ticker') == scope.ticker
                and row.get('exchange') == scope.exchange and row.get('country') == 'KR']
        if len(issuers) != 1 or len(rows) != 1:
            raise ValueError('exact_research_shared_listing_ambiguous_or_missing')
        row = rows[0]
        if (row['corp_code'] != issuers[0].corp_code
                or row.get('identity_quality') not in {'verified', 'full'}
                or row.get('identity_provider') not in {'official_exchange_identity', 'opendart', 'kiwoom'}
                or not row.get('security_type') or not row.get('canonical_security_id')
                or not row.get('original_receipt_sha256')
                or not re.fullmatch(r'[a-f0-9]{64}', row['original_receipt_sha256'])):
            raise ValueError('exact_research_shared_listing_basis_unqualified')
        return dict(dart_corp_code_map=corp_pin,
            listing_identity={key:row[key] for key in (
                'corp_code','exchange','canonical_security_id','security_type','share_class') if key in row},
            routing_provenance=dict(listing_sha256=listing_pin['sha256'],
                original_receipt_sha256=row['original_receipt_sha256']))
    source = catalog['us']
    pin = source['ticker_exchange_map']
    listing = json.loads(_routing_pin(pin, scope.analysis_as_of))
    fields = listing['fields']
    if len(fields) != len(set(fields)) or not {'cik','ticker','exchange'} <= set(fields):
        raise ValueError('exact_research_sec_ticker_map_fields')
    rows = [dict(zip(fields, row, strict=True)) for row in listing['data']]
    rows = [row for row in rows if row['ticker'] == scope.ticker and str(row['exchange']).upper() == scope.exchange]
    if len(rows) != 1 or not re.fullmatch(r'\d{1,10}', str(rows[0]['cik'])):
        raise ValueError('exact_research_sec_ticker_map_ambiguous_or_missing')
    cik = str(rows[0]['cik']).zfill(10)
    submissions = _retained_submissions(source['submissions_root'], cik, scope.analysis_as_of)
    return dict(cik=cik, sec_submissions=submissions, canonical_security_id=scope.exchange+':'+scope.ticker,
                routing_provenance=dict(ticker_map_sha256=pin['sha256'],
                    submissions_receipt_sha256=submissions['original_receipt']['sha256']))


def _kr_discovery(scope, route, api_key):
    from app.providers.opendart_corp_codes import _parse_corp_code_zip
    pin = route['dart_corp_code_map']
    available_at = datetime.fromisoformat(pin['captured_at'])
    if available_at.utcoffset() is None or available_at > scope.analysis_as_of:
        raise ValueError('exact_research_dart_corporate_map_time')
    matches = [row for row in _parse_corp_code_zip(_raw(pin)) if row.stock_code == scope.ticker]
    routing = route['listing_identity']
    if (len(matches) != 1 or matches[0].corp_code != routing['corp_code'] or routing['exchange'] != scope.exchange
            or not api_key):
        raise ValueError('exact_research_dart_identity_routing_mismatch')
    issuer = matches[0]
    url = 'https://opendart.fss.or.kr/api/company.json'
    params = {'corp_code': issuer.corp_code, 'crtfc_key': api_key}

    def parse(raw, received):
        row = json.loads(raw)
        exchange = {'Y': 'KOSPI', 'K': 'KOSDAQ'}.get(row.get('corp_cls'))
        if (row.get('status') != '000' or (row.get('stock_code'), row.get('corp_code'), exchange) != (
                scope.ticker, issuer.corp_code, scope.exchange) or not row.get('corp_name')):
            raise ValueError('exact_research_dart_official_listing_mismatch')
        return SecurityMaster(ticker=scope.ticker, exchange=exchange, country='KR',
            company_name=row.get('stock_name') or row['corp_name'], legal_name=row['corp_name'],
            canonical_security_id=routing['canonical_security_id'], canonical_company_id='DART:'+issuer.corp_code,
            corp_code=issuer.corp_code, issuer_type='krx', security_type=routing['security_type'],
            share_class=routing.get('share_class'), identity_quality='verified',
            identity_provider='official_exchange_identity', updated_at=received)

    return url, params, {}, parse


def _us_discovery(scope, route, user_agent):
    from app.services.official_security_identity_service import parse_sec_cover_page_identity
    pin = route['sec_submissions']
    received = datetime.fromisoformat(pin['captured_at'])
    local_date = scope.analysis_as_of.astimezone(ZoneInfo('America/New_York')).date()
    doc = json.loads(_raw(pin))
    cik = str(doc.get('cik') or '').zfill(10)
    if (received.utcoffset() is None or received > scope.analysis_as_of or not re.fullmatch(r'\d{10}', cik)
            or cik != route['cik'] or not user_agent or scope.ticker not in doc.get('tickers', ())):
        raise ValueError('exact_research_sec_metadata_routing_mismatch')
    recent = doc['filings']['recent']
    rows = zip(*(recent[k] for k in ('form', 'filingDate', 'accessionNumber', 'primaryDocument')), strict=True)
    cover_forms = {'10-K', '10-Q', '20-F', '40-F'}
    filing = next((r for r in rows if r[0] in cover_forms and r[1] <= local_date.isoformat()), None)
    if filing is None:
        raise ValueError('exact_research_sec_cover_reference_unavailable')
    form, file_date, accession, primary = filing
    if (not re.fullmatch(r'\d{10}-\d{2}-\d{6}', accession)
            or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', primary)):
        raise ValueError('exact_research_sec_cover_reference_invalid')
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{primary}"

    def parse(raw, captured):
        cover = parse_sec_cover_page_identity(raw.decode(), ticker=scope.ticker, source_url=url,
            filing_accession=accession, filing_date=file_date, cik=cik, source_form=form)
        if (str(cover.cik).zfill(10), cover.exchange) != (cik, scope.exchange):
            raise ValueError('exact_research_sec_official_security_scope_mismatch')
        return SecurityMaster(ticker=scope.ticker, exchange=cover.exchange, country='US', cik=cik,
            company_name=cover.issuer_name, canonical_security_id=route['canonical_security_id'],
            canonical_company_id='CIK:'+cik, issuer_type=cover.issuer_type, security_type=cover.security_type,
            share_class=cover.share_class, adr_identifier=cover.adr_identifier,
            ordinary_share_identifier=cover.ordinary_share_identifier, identity_quality='verified',
            identity_provider='sec_official_identity', updated_at=captured)

    return url, {}, {'User-Agent': user_agent}, parse


async def discover_identity(scope, policy, *, approval, directory, settings, inner=None):
    """Reuse one already approved public identity call before general Source."""
    import httpx
    from app.services.public_capture_storage import FileCaptureArchive
    from app.services.vnext_public_capture import PublicTransport, public_descriptor

    if not scope.identity_discovery:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING')
    route = policy.get('identity_discovery', {}).get(scope.ticker)
    if route is None:
        try:
            route = shared_identity_route(scope, policy)
        except ExactResearchSourceRefusal:
            raise
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_SHARED_IDENTITY_ROUTING_UNQUALIFIED') from error
    provider, label = ('opendart','OpenDART') if scope.market == 'kr' else ('sec_edgar','SEC')
    if scope.provider_caps.get(provider, 0) < 2:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_PROVIDER_BUDGET_REQUIRED')
    decision = registration._approval(approval)
    if decision.user_message_sha256 != scope.approval_plan_sha256 or decision.subjects != (scope.ticker,):
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_APPROVAL_MISMATCH')
    durable_json(Path(directory)/'identity-route.json', dict(
        contract='tm-exact-private-identity-route-v1', request_id=scope.request_id,
        request_sha256=scope.request_sha256, approval_plan_sha256=scope.approval_plan_sha256,
        ticker=scope.ticker, market=scope.market, exchange=scope.exchange,
        analysis_as_of=scope.analysis_as_of.isoformat(), route=route, route_sha256=digest(route)), exclusive=True)
    try:
        url, params, headers, parse = (_kr_discovery(scope, route, settings.opendart_api_key) if scope.market == 'kr'
                                     else _us_discovery(scope, route, settings.sec_user_agent))
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_ROUTING_UNAVAILABLE') from error
    now = datetime.now(timezone.utc)
    remaining = (scope.analysis_as_of - now).total_seconds()
    if remaining <= 0:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_CUTOFF_ELAPSED')
    run = 'identity-' + digest((scope.request_id, scope.approval_plan_sha256))[:28]
    implementation = Path(__file__).resolve()
    store = FileCaptureArchive(Path(directory)/'identity', run_id=run, started_at=now.isoformat(),
        securities=[{'ticker':scope.ticker, 'research_request_sha256':scope.request_sha256}],
        code_pins={str(implementation):sha256_bytes(implementation.read_bytes())}, enabled=True,
        capture_providers=(label,))
    wire = httpx.Request('GET', url, params=params, headers=headers)
    request = {k:v for k,v in public_descriptor(wire).items() if k != 'page'}
    adapter = PublicTransport(store, run, secrets=(params.get('crtfc_key'),), inner=inner, interval=0,
        scope_plan={'limits':{label:1}, 'requests':[request], 'allow_pagination':False})
    try:
        async with asyncio.timeout(min(20, remaining)):
            response = await adapter.handle_async_request(wire)
        attempts = {provider: 1}
        if response.status_code != 200:
            code = 'EXACT_RESEARCH_IDENTITY_RATE_LIMITED' if response.status_code == 429 else 'EXACT_RESEARCH_IDENTITY_HTTP_DENIED'
            raise ExactResearchSourceRefusal(code, attempts)
        receipt = response.extensions['vnext']
        captured = datetime.fromisoformat(receipt['captured_at'])
        try:
            if not now <= captured <= scope.analysis_as_of or sha256_bytes(response.content) != receipt['raw_sha256']:
                raise ValueError('issued_identity_after_exact_cutoff_or_changed')
            security = parse(response.content, captured)
        except (KeyError, TypeError, ValueError) as error:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_UNQUALIFIED', attempts) from error
        official = dict(provider='opendart' if scope.market == 'kr' else 'sec_official_identity',
            received_at=captured.isoformat(), identity_sha256=digest(security.model_dump(mode='json')),
            currency='KRW' if scope.market == 'kr' else 'USD', raw_sha256=receipt['raw_sha256'],
            owner_receipt_sha256=digest(receipt), identity_http=attempts)
        return security, official
    finally:
        adapter.finish()
        store.seal_captures()


def exact_scope(transport):
    raw = transport['request_scope']
    window = raw['execution_window']
    plan = transport['approval_plan_sha256']
    scope = exact.ExactResearchScope(request_id=raw['request_id'], run_id=raw['run_id'], ticker=raw['ticker'], market=raw['market'].lower(),
        exchange=raw['exchange'], analysis_as_of=raw['analysis_as_of'], starts_at=window['starts_at'],
        ends_at=window['ends_at'], approval_plan_sha256=plan, request_sha256=transport['request_sha256'],
        configuration_sha256=transport['configuration_sha256'],
        stock_receipt_sha256=raw.get('stock_receipt_sha256'), context_sha256=raw.get('context_sha256'),
        provider_caps=raw['provider_caps'], max_http=raw['max_http'], max_model_attempts=raw['max_model_attempts'],
        identity_discovery=raw['identity_discovery'], kiwoom_lane_start_sequence=raw['kiwoom_lane_start_sequence'])
    if window['completed_session'] != registration.completed_clock(scope.market, scope.analysis_as_of)['target']:
        raise ValueError('exact_research_completed_session_changed')
    return scope


def selected_identity(scope, security, admission):
    return dict(ticker=security.ticker, market=scope.market, exchange=security.exchange,
        company_name=security.company_name, canonical_security_id=security.canonical_security_id,
        issuer=security.canonical_company_id, currency='KRW' if scope.market == 'kr' else 'USD',
        share_basis=security.security_type, official_profile_sha256=admission['official_receipt']['raw_sha256'])


def retained_sec_documents(scope, security, source_policy):
    from urllib.parse import urlsplit

    if scope.market != 'us':
        return {}
    documents = {}
    for item in source_policy.get('retained_sec_documents', {}).get(scope.ticker, ()):
        proof = json.loads(_raw(item['proof']))
        pin, request, original = (proof[k] for k in ('pin', 'original_request', 'original_receipt'))
        url = request['url']
        destination = urlsplit(url)
        if (destination.scheme != 'https' or destination.netloc != 'www.sec.gov' or destination.query
                or destination.fragment or pin['identity'] != {'ticker':scope.ticker, 'issuer':security.cik,
                    'canonical_security_id':security.canonical_security_id} or url in documents
                or pin['raw_sha256'] != sha256_bytes(_raw(item['body']))
                or not datetime.fromisoformat(original['finished_at']) < scope.analysis_as_of):
            raise ValueError('exact_research_retained_sec_identity_or_origin_mismatch')
        # The original SealedFinancialReader validates this old proof again
        # against the exact current filing/descriptor before consuming it.
        documents[url] = {'proof':proof, 'body':item['body']['path']}
    return {scope.ticker:documents} if documents else {}


def source_accounting(ledger):
    state = ledger.state()
    providers = dict(ledger.identity['exact_research_limits']['identity_http'])
    for name, count in state['http'].items():
        providers[name] = providers.get(name, 0) + count
    return {'physical_http': sum(providers.values()), 'provider_http': providers}


def _confirmed_source_failure(ledger):
    state = ledger.state()
    runtime = state['runtime'] or {}
    if (state['pending'] is not None or runtime.get('pending')
            or any(row.get('outcome') == 'TRANSPORT_UNKNOWN' for row in runtime.get('attempts', {}).values())):
        return None
    if any(row.get('status') == 429 for row in runtime.get('attempts', {}).values()):
        return 'EXACT_RESEARCH_SOURCE_RATE_LIMITED'
    return 'EXACT_RESEARCH_SOURCE_INCOMPLETE'


async def prepare_exact_research(*, transport, policy, directory, settings, collector=None, native_inspector=None):
    source_policy = policy['source']
    scope = exact_scope(transport)
    initial_code = runtime_code_identity()
    market = scope.market
    master = 'mcp-' + digest((scope.request_id, scope.run_id))[:36]
    generation, execution = master + '-source', master + '-analysis'
    now = datetime.now(timezone.utc)
    if not scope.starts_at <= now < scope.ends_at:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_APPROVAL_WINDOW_CLOSED')
    if scope.kiwoom_lane_start_sequence is not None:
        from app.services.kiwoom_global_lane import configured_lane
        lane = configured_lane()
        if lane is None:
            raise ValueError('exact_research_existing_global_kiwoom_lane_required')
        with os.fdopen(lane._open(), 'rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if lane._state()['sequence'] != scope.kiwoom_lane_start_sequence:
                raise ValueError('exact_research_existing_kiwoom_lane_sequence_changed')
    approval = registration.record_backend_approval(registration.ApprovalDecision(
        event_id=master, approved=True, user_message_sha256=scope.approval_plan_sha256,
        effective_at=scope.starts_at, expires_at=scope.ends_at, subjects=(scope.ticker,)))
    owner = ledger = child = None

    def cleanup():
        if owner is not None:
            exact.close(owner)
        if approval in registration._APPROVALS:
            registration.revoke_approval(approval)

    try:
        try:
            security, official = official_identity(scope, source_policy)
        except ExactResearchSourceRefusal:
            security, official = await discover_identity(scope, source_policy, approval=approval,
                directory=directory, settings=settings)
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_UNQUALIFIED') from error
        now = datetime.now(timezone.utc)
        if now < scope.analysis_as_of:
            # The approval is fixed. Actual physical dispatch is never backdated.
            await asyncio.sleep((scope.analysis_as_of - now).total_seconds())
        remaining = (scope.ends_at - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_APPROVAL_WINDOW_CLOSED', official.get('identity_http'))
        from app.services.regular_kis_night import night_source_policy, regular_night_endpoints
        from app.services.unified_source_policy import UnifiedSourcePolicy
        source_rules = night_source_policy(UnifiedSourcePolicy(POLICY.allowed_providers | {'official_exchange_identity'}))
        try:
            owner = exact.issue(approval=approval, scope=scope, security=security, official_receipt=official,
                source_generation=generation, policy=source_rules)
        except (KeyError, TypeError, ValueError) as error:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_UNQUALIFIED', official.get('identity_http')) from error
        _, admission = exact.data(owner)
        configuration = ProductionSourceConfiguration.model_validate(source_policy['configuration'])
        root = Path(directory) / 'source'
        root.mkdir(mode=0o700)
        protocols = configuration.seal_protocols(root, market)
        native = (native_inspector or inspect_native)(configuration, root,
            settings_env_file=source_policy['settings_env_file'], settings=settings)
        endpoints = dict(source_policy['endpoints'][market])
        if market == 'us':
            endpoints.pop('krx_night_futures', None)
        consumer = SelectedConsumerPolicy(us_night=KIS_NIGHT_REST)
        endpoints.update(regular_night_endpoints())
        from app.jobs.unified_market_snapshot import LOCAL_PROVIDERS
        expected = (LOCAL_PROVIDERS[market] - {'krx_night_futures'}) | set(regular_night_endpoints())
        if set(endpoints) != expected:
            raise ValueError('exact_research_original_provider_routes_required')
        credentials = credential_binding(settings, market, consumer_policy=consumer)
        from app.macro.providers.market import MARKET_SYMBOLS
        from app.services.campaign_runtime_cap import OPTIONAL_NEWS_429
        auxiliary = source_policy.get('issuer_auxiliary', {}).get(scope.ticker)
        market_symbols = list(MARKET_SYMBOLS)
        if auxiliary is not None:
            market_symbols.append(auxiliary['security']['ticker'])
        ledger = SelectedRunLedger(path=Path(directory) / 'campaign.jsonl', approval=approval, master_id=master,
            children={market: dict(generation=generation, execution_generation=execution, subjects=[scope.ticker])},
            provider_caps={}, max_http=0, max_models=scope.max_model_attempts, database_identity=None,
            staged_markets=True, timeout_retry_market=market, b2_retry_policy=(ALL_MODEL_STAGE_TWO_RETRY_V2 if scope.max_model_attempts == 15
                else ALL_MODEL_STAGE_ONE_RETRY_V1),
            wallclock_seconds_max=max(1, round((scope.ends_at - scope.starts_at).total_seconds())),
            runtime_cap=dict(endpoints=endpoints, market_subjects={'us': market_symbols, 'kr': []},
                stop_on_first_external_failure=True, optional_regular_kis_night=True,
                **({'optional_news_429': OPTIONAL_NEWS_429} if market == 'us' else {})),
            plan_http_market=market, exact_research_owner=owner)
        listing = (json.loads((root/'static/kr-list-routing.json').read_bytes())['list'] if market == 'kr' else [])
        frozen, compiler, kis, _ = freeze_exact_child(research_owner=owner, policy=source_rules,
            code_sha=source_policy['code_sha'], native=native, native_owner_root=configuration.native_owner_root,
            config_identities={p:digest(v) for p,v in credentials.items()},
            configured_kr_pages=settings.kiwoom_rest_max_pages, listing_rows=listing,
            kis_static_hashes={n:p.sha256 for n,p in configuration.kis_protocols.items()},
            completed_close_documentation=(dict(path='static/completed-close-documentation.json',
                sha256=configuration.completed_close.sha256) if market == 'us' else None),
            official_identities={scope.ticker: official.get('valuation_identity', {})},
            consumer_policy=consumer, master_id=master, ohlcv_source_url=settings.ohlcv_base_url.rstrip('/')+'/ohlcv',
            enabled=True, run_ledger=ledger, include_kr_stock_flow=market == 'kr', kr_stock_chart_v3=market == 'kr',
            us_runtime_settings=settings if market == 'us' else None, issuer_auxiliary=auxiliary,
            enrich_financial_context=True,
            kis_night_settings=settings, kis_night_run_root=source_policy['kr_archive_root'])
        plan = SelectedRequestPlan.model_validate(frozen['plan'])
        try:
            ledger.bind_source_plan(market, plan, kis_plan=kis)
        except ValueError as error:
            if str(error) == 'exact_research_provider_or_physical_budget_exceeded':
                raise ExactResearchSourceRefusal('EXACT_RESEARCH_SOURCE_BUDGET_EXCEEDED', official.get('identity_http')) from error
            raise
        if kis is not None:
            durable_json(root/'kis-plan.json', kis, exclusive=True)
        try:
            retained_sec = retained_sec_documents(scope, security, source_policy)
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_RETAINED_SEC_UNQUALIFIED', official.get('identity_http')) from error
        if retained_sec:
            frozen['retained_sec_documents'] = {ticker:sorted((item['proof']['pin'] for item in values.values()), key=digest)
                for ticker,values in retained_sec.items()}
        frozen.update(protocol_inputs=protocols, private_export_limit_bytes=64*1024**2,
            available_evidence_policy='FIELD_LOCAL_DATED_USE_V1', research_kr_archive_root=source_policy['kr_archive_root'],
            protected_input_hashes={str(p.relative_to(root)):sha256_bytes(p.read_bytes())
                for p in (root/'static').rglob('*') if p.is_file()})
        durable_json(root/'production-frozen-source-plan.json', frozen, exclusive=True)
        durable_json(root/'exact-research-admission.json', admission, exclusive=True)
        if runtime_code_identity() != initial_code:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_SOURCE_CODE_CHANGED', official.get('identity_http'))
        from app.services.exact_research_window import source_window
        window = source_window(scope.ends_at, market, maximum_model_attempts=scope.max_model_attempts)
        durable_json(Path(directory)/'execution-window.json', window, exclusive=True)
        if window['source_budget_seconds'] <= 0:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_MODEL_WINDOW_INSUFFICIENT',
                source_accounting(ledger)['provider_http'])
        try:
            child, proof = await CanonicalProductionSourceBackend.prepare_exact_research(research_owner=owner,
                settings=settings, run_ledger=ledger, root=root, frozen=frozen, compiler=compiler, credentials=credentials,
                policy=source_rules, deadline=time.monotonic() + window['source_budget_seconds'], kis_plan=kis,
                execution_generation=execution, mixed_limitations=market == 'us', transport=collector, native_settings=settings,
                retained_sec=retained_sec or None)
        except (ValueError, TimeoutError) as error:
            _record_source_validation_failure(directory, error)
            if code := _confirmed_source_failure(ledger):
                raise ExactResearchSourceRefusal(code, source_accounting(ledger)['provider_http']) from error
            raise
        availability = datetime.fromisoformat(child.plan.cohort.cutoff)
        packet = proof['source']['stocks'][scope.ticker]['packet']
        business_window = packet['source_time_domains']['business_window']
        if runtime_code_identity() != initial_code:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_SOURCE_CODE_CHANGED', source_accounting(ledger)['provider_http'])
        if (not scope.analysis_as_of <= availability <= scope.ends_at
                or datetime.fromisoformat(business_window['source_query_cutoff']) != scope.analysis_as_of
                or datetime.fromisoformat(business_window['business_availability_cutoff']) != availability):
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_COLLECTION_EXCEEDED_APPROVAL_WINDOW',
                source_accounting(ledger)['provider_http'])
        proof.update(identity=selected_identity(scope, security, admission), research_scope=admission,
            security=security.model_dump(mode='json'), collection_times={
                'source_query_cutoff':scope.analysis_as_of.isoformat(), 'source_collected_at':availability.isoformat(),
                'completed_session':admission['calendar']['target']})
        return child, proof, ledger, cleanup
    except BaseException:
        if child is not None:
            child.owner.close()
        cleanup()
        raise
