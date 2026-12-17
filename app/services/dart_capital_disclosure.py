"""Bounded capital-allocation disclosures: exact list/receipt, context only."""
from datetime import datetime, timedelta
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from app.services.dart_report_artifact import DART_REPORT_URL, extract_dart_xml
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest

VERSION = 'DART_CAPITAL_DISCLOSURE_CONTEXT_V1'
CAP = 2
LOOKBACK = 120
_TOPICS = (
    ('value_plan', re.compile(r'기업\s*가치\s*제고|밸류업')),
    ('retirement', re.compile(r'(?:(?:자기\s*주식|자사주).{0,24}(?:소각|취득|매입|처분)|주식\s*소각)')),
    ('payout', re.compile(r'주주\s*환원|배당')),
    ('debt', re.compile(r'차입금.{0,24}(?:상환|감축)|금융비용.{0,24}(?:절감|감축)')),
)


def list_params(plan):
    day = datetime.fromisoformat(plan['cutoff']).astimezone(ZoneInfo('Asia/Seoul')).date()
    return dict(corp_code=plan['issuer'], bgn_de=(day-timedelta(days=LOOKBACK)).strftime('%Y%m%d'),
                end_de=day.strftime('%Y%m%d'), last_reprt_at='N', page_count=100, page_no=1)


def selection(payload, plan):
    """Take only latest independent topics from the one observed list page."""
    if not plan.get('dart_capital_disclosures') or not isinstance(payload, dict):
        return [], 'INDEX_UNAVAILABLE'
    if payload.get('status') == '013':
        return [], 'NO_DISCLOSURES_RETURNED'
    if (payload.get('status') != '000' or payload.get('page_no') != 1
            or not isinstance(payload.get('list'), list) or len(payload['list']) > 100
            or type(payload.get('total_page')) is not int or payload['total_page'] < 1):
        return [], 'INDEX_SHAPE_UNAVAILABLE'
    window = list_params(plan)
    rows = {}
    for row in payload['list']:
        if not isinstance(row, dict):
            continue
        if (row.get('corp_code') != plan['issuer'] or row.get('stock_code') != plan['ticker']
                or not re.fullmatch(r'\d{14}', str(row.get('rcept_no', '')))
                or not re.fullmatch(r'\d{8}', str(row.get('rcept_dt', '')))
                or not window['bgn_de'] <= row['rcept_dt'] <= window['end_de']):
            continue
        title = row.get('report_nm')
        if not isinstance(title, str) or not 2 <= len(title) <= 180:
            continue
        topic = next((key for key, rx in _TOPICS if rx.search(title)), None)
        if not topic:
            continue
        try:
            day = datetime.strptime(row['rcept_dt'], '%Y%m%d').date().isoformat()
        except ValueError:
            continue
        item = dict(role='capital_disclosure', receipt_no=row['rcept_no'], receipt_date=day,
                    report_name=title, ticker=plan['ticker'], corp_code=plan['issuer'], topic=topic)
        old = rows.get(item['receipt_no'])
        if item['receipt_no'] in rows and old != item:
            rows[item['receipt_no']] = None
        else:
            rows[item['receipt_no']] = item
    hits, topics = [], set()
    for item in sorted((r for r in rows.values() if r), key=lambda r:(r['receipt_date'],r['receipt_no']), reverse=True):
        if item['topic'] in topics:
            continue
        topics.add(item['topic'])
        hits.append(item)
        if len(hits) == CAP:
            break
    return hits, 'FIRST_PAGE_ONLY' if payload['total_page'] > 1 else 'OBSERVED_PAGE_COMPLETE'


def body_passages(xml, filing):
    """Reuse existing DART textual blocks; do not parse/register new amounts.

    A label and its own same-row value are kept together, without joining
    neighbouring rows or claiming completion/achievement of stated targets.
    """
    from app.services.dart_business_report import _blocks, _grid, plain
    try:
        doc = xml.decode('utf-8-sig')
    except UnicodeError:
        return []
    if '<!ENTITY' in doc.upper() or '<BODY' not in doc:
        return []
    begin = doc.index('<BODY')
    def lineno(pos):
        return doc.count('\n', 0, pos) + 1
    rx = dict(_TOPICS)[filing['topic']]
    result = []
    for kind, a, b in _blocks(doc, begin, len(doc)):
        if kind == 'text':
            passage = plain(doc[a:b])
            values = [(passage, lineno(a))]
        else:
            values = []
            if re.search(r'ROWSPAN\s*=', doc[a:b], re.I):
                continue
            for cells in _grid(doc[a:b], a, lineno):
                # Only cells on this physical row; don't inherit a rowspan
                # label from a prior row into a new numeric assertion.
                current = list(dict.fromkeys(c.text for c in cells if c.text))
                if 2 <= len(current) <= 5:
                    values.append((' / '.join(current), min(c.line for c in cells)))
        for passage, line in values:
            if (not 8 <= len(passage) <= 340 or not rx.search(passage)
                    or passage == filing['report_name'] or any(passage == x[0] for x in result)):
                continue
            result.append((passage, line))
            if len(result) == 2:
                return result
    return result


