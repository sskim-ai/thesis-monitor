"""Replay one SEC primary document from separately pinned opening receipts."""

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from app.providers.filings import SecEdgarProvider
from app.services.filing_excerpt_display import ordinary_filing_quote, qualitative_filing_excerpt
from app.services.market_session import NEW_YORK
from app.services.official_security_identity_service import _inline_xbrl_facts
from app.services.preopen_sources import _incremental, _instant, _sec_filings, _window
from app.services.reported_filing_context import extract_filing, select_observations
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest

_SHA = re.compile('[a-f0-9]{64}')
OPENING_SEC_BODY_LIMIT = 4_000_000
_MAX_RECEIPT_BYTES = 16_000


@dataclass(frozen=True)
class RetainedSecFiling:
    """References to already retained evidence, never a provider request."""
    directory: Path
    submissions_receipt_sha256: str
    primary_receipt_sha256: str


def _read_capture(directory, pin, topic):
    if not _SHA.fullmatch(pin):
        raise ValueError('OPENING_FILING_RECEIPT_PIN_INVALID')
    path = plain_path(directory / f'receipt-{pin}.json')
    if not path.is_file() or path.stat().st_size > _MAX_RECEIPT_BYTES:
        raise ValueError('OPENING_FILING_RECEIPT_UNAVAILABLE')
    receipt = json.loads(path.read_bytes())
    raw_sha = receipt.get('raw_sha256') or ''
    size = receipt.get('raw_bytes')
    outcomes = {'PARSED', 'RESPONSE_CAPTURED'} if topic == 'filing_document' else {'PARSED'}
    if (digest(receipt) != pin or receipt.get('provider') != 'sec_edgar' or receipt.get('topic') != topic
            or receipt.get('http_status') != 200 or receipt.get('read_outcome') not in outcomes
            or receipt.get('body_status') != 'RETAINED' or not _SHA.fullmatch(raw_sha)
            or receipt.get('body_path') != f'source/body-{raw_sha}.bin'
            or type(size) is not int or not 0 < size <= OPENING_SEC_BODY_LIMIT):
        raise ValueError('OPENING_FILING_CAPTURE_INVALID')
    body_path = plain_path(directory / f'body-{raw_sha}.bin')
    if not body_path.is_file() or body_path.stat().st_size != size:
        raise ValueError('OPENING_FILING_BODY_UNAVAILABLE')
    body = body_path.read_bytes()
    if len(body) != size or sha256_bytes(body) != raw_sha:
        raise ValueError('OPENING_FILING_BODY_HASH_MISMATCH')
    return receipt, body


def _request_matches(receipt, url):
    parsed = urlsplit(url)
    return (parsed.scheme == 'https' and not (parsed.query or parsed.fragment)
            and receipt.get('request') == dict(method='GET', host=parsed.hostname, path=parsed.path, params=[]))


def _metadata_candidates(metadata, submissions, rows, base_cutoff, cutoff):
    ticker, security_id = metadata.get('ticker'), metadata.get('security_id')
    row, = [row for row in rows if row['ticker'] == ticker]
    security = row['preopen']['security']
    cik = str(security.get('cik', '')).zfill(10)
    if (not ticker or not security_id
            or security['canonical_security_id'] != security_id or not re.fullmatch(r'[0-9]{10}', cik)
            or not _request_matches(metadata, SecEdgarProvider.endpoint_template.format(cik=cik))):
        raise ValueError('OPENING_FILING_SECURITY_MISMATCH')
    start, received = (_instant(metadata.get(field)) for field in ('requested_at', 'received_at'))
    if None in (start, received) or not base_cutoff <= start <= received <= cutoff:
        raise ValueError('OPENING_FILING_CAPTURE_TIME_MISMATCH')
    lower, first, _, previous = _window(row, 'sec_edgar', at=start, base_cutoff=base_cutoff, zone=NEW_YORK)
    candidates, _, _ = _sec_filings(submissions, cik, first=first, today=start.astimezone(NEW_YORK).date())
    candidates = _incremental(candidates, lower=lower, base_cutoff=base_cutoff,
                              previous=previous, checked=received, zone=NEW_YORK)
    counts = Counter(submissions['filings']['recent']['accessionNumber'])
    eligible = [event for event in candidates if event['filing_form'] == '8-K' and event['material']
                and counts[event['id']] == 1 and event.get('published_at') and event.get('filing_date')]
    return eligible, ticker, security, received


def retained_primary_candidates(directory, metadata_pin, rows, *, base_cutoff, cutoff):
    """Resolve eligible primary targets from the captured submissions before any body read."""
    try:
        metadata, raw = _read_capture(directory, metadata_pin, 'filings')
        eligible, _, _, _ = _metadata_candidates(metadata, json.loads(raw), rows, base_cutoff, cutoff)
        return eligible
    except (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError):
        return ()


