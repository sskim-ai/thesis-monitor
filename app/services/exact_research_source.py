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
from app.services.model_execution_plan import CORE_SINGLETON_RETRY_V2
from app.services.production_source_backend import CanonicalProductionSourceBackend, runtime_code_identity
from app.services.production_source_configuration import ProductionSourceConfiguration
from app.services.production_source_context import POLICY, credential_binding, inspect_native
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.selected_source_context import freeze_exact_child
from app.services.selected_source_plan import KIS_NIGHT_REST, SelectedConsumerPolicy, SelectedRequestPlan
from app.services.unified_run_artifacts import durable_bytes, durable_json, sha256_bytes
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


def _raw(pin, *, custody=None):
    path = (Path(pin['path']) if custody is None else
            custody.resolve(pin['path'], expected_sha256=pin['sha256']))
    if (not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents))
            or not path.is_file() or not 0 < path.stat().st_size <= 32 * 1024**2):
        raise ValueError('exact_research_source_pin_path_or_size')
    raw = path.read_bytes()
    if sha256_bytes(raw) != pin['sha256']:
        raise ValueError('exact_research_source_pin_hash_changed')
    return raw


def _identity_custody(profile):
    binding = profile.get('retained_identity_custody')
    if binding is None:
        return None
    if set(binding) != {'root', 'path', 'sha256'}:
        raise ValueError('exact_research_identity_custody_binding_invalid')
    from app.services.research_custody import ResearchCustody
    return ResearchCustody(binding['root'], binding['path'], binding['sha256'])


def official_identity(scope, profile):
    """Replay an operator-pinned owner export against its original public bytes."""
    pin = profile.get('official_identities', {}).get(scope.ticker)
    if pin is None:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING')
    document = json.loads(_raw(pin))
    raw = _raw(document['raw'], custody=_identity_custody(profile))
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
            filing_accession=accession, filing_date=filing['filingDate'], cik=cik, source_form=filing['form'],
            expected_exchange=scope.exchange)
        if (str(row.cik).zfill(10), row.exchange, row.security_type, row.share_class) != (
                cik, security.exchange, security.security_type, security.share_class):
            raise ValueError('exact_research_original_sec_cover_mismatch')
    return security, receipt


def _routing_pin(pin, cutoff):
    captured = datetime.fromisoformat(pin['captured_at'])
    if captured.utcoffset() is None or captured > cutoff:
        raise ValueError('exact_research_shared_routing_after_cutoff')
    return _raw(pin)


class _SecSubmissionsAbsent(FileNotFoundError):
    """Only a wholly absent pair in a qualified custodian."""


