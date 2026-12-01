"""Project exact historical OpenDART versions and raw weekly price evidence offline."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta
from fractions import Fraction
import json
from math import isfinite
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from app.services.dart_report_artifact import extract_dart_xml
from app.services.filing_per_share import weekly_price_basis
from app.providers.filings import FINANCIAL_ACCOUNT_IDS
from app.services.fresh_valuation_capability import (_dart_column_contexts, _dart_filing_context,
    _dart_methods, _dart_sce_parent, _dart_share_note, dart_ordinary_identity)
from app.services.opendart_financial_recovery_service import filing_from_row
from app.services.price_structure_wave_fibonacci_v3_service import _calendar_for_range
from app.services.retained_dart_reports import check_origin
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


KOREAN_REGULAR_BASIS = 'KRX_REGULAR_CLOSE_UNADJUSTED'
_OHLC = ('open', 'high', 'low', 'close')
_PERIOD = re.compile(r'\b(20\d{2})[.\-/](\d{1,2})(?:\s*[.\-/]\d{1,2})?\s*\)')
_KST = ZoneInfo('Asia/Seoul')


def _row_period(row):
    period = _PERIOD.search(row['report_nm'])
    if not period:
        return None
    year, month = map(int, period.groups())
    return date(year, month, monthrange(year, month)[1]).isoformat() if 1 <= month <= 12 else None


def catalog_filings(security, pages):
    """Retain originals and corrections as distinct published events, including absent documents."""
    ticker, issuer = security['ticker'], security['corp_code']
    entries, period_receipts = {}, defaultdict(list)
    for page in pages:
        for row in page['rows']:
            if row.get('stock_code') != ticker or row.get('corp_code') != issuer:
                continue
            filing = filing_from_row(row, ticker=ticker, corp_code=issuer)
            if not filing or not re.fullmatch(r'\d{14}', filing.receipt_no):
                continue
            period = _row_period(row)
            if period is None or date.fromisoformat(period) > filing.receipt_date:
                continue
            entry = dict(asdict(filing), receipt_date=filing.receipt_date.isoformat(), period_end=period)
            if filing.receipt_no in entries and entries[filing.receipt_no]['filing'] != entry:
                raise ValueError('archive_discovery_accession_conflict')
            if filing.receipt_no not in entries:
                entries[filing.receipt_no] = dict(filing=entry, discovery_evidence_refs=[])
                period_receipts[period, filing.report_code].append(filing.receipt_no)
            entries[filing.receipt_no]['discovery_evidence_refs'].append(page['source_sha256'])

    for receipts in period_receipts.values():
        originals = [entries[r]['filing'] for r in receipts if not entries[r]['filing']['correction']]
        for receipt in receipts:
            filing = entries[receipt]['filing']
            possible = [prior['receipt_no'] for prior in originals
                        if prior['receipt_date'] < filing['receipt_date']]
            if filing['correction'] and len(possible) == 1:
                entries[receipt]['original_receipt_no'] = possible[0]
    return entries


def verified_discovery_page(raw, request, receipt, *, security):
    """Accept only hash-bound discovery of this issuer, including partial pages."""
    query = request['params']
    received_at = datetime.fromisoformat(receipt['finished_at'])
    first, last = (date.fromisoformat(query[key]) for key in ('bgn_de', 'end_de'))
    if (request['url'].split('?')[0] != 'https://opendart.fss.or.kr/api/list.json'
            or request.get('method') != 'GET' or query.get('corp_code') != security['corp_code']
            or query.get('pblntf_ty') != 'A' or query.get('last_reprt_at') != 'N'
            or received_at.utcoffset() is None or not first <= last <= received_at.astimezone(_KST).date()
            or receipt.get('HTTP_status') != 200 or receipt.get('failure_class')
            or receipt['raw_sha256'] != sha256_bytes(raw) or receipt['request_sha256'] != digest(request)):
        raise ValueError('archive_discovery_page_mismatch')
    payload = json.loads(raw)
    page_number = int(query.get('page_no') or '1')
    total_pages = int(payload.get('total_page') or '0')
    if (payload.get('status') not in ('000', '013') or not isinstance(payload.get('list', []), list)
            or page_number != int(payload.get('page_no') or '1')
            or (total_pages < page_number and payload.get('status') != '013')):
        raise ValueError('archive_discovery_page_structure')
    for row in payload.get('list', []):
        if (row.get('corp_code') != security['corp_code'] or row.get('stock_code') != security['ticker']
                or not first <= date.fromisoformat(row['rcept_dt']) <= last):
            raise ValueError('archive_discovery_row_mismatch')
    query_key = digest({k: v for k, v in query.items() if k not in ('page_no', 'crtfc_key')})
    return dict(rows=payload.get('list', []), source_sha256=sha256_bytes(raw), query_sha256=query_key,
                received_at=receipt['finished_at'], from_date=query['bgn_de'], to_date=query['end_de'],
                page_no=page_number, total_page=total_pages, total_count=int(payload.get('total_count') or 0),
                receipt_sha256=digest(receipt))


def verified_codex_discovery_page(raw, wire, *, security):
    """Adapt a preserved independent wire record to the existing list validator."""
    attempt, result = wire['attempt'], wire['result']
    if (attempt['endpoint'] != 'list.json' or attempt['subject'] != security['ticker']
            or result['error'] is not None or result['provider_status'] != json.loads(raw).get('status')):
        raise ValueError('archive_codex_discovery_mismatch')
    request = dict(method='GET', url='https://opendart.fss.or.kr/api/list.json', params=attempt['params'])
    receipt = dict(HTTP_status=result['http'], finished_at=result['at'], raw_sha256=result['raw']['sha256'],
                   request_sha256=digest(request))
    page = verified_discovery_page(raw, request, receipt, security=security)
    return dict(page, receipt_sha256=digest(wire), capture_kind='INDEPENDENT_CODEX_LEDGER',
                derived_request_sha256=receipt['request_sha256'], derived_receipt_sha256=page['receipt_sha256'])


def check_independent_codex_capture(raw, wire, *, endpoint, ticker, params):
    """Verify the original auth-redacted transport pair before adapting it."""
    attempt, result = wire['attempt'], wire['result']
    start, finish = (datetime.fromisoformat(row['at']) for row in (attempt, result))
    if (attempt['event'] != 'ATTEMPT' or result['event'] != 'RESULT'
            or attempt['number'] != result['number'] or attempt['endpoint'] != endpoint
            or result['endpoint'] != endpoint or attempt['subject'] != ticker or result['subject'] != ticker
            or attempt['params'] != params or attempt.get('attempt') != 1 or attempt.get('retry') is not False
            or result['transport_outcome'] != 'RESPONSE_CONFIRMED' or result['http'] != 200
            or result['bytes'] != len(raw) or result['raw']['bytes'] != len(raw)
            or result['raw']['sha256'] != sha256_bytes(raw)
            or start.utcoffset() is None or finish.utcoffset() is None or start > finish):
        raise ValueError('archive_codex_original_capture_mismatch')
    return finish


def discovery_windows(pages):
    grouped = defaultdict(list)
    for page in pages:
        grouped[page['query_sha256']].append(page)
    windows = []
    for key, rows in sorted(grouped.items()):
        first, last = (date.fromisoformat(rows[0][k]).isoformat() for k in ('from_date','to_date'))
        page_totals = {r['total_page'] for r in rows}
        row_totals = {r['total_count'] for r in rows}
        found = defaultdict(set)
        for r in rows:
            found[r['page_no']].add(r['source_sha256'])
        page_max = max(page_totals)
        page_range = set(range(1, max(1,page_max)+1))
        receipt_count = len({item['rcept_no'] for r in rows for item in r['rows']})
        complete = (len(page_totals) == len(row_totals) == 1 and found.keys() == page_range
                    and all(len(values) == 1 for values in found.values()) and receipt_count == max(row_totals))
        windows.append(dict(from_date=first,to_date=last,complete=complete,query_sha256=key,
                            missing_pages=sorted(page_range-found.keys())))
    return windows


def verified_statement(raw, request, receipt, *, security, filing):
    """Use an API statement only for the actual version present in every returned row."""
    query = request['params']
    expected = dict(basis='CFS',receipt_no=filing['receipt_no'])
    period = (filing['corp_code'],filing['report_code'],str(filing['business_year']),filing['receipt_no'])
    received = datetime.fromisoformat(receipt['finished_at'])
    if (request['url'].split('?')[0] != 'https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json'
            or request.get('method') != 'GET' or query.get('corp_code') != security['corp_code']
            or (query.get('corp_code'),query.get('reprt_code'),str(query.get('bsns_year'))) != period[:3]
            or query.get('fs_div') != 'CFS' or received.utcoffset() is None
            or received.astimezone(_KST).date() < date.fromisoformat(filing['receipt_date'])
            or receipt.get('HTTP_status') != 200 or receipt.get('failure_class')
            or receipt['raw_sha256'] != sha256_bytes(raw) or receipt['request_sha256'] != digest(request)
            or any(receipt.get('filing',{}).get(k) != value or request.get('filing',{}).get(k) != value
                   for k,value in expected.items())):
        raise ValueError('archive_statement_capture_mismatch')
    payload = json.loads(raw)
    rows = payload.get('list')
    if payload.get('status') != '000' or not rows or any(
            (row.get('corp_code'),row.get('reprt_code'),str(row.get('bsns_year')),row.get('rcept_no')) != period
            or row.get('fs_div') not in ('CFS',None,'') for row in rows):
        raise ValueError('archive_statement_returned_filing_mismatch')
    return dict(rows=rows, source_sha256=receipt['raw_sha256'],received_at=receipt['finished_at'],
                receipt_sha256=digest(receipt))


def archived_statement_rows(statement, filing, report):
    """Reuse B1's actual account and period projection when the versioned XML is available."""
    note = _dart_share_note(*report)
    exact = {concept: metric for metric in ('basic_eps','diluted_eps','owners_parent_equity')
             for concept in FINANCIAL_ACCOUNT_IDS[metric]}
    for ordinal, raw in enumerate(statement['rows']):
        metric = ('owners_parent_equity' if _dart_sce_parent(raw)
                  else exact.get(str(raw.get('account_id','')).lower()))
        if not metric:
            continue
        context = _dart_filing_context(raw,metric,dict(filing,role='current'),'CFS',note)
        candidate = dict(metric=metric,semantic=raw['account_id'],source_row_ordinal=ordinal,
            source_occurrence=raw,raw_sha256=statement['source_sha256'],security_basis='UNRESOLVED',split_basis='UNRESOLVED')
        for item in _dart_column_contexts(context):
            yield dict(candidate,filing_context=item) if item else candidate