def replay(plan, acquisition, directory, receipts):
    """Reproduce nominations and original request identities, not reported facts."""
    from app.services.bounded_financial_projection import _raw
    from app.services.opendart_financial_recovery_service import LIST_ENDPOINT

    extra = acquisition.get('dart_capital_disclosures')
    index = [r for r in receipts if r['stage'] == 'dart_capital_discovery']
    docs = [r for r in receipts if r['stage'] == 'dart_report'
            and (r.get('filing') or {}).get('role') == 'capital_disclosure']
    if not plan.get('dart_capital_disclosures'):
        if extra is not None or index or docs:
            raise ValueError('capital_disclosure_without_frozen_scope')
        return []
    if not isinstance(extra, dict) or len(index) != 1:
        raise ValueError('capital_disclosure_index_receipt_missing')
    def check_request(r, url, params):
        frozen = json.loads((Path(directory)/(r['logical_id'].split(':')[-1]+'.plan.json')).read_bytes())
        if (digest(frozen) != r['request_sha256'] or r['plan_sha256'] != digest(plan)
                or frozen['plan_sha256'] != digest(plan) or frozen['url'] != url
                or frozen['params'] != params or frozen['method'] != 'GET'
                or frozen['filing'] != r.get('filing') or frozen['stage'] != r['stage']
                or r['attempt'] != 1 or frozen['logical_id'] != r['logical_id']):
            raise ValueError('capital_disclosure_request_binding_mismatch')
    r = index[0]
    check_request(r, LIST_ENDPOINT, list_params(plan))
    artifact = r['artifact'] if not r['failure_class'] else None
    if artifact:
        selected, scope = selection(json.loads(_raw(Path(directory), artifact, receipts)), plan)
    else:
        selected, scope = [], 'INDEX_UNAVAILABLE'
    if (extra.get('index_artifact') != artifact or extra.get('selected') != selected
            or extra.get('index_scope') != scope or [r['filing'] for r in docs] != selected):
        raise ValueError('capital_disclosure_selection_replay_mismatch')
    captured = []
    for r in docs:
        check_request(r, DART_REPORT_URL, {'rcept_no': r['filing']['receipt_no']})
        if not r['failure_class']:
            raw = _raw(Path(directory), r['artifact'], receipts)
            xml, name = extract_dart_xml(raw, r['filing']['receipt_no'], corp_code=plan['issuer'])
            captured.append(dict(filing=r['filing'], artifact=r['artifact']))
    if extra.get('documents') != captured:
        raise ValueError('capital_disclosure_document_replay_mismatch')
    if not artifact:
        return []
    index_receipt = index[0]
    result = []
    for filing in selected:
        doc = next((r for r in docs if r['filing'] == filing and not r['failure_class']), None)
        observations = []
        if doc:
            xml, name = extract_dart_xml(_raw(Path(directory), doc['artifact'], receipts),
                filing['receipt_no'], corp_code=plan['issuer'])
            observations = body_passages(xml, filing)
        # A title-only or unreadable body is explicitly distinguishable from
        # a verified original passage. Neither owns a valuation denominator.
        if not observations:
            observations = [(filing['report_name'] + ' · 확인된 공시 제목만 제공; 내용과 이행 여부 미확인.', 1)]
        for excerpt, line in observations:
            body = bool(doc and not excerpt.endswith('내용과 이행 여부 미확인.'))
            source = doc if body else index_receipt
            planned = re.search(r'계획|목표|예정|결정|검토|추진|정책', excerpt + filing['report_name'])
            classification = ('DISCLOSURE_LIMIT' if not body or re.search(r'참조|참고', excerpt)
                else 'MANAGEMENT_OUTLOOK_OR_ESTIMATE' if planned else 'COMPANY_REPORTED_OBSERVATION')
            record = dict(source_document_id=filing['receipt_no'], source_document_type='CAPITAL_DISCLOSURE',
                document=filing['report_name'], filing_date=filing['receipt_date'], report_start=None,
                report_end=None, source_provider='opendart', ticker=plan['ticker'], issuer_id=plan['issuer'],
                security_id=plan['security']['canonical_security_id'], raw_artifact_sha256=source['raw_sha256'],
                section='수시공시 원문' if body else '수시공시 목록', line=line, statement_basis='capital_allocation',
                classification=classification, excerpt=excerpt,
                selection_version=VERSION, disclosure_scope=scope, disclosure_body_verified=body,
                index_sha256=index_receipt['raw_sha256'])
            result.append(dict(ref_id=digest(record), as_of=filing['receipt_date'],
                kind='DART_BUSINESS_EXCERPT_CONTEXT_ONLY', observation=record))
    return result