def _sec_submissions_paths(root, cik):
    root = Path(root)
    if (not re.fullmatch(r'\d{10}', cik) or not root.is_absolute() or not root.is_dir()
            or any(p.is_symlink() for p in (root, *root.parents))
            or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022):
        raise ValueError('exact_research_shared_sec_root_unqualified')
    return root/('CIK'+cik+'.json'), root/('CIK'+cik+'.receipt.json')


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _submissions_original(receipt, *, cik, custody=None):
    """Read the existing provider bytes behind a derived custody reference."""
    ref = receipt['custody_reference']
    pin = ref['original_receipt']
    original = json.loads(_raw(pin, custody=custody))
    kind = ref['kind']
    if kind == 'SEALED_REGULAR_V1':
        request = json.loads(_raw(ref['original_request'], custody=custody))
        wire = request['request']
        captured = original['retrieval_time']
        attempt = [x for x in original['attempts'] if x['status'] == 200
                   and x['raw_sha256'] == original['raw_sha256'] and x['finished_at'] == captured]
        if (original['status'] != 'PASS' or len(attempt) != 1
                or request['logical_request_id'] != original['logical_request_id']
                or request['descriptor_sha256'] != original['descriptor_sha256']
                or request['request_sha256'] != digest(wire)
                or request['request_sha256'] != original['request_sha256']
                or request['request_sha256'] != original['resolved_request_sha256']
                or request['plan_sha256'] != original['plan_sha256']):
            raise ValueError('exact_research_retained_submissions_original_mismatch')
        status, raw_sha = attempt[0]['status'], original['raw_sha256']
    elif kind == 'BOUNDED_CAPTURE_V1':
        wire = original['original_wire']
        plan = json.loads(_raw(ref['original_request'], custody=custody))
        if (wire['provider'] != 'sec_edgar' or wire['http_status'] != original['HTTP_status']
                or original['raw_sha256'] != wire['raw_sha256'] or plan['params'] != wire['params']
                or plan['params'] or plan['url'] != wire['url'] or plan['method'] != wire['method']
                or plan['logical_id'] != original['logical_id'] or plan['plan_sha256'] != original['plan_sha256']):
            raise ValueError('exact_research_retained_submissions_original_mismatch')
        status, raw_sha, captured = wire['http_status'], wire['raw_sha256'], wire['received_at']
    elif kind == 'PUBLIC_CAPTURE_V1':
        if original['provider'] != 'SEC' or original['raw_birth'] != 'CURRENT_HTTP':
            raise ValueError('exact_research_retained_submissions_original_mismatch')
        descriptor = original['request']
        if descriptor['host'] != 'data.sec.gov' or descriptor['query'] or descriptor.get('body'):
            raise ValueError('exact_research_retained_submissions_original_mismatch')
        wire = dict(method=descriptor['method'], url='https://' + descriptor['host'] + descriptor['path'])
        status, raw_sha, captured = original['status'], original['raw_sha256'], original['captured_at']
    else:
        raise ValueError('exact_research_retained_submissions_original_kind')
    if (status != 200 or raw_sha != receipt['raw_sha256']
            or (wire['method'], wire['url']) != ('GET', f'https://data.sec.gov/submissions/CIK{cik}.json')
            or datetime.fromisoformat(captured) != datetime.fromisoformat(receipt['captured_at'])):
        raise ValueError('exact_research_retained_submissions_original_mismatch')
    return pin


def _retained_submissions(root, cik, cutoff, *, custody=None):
    """Read the provider owner's current retained pair, then freeze exact bytes.

    The shared root is operator configured.  A request supplies neither paths
    nor CIK.  The official ticker catalog resolves CIK and the original receipt
    must prove the exact SEC request, successful status, body and capture time.
    A new retained issuer therefore needs no per-ticker engine-policy edit.
    """
    body, proof = _sec_submissions_paths(root, cik)
    if not _present(body) and not _present(proof) and not _present(body.with_suffix('.original-receipt.json')):
        raise _SecSubmissionsAbsent('exact_research_retained_submissions_absent')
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
            or captured.utcoffset() is None):
        raise ValueError('exact_research_retained_submissions_provenance_mismatch')
    if captured > cutoff:
        raise ValueError('exact_research_retained_submissions_cutoff_exceeded')
    custody_pin = dict(path=str(proof), sha256=sha256_bytes(receipt_raw))
    original = _submissions_original(receipt, cik=cik, custody=custody) if 'custody_reference' in receipt else custody_pin
    return dict(path=str(body), sha256=sha256_bytes(raw), captured_at=captured.isoformat(),
                original_receipt=original, custody_receipt=custody_pin)


def shared_identity_route(scope, policy, *, allow_missing_submissions=False):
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
        if len(rows) != 1:
            raise ValueError('exact_research_shared_listing_ambiguous_or_missing')
        if len(issuers) != 1:
            # A listed share and a DART issuer are independent facts.
            # No suffix heuristic can confer the common share's financial basis.
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_KR_ISSUER_RELATION_UNPROVEN')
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
    provenance = dict(ticker_map_sha256=pin['sha256'])
    route = dict(cik=cik, canonical_security_id=scope.exchange+':'+scope.ticker, routing_provenance=provenance)
    try:
        submissions = _retained_submissions(source['submissions_root'], cik, scope.analysis_as_of,
                                            custody=_identity_custody(policy))
    except _SecSubmissionsAbsent:
        if not allow_missing_submissions:
            raise
        return route
    route['sec_submissions'] = submissions
    provenance['submissions_receipt_sha256'] = submissions['original_receipt']['sha256']
    return route


def _kr_discovery(scope, route, api_key):
    from app.providers.opendart_corp_codes import _parse_corp_code_zip
    from app.services.sealed_opendart_contract import opendart_headers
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

    return url, params, opendart_headers(), parse