def _archive_report(raw, filing, *, retrieved_at, origin_sha256):
    xml, name = extract_dart_xml(raw, filing['receipt_no'], corp_code=filing['corp_code'],
                                report_code=filing['report_code'])
    proof = dict(receipt_no=filing['receipt_no'], corp_code=filing['corp_code'], ticker=filing['ticker'],
                 report_code=filing['report_code'], filing_date=filing['receipt_date'],
                 business_year=filing['business_year'], zip_sha256=sha256_bytes(raw),
                 xml_sha256=sha256_bytes(xml), retrieved_at=retrieved_at, xml_name=name, filing=filing,
                 origin_sha256=origin_sha256)
    note = _dart_share_note(xml, proof)
    if not note or note['end'] != filing['period_end']:
        proof['projection_denial'] = 'ARCHIVE_DISCLOSED_AND_XML_PERIOD_UNRESOLVED'
    return xml, proof


def verified_store_report(store, plan, filing, *, dataset_frozen_at):
    """Consume an earlier saved original without rewriting the original capture clock."""
    found = store.find({k:v for k,v in plan.items() if k != 'cutoff'}, dict(filing, role='current'))
    if not found:
        return None
    origin, raw = found
    retrieved_at = check_origin(filing, origin, raw)['finished_at']
    if datetime.fromisoformat(retrieved_at) > datetime.fromisoformat(dataset_frozen_at):
        return None
    xml, proof = _archive_report(raw, filing, retrieved_at=retrieved_at, origin_sha256=origin['pin']['origin_sha256'])
    proof['locator'] = dict(retained_store_key=f"{filing['corp_code']}/{filing['receipt_no']}",
                            archive_member=proof['xml_name'], origin_sha256=proof['origin_sha256'])
    return xml, proof


