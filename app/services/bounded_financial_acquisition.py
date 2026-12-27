"""Opt-in SEC/OpenDART acquisition plans. No production registration or DB access.

Discovery and document slots have separate budgets. Every response-dependent
request is durably frozen before dispatch; exhausted discovery is never complete.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
import json
import re
from urllib.parse import urlsplit

import httpx

from app.services.dart_report_artifact import DART_REPORT_URL, document_error_status, eligible_report_filing, extract_dart_xml
from app.services.opendart_financial_recovery_service import (
    LIST_ENDPOINT, STATEMENT_ENDPOINT, authoritative_filings,
)
from app.services.sec_financial_snapshot_service import _linked_documents
from app.services.security_identity_service import is_foreign_us_reporting_direct_share
from app.services.unified_run_artifacts import durable_bytes, durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest

CONTRACT = "bounded-official-financial-acquisition-v1"
RETAINED = frozenset({"SNDK", "005930", "047810"})


class AcquisitionDenied(ValueError):
    pass


class SystemicStop(AcquisitionDenied):
    pass


@dataclass(frozen=True)
class Limits:
    discovery: int
    candidates: int
    current: int
    prior: int
    documents_per_filing: int
    linked_exhibits: int
    indexes_per_filing: int
    companyfacts: int

    @property
    def maximum_logical(self):
        return self.discovery + self.companyfacts + (self.current + self.prior) * (
            self.documents_per_filing + self.indexes_per_filing)


# Class-level resource limits, not coverage targets. Overflow is an explicit denial.
DOMESTIC = Limits(1, 32, 1, 1, 1, 0, 0, 1)
FOREIGN = Limits(1, 128, 2, 2, 3, 2, 1, 1)
DART = Limits(2, 200, 1, 1, 2, 0, 0, 0)
# Response-owned optional archive slots for domestic periodic filers only.
SEC_ARCHIVE_MAX = 4


def ttm_slot_cap(plan):
    return plan.get('sec_ttm_slot_cap', len(plan.get('sec_ttm_accessions', ())))


def make_plan(security, *, market, cutoff, run_id, all_subjects_fresh=False, exact_financial_owner=False,
              fpi_nomination=None, maximum_retries_per_request=2, dart_business_report=False,
              sec_ttm_accessions=(), recent_interim=False, sec_ttm_slot_cap=0, dart_capital_disclosures=False,
              sec_archive_slot_cap=0):
    if type(dart_business_report) is not bool or dart_business_report and (market != "kr" or maximum_retries_per_request != 0):
        raise AcquisitionDenied("dart_report_requires_kr_no_retry_plan")
    if type(maximum_retries_per_request) is not int or not 0 <= maximum_retries_per_request <= 2:
        raise AcquisitionDenied('finite_transient_retry_policy_required')
    if type(all_subjects_fresh) is not bool:
        raise AcquisitionDenied('explicit_acquisition_mode_required')
    if type(exact_financial_owner) is not bool:
        raise AcquisitionDenied('explicit_financial_owner_mode_required')
    if cutoff.utcoffset() is None or (security["ticker"] in RETAINED and not all_subjects_fresh):
        raise AcquisitionDenied("retained_or_naive_cutoff")
    if not all(security.get(k) for k in ("canonical_company_id", "canonical_security_id", "identity_provider")):
        raise AcquisitionDenied("SECURITY_IDENTITY_UNRESOLVED")
    if market == "us":
        issuer = str(security.get("cik") or "")
        kind = security.get("issuer_type")
        us_form_filer = kind == "domestic_us" or is_foreign_us_reporting_direct_share(security)
        if (not us_form_filer and kind not in {"foreign_private_issuer", "adr"}
                or not re.fullmatch(r"\d{1,10}", issuer)):
            raise AcquisitionDenied("SECURITY_IDENTITY_UNRESOLVED")
        limits = DOMESTIC if us_form_filer else FOREIGN
        forms = ["10-Q", "10-K", "10-Q/A", "10-K/A"] if limits == DOMESTIC else ["6-K", "20-F", "6-K/A", "20-F/A"]
        provider = "sec_edgar"
        issuer = issuer.zfill(10)
    elif market == "kr":
        issuer = str(security.get("corp_code") or "")
        if not re.fullmatch(r"\d{8}", issuer):
            raise AcquisitionDenied("SECURITY_IDENTITY_UNRESOLVED")
        limits, forms, provider = DART, ["11013", "11012", "11014", "11011"], "opendart"
    else:
        raise AcquisitionDenied("unsupported_market")
    if exact_financial_owner and limits == FOREIGN:
        limits = Limits(1, 128, 3, 0, 3, 2, 1, 1)
    names = ({'SEC_MAX_DISCOVERY_REQUESTS':limits.discovery,
        'SEC_MAX_DISCOVERY_PAGES_OR_INDEX_FILES':limits.discovery + (limits.current+limits.prior)*limits.indexes_per_filing,
        'SEC_MAX_CANDIDATE_FILINGS':limits.candidates, 'SEC_MAX_SELECTED_CURRENT_FILINGS':limits.current,
        'SEC_MAX_SELECTED_PRIOR_FILINGS':limits.prior, 'SEC_MAX_DOCUMENTS_PER_FILING':limits.documents_per_filing,
        'SEC_MAX_LINKED_EXHIBITS_PER_FILING':limits.linked_exhibits,
        'SEC_MAX_TOTAL_LOGICAL_REQUESTS_PER_SUBJECT':limits.maximum_logical} if market=='us' else {
        'DART_MAX_DISCOVERY_PAGES':limits.discovery, 'DART_MAX_CANDIDATE_FILINGS':limits.candidates,
        'DART_MAX_SELECTED_CURRENT_FILINGS':limits.current, 'DART_MAX_SELECTED_PRIOR_FILINGS':limits.prior,
        'DART_MAX_STATEMENT_REQUESTS_PER_FILING':limits.documents_per_filing,
        'DART_MAX_TOTAL_LOGICAL_REQUESTS_PER_SUBJECT':limits.maximum_logical})
    plan = {**({'financial_owner_policy': 'EXACT_FISCAL_ANNUAL_AND_CURRENT_FPI_V1'} if exact_financial_owner else {}),
        "contract": CONTRACT, "run_id": run_id, "ticker": security["ticker"],
        "market": market, "provider": provider, "issuer": issuer,
        "security": security, "identity_sha256": digest(security),
        "cutoff": cutoff.isoformat(), "begin": (cutoff.date() - timedelta(days=550)).isoformat(),
        "forms": forms, "limits": asdict(limits), "named_caps": names, "timeout_seconds": 600,
        "maximum_retries_per_request": maximum_retries_per_request, "maximum_attempts_per_request": maximum_retries_per_request+1,
        "planned_logical_requests": limits.discovery + limits.companyfacts,
        "maximum_logical_requests": limits.maximum_logical,
        "maximum_HTTP_attempts": limits.maximum_logical * (maximum_retries_per_request+1),
        "planned_retry_attempts": 0, "redirects": False,
        "selection": "latest_period_current_and_prior_year_comparable_no_value_ranking",
        "scope": "reported_revenue_operating_income_net_income_only"}
    if dart_business_report:
        plan['dart_business_report'] = True
        plan['maximum_logical_requests'] += 1
        plan['maximum_HTTP_attempts'] += 1
        names['DART_MAX_TOTAL_LOGICAL_REQUESTS_PER_SUBJECT'] += 1
        names['DART_MAX_CURRENT_REPORT_DOCUMENTS'] = 1
    if dart_capital_disclosures:
        if (market != 'kr' or maximum_retries_per_request != 0
                or dart_capital_disclosures is not True):
            raise AcquisitionDenied('dart_capital_requires_kr_no_retry_plan')
        from app.services.dart_capital_disclosure import CAP
        plan['dart_capital_disclosures'] = True
        names['DART_MAX_CAPITAL_DISCOVERY_PAGES'] = 1
        names['DART_MAX_CAPITAL_REPORT_DOCUMENTS'] = CAP
        plan['maximum_logical_requests'] += 1 + CAP
        plan['maximum_HTTP_attempts'] += 1 + CAP
        names['DART_MAX_TOTAL_LOGICAL_REQUESTS_PER_SUBJECT'] = plan['maximum_logical_requests']
    if sec_ttm_accessions:
        if (limits != DOMESTIC or market != 'us' or maximum_retries_per_request != 0
                or security.get('security_type') not in {'common_stock', 'ordinary_shares'}
                or not isinstance(sec_ttm_accessions, (list, tuple)) or len(sec_ttm_accessions) > 3
                or any(not isinstance(v, str) or not re.fullmatch(r'\d{10}-\d{2}-\d{6}', v)
                       for v in sec_ttm_accessions)
                or len(set(sec_ttm_accessions)) != len(sec_ttm_accessions)):
            raise AcquisitionDenied('sec_ttm_exact_accession_scope_required')
        plan['sec_ttm_accessions'] = sorted(sec_ttm_accessions)
        names['SEC_MAX_TTM_ADDITIONAL_PRIMARY_DOCUMENTS'] = len(sec_ttm_accessions)
        plan['maximum_logical_requests'] += len(sec_ttm_accessions)
        plan['maximum_HTTP_attempts'] += len(sec_ttm_accessions)
        names['SEC_MAX_TOTAL_LOGICAL_REQUESTS_PER_SUBJECT'] = plan['maximum_logical_requests']
    if sec_ttm_slot_cap:
        if (type(sec_ttm_slot_cap) is not int or not 1 <= sec_ttm_slot_cap <= 3
                or sec_ttm_accessions or limits != DOMESTIC or market != 'us'
                or maximum_retries_per_request != 0
                or security.get('security_type') not in {'common_stock', 'ordinary_shares'}):
            raise AcquisitionDenied('sec_ttm_dynamic_scope_required')
        plan['sec_ttm_slot_cap'] = sec_ttm_slot_cap
        names['SEC_MAX_TTM_ADDITIONAL_PRIMARY_DOCUMENTS'] = sec_ttm_slot_cap
        plan['maximum_logical_requests'] += sec_ttm_slot_cap
        plan['maximum_HTTP_attempts'] += sec_ttm_slot_cap
        names['SEC_MAX_TOTAL_LOGICAL_REQUESTS_PER_SUBJECT'] = plan['maximum_logical_requests']
    if type(sec_archive_slot_cap) is not int or not 0 <= sec_archive_slot_cap <= SEC_ARCHIVE_MAX:
        raise AcquisitionDenied('sec_archive_finite_scope_required')
    if sec_archive_slot_cap:
        if (limits != DOMESTIC or market != 'us' or not exact_financial_owner
                or maximum_retries_per_request != 0
                or security.get('security_type') not in {'common_stock', 'ordinary_shares'}):
            raise AcquisitionDenied('sec_archive_domestic_no_retry_scope_required')
        plan['sec_archive_slot_cap'] = sec_archive_slot_cap
        names['SEC_MAX_ARCHIVED_SUBMISSION_FILES'] = sec_archive_slot_cap
        names['SEC_MAX_DISCOVERY_REQUESTS'] += sec_archive_slot_cap
        names['SEC_MAX_DISCOVERY_PAGES_OR_INDEX_FILES'] += sec_archive_slot_cap
        plan['maximum_logical_requests'] += sec_archive_slot_cap
        plan['maximum_HTTP_attempts'] += sec_archive_slot_cap
        names['SEC_MAX_TOTAL_LOGICAL_REQUESTS_PER_SUBJECT'] = plan['maximum_logical_requests']
    if recent_interim and exact_financial_owner and '6-K' in forms and fpi_nomination is None:
        from app.services.sec_current_financial_candidates import DISCOVERY
        from app.config import get_settings
        plan['interim_discovery'] = DISCOVERY
        plan['interim_cadence_days'] = get_settings().financial_reporting_cadence_days
    if fpi_nomination is not None:
        from app.services.sec_current_financial_candidates import NOMINATED_CONTRACT, validate_nomination
        nomination = validate_nomination(fpi_nomination, plan)
        plan.update(fpi_candidate_contract=NOMINATED_CONTRACT, fpi_nomination=nomination)
    return plan


_SEC_ARCHIVE_NAMES = ('form', 'accessionNumber', 'primaryDocument', 'filingDate',
                      'reportDate', 'acceptanceDateTime')


def _sec_archive_day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise AcquisitionDenied('SEC_ARCHIVE_DATE_UNRESOLVED')
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise AcquisitionDenied('SEC_ARCHIVE_DATE_UNRESOLVED') from exc


def _sec_archive_rows(columns, *, periodic_only=False, forms=()):
    required = _SEC_ARCHIVE_NAMES[:-1]
    if not isinstance(columns, dict) or not all(isinstance(columns.get(k), list) for k in required):
        raise AcquisitionDenied('SEC_ARCHIVE_COLUMNS_UNRESOLVED')
    if len({len(columns[k]) for k in required}) != 1:
        raise AcquisitionDenied('SEC_ARCHIVE_COLUMNS_UNRESOLVED')
    size = len(columns['form'])
    acceptance = columns.get('acceptanceDateTime', [''] * size)
    if not isinstance(acceptance, list) or len(acceptance) != size:
        raise AcquisitionDenied('SEC_ARCHIVE_COLUMNS_UNRESOLVED')
    for values in zip(*(columns[k] for k in required), acceptance, strict=True):
        row = dict(zip(_SEC_ARCHIVE_NAMES, values, strict=True))
        if not periodic_only or row['form'] in forms:
            yield row


def sec_archive_files(payload, plan):
    """Select all files that can affect current, prior or TTM, not all filings.

    Earlier archives may be omitted only if a verified recent report period
    dominates every archived filing date, and the archive ends before the
    earliest previous-year / TTM report date allowed by the existing selectors.
    """
    cap = plan.get('sec_archive_slot_cap', 0)
    if not cap:
        return []
    if (str(payload.get('cik', '')).lstrip('0') != plan['issuer'].lstrip('0')):
        raise AcquisitionDenied('SECURITY_IDENTITY_UNRESOLVED')
    filings = payload.get('filings', {})
    files = filings.get('files')
    if not isinstance(files, list):
        raise AcquisitionDenied('SEC_ARCHIVE_INDEX_UNRESOLVED')
    begin, cutoff = _sec_archive_day(plan['begin']), _sec_archive_day(plan['cutoff'][:10])
    relevant = []
    seen = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise AcquisitionDenied('SEC_ARCHIVE_INDEX_UNRESOLVED')
        last = _sec_archive_day(entry.get('filingTo'))
        # Do not impose new schema requirements on out-of-window legacy files.
        if last < begin:
            continue
        first = _sec_archive_day(entry.get('filingFrom'))
        if first > last:
            raise AcquisitionDenied('SEC_ARCHIVE_DATE_UNRESOLVED')
        if first > cutoff:
            continue
        name = entry.get('name')
        if (not isinstance(name, str) or not re.fullmatch(
                rf'CIK{plan["issuer"]}-submissions-\d{{3,}}\.json', name)
                or name in seen or type(entry.get('filingCount')) is not int
                or entry['filingCount'] < 1):
            raise AcquisitionDenied('SEC_ARCHIVE_INDEX_UNRESOLVED')
        seen.add(name)
        relevant.append((last, first, {k: entry[k] for k in ('name', 'filingFrom', 'filingTo', 'filingCount')}))
    if not relevant:
        return []
    recent = []
    for row in _sec_archive_rows(filings.get('recent'), periodic_only=True, forms=plan['forms']):
        filed = _sec_archive_day(row['filingDate'])
        if begin <= filed <= cutoff:
            # Unknown or inverted report dates cannot narrow required coverage.
            report = _sec_archive_day(row['reportDate']) if row['reportDate'] else None
            if report and report > filed:
                raise AcquisitionDenied('SEC_ARCHIVE_DATE_UNRESOLVED')
            recent.append((report or filed, row['filingDate'], row['accessionNumber'], report))
    if recent:
        current = max(recent, key=lambda x: x[:3])
        if current[3] and current[0] > max(item[0] for item in relevant):
            floor = max(begin, current[0] - timedelta(days=400))
            relevant = [item for item in relevant if item[0] >= floor]
    ordered = [item[2] for item in sorted(relevant, key=lambda x: (x[0], x[1], x[2]['name']), reverse=True)]
    if len(ordered) > cap:
        raise AcquisitionDenied('SEC_ARCHIVE_DISCOVERY_BOUND_EXHAUSTED')
    return ordered


def sec_archive_url(entry):
    return 'https://data.sec.gov/submissions/' + entry['name']


def sec_discovery_with_archives(payload, plan, archives):
    """Return a derived lookup only; raw discovery/archives stay in receipts."""
    if not plan.get('sec_archive_slot_cap'):
        if archives:
            raise AcquisitionDenied('SEC_ARCHIVE_OUTSIDE_PLAN')
        return payload
    selected = sec_archive_files(payload, plan)
    if len(archives) != len(selected):
        raise AcquisitionDenied('SEC_ARCHIVE_DISCOVERY_INCOMPLETE')
    if not selected and not any(not f.get('filingTo') or f['filingTo'] >= plan['begin']
                                for f in payload['filings']['files']):
        # Ordinary recent-only filers keep their identical existing selection.
        return payload
    rows = {}
    cutoff, begin = plan['cutoff'][:10], plan['begin']

    def add(row):
        if row['form'] not in plan['forms'] or not begin <= row['filingDate'] <= cutoff:
            return
        filed = _sec_archive_day(row['filingDate'])
        report = _sec_archive_day(row['reportDate']) if row['reportDate'] else None
        if report and report > filed:
            raise AcquisitionDenied('SEC_ARCHIVE_DATE_UNRESOLVED')
        key = row['accessionNumber']
        if key in rows and row != rows[key]:
            raise AcquisitionDenied('SEC_ARCHIVE_ACCESSION_CONFLICT')
        rows.setdefault(key, row)

    for row in _sec_archive_rows(payload['filings']['recent'], periodic_only=True, forms=plan['forms']):
        add(row)
    for expected, (url, columns) in zip(selected, archives, strict=True):
        if url != sec_archive_url(expected):
            raise AcquisitionDenied('SEC_ARCHIVE_RESPONSE_SCOPE_MISMATCH')
        if not isinstance(columns, dict) or not isinstance(columns.get('filingDate'), list):
            raise AcquisitionDenied('SEC_ARCHIVE_COLUMNS_UNRESOLVED')
        if len(columns['filingDate']) != expected['filingCount']:
            raise AcquisitionDenied('SEC_ARCHIVE_FILE_COUNT_MISMATCH')
        # Even nonperiodic rows establish that the advertised shard is closed.
        days = [_sec_archive_day(value) for value in columns['filingDate']]
        if (min(days).isoformat() != expected['filingFrom'] or max(days).isoformat() != expected['filingTo']):
            raise AcquisitionDenied('SEC_ARCHIVE_FILE_RANGE_MISMATCH')
        for row in _sec_archive_rows(columns, periodic_only=True, forms=plan['forms']):
            add(row)
    # The independent ordinary SEC and TTM selectors retain their own period,
    # candidate, accession, appearance and cutoff tests. The synthetic lookup
    # is never written or presented as a provider response.
    if len(rows) > plan['limits']['candidates']:
        raise AcquisitionDenied('SEC_DISCOVERY_BOUND_EXHAUSTED')
    return {'cik': payload['cik'], 'filings': {
        'recent': {k: [r[k] for r in rows.values()] for k in _SEC_ARCHIVE_NAMES}, 'files': []}}


def sec_selection(payload, plan):
    if str(payload.get("cik", "")).lstrip("0") != plan["issuer"].lstrip("0"):
        raise AcquisitionDenied("SECURITY_IDENTITY_UNRESOLVED")
    recent = payload.get("filings", {}).get("recent", {})
    names = ("form", "accessionNumber", "primaryDocument", "filingDate", "reportDate")
    if not all(isinstance(recent.get(k), list) for k in names):
        raise AcquisitionDenied("DOCUMENT_UNAVAILABLE")
    if len({len(recent[k]) for k in names}) != 1:
        raise AcquisitionDenied("LINEAGE_UNRESOLVED")
    rows = [dict(zip(names, values, strict=True)) for values in zip(*(recent[k] for k in names), strict=True)]
    cutoff = plan["cutoff"][:10]
    candidates = [r for r in rows if r["form"] in plan["forms"] and plan["begin"] <= r["filingDate"] <= cutoff]
    # Historical submission files may contain filings in the requested window.
    # This route authorizes recent only, so it cannot silently claim full discovery.
    archived = payload.get("filings", {}).get("files", [])
    if any(not f.get("filingTo") or f["filingTo"] >= plan["begin"] for f in archived):
        raise AcquisitionDenied("SEC_DISCOVERY_BOUND_EXHAUSTED")
    if len(candidates) > plan["limits"]["candidates"]:
        raise AcquisitionDenied("SEC_DISCOVERY_BOUND_EXHAUSTED")
    for r in candidates:
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", r["accessionNumber"]):
            raise AcquisitionDenied("LINEAGE_UNRESOLVED")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", r["primaryDocument"]):
            raise AcquisitionDenied("DOCUMENT_UNAVAILABLE")
    if plan.get('financial_owner_policy') == 'EXACT_FISCAL_ANNUAL_AND_CURRENT_FPI_V1' and '6-K' in plan['forms']:
        from app.services.sec_current_financial_candidates import candidate_plan
        return candidate_plan(candidates, plan)['candidates']
    selected = []
    groups = [candidates] if '10-Q' in plan['forms'] else [
        [r for r in candidates if r["form"].split('/')[0] == form] for form in ('6-K','20-F')]
    for group in groups:
        if not group:
            continue
        # An absent report date is not fabricated. Filing date selects discovery,
        # while extraction must still prove the economic period independently.
        current = max(group, key=lambda r: (r["reportDate"] or r["filingDate"], r["filingDate"], r["accessionNumber"]))
        selected.append({**current, "role": "current"})
        if current["reportDate"]:
            end = date.fromisoformat(current["reportDate"])
            peers = [r for r in group if r["reportDate"] and r["form"].split('/')[0] == current["form"].split('/')[0]
                     and 330 <= (end - date.fromisoformat(r["reportDate"])).days <= 400]
            if peers:
                prior = max(peers, key=lambda r: (r["reportDate"], r["filingDate"], r["accessionNumber"]))
                selected.append({**prior, "role": "prior"})
    return selected


def sec_base(plan, filing):
    return f'https://www.sec.gov/Archives/edgar/data/{int(plan["issuer"])}/{filing["accessionNumber"].replace("-", "")}/'


def sec_ttm_selection(discovery, companyfacts, plan, filings):
    from app.services.sec_ttm_primary_selection import select_ttm_primaries

    selected = select_ttm_primaries(discovery, companyfacts, plan, filings)
    if any(not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', r['primaryDocument'] or '') for r in selected):
        raise AcquisitionDenied('DOCUMENT_UNAVAILABLE')
    return selected


def sec_document_identity(url, plan, filing):
    """Drop only a fragment inside the exact SEC issuer/accession document."""
    parsed = urlsplit(url)
    base = sec_base(plan, filing)
    canonical = parsed._replace(fragment='').geturl()
    if (parsed.scheme != 'https' or parsed.netloc != 'www.sec.gov'
            or '?' in url.split('#', 1)[0] or not canonical.startswith(base)
            or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', canonical[len(base):])
            or canonical[len(base):] in {'.', '..'}):
        raise AcquisitionDenied('SEC_DOCUMENT_SOURCE_SCOPE_DENIED')
    return canonical


def exhibit_identities(index, primary_text, plan, filing):
    """Retain original aliases for audit; intra-primary anchors need no request."""
    base = sec_base(plan, filing)
    primary = base + filing['primaryDocument']
    urls = set()
    for item in index.get('directory', {}).get('item', []):
        name = str(item.get('name', ''))
        if re.search(r'(?:ex-?99|earn|result|release|financial)', name.lower()):
            urls.add(base + name)
    for href, _label in _linked_documents(primary_text):
        # Reject traversal before URL joining can erase it.
        if any(p in {'.', '..'} for p in urlsplit(href).path.split('/')) or '%' in urlsplit(href).path:
            raise AcquisitionDenied('SEC_DOCUMENT_SOURCE_SCOPE_DENIED')
        urls.add(str(httpx.URL(primary).join(href)))
    return [{'original_url': u, 'document_identity': sec_document_identity(u, plan, filing),
             'already_captured_primary': sec_document_identity(u, plan, filing) == primary}
            for u in sorted(urls)]


def exhibit_selection(index, primary_text, plan, filing):
    if plan.get('financial_owner_policy'):
        from app.services.fpi_filing_document_graph import document_slot_plan
        slots = document_slot_plan(index, primary_text, plan, filing)
        if slots['status'] != 'PASS':
            raise AcquisitionDenied(slots['denial_reason'])
        return slots['selected_urls']
    aliases = exhibit_identities(index, primary_text, plan, filing)
    urls = {r['document_identity'] for r in aliases if not r['already_captured_primary']}
    if len(urls) > plan["limits"]["linked_exhibits"]:
        raise AcquisitionDenied("SEC_DOCUMENT_BOUND_EXHAUSTED")
    return sorted(urls)


def dart_selection(rows, plan):
    if len(rows) > plan["limits"]["candidates"]:
        raise AcquisitionDenied("OPENDART_DISCOVERY_BOUND_EXHAUSTED")
    if any(r.get("corp_code") != plan["issuer"] for r in rows):
        raise AcquisitionDenied("SECURITY_IDENTITY_UNRESOLVED")
    if any(not re.fullmatch(r'\d{8}', str(r.get('rcept_dt') or '')) or
           not plan['begin'].replace('-','') <= r['rcept_dt'] <= plan['cutoff'][:10].replace('-','') for r in rows):
        raise AcquisitionDenied('DISCOVERY_DATE_WINDOW_MISMATCH')
    selected, history = authoritative_filings(rows, ticker=plan["ticker"], corp_code=plan["issuer"], limit=1)
    if not selected:
        return []
    current = selected[0]
    prior = [r for r in history if r.report_code == current.report_code and r.business_year == current.business_year - 1]
    return [("current", current)] + ([("prior", max(prior, key=lambda r: (r.receipt_date, r.correction, r.receipt_no)))] if prior else [])


def retryable(exc=None, status=None, provider_status=None):
    if provider_status is not None:
        return provider_status == "800"
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, TimeoutError)) or status in {408, 429, 500, 502, 503, 504}


class BoundedReader:
    authorization_denial_is_systemic = True

    def response_metadata(self, response):
        return {}

    def __init__(self, plan, output, *, api_key=None, user_agent=None, transport=None, guard=None):
        self.plan = json.loads(json.dumps(plan))
        self.max_attempts = self.plan.get('maximum_attempts_per_request', 3)
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise SystemicStop('invalid_transport_attempt_limit')
        self.plan_sha = digest(plan)
        self.output = output
        self.api_key = api_key
        self.user_agent = user_agent
        self.transport = transport
        self.guard = guard
        self.logical = 0
        self.attempts = 0
        self.stage_counts = {}
        self.receipts = []
        self.filings = []
        self.filing_counts = {}
        self.capital_filings = []
        self.sec_archives = None

    def freeze_sec_archive_files(self, discovery):
        if self.sec_archives is not None:
            raise SystemicStop("sec_archive_selection_already_frozen")
        self.sec_archives = sec_archive_files(discovery, self.plan)
        if self.plan.get("sec_archive_slot_cap"):
            durable_json(self.output / "sec-archive-selection.json", self.sec_archives, exclusive=True)
        return self.sec_archives

    def select(self, filings):
        if self.filings:
            raise SystemicStop("filing_selection_already_frozen")
        for role in ('current', 'prior'):
            if sum(r['role'] == role for r in filings) > self.plan['limits'][role]:
                raise SystemicStop("filing_selection_budget_exceeded")
        extra = [r['accessionNumber'] for r in filings if r['role'] == 'ttm_operand']
        if (len(set(extra)) != len(extra) or len(extra) > ttm_slot_cap(self.plan)
                or (not self.plan.get('sec_ttm_slot_cap') and set(extra) - set(self.plan.get('sec_ttm_accessions', ())))
                or set(extra) & {r.get('accessionNumber') for r in filings if r['role'] != 'ttm_operand'}):
            raise SystemicStop('sec_ttm_outside_frozen_accessions')
        self.filings = json.loads(json.dumps(filings))
        durable_json(self.output / 'selected-filings.json', self.filings, exclusive=True)

    def _scope(self, stage, url, params):
        plan = self.plan
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.query or parsed.fragment or parsed.username:
            raise SystemicStop("unexpected_provider_request")
        if plan["provider"] == "sec_edgar":
            if stage == 'sec_archive_discovery':
                if (params or self.sec_archives is None or url not in
                        {sec_archive_url(entry) for entry in self.sec_archives}):
                    raise SystemicStop('unexpected_sec_archive_request')
                return
            allowed = {"discovery": f'https://data.sec.gov/submissions/CIK{plan["issuer"]}.json',
                "companyfacts": f'https://data.sec.gov/api/xbrl/companyfacts/CIK{plan["issuer"]}.json'}
            if params or (stage in allowed and url != allowed[stage]):
                raise SystemicStop("unexpected_provider_request")
            if stage not in allowed and (stage not in {"index", "document"} or not re.fullmatch(
                    rf'https://www\.sec\.gov/Archives/edgar/data/{int(plan["issuer"])}/\d{{18}}/[A-Za-z0-9_.-]+', url)):
                raise SystemicStop("unexpected_provider_request")
        else:
            if stage == 'dart_capital_discovery':
                from app.services.dart_capital_disclosure import list_params
                if (not plan.get('dart_capital_disclosures') or url != LIST_ENDPOINT
                        or params != list_params(plan)):
                    raise SystemicStop('unexpected_dart_capital_index_request')
                return
            if stage == 'dart_report':
                if plan.get('dart_capital_disclosures') and url == DART_REPORT_URL and any(
                        params == {'rcept_no': r['receipt_no']} for r in self.capital_filings):
                    return
                current = [f for f in self.filings if f['role'] == 'current']
                if (not plan.get('dart_business_report') or len(current) != 1 or url != DART_REPORT_URL
                        or not re.fullmatch(r'[0-9]{14}', str(current[0]['receipt_no']))
                        or params != {'rcept_no': current[0]['receipt_no']}):
                    raise SystemicStop('unexpected_dart_report_request')
                return
            if stage not in {"discovery", "statement"} or url != {"discovery": LIST_ENDPOINT, "statement": STATEMENT_ENDPOINT}[stage]:
                raise SystemicStop("unexpected_provider_request")
            if params.get("corp_code") != plan["issuer"] or "crtfc_key" in params:
                raise SystemicStop("unexpected_issuer_or_secret_in_plan")

    async def read(self, stage, url, params=None, *, filing=None):
        params = dict(params or {})
        self._scope(stage, url, params)
        if digest(self.plan) != self.plan_sha:
            raise SystemicStop("plan_drift")
        limits = self.plan["limits"]
        if stage == 'dart_report' and filing not in (
                [f for f in self.filings if f['role'] == 'current'] + self.capital_filings):
            raise SystemicStop('report_not_in_frozen_selection')
        if stage in {'document', 'index', 'statement'}:
            if stage == 'statement':
                selected = [r for r in self.filings if r['receipt_no'] == (filing or {}).get('receipt_no')]
                if len(selected) != 1 or filing.get('basis') not in {'CFS', 'OFS'} or params != {
                        'corp_code': self.plan['issuer'], 'bsns_year': selected[0]['business_year'],
                        'reprt_code': selected[0]['report_code'], 'fs_div': filing['basis']}:
                    raise SystemicStop('statement_not_in_frozen_selection')
                key = filing['receipt_no']
            else:
                if (filing not in self.filings or not url.startswith(sec_base(self.plan, filing))
                        or filing['role'] == 'ttm_operand' and
                        (stage != 'document' or url != sec_base(self.plan, filing) + filing['primaryDocument'])):
                    raise SystemicStop('document_not_in_frozen_selection')
                key = filing['accessionNumber']
            field = (key, stage)
            limit = limits['indexes_per_filing'] if stage == 'index' else limits['documents_per_filing']
            if self.filing_counts.get(field, 0) >= limit:
                raise SystemicStop('per_filing_document_budget_exceeded')
            self.filing_counts[field] = self.filing_counts.get(field, 0) + 1
        if self.plan['provider'] == 'opendart' and stage == 'discovery':
            page = self.stage_counts.get(stage, 0) + 1
            if params != {'corp_code': self.plan['issuer'], 'bgn_de': self.plan['begin'].replace('-', ''),
                    'end_de': self.plan['cutoff'][:10].replace('-', ''), 'pblntf_ty': 'A',
                    'last_reprt_at': 'N', 'page_count': 100, 'page_no': page}:
                raise SystemicStop('discovery_outside_frozen_window')
        maximum = {"dart_report": int(bool(self.plan.get("dart_business_report"))) +
                   self.plan['named_caps'].get('DART_MAX_CAPITAL_REPORT_DOCUMENTS', 0),
                   "dart_capital_discovery": int(bool(self.plan.get("dart_capital_disclosures"))),
                   "discovery": limits["discovery"], "companyfacts": limits["companyfacts"],
            "sec_archive_discovery": self.plan.get("sec_archive_slot_cap", 0),
            "index": (limits["current"] + limits["prior"]) * limits["indexes_per_filing"],
            "document": (limits["current"] + limits["prior"]) * limits["documents_per_filing"]
                        + ttm_slot_cap(self.plan),
            "statement": (limits["current"] + limits["prior"]) * limits["documents_per_filing"]}[stage]
        if self.logical >= self.plan["maximum_logical_requests"] or self.stage_counts.get(stage, 0) >= maximum:
            raise SystemicStop("request_budget_enforcement_stop")
        self.logical += 1
        self.stage_counts[stage] = self.stage_counts.get(stage, 0) + 1
        name = f'request-{self.logical:03d}'
        frozen = {"stage": stage, "method": "GET", "url": url, "params": params, "filing": filing,
            "plan_sha256": self.plan_sha, "logical_id": self.plan["ticker"] + ":" + name}
        durable_json(self.output / (name + '.plan.json'), frozen, exclusive=True)
        request_sha = digest(frozen)
        wire_params = {**params, "crtfc_key": self.api_key} if self.plan["provider"] == "opendart" else params
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"} if self.user_agent else {}
        for attempt in range(1, self.max_attempts + 1):
            if self.guard:
                self.guard()
            self.attempts += 1
            started = datetime.now(timezone.utc).isoformat()
            receipt = {"logical_id": frozen["logical_id"], "stage": stage, "plan_sha256": self.plan_sha,
                "request_sha256": request_sha, "attempt": attempt, "attempt_ordinal": self.attempts,
                "started_at": started, "timeout_seconds": 600, "retry": attempt > 1,
                "retry_reason": self.receipts[-1]["failure_class"] if attempt > 1 else None,
                "page": params.get("page_no"), "filing": filing}
            artifact_name = f'{name}-attempt-{attempt}'
            durable_json(self.output / (artifact_name + '.start.json'), receipt, exclusive=True)
            raw, status, provider_status, error, systemic = None, None, None, None, None
            try:
                async with httpx.AsyncClient(timeout=600, follow_redirects=False, headers=headers, transport=self.transport) as client:
                    response = await asyncio.wait_for(client.get(url, params=wire_params), timeout=600)
                raw, status = response.content, response.status_code
                receipt.update(self.response_metadata(response))
                if self.api_key and self.api_key.encode() in raw:
                    raise SystemicStop("provider_response_secret_echo")
                if status in {401, 403} and self.authorization_denial_is_systemic:
                    raise SystemicStop("provider_authorization_denied")
                if stage == 'dart_report' and status == 200:
                    provider_status = document_error_status(raw)
                    if provider_status and provider_status not in {'013', '014'}:
                        raise SystemicStop('dart_document_provider_denied:' + str(provider_status))
                    extract_dart_xml(raw, filing['receipt_no'], corp_code=filing['corp_code'], report_code=filing.get('report_code'))
                elif self.plan["provider"] == "opendart" and status == 200:
                    provider_status = response.json().get("status")
                    if stage == 'dart_capital_discovery' and provider_status not in {None, '000','013'}:
                        raise SystemicStop('dart_capital_provider_denied:' + str(provider_status))
                failed = status != 200 or (provider_status not in {None, "000", "013"})
                transient = retryable(status=status, provider_status=provider_status)
                failure = "TRANSIENT_PROVIDER" if failed and transient else "PROVIDER_DENIAL" if failed else None
            except SystemicStop as exc:
                systemic, transient, failure = str(exc), False, 'SYSTEMIC_STOP'
                if systemic == 'provider_response_secret_echo':
                    raw = None
            except (httpx.HTTPError, TimeoutError, ValueError) as exc:
                error = type(exc).__name__
                transient = retryable(exc=exc)
                failure = "TRANSIENT_TRANSPORT" if transient else "NONRETRYABLE_TRANSPORT_OR_SCHEMA"
            receipt.update(finished_at=datetime.now(timezone.utc).isoformat(), HTTP_status=status,
                provider_status=provider_status, error_type=error, failure_class=failure,
                systemic_reason=systemic,
                raw_sha256=sha256_bytes(raw) if raw is not None else None,
                artifact=artifact_name + '.body' if raw is not None else None)
            if raw is not None:
                durable_bytes(self.output / receipt['artifact'], raw, exclusive=True)
            durable_json(self.output / (artifact_name + '.receipt.json'), receipt, exclusive=True)
            self.receipts.append(receipt)
            if systemic:
                raise SystemicStop(systemic)
            if not failure:
                return raw, receipt
            if not transient or attempt == self.max_attempts:
                raise AcquisitionDenied(failure)
            await asyncio.sleep(attempt)
        raise AssertionError("unreachable")


async def collect(reader):
    plan = reader.plan
    output = {"plan_sha256": reader.plan_sha, "selected_filings": [], "documents": [], "denials": []}
    reader.output_state = output
    if plan["provider"] == "sec_edgar":
        raw, _receipt = await reader.read("discovery", f'https://data.sec.gov/submissions/CIK{plan["issuer"]}.json')
        discovery = json.loads(raw)
        if plan.get('sec_archive_slot_cap'):
            archives = []
            output['sec_archives'] = []
            for entry in reader.freeze_sec_archive_files(discovery):
                url = sec_archive_url(entry)
                raw, receipt = await reader.read('sec_archive_discovery', url)
                archives.append((url, json.loads(raw)))
                output['sec_archives'].append({'file': entry, 'url': url, 'artifact': receipt['artifact']})
            discovery = sec_discovery_with_archives(discovery, plan, archives)
        filings = sec_selection(discovery, plan)
        if plan.get('financial_owner_policy') and '6-K' in plan['forms']:
            from app.services.sec_current_financial_candidates import candidate_plan
            payload = json.loads(raw)['filings']['recent']
            names = ('form', 'accessionNumber', 'primaryDocument', 'filingDate', 'reportDate')
            rows = [dict(zip(names, values, strict=True)) for values in zip(*(payload[n] for n in names), strict=True)]
            rows = [r for r in rows if r['form'] in plan['forms'] and plan['begin'] <= r['filingDate'] <= plan['cutoff'][:10]]
            output['current_candidate_plan'] = candidate_plan(rows, plan)
            durable_json(reader.output / 'fpi-current-financial-candidate-plan.json', output['current_candidate_plan'], exclusive=True)
        output["selected_filings"] = filings
        # The opt-in selector requires both response parents before choosing
        # additional valuation-only filings; legacy selection is unchanged.
        ttm_enabled = bool(ttm_slot_cap(plan))
        if not ttm_enabled:
            reader.select(filings)
        payload = None
        try:
            raw, receipt = await reader.read("companyfacts", f'https://data.sec.gov/api/xbrl/companyfacts/CIK{plan["issuer"]}.json')
        except SystemicStop:
            raise
        except AcquisitionDenied as exc:
            output['source_notes']=[{'stage':'companyfacts','reason':str(exc)}]
        else:
            payload = json.loads(raw)
            if str(payload.get("cik", "")).lstrip("0") != plan["issuer"].lstrip("0"):
                raise AcquisitionDenied("SECURITY_IDENTITY_UNRESOLVED")
            output["companyfacts_artifact"] = receipt["artifact"]
        if ttm_enabled:
            ttm = sec_ttm_selection(discovery, payload, plan, filings)
            output.update(ttm_filings=ttm, ttm_documents=[])
            reader.select(filings + ttm)
        for filing in filings:
            base = sec_base(plan, filing)
            index = {}
            if plan["limits"]["indexes_per_filing"]:
                raw, _ = await reader.read("index", base + 'index.json', filing=filing)
                index = json.loads(raw)
            raw, receipt = await reader.read("document", base + filing["primaryDocument"], filing=filing)
            output["documents"].append({"filing": filing, "artifact": receipt["artifact"], "url": base + filing["primaryDocument"]})
            if plan["limits"]["linked_exhibits"]:
                if plan.get('financial_owner_policy'):
                    from app.services.fpi_filing_document_graph import document_slot_plan
                    slots = document_slot_plan(index, raw.decode('utf-8', errors='replace'), plan, filing)
                    output.setdefault('document_slot_plans', []).append(slots)
                    durable_json(reader.output / ('fpi-document-slots-' + filing['accessionNumber'] + '.json'), slots, exclusive=True)
                try:
                    exhibits = exhibit_selection(index, raw.decode('utf-8', errors='replace'), plan, filing)
                except AcquisitionDenied as exc:
                    output["denials"].append(str(exc))
                    continue
                for url in exhibits:
                    raw, receipt = await reader.read("document", url, filing=filing)
                    output["documents"].append({"filing": filing, "artifact": receipt["artifact"], "url": url})
        if ttm_enabled:
            for filing in ttm:
                url = sec_base(plan, filing) + filing['primaryDocument']
                try:
                    _, receipt = await reader.read('document', url, filing=filing)
                except SystemicStop:
                    raise
                except AcquisitionDenied as exc:
                    failed = reader.receipts[-1] if reader.receipts else {}
                    status = failed.get('HTTP_status')
                    if failed.get('filing') != filing or status is None or 300 <= status < 400:
                        raise SystemicStop('sec_ttm_primary_outcome_unverified_or_redirected') from exc
                    output.setdefault('ttm_document_notes', []).append({
                        'accessionNumber': filing['accessionNumber'], 'reason': str(exc)})
                else:
                    output['ttm_documents'].append(dict(filing=filing, artifact=receipt['artifact'], url=url))
        if plan.get('financial_owner_policy') and plan['limits']['linked_exhibits']:
            from app.services.fpi_filing_document_graph import terminal_slots, frozen_slot_accounting
            output['document_slot_accounting'] = [terminal_slots(s, output['documents'], reader.receipts)
                for s in output.get('document_slot_plans', [])]
            durable_json(reader.output / 'fpi-document-slot-accounting.json', output['document_slot_accounting'], exclusive=True)
            output['frozen_slot_accounting'] = frozen_slot_accounting(plan, filings,
                output.get('document_slot_plans', []), reader.receipts)
            durable_json(reader.output / 'fpi-frozen-slot-accounting.json', output['frozen_slot_accounting'], exclusive=True)
    else:
        rows = []
        for page in range(1, plan["limits"]["discovery"] + 1):
            params = {"corp_code": plan["issuer"], "bgn_de": plan["begin"].replace('-', ''),
                "end_de": plan["cutoff"][:10].replace('-', ''), "pblntf_ty": "A", "last_reprt_at": "N",
                "page_count": 100, "page_no": page}
            raw, _ = await reader.read("discovery", LIST_ENDPOINT, params)
            payload = json.loads(raw)
            rows.extend(payload.get("list", []))
            total = int(payload.get("total_page") or 1)
            if total > plan["limits"]["discovery"]:
                raise AcquisitionDenied("OPENDART_DISCOVERY_BOUND_EXHAUSTED")
            if page >= total:
                break
        filings = dart_selection(rows, plan)
        output["selected_filings"] = [{"role": role, **asdict(filing), "receipt_date": filing.receipt_date.isoformat()} for role, filing in filings]
        reader.select(output["selected_filings"])
        for role, filing in filings:
            for basis in ('CFS', 'OFS'):
                params = {"corp_code": plan["issuer"], "bsns_year": filing.business_year,
                    "reprt_code": filing.report_code, "fs_div": basis}
                metadata = {"role": role, "receipt_no": filing.receipt_no, "basis": basis}
                raw, receipt = await reader.read("statement", STATEMENT_ENDPOINT, params, filing=metadata)
                output["documents"].append({"filing": metadata, "artifact": receipt["artifact"]})
        if plan.get('dart_business_report'):
            current = next((f for f in output['selected_filings'] if f['role'] == 'current'), None)
            report = {'status': 'UNAVAILABLE', 'filing': current}
            output['dart_report'] = report
            if eligible_report_filing(rows, current):
                try:
                    _, receipt = await reader.read('dart_report', DART_REPORT_URL,
                        {'rcept_no': current['receipt_no']}, filing=current)
                except SystemicStop:
                    raise
                except AcquisitionDenied as exc:
                    report['reason'] = str(exc)
                else:
                    report.update(status='RETAINED' if receipt['attempt'] == 0 else 'CAPTURED',
                                  artifact=receipt['artifact'])
            else:
                report['reason'] = 'NO_ELIGIBLE_CURRENT_RECEIPT'
        if plan.get('dart_capital_disclosures'):
            from app.services.dart_capital_disclosure import list_params, selection
            report = dict(index_artifact=None, selected=[], documents=[], index_scope='INDEX_UNAVAILABLE')
            output['dart_capital_disclosures'] = report
            try:
                raw, receipt = await reader.read('dart_capital_discovery', LIST_ENDPOINT, list_params(plan))
            except SystemicStop:
                raise
            except AcquisitionDenied:
                pass
            else:
                selected, scope = selection(json.loads(raw), plan)
                report.update(index_artifact=receipt['artifact'], selected=selected, index_scope=scope)
                reader.capital_filings = selected
                for filing in selected:
                    try:
                        _, receipt = await reader.read('dart_report', DART_REPORT_URL,
                            {'rcept_no': filing['receipt_no']}, filing=filing)
                    except SystemicStop:
                        raise
                    except AcquisitionDenied:
                        continue
                    else:
                        report['documents'].append(dict(filing=filing, artifact=receipt['artifact']))
    return output