def _submissions_cover(scope, raw, cik, captured_at):
    received = datetime.fromisoformat(captured_at)
    local_date = scope.analysis_as_of.astimezone(ZoneInfo('America/New_York')).date()
    doc = json.loads(raw)
    matches = [e for ticker, e in zip(doc['tickers'], doc['exchanges'], strict=True) if ticker == scope.ticker]
    if (received.utcoffset() is None or received > scope.analysis_as_of or not re.fullmatch(r'\d{10}', cik)
            or cik != str(doc['cik']).zfill(10) or len(matches) != 1 or str(matches[0]).upper() != scope.exchange):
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
    return form, file_date, accession, primary


def _us_discovery(scope, route, user_agent):
    from app.services.official_security_identity_service import parse_sec_cover_page_identity

    pin, cik = route['sec_submissions'], route['cik']
    if not user_agent:
        raise ValueError('sec_user_agent_required')
    form, file_date, accession, primary = _submissions_cover(scope, _raw(pin), cik, pin['captured_at'])
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{primary}"

    def parse(raw, captured):
        cover = parse_sec_cover_page_identity(raw.decode(), ticker=scope.ticker, source_url=url,
            filing_accession=accession, filing_date=file_date, cik=cik, source_form=form,
            expected_exchange=scope.exchange)
        if (str(cover.cik).zfill(10), cover.exchange) != (cik, scope.exchange):
            raise ValueError('exact_research_sec_official_security_scope_mismatch')
        return SecurityMaster(ticker=scope.ticker, exchange=cover.exchange, country='US', cik=cik,
            company_name=cover.issuer_name, canonical_security_id=route['canonical_security_id'],
            canonical_company_id='CIK:'+cik, issuer_type=cover.issuer_type, security_type=cover.security_type,
            share_class=cover.share_class, adr_identifier=cover.adr_identifier,
            ordinary_share_identifier=cover.ordinary_share_identifier, identity_quality='verified',
            identity_provider='sec_official_identity', updated_at=captured)

    return url, {}, {'User-Agent': user_agent}, parse


async def _capture_identity(scope, *, approval, directory, url, params, headers, label, provider, attempts, inner):
    """Capture one frozen GET through the existing approved provider boundary."""
    import httpx
    from app.services.public_capture_storage import FileCaptureArchive
    from app.services.vnext_public_capture import PublicTransport, public_descriptor
    from app.services.bounded_financial_acquisition import SystemicStop

    try:
        decision = registration._approval(approval)
    except ValueError as error:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_APPROVAL_NOT_CURRENT', attempts) from error
    if (decision.user_message_sha256 != scope.approval_plan_sha256 or decision.subjects != (scope.ticker,)
            or decision.effective_at < scope.starts_at or decision.expires_at != scope.ends_at):
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_APPROVAL_MISMATCH', attempts)
    identity_slots = 2 if provider == 'sec_edgar' else 1
    if (provider not in scope.provider_caps or attempts.get(provider, 0) >= identity_slots
            or scope.max_http is not None and (attempts.get(provider, 0) + 1 >= scope.provider_caps[provider]
                                               or sum(attempts.values()) + 1 >= scope.max_http)):
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_PROVIDER_BUDGET_REQUIRED', attempts)
    now = datetime.now(timezone.utc)
    remaining = (scope.analysis_as_of - now).total_seconds()
    if remaining <= 0:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_CUTOFF_ELAPSED', attempts)
    run = 'identity-' + digest((scope.request_id, scope.approval_plan_sha256, directory.name))[:28]
    implementation = Path(__file__).resolve()
    store = FileCaptureArchive(directory, run_id=run, started_at=now.isoformat(),
        securities=[{'ticker':scope.ticker, 'research_request_sha256':scope.request_sha256}],
        code_pins={str(implementation):sha256_bytes(implementation.read_bytes())}, enabled=True,
        capture_providers=(label,))
    wire = httpx.Request('GET', url, params=params, headers=headers)
    request = {k:v for k,v in public_descriptor(wire).items() if k != 'page'}
    adapter = PublicTransport(store, run, secrets=(params.get('crtfc_key'),), inner=inner, interval=0,
        scope_plan={'limits':{label:1}, 'requests':[request], 'allow_pagination':False})
    try:
        try:
            async with asyncio.timeout(min(20, remaining)):
                response = await adapter.handle_async_request(wire)
        except (httpx.HTTPError, OSError, TimeoutError, SystemicStop) as error:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_TRANSPORT_DENIED', {
                **attempts, **({provider: attempts.get(provider, 0) + 1} if adapter.events else {})
            }) from error
        attempts[provider] = attempts.get(provider, 0) + 1
        if response.status_code != 200:
            code = 'EXACT_RESEARCH_IDENTITY_RATE_LIMITED' if response.status_code == 429 else 'EXACT_RESEARCH_IDENTITY_HTTP_DENIED'
            raise ExactResearchSourceRefusal(code, attempts)
        receipt = response.extensions['vnext']
        captured = datetime.fromisoformat(receipt['captured_at'])
        if not now <= captured <= scope.analysis_as_of or sha256_bytes(response.content) != receipt['raw_sha256']:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_UNQUALIFIED', attempts)
        return response.content, receipt
    finally:
        adapter.finish()
        store.seal_captures()