def verified_codex_report(document, filing):
    raw, origin = document['raw'], document['proof']
    retrieved_at = check_origin(filing,origin,raw)['finished_at']
    xml, proof = _archive_report(raw,filing,retrieved_at=retrieved_at,origin_sha256=origin['pin']['origin_sha256'])
    proof['locator'] = dict(document['locator'],archive_member=proof['xml_name'],origin_sha256=proof['origin_sha256'])
    return xml, proof


def retained_split_proof(action):
    """Admit a bounded same-security pre-split quote epoch from exact KIS evidence."""
    from scripts.kis_exact_action_guard import ACTION, VARIANTS, _dates
    from scripts.kis_eps_wire_calibration import verified
    if not action or action.get('contract') != ACTION or action.get('query_status') != 'COMPLETE':
        return None
    verified(action,ACTION)
    variants = action['variants']
    if (set(variants) != set(VARIANTS) or any(f['state'] != 'COMPLETE_QUERY' for f in variants.values())
            or any(v['returned_exact_security_rows'] for key,v in variants.items() if key != 'rev_split')):
        return None
    family = variants['rev_split']
    rows = family['returned_exact_security_rows']
    if len(rows) != 1:
        return None
    row = rows[0]
    try:
        record, = _dates(row['record_date'])
        first_new, = _dates(row['list_dt'])
        halt_first, halt_last = _dates(row['td_stop_dt'])
        before, after = (int(row[field]) for field in ('inter_bf_face_amt','inter_af_face_amt'))
        beginning = date.fromisoformat(family['guard_envelope']['start'])
        last = date.fromisoformat(action['price_date'])
        page_times = [[datetime.fromisoformat(page['retrieved_at']) for page in variant['pages']]
                      for variant in variants.values()]
        if any(not times or any(t.utcoffset() is None for t in times) for times in page_times):
            return None
    except (KeyError,ValueError,TypeError):
        return None
    if (row['sht_cd'] != action['security_code'] or not beginning <= halt_first <= record <= halt_last < first_new <= last
            or min(before,after) <= 0 or before == after):
        return None
    ratio = Fraction(before,after)
    return dict(kind='KIS_EXACT_SPLIT_PRE_QUOTE_EPOCH', source_sha256=family['source_hashes'],
                receipt_sha256=action['receipt_sha256'], security_id=action['canonical_security_id'],
                window_start=beginning.isoformat(), window_end=last.isoformat(), record_date=record.isoformat(),
                first_new_quote_session=first_new.isoformat(), halt_start=halt_first.isoformat(),
                halt_end=halt_last.isoformat(), face_before=before, face_after=after,
                ratio_numerator=ratio.numerator, ratio_denominator=ratio.denominator,
                captured_at=max(t for times in page_times for t in times).isoformat())