def _selected_filing(metadata, primary, submissions, rows, base_cutoff, cutoff):
    candidates, ticker, security, received = _metadata_candidates(metadata, submissions, rows, base_cutoff, cutoff)
    if (primary.get('ticker'), primary.get('security_id')) != (ticker, security['canonical_security_id']):
        raise ValueError('OPENING_FILING_SECURITY_MISMATCH')
    doc_start, doc_received = (_instant(primary.get(field)) for field in ('requested_at', 'received_at'))
    if (None in (doc_start, doc_received) or not received <= doc_start <= doc_received <= cutoff
            or doc_received.astimezone(NEW_YORK).date() != cutoff.astimezone(NEW_YORK).date()):
        raise ValueError('OPENING_FILING_CAPTURE_TIME_MISMATCH')
    eligible = [event for event in candidates
                if event['id'] == primary.get('accession') and _request_matches(primary, event['url'])]
    if len(eligible) != 1:
        raise ValueError('OPENING_FILING_NOT_SELECTED')
    return eligible[0], ticker, security


def _context_rows(event, ticker, security, raw):
    document = raw.decode('utf-8-sig')
    cover = _inline_xbrl_facts(document)
    cik_values = {value.zfill(10) for row in cover.values() if (value := row.get('EntityCentralIndexKey'))}
    forms = {value for row in cover.values() if (value := row.get('DocumentType'))}
    if cik_values != {event['issuer_cik']} or forms != {event['filing_form']}:
        raise ValueError('OPENING_FILING_PRIMARY_COVER_MISMATCH')
    filing = dict(form=event['filing_form'], accessionNumber=event['id'],
                  reportDate=event['filing_report_end'], filingDate=event['filing_date'])
    plan = dict(ticker=ticker, issuer=event['issuer_cik'],
                security=dict(canonical_security_id=security['canonical_security_id']))
    prose, _ = extract_filing(plan, filing, event['filing_primary_document'], raw)
    records = []
    for source in select_observations(prose, ()):
        observation = source['observation']
        if source['ref_id'] != digest(observation):
            continue
        excerpt, classification = observation['excerpt'], observation['classification']
        if ordinary_filing_quote(excerpt, dart=False, preserve_period_labels=True):
            records.append(dict(ref_id=source['ref_id'], classification=classification, excerpt=excerpt, literal=True))
        elif indirect := qualitative_filing_excerpt(excerpt, dart=False, classification=classification):
            records.append(dict(ref_id=source['ref_id'], classification=classification, excerpt=indirect, literal=False))
    return records


def attach_retained_sec_filing(sources, rows, reference, *, base_cutoff, cutoff, **capture_details):
    """Keep a qualified filing primary as context. Never infer a material change."""
    coverage = dict(topic='filing_document', provider='sec_edgar',
                    status='UNAVAILABLE', reason='RETAINED_PRIMARY_UNAVAILABLE', **capture_details)
    sources['coverage'].append(coverage)
    if base_cutoff is None:
        return
    try:
        metadata, raw_metadata = _read_capture(reference.directory, reference.submissions_receipt_sha256, 'filings')
        primary, raw_primary = _read_capture(reference.directory, reference.primary_receipt_sha256, 'filing_document')
        event, ticker, security = _selected_filing(metadata, primary, json.loads(raw_metadata), rows, base_cutoff, cutoff)
        context = _context_rows(event, ticker, security, raw_primary)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith('OPENING_FILING_'):
            coverage['reason'] = str(exc)
        return
    bound_review = dict(scope='PRIMARY_ONLY', sha256=primary['raw_sha256'],
        submissions_sha256=metadata['raw_sha256'], document_receipt_sha256=reference.primary_receipt_sha256,
        submissions_receipt_sha256=reference.submissions_receipt_sha256, received_at=primary['received_at'],
        observations=context)
    scoped = sources['events'].setdefault(ticker, [])
    reviewed = dict(event, document_checked=True,
        evidence_scope='FILING_PRIMARY_CONTEXT', document_review=bound_review)
    for index, known in enumerate(scoped):
        if (known.get('provider'), known.get('id')) == ('sec_edgar', event['id']):
            scoped[index] = reviewed
            break
    else:
        scoped.append(reviewed)
    coverage.update(status='RETAINED_CONTEXT', ticker=ticker, security_id=security['canonical_security_id'],
                    reason='PRIMARY_WITHOUT_ECONOMIC_REVIEW', **{k: v for k, v in bound_review.items() if k != 'observations'})