def _retain_current_submissions(root, scope, cik, raw, receipt, *, custody=None):
    _submissions_cover(scope, raw, cik, receipt['captured_at'])
    body, proof = _sec_submissions_paths(root, cik)
    original = body.with_suffix('.original-receipt.json')
    if any(_present(path) for path in (body, proof, original)):
        raise ValueError('exact_research_submissions_custody_changed')
    durable_json(original, receipt, exclusive=True)
    durable_bytes(body, raw, exclusive=True)
    durable_json(proof, dict(provider='sec_edgar', status=200,
        request=dict(method='GET', url=f'https://data.sec.gov/submissions/CIK{cik}.json'),
        raw_sha256=receipt['raw_sha256'], captured_at=receipt['captured_at'],
        custody_reference=dict(kind='PUBLIC_CAPTURE_V1',
            original_receipt=dict(path=str(original), sha256=sha256_bytes(original.read_bytes())))), exclusive=True)
    return _retained_submissions(root, cik, scope.analysis_as_of, custody=custody)


async def discover_identity(scope, policy, *, approval, directory, settings, inner=None):
    """Use retained identity inputs; a missing SEC issuer permits one approved GET."""
    if not scope.identity_discovery:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING')
    route = policy.get('identity_discovery', {}).get(scope.ticker)
    attempts = {}
    pending_submissions = False
    if route is None:
        try:
            route = shared_identity_route(scope, policy, allow_missing_submissions=True)
            pending_submissions = scope.market == 'us' and 'sec_submissions' not in route
        except ExactResearchSourceRefusal:
            raise
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_SHARED_IDENTITY_ROUTING_UNQUALIFIED') from error
    provider, label = ('opendart','OpenDART') if scope.market == 'kr' else ('sec_edgar','SEC')
    # Preserve the existing downstream reserve; never expand the approved cap.
    if (provider not in scope.provider_caps or scope.max_http is not None
            and scope.provider_caps[provider] < (3 if pending_submissions else 2)):
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_PROVIDER_BUDGET_REQUIRED')
    directory = Path(directory)
    if pending_submissions:
        cik = route['cik']
        if not settings.sec_user_agent:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_ROUTING_UNAVAILABLE')
        raw, receipt = await _capture_identity(scope, approval=approval, directory=directory/'identity-submissions',
            url=f'https://data.sec.gov/submissions/CIK{cik}.json', params={},
            headers={'User-Agent':settings.sec_user_agent}, label=label, provider=provider, attempts=attempts, inner=inner)
        try:
            submissions = _retain_current_submissions(
                policy['identity_routing']['us']['submissions_root'], scope, cik, raw, receipt,
                custody=_identity_custody(policy))
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise ExactResearchSourceRefusal('EXACT_RESEARCH_NEW_SUBMISSIONS_UNQUALIFIED', attempts) from error
        route['sec_submissions'] = submissions
        route['routing_provenance']['submissions_receipt_sha256'] = submissions['original_receipt']['sha256']
    durable_json(directory/'identity-route.json', dict(
        contract='tm-exact-private-identity-route-v1', request_id=scope.request_id,
        request_sha256=scope.request_sha256, approval_plan_sha256=scope.approval_plan_sha256,
        ticker=scope.ticker, market=scope.market, exchange=scope.exchange,
        analysis_as_of=scope.analysis_as_of.isoformat(), route=route, route_sha256=digest(route)), exclusive=True)
    try:
        url, params, headers, parse = (_kr_discovery(scope, route, settings.opendart_api_key) if scope.market == 'kr'
                                     else _us_discovery(scope, route, settings.sec_user_agent))
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_IDENTITY_ROUTING_UNAVAILABLE', attempts) from error
    raw, receipt = await _capture_identity(scope, approval=approval, directory=directory/'identity',
        url=url, params=params, headers=headers, label=label, provider=provider, attempts=attempts, inner=inner)
    captured = datetime.fromisoformat(receipt['captured_at'])
    try:
        security = parse(raw, captured)
    except (KeyError, TypeError, ValueError) as error:
        _record_source_validation_failure(directory, error)
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_UNQUALIFIED', attempts) from error
    official = dict(provider='opendart' if scope.market == 'kr' else 'sec_official_identity',
        received_at=captured.isoformat(), identity_sha256=digest(security.model_dump(mode='json')),
        currency='KRW' if scope.market == 'kr' else 'USD', raw_sha256=receipt['raw_sha256'],
        owner_receipt_sha256=digest(receipt), identity_http=attempts)
    if pending_submissions:
        official['submissions_discovery_receipt_sha256'] = submissions['original_receipt']['sha256']
    return security, official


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
        execution_profile=raw.get('execution_profile'), analysis_topology=raw.get('analysis_topology'),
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