def retained_weekly_prices(technical, raw_pages, *, assessment_session, dataset_frozen_at, split=None):
    """Assign bars to actual exchange week ends and anchor unchanged share units."""
    series = weekly_price_basis(technical)
    if not series or series.get('market') != 'kr':
        return [], {}
    ticker, security_id, _, target = series['subject']
    cutoff = datetime.fromisoformat(dataset_frozen_at)
    if cutoff.utcoffset() is None:
        raise ValueError('archive_price_time_missing')
    if split and (split['security_id'] != security_id or datetime.fromisoformat(split['captured_at']) > cutoff):
        split = None
    price_day = date.fromisoformat(target)
    assessment = min(date.fromisoformat(assessment_session),price_day)
    first = min(date.fromisoformat(day) for day in series['unadjusted_weekly_valuation'][1])
    _, cal = _calendar_for_range('KR', start=first, end=price_day+timedelta(days=7))
    sessions = defaultdict(list)
    for session in cal.sessions_in_range(first, price_day+timedelta(days=7)):
        day = session.date()
        sessions[day-timedelta(days=day.weekday())].append(day)
    inputs = {}
    for role, adjusted in (('unadjusted_weekly_valuation', '0'), ('adjusted_weekly', '1')):
        receipt = technical['receipts'][role]
        bars = {}
        captures = []
        for page in receipt['pages']:
            body = raw_pages[page['artifact']]
            payload, request = json.loads(body), page['request']
            params = request['payload']
            captured = datetime.fromisoformat(page['received_at'])
            if (page['http_status'] != 200 or captured.utcoffset() is None or captured > cutoff
                    or request['api_id'] != 'ka10082' or params['stk_cd'] != ticker
                    or params['upd_stkpc_tp'] != adjusted or page['source_sha256'] != sha256_bytes(body)
                    or page['request_sha256'] != digest(request) or payload.get('return_code') != 0):
                raise ValueError('archive_price_original_mismatch')
            for row in payload['stk_stk_pole_chart_qry']:
                day = date.fromisoformat(row['dt']).isoformat()
                ohlc = tuple(abs(int(row[key])) for key in ('open_pric', 'high_pric', 'low_pric', 'cur_prc'))
                observation = (ohlc, page['source_sha256'])
                if day in bars and bars[day][0] != ohlc:
                    raise ValueError('archive_original_weekly_ohlc_conflict')
                bars[day] = observation
            captures.append(captured)
        for day, row in series[role][1].items():
            if day not in bars or bars[day][0] != tuple(row[k] for k in _OHLC):
                raise ValueError('archive_weekly_normalized_raw_disagreement')
        inputs[role] = bars, max(captures)
    raw, raw_capture = inputs['unadjusted_weekly_valuation']
    adjusted, adj_capture = inputs['adjusted_weekly']
    split_anchored = False
    if split:
        listing = date.fromisoformat(split['first_new_quote_session'])
        new_quotes = (d[0].isoformat() for d in sessions.values() if listing <= d[0] and d[-1] <= assessment)
        split_anchored = cal.is_session(listing) and any(key in series['unadjusted_weekly_valuation'][1]
            and key in series['adjusted_weekly'][1] and raw[key][0] == adjusted[key][0] for key in new_quotes)
    prices, share_bases = [], {}
    epoch = epoch_kind = None
    for dates in sessions.values():
        label, last = dates[0].isoformat(), dates[-1]
        if last > assessment or last > price_day:
            break
        raw_bar = raw.get(label)
        adj_bar = adjusted.get(label)
        if label not in series['unadjusted_weekly_valuation'][1] or not raw_bar:
            epoch = epoch_kind = None
            continue
        opening, high, low, close = raw_bar[0]
        if not 0 < low <= min(opening,close) <= max(opening,close) <= high:
            epoch = epoch_kind = None
            continue
        mode = None
        if label in series['adjusted_weekly'][1] and adj_bar:
            old_week = (split_anchored and split['window_start'] <= label
                        and last.isoformat() < split['halt_start'])
            if old_week and all(raw_value * split['ratio_denominator'] == adjusted_value * split['ratio_numerator']
                                for raw_value,adjusted_value in zip(raw_bar[0],adj_bar[0],strict=True)):
                mode = 'KIS_EXACT_SPLIT_PRE_QUOTE_EPOCH'
            elif (not split or label >= split['first_new_quote_session']) and raw_bar[0] == adj_bar[0]:
                mode = 'RAW_ADJUSTED_OHLC_EQUAL'
        evidence = [raw_bar[1], series['role_receipts']['unadjusted_weekly_valuation']]
        basis_proof = split if mode == 'KIS_EXACT_SPLIT_PRE_QUOTE_EPOCH' else None
        if mode:
            basis_ref = series['role_receipts']['adjusted_weekly']
            evidence.extend([adj_bar[1], basis_ref])
            if basis_proof:
                evidence.extend([basis_proof['receipt_sha256'], *basis_proof['source_sha256']])
            if epoch is None or mode != epoch_kind:
                binding = dict(security_id=security_id, first_completed_week=last.isoformat(),
                               raw_role=series['role_receipts']['unadjusted_weekly_valuation'],adj_role=basis_ref)
                if basis_proof:
                    binding['split_action'] = basis_proof['receipt_sha256']
                epoch, epoch_kind = digest(binding), mode
            for day in dates:
                share_bases[day.isoformat()] = (dict(epoch=epoch, before=basis_proof['halt_start']) if basis_proof else epoch)
        else:
            epoch = epoch_kind = None
        prices.append(dict(session=last.isoformat(), price=close, currency='KRW', security_id=security_id,
                           basis=KOREAN_REGULAR_BASIS, share_basis=epoch, source_sha256=raw_bar[1],
                           captured_at=max(raw_capture, adj_capture).isoformat(), evidence_refs=evidence,
                           week_label=label, opening=opening, high=high, low=low))
        if basis_proof:
            prices[-1]['share_basis_evidence'] = basis_proof
    return prices, share_bases


