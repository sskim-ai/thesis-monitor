"""Prior annual filings for the current ordinary-share denominator."""
from datetime import datetime
import json
from pathlib import Path

from app.services.dart_report_artifact import eligible_report_filing, extract_dart_xml
from app.services.unified_run_artifacts import sha256_bytes


def prior_annual_filing(rows, plan, current):
    """Select the newest known original or correction for the preceding fiscal year."""
    from dataclasses import asdict
    from app.services.opendart_financial_recovery_service import authoritative_filings

    if (plan.get('provider') != 'opendart' or not current or current['report_code'] == '11011'
            or any(row.get('corp_code') != plan['issuer'] for row in rows)):
        return None
    cutoff = datetime.fromisoformat(plan['cutoff'])
    from zoneinfo import ZoneInfo
    day = cutoff.astimezone(ZoneInfo('Asia/Seoul')).date()
    _, history = authoritative_filings(rows, ticker=plan['ticker'], corp_code=plan['issuer'])
    matches = [f for f in history if f.report_code == '11011' and f.receipt_date <= day
               and f.business_year == int(current['business_year']) - 1]
    if not matches:
        return None
    selected = max(matches, key=lambda f: (f.receipt_date, f.correction, f.receipt_no))
    result = dict(asdict(selected), receipt_date=selected.receipt_date.isoformat(), role='fiscal_operand')
    return result if eligible_report_filing(rows, result) else None


def retain_prior_annual(store, plan, current, rows, directory, acquisition):
    """Freeze a local copy alongside the current owner evidence. No dispatch slot."""
    from app.services.unified_run_artifacts import durable_bytes

    filing = prior_annual_filing(rows, plan, current)
    if filing is None:
        return
    acquisition['dart_prior_annual'] = {'status': 'UNAVAILABLE', 'filing': filing,
        'reason': 'SELECTED_PRIOR_ANNUAL_NOT_FOUND_IN_RETAINED_SOURCES'}
    try:
        found = store.find(plan, filing)
        if found is None:
            return
        origin, raw = found
        extract_dart_xml(raw, filing['receipt_no'], corp_code=filing['corp_code'], report_code='11011')
    except (OSError, ValueError) as error:
        acquisition['dart_prior_annual']['reason'] = (
            'RETAINED_PRIOR_ANNUAL_READ_FAILED' if isinstance(error, OSError)
            else 'RETAINED_PRIOR_ANNUAL_VERIFICATION_FAILED')
        return
    durable_bytes(Path(directory) / 'dart-prior-annual.zip', raw, exclusive=True)
    acquisition['dart_prior_annual'].update(status='RETAINED', origin=origin,
                                           reason='VERIFIED_ORIGINAL_DOCUMENT_REUSED')


def verified_prior_annual(plan, acquisition, directory, receipts, current):
    from app.services.bounded_financial_projection import _raw
    from app.services.retained_dart_reports import check_origin

    registered = acquisition.get('dart_prior_annual') or {}
    if registered.get('status') != 'RETAINED' or current is None:
        return None
    try:
        directory = Path(directory)
        rows = []
        for receipt in receipts:
            if receipt['stage'] == 'discovery' and not receipt.get('failure_class'):
                rows.extend(json.loads(_raw(directory, receipt['artifact'], receipts)).get('list', []))
        filing = prior_annual_filing(rows, plan, current)
        if not filing or registered['filing'] != filing:
            return None
        path = directory / 'dart-prior-annual.zip'
        if path.is_symlink():
            return None
        raw = path.read_bytes()
        proof = registered['origin']
        received = check_origin(filing, proof, raw)['finished_at']
        if datetime.fromisoformat(received) >= datetime.fromisoformat(plan['cutoff']):
            return None
        xml, member = extract_dart_xml(raw, filing['receipt_no'], corp_code=filing['corp_code'], report_code='11011')
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return xml, dict(ticker=filing['ticker'], corp_code=filing['corp_code'], report_code='11011',
                     business_year=filing['business_year'], receipt_no=filing['receipt_no'],
                     filing_date=filing['receipt_date'], retrieved_at=received, xml_name=member,
                     xml_sha256=sha256_bytes(xml), zip_sha256=sha256_bytes(raw),
                     origin_sha256=proof['pin']['origin_sha256'])