def _confirmed_kis_auth_failure(ledger, state, root):
    from app.services.campaign_runtime_cap import optional_regular_night_result
    runtime = state['runtime']
    attempts = runtime['attempts']
    first = runtime['first_external_failure']
    failed = attempts.get(first, {})
    kr = ledger.identity['children'].get('kr', {})
    if (ledger.identity.get('purpose') != 'EXACT_RESEARCH_NO_SEND' or state['model_total']
            or state['state'] != 'STOPPED_NO_SEND' or state['pending'] is not None or runtime['pending']
            or len(attempts) != len(state['completed']) or not state['completed']
            or state['completed'][-1] != 'HTTP:kr:kis-wire:1'
            or any(failed.get(k) != v for k,v in dict(endpoint='KIS_AUTH', provider='kis', market='kr',
                generation=kr.get('generation'), method='POST', owner='production_kis_worker', phase='SOURCE',
                outcome='HTTP_RESPONSE', status=403, research_logical_slot='kis-wire:1').items())):
        return None
    unknown = False
    for key, row in attempts.items():
        if row.get('transport_entered') is not True:
            return None
        if row.get('outcome') == 'HTTP_RESPONSE':
            if key != first and row.get('status') != 200:
                return None
            continue
        if (row.get('outcome') != 'TRANSPORT_UNKNOWN' or row.get('provider') != 'kis_night_rest'
                or row.get('endpoint') != 'KIS_NIGHT_CHART' or row.get('method') != 'GET'
                or row.get('error_type') not in {'TimeoutError','ReadTimeout'}
                or not optional_regular_night_result(row, ledger.identity)
                or state.get('settled_optional_night', {}).get(key) != 'HTTP:kr:' + row['optional_regular_kis_night']):
            return None
        unknown = True  # Only the local workflow is settled. Remote receipt is unknown.
    try:
        worker = json.loads((root/'kis-worker-exit.json').read_bytes())
        auth = json.loads((root/'kis/auth-receipt.json').read_bytes())
        terminal = json.loads((root/'kis/terminal.json').read_bytes())
        if (worker['stage'] != 'KIS_WORKER' or worker['generation_id'] != kr['generation']
                or worker['child_reaped'] is not True or worker['status'] != 'FAIL'
                or type(worker['returncode']) is not int or worker['returncode'] != 1
                or auth['http_status'] != 403 or auth['success'] is not False or terminal['state'] != 'AUTH_FAILURE'):
            return None
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return ('EXACT_RESEARCH_KIS_AUTH_HTTP_403_OPTIONAL_NIGHT_TIMEOUT_REMOTE_UNKNOWN' if unknown
            else 'EXACT_RESEARCH_KIS_AUTH_HTTP_403')