def _proof_metadata(item, metric, period_end, basis, dependencies):
    proof = {k: item[k] for k in ('qualified','value','method','currency','period_start','period_end',
                                   'publication_date','evidence_refs','occurrence_ids','reasons','operands','source_occurrences')
             if k in item}
    if proof.get('qualified') and (proof.get('period_end') != period_end
            or not isinstance(proof.get('value'), (float,int)) or not isfinite(proof['value'])):
        raise ValueError('archive_dart_projection_period_value_mismatch')
    source_method = proof.get('method') or ''
    proof.update(statement_basis='CFS', share_class='ORDINARY', share_basis=basis,
                 unit='KRW/shares', unit_scale=1,
                 total_profit_scope='TOTAL' if metric == 'PER' else None,
                 eps_class=('DILUTED' if 'DILUTED' in source_method else 'BASIC') if metric == 'PER' else None,
                 denominator_method_version='f13ae1d5-b1-consolidated-ordinary',
                 dependency_receipts=dependencies)
    return proof


def _project_methods(security, plan, report, rows, annual=None):
    identity = dart_ordinary_identity(plan, security)
    occurrences = list(rows)
    methods = _dart_methods(occurrences,security,identity,report,_dart_share_note(*report),plan,{},annual)
    selected = {key for method in methods.values() if method['qualified'] for key in method['occurrence_ids']}
    indexed = {}
    for item in occurrences:
        key = 'valuation-occurrence:'+digest(item)
        if key in selected:
            indexed[key] = {k:item[k] for k in ('raw_sha256','source_row_ordinal','source_occurrence','filing_context')}
    for method in methods.values():
        method['source_occurrences'] = {key:indexed[key] for key in method.get('occurrence_ids',[]) if key in indexed}
    return methods


def project_archive_filings(security, plan, catalog, reports, statements, share_bases, *, dataset_frozen_at):
    """Project one B1 denominator per observed report/basis and disclose exact gaps."""
    if not dart_ordinary_identity(plan, security)['normalized_type']:
        raise ValueError('archive_dart_ordinary_security_unresolved')
    findings = []
    known = [row['filing'] for row in catalog.values()]
    cutoff = datetime.fromisoformat(dataset_frozen_at)
    if cutoff.utcoffset() is None:
        raise ValueError('archive_dataset_freeze_missing_zone')
    projection_plan = dict(plan, cutoff=dataset_frozen_at)
    for accession, entry in sorted(catalog.items()):
        filing = entry['filing']
        if date.fromisoformat(filing['receipt_date']) > cutoff.astimezone(_KST).date():
            continue
        period_end = filing['period_end']
        row = dict(receipt_no=accession, period_end=period_end, report_code=filing['report_code'],
                   business_year=filing['business_year'], public_available_at=filing['receipt_date'],
                   publication_precision='DATE', correction=filing['correction'], zip_sha256=None,
                   xml_sha256=None, retrieved_at=None, denominators={}, denominator_variants={},
                   discovery_evidence_refs=sorted(set(entry['discovery_evidence_refs'])),
                   original_receipt_no=entry.get('original_receipt_no'))
        findings.append(row)
        if entry.get('document_unavailable'):
            row['document_unavailable'] = entry['document_unavailable']
        report = reports.get(accession)
        if not report:
            continue
        _, source = report
        retrieved = datetime.fromisoformat(source['retrieved_at'])
        if (retrieved.utcoffset() is None or retrieved > cutoff or source['filing_date'] != filing['receipt_date']
                or source['ticker'] != security['ticker'] or source['corp_code'] != security['corp_code']
                or source['receipt_no'] != accession):
            continue
        row.update({key: source[key] for key in ('zip_sha256','xml_sha256','retrieved_at','origin_sha256','xml_name','locator')
                    if key in source})
        note = _dart_share_note(*report)
        if source.get('projection_denial') or not note or note['end'] != period_end:
            row['denominators'] = {metric:dict(qualified=False,reasons=['ARCHIVE_DISCLOSED_AND_XML_PERIOD_UNRESOLVED'])
                                   for metric in ('PER','PBR')}
            continue
        end = date.fromisoformat(period_end)
        # B1 starts with a fully closed weekly price anchor before the accounting instant.
        anchor = [day for day in share_bases if end-timedelta(days=16) <= date.fromisoformat(day)
                  <= end-timedelta(days=7)]
        basis = share_bases[max(anchor)] if anchor else None
        # A later filing can retrospectively present split-adjusted share units.
        # Only filings themselves published before the halt may use the old epoch.
        if isinstance(basis,dict):
            basis = basis['epoch'] if filing['receipt_date'] < basis['before'] else None
        annuals = sorted((candidate for candidate in known if candidate['report_code']=='11011'
                          and candidate['business_year'] == filing['business_year']-1
                          and candidate['period_end'] < period_end),
                         key=lambda item: (item['receipt_date'], item['receipt_no']))
        earlier = [annual for annual in annuals if annual['receipt_date'] <= filing['receipt_date']]
        prior_annual = reports.get(earlier[-1]['receipt_no']) if earlier else None
        if prior_annual and prior_annual[1].get('projection_denial'):
            prior_annual = None
        methods = _project_methods(security, projection_plan, report, statements.get(accession, ()), prior_annual)
        later = [item for item in annuals if item['correction'] and item['receipt_date'] > filing['receipt_date']]
        invalidation = [item['receipt_no'] for item in later]
        per_is_weighted = methods['PER'].get('method') == 'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS'
        for metric, proof in methods.items():
            dependencies = []
            if per_is_weighted and metric == 'PER' and prior_annual and prior_annual[1]['xml_sha256'] in proof.get('evidence_refs', []):
                dependencies = [prior_annual[1]['receipt_no']]
            projected = _proof_metadata(proof, metric, period_end, basis, dependencies)
            if per_is_weighted and metric == 'PER':
                projected['invalidated_by_receipts'] = invalidation
            row['denominators'][metric] = projected
        for index, annual in enumerate(later):
            prior = reports.get(annual['receipt_no'])
            if not prior or prior[1].get('projection_denial'):
                continue
            idea = _project_methods(security, projection_plan, report, statements.get(accession, ()), prior)['PER']
            if (idea.get('method') == 'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS' and idea.get('qualified')
                    and prior[1]['xml_sha256'] in idea.get('evidence_refs', [])):
                variant = _proof_metadata(idea, 'PER', period_end, basis, [annual['receipt_no']])
                variant['invalidated_by_receipts'] = invalidation[index+1:]
                row['denominator_variants'].setdefault('PER', []).append(variant)
    return findings


def read_sealed_file(root, seal, relative):
    """Bind files inside the original source seal and do not consume path escapes."""
    path = root / relative
    if (Path(relative).is_absolute() or '..' in Path(relative).parts
            or any(piece.is_symlink() for piece in (path,*path.parents))):
        raise ValueError('archive_sealed_original_out_of_scope')
    raw = path.read_bytes()
    if dict(bytes=len(raw), sha256=sha256_bytes(raw)) != seal['files'][relative]:
        raise ValueError('archive_sealed_original_mismatch')
    return raw