def _confirmed_source_failure(ledger, *, root=None, error=None):
    state = ledger.state()
    runtime = state['runtime'] or {}
    if (root is not None and str(error) == 'production_kis_acquisition_failed'
            and runtime.get('attempts', {}).get(runtime.get('first_external_failure'), {}).get('endpoint') == 'KIS_AUTH'
            and runtime['attempts'][runtime['first_external_failure']].get('status') == 403):
        return _confirmed_kis_auth_failure(ledger, state, root)
    if (state['pending'] is not None or runtime.get('pending')
            or any(row.get('outcome') == 'TRANSPORT_UNKNOWN' for row in runtime.get('attempts', {}).values())):
        return None
    if any(row.get('status') == 429 for row in runtime.get('attempts', {}).values()):
        return 'EXACT_RESEARCH_SOURCE_RATE_LIMITED'
    return 'EXACT_RESEARCH_SOURCE_INCOMPLETE'


async def prepare_exact_research(*, transport, policy, directory, settings, collector=None, native_inspector=None):
    source_policy = policy['source']
    scope = exact_scope(transport)
    from app.services.vnext_execution_profile import exact_research_profile
    from app.services.analysis_execution_policy import runtime_policy_for_profile
    runtime = runtime_policy_for_profile(exact_research_profile(scope.max_model_attempts,
        execution_profile=scope.execution_profile, analysis_topology=scope.analysis_topology))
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
            _record_source_validation_failure(directory, error)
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
            staged_markets=True, timeout_retry_market=market,
            analysis_topology=scope.analysis_topology or 'CANONICAL_PRODUCTION', execution_profile=scope.execution_profile,
            core_timeout_retry_mode=(CORE_SINGLETON_RETRY_V2 if scope.analysis_topology is not None else None),
            b2_retry_policy=(ALL_MODEL_STAGE_TWO_RETRY_V2 if runtime.timeout_retry_limit == 2
                else ALL_MODEL_STAGE_ONE_RETRY_V1),
            wallclock_seconds_max=max(1, round((scope.ends_at - scope.starts_at).total_seconds())),
            runtime_cap=dict(endpoints=endpoints, market_subjects={'us': market_symbols, 'kr': []},
                stop_on_first_external_failure=True, optional_regular_kis_night=True,
                **({'isolate_exact_research_provider_failure': True} if scope.max_http is None else {}),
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
        window = source_window(scope.ends_at, market, maximum_model_attempts=scope.max_model_attempts,
            execution_profile=scope.execution_profile, analysis_topology=scope.analysis_topology)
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
            from app.services.campaign_runtime_cap import research_provider_failure
            _record_source_validation_failure(directory, error)
            state = ledger.state()
            runtime = state['runtime']
            failures = {key: dict(provider=attempt['provider'], slot=attempt['research_logical_slot'],
                                  http_status=attempt.get('status'), error_type=attempt.get('error_type'))
                        for key, attempt in runtime['attempts'].items()
                        if research_provider_failure(attempt, ledger.identity)}
            qualification_gap = (str(error) == 'production_source_request_coverage_gap'
                                 or str(error).startswith('SOURCE_PARTIAL:'))
            if (failures and qualification_gap and not runtime['pending'] and state['pending'] is None
                    and runtime['first_external_failure'] is None and state['state'] != 'STOPPED_NO_SEND'):
                outcome = root / 'acquisition-outcome.json'
                durable_json(Path(directory) / 'source-provider-limitations.json', dict(
                    status='NOT_SOURCE_ADMITTED', source_plan_sha256=plan.plan_sha256, failures=failures,
                    acquisition_outcome_sha256=sha256_bytes(outcome.read_bytes())), exclusive=True)
                raise ExactResearchSourceRefusal('EXACT_RESEARCH_PROVIDER_EVIDENCE_INCOMPLETE',
                                                 source_accounting(ledger)['provider_http']) from error
            if code := _confirmed_source_failure(ledger, root=root, error=error):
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
