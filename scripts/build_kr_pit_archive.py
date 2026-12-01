"""Rebuild a KR historical archive from sealed regular runs and a retained DART store.

This command consumes existing files only. It does not import documents into the
store, amend any run or write the output unless the caller supplies an explicit
destination.
"""

import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import re

from app.services.bounded_financial_projection import verify_capture
from app.services.dart_report_artifact import document_error_status, extract_dart_xml, verified_dart_report
from app.services.fresh_valuation_capability import denominator_scope
from app.services.production_kis_sources import replay_current_kis
from app.services.retained_dart_annual import verified_prior_annual
from app.services.retained_dart_pit import (archived_statement_rows, catalog_filings, check_independent_codex_capture, discovery_windows,
    project_archive_filings, read_sealed_file, retained_split_proof, retained_weekly_prices, verified_discovery_page,
    verified_codex_discovery_page, verified_codex_report, verified_statement, verified_store_report)
from app.services.retained_dart_reports import DartReportStore, check_origin
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest


def _json(raw):
    return json.loads(raw)


def _capture(root, seal, plan):
    ticker = plan['ticker']
    prefix = f'financial/{ticker}'
    acquisition = _json(read_sealed_file(root, seal, f'{prefix}/owner-acquisition.json'))
    receipts = _json(read_sealed_file(root, seal, f'{prefix}/owner-receipts.json'))
    pages, statement_sources = [], []
    for receipt in receipts:
        name = receipt['logical_id'].split(':')[-1]
        request = _json(read_sealed_file(root, seal, f'{prefix}/{name}.plan.json'))
        if receipt.get('failure_class'):
            continue
        raw = read_sealed_file(root, seal, f'{prefix}/{receipt["artifact"]}')
        if receipt['stage'] == 'discovery':
            page = verified_discovery_page(raw, request, receipt, security=plan['security'])
            page['locator'] = dict(source_seal_sha256=seal['receipt_sha256'],
                source_path=f'{prefix}/{receipt["artifact"]}', request_path=f'{prefix}/{name}.plan.json',
                receipt_path=f'{prefix}/owner-receipts.json', receipt_logical_id=receipt['logical_id'])
            pages.append(page)
        elif receipt['stage'] == 'statement' and (filing := receipt.get('filing')) and filing['basis'] == 'CFS':
            locator = dict(source_seal_sha256=seal['receipt_sha256'],source_path=f'{prefix}/{receipt["artifact"]}',
                           request_path=f'{prefix}/{name}.plan.json',receipt_path=f'{prefix}/owner-receipts.json',
                           receipt_logical_id=receipt['logical_id'])
            statement_sources.append((filing['receipt_no'],dict(source_sha256=receipt['raw_sha256'],
                receipt_sha256=digest(receipt),received_at=receipt['finished_at'],locator=locator)))
    inputs = dict(plan=plan, acquisition=acquisition, directory=root/prefix, receipts=receipts)
    verify_capture(**inputs)
    scope = denominator_scope({}, security=plan['security'], source_inputs=inputs)['raw_source_projection']
    captured = verified_dart_report(plan,acquisition,inputs['directory'],receipts)
    reports = []
    if captured:
        _, source = captured
        matching = [r for r in receipts if r['artifact'] == source['artifact']]
        origin = matching[0].get('retained_dart_origin')
        source['origin_sha256'] = (origin['origin_sha256'] if origin
                                   else matching[0]['sealed_final_receipt_sha256'])
        receipt_name = source['artifact'].removesuffix('.body') + '.receipt.json'
        source['locator'] = dict(source_seal_sha256=seal['receipt_sha256'],
                                 source_path=f'{prefix}/{source["artifact"]}',
                                 receipt_path=f'{prefix}/{receipt_name}')
        reports.append(captured)
        annual = verified_prior_annual(plan,acquisition,inputs['directory'],receipts,source['filing'])
        if annual:
            read_sealed_file(root,seal,f'{prefix}/dart-prior-annual.zip')
            annual[1]['locator'] = dict(source_seal_sha256=seal['receipt_sha256'],
                source_path=f'{prefix}/dart-prior-annual.zip', receipt_path=f'{prefix}/owner-acquisition.json')
            reports.append(annual)
    rows = [row for row in scope['candidate_occurrences'] if row['source_occurrence'].get('account_id')]
    return pages, reports, rows, statement_sources, scope['official_per_share']


def _price_inputs(root, seal):
    stocks = {}
    for relative in seal['files']:
        if not relative.startswith('native/stocks/role-') or not relative.endswith('.receipt.json'):
            continue
        receipt = _json(read_sealed_file(root,seal,relative))
        role, ticker = (receipt['entry'][key] for key in ('role','subject'))
        if role not in ('unadjusted_weekly_valuation','adjusted_weekly','adjusted_daily'):
            continue
        details = stocks.setdefault(ticker,dict(technical=dict(ticker=ticker,receipts={},artifacts={}),raw_pages={}))
        technical = details['technical']
        technical['receipts'][role] = receipt
        technical['artifacts'][receipt['normalized_artifact']] = read_sealed_file(
            root,seal,'native/stocks/'+receipt['normalized_artifact'])
        if role != 'adjusted_daily':
            for page in receipt['pages']:
                name = page['artifact']
                details['raw_pages'][name] = read_sealed_file(root,seal,'native/stocks/'+name)
        details.setdefault('locators', {})[role] = dict(source_seal_sha256=seal['receipt_sha256'],
            receipt_path=relative, normalized_path='native/stocks/'+receipt['normalized_artifact'],
            raw_paths={p['source_sha256']:'native/stocks/'+p['artifact'] for p in receipt['pages']})
    return stocks


def _split_inputs(root, seal, plan):
    if not any(name.startswith('kis/actions/action/') and name.endswith('.body') for name in seal['files']):
        return {}
    for name in seal['files']:
        if name.startswith('kis/actions/action/'):
            read_sealed_file(root,seal,name)
    outcome, kisplan = (_json(read_sealed_file(root,seal,name)) for name in ('acquisition-outcome.json','kis-plan.json'))
    view = replay_current_kis(root,plan,outcome,kisplan)
    return {r['security_code']: proof for r in view['rows'] if (proof := retained_split_proof(r.get('action')))}


def _load_runs(regular_roots, frozen_at):
    subjects = {}
    price_corpus = []
    for run in regular_roots:
        root = run/'source'
        seal = _json((run/'source-seal.json').read_bytes())
        if digest({k:v for k,v in seal.items() if k!='receipt_sha256'}) != seal['receipt_sha256']:
            raise ValueError('archive_original_source_seal_mismatch')
        plan = _json(read_sealed_file(root,seal,'production-frozen-source-plan.json'))
        if (plan.get('selected_market') or plan['plan'].get('market')) != 'kr' or datetime.fromisoformat(plan['frozen_at']) > datetime.fromisoformat(frozen_at):
            continue
        stocks = _price_inputs(root,seal)
        for ticker, split in _split_inputs(root,seal,plan).items():
            if ticker in stocks:
                stocks[ticker]['split'] = split
        price_corpus.append((plan['frozen_at'], stocks))
        for ticker, financial_plan in sorted(plan['candidate']['financial_plans'].items()):
            pages, reports, rows, statement_sources, current = _capture(root,seal,financial_plan)
            security = financial_plan['security']
            inputs = subjects.setdefault(ticker,dict(security=security,plan=financial_plan,
                pages=[],reports={},statements=defaultdict(dict),statement_sources=defaultdict(dict),current_methods={},cutoff=''))
            if any(security[k] != inputs['security'][k] for k in ('corp_code','canonical_security_id','ticker')):
                raise ValueError('archive_cross_run_security_mismatch')
            inputs['pages'].extend(pages)
            for captured in reports:
                xml, proof = captured
                previous = inputs['reports'].setdefault(proof['receipt_no'], captured)
                if previous[0] != xml:
                    raise ValueError('archive_same_accession_original_conflict')
                if datetime.fromisoformat(previous[1]['retrieved_at']) > datetime.fromisoformat(proof['retrieved_at']):
                    inputs['reports'][proof['receipt_no']] = captured
            for row in rows:
                accession = row['source_occurrence'].get('rcept_no')
                if accession:
                    inputs['statements'][accession][digest(row)] = row
            for accession, statement in statement_sources:
                inputs['statement_sources'][accession][statement['receipt_sha256']] = statement
            if not inputs['cutoff'] or datetime.fromisoformat(inputs['cutoff']) < datetime.fromisoformat(plan['frozen_at']):
                inputs.update(cutoff=plan['frozen_at'],current_methods=current)
    return subjects, price_corpus


def read_discovery_manifest(path, subjects):
    """Read exact retained request, receipt and response snapshots under a mounted folder."""
    manifest = _json(path.read_bytes())
    pages, statements = defaultdict(list), defaultdict(list)
    if (set(manifest)-{'files','pages','statements'} or not isinstance(manifest.get('files'),dict)
            or not all(isinstance(manifest.get(kind,[]),list) for kind in ('pages','statements'))):
        raise ValueError('archive_discovery_manifest_structure')
    manifest_sha = digest(manifest)
    for kind in ('pages','statements'):
        for entry in manifest.get(kind,[]):
            subject = entry['ticker']
            keys = ('source_path','request_path','receipt_path')
            raw, request_raw, receipt_raw = [read_sealed_file(path.parent,manifest,entry[key]) for key in keys]
            request, receipt = _json(request_raw), _json(receipt_raw)
            locator = dict({key:entry[key] for key in keys},manifest_sha256=manifest_sha,
                request_file_sha256=sha256_bytes(request_raw),receipt_file_sha256=sha256_bytes(receipt_raw))
            if 'sealed_final_path' in entry:
                relative = entry['sealed_final_path']
                final_raw = read_sealed_file(path.parent,manifest,relative)
                final_pin = _check_manifest_final_receipt(_json(final_raw),receipt)
                locator.update(sealed_final_path=relative,sealed_final_file_sha256=sha256_bytes(final_raw),
                               sealed_final_receipt_sha256=final_pin)
            if kind == 'pages':
                page = verified_discovery_page(raw,request,receipt,security=subjects[subject]['security'])
                pages[subject].append(dict(page,locator=locator))
            else:
                statements[subject].append((entry['receipt_no'],raw,request,receipt,locator))
    return pages, statements


def _check_manifest_final_receipt(final, receipt):
    """Bind an optional archived dispatcher final to its financial-owner attempt."""
    pin = receipt.get('sealed_final_receipt_sha256')
    bindings = dict(generation_id='sealed_generation_id',logical_request_id='sealed_logical_id',
                    descriptor_sha256='sealed_descriptor_sha256',raw_sha256='raw_sha256',
                    retrieval_time='finished_at')
    attempts = final.get('attempts') or []
    attempt = attempts[-1] if attempts else {}
    wire = dict(attempt='attempt',started_at='started_at',finished_at='finished_at',
                raw_sha256='raw_sha256',status='HTTP_status',provider_status='provider_status')
    if (not pin or final.get('receipt_sha256') != pin or final.get('status') != 'PASS'
            or digest({k:v for k,v in final.items() if k != 'receipt_sha256'}) != pin
            or any(k not in final or v not in receipt or final[k] != receipt[v] for k,v in bindings.items())
            or any(k not in attempt or v not in receipt or attempt[k] != receipt[v] for k,v in wire.items())):
        raise ValueError('archive_manifest_final_receipt_mismatch')
    return pin


def read_codex_handoff(root, subjects, frozen_at):
    """Verify offline DART intake against the supplied unmodified Codex request ledger."""
    paths = {}
    for line in (root/'SHA256SUMS.txt').read_text().splitlines():
        pin, relative = line.split('  ',1)
        if relative in paths or not re.fullmatch(r'[0-9a-f]{64}',pin):
            raise ValueError('archive_codex_manifest_invalid')
        paths[relative] = pin
    def read(relative):
        path = root/relative
        if (Path(relative).is_absolute() or '..' in Path(relative).parts
                or any(piece.is_symlink() for piece in (path,*path.parents))):
            raise ValueError('archive_codex_path_invalid')
        raw = path.read_bytes()
        if paths[relative] != sha256_bytes(raw):
            raise ValueError('archive_codex_artifact_hash_mismatch')
        return raw
    ledger = read('REQUEST_LEDGER.jsonl')
    events = [_json(line) for line in ledger.splitlines()]
    plan_raw = read('FROZEN_PLAN.json')
    if not events or events[0]['event'] != 'OPEN' or events[0]['frozen_plan'] != {
            'path':'FROZEN_PLAN.json','sha256':paths['FROZEN_PLAN.json'],'bytes':len(plan_raw)}:
        raise ValueError('archive_codex_plan_hash_mismatch')
    plan = _json(plan_raw)
    attempts, results, pages, documents = {}, {}, defaultdict(list), defaultdict(dict)
    closes = [row for row in events if row['event'] == 'CLOSE']
    for row in events:
        group = {'ATTEMPT':attempts,'RESULT':results}.get(row['event'])
        if group is not None:
            if row['number'] in group:
                raise ValueError('archive_codex_duplicate_wire_record')
            group[row['number']] = row
    if (len(closes) != 1 or events[-1] != closes[0] or closes[0]['physical_http'] != len(attempts)
            or len(attempts) > plan['physical_cap_after_deduction'] or attempts.keys() != results.keys()
            or plan['collected_provider'] != 'opendart' or plan['retry'] != 0):
        raise ValueError('archive_codex_ledger_incomplete')
    opened, closed = (datetime.fromisoformat(row['at']) for row in (events[0],closes[0]))
    if opened.utcoffset() is None or closed.utcoffset() is None or opened > closed:
        raise ValueError('archive_codex_collection_time_mismatch')
    planned_docs = {(p['ticker'],p['query']['rcept_no']):p for p in plan['document_requests']}
    planned_pages = [(p['ticker'],p['params']) for p in plan['discovery_requests']]
    receipts = {p for p in paths if p.startswith('receipts/')}
    for number, attempt in attempts.items():
        result = results[number]
        endpoint, ticker, params = (attempt[k] for k in ('endpoint','subject','params'))
        accession = params.get('rcept_no')
        doc = planned_docs.get((ticker,accession)) if endpoint == 'document.xml' else None
        if endpoint == 'list.json':
            requested = any(t == ticker and p == params for t,p in planned_pages)
            if not requested:
                raise ValueError('archive_codex_discovery_outside_plan')
        elif not doc or params != doc['query']:
            raise ValueError('archive_codex_document_outside_plan')
        wire_path = f'receipts/{number:02}-{ticker}-{endpoint}.json'
        wire = _json(read(wire_path))
        receipts.remove(wire_path)
        if wire != dict(attempt=attempt,result=result):
            raise ValueError('archive_codex_receipt_not_in_original_ledger')
        raw = read(result['raw']['path'])
        finish = check_independent_codex_capture(raw,wire,endpoint=endpoint,ticker=ticker,params=params)
        if not opened <= datetime.fromisoformat(attempt['at']) <= finish <= closed:
            raise ValueError('archive_codex_capture_outside_open_ledger')
        if ticker not in subjects or finish > datetime.fromisoformat(frozen_at):
            continue
        locator = dict(source_path=result['raw']['path'],receipt_path=wire_path,
                       receipt_file_sha256=paths[wire_path], ledger_sha256=sha256_bytes(ledger))
        if endpoint == 'list.json':
            page = verified_codex_discovery_page(raw,wire,security=subjects[ticker]['security'])
            pages[ticker].append(dict(page,locator=locator))
            continue
        if doc['filing']['corp_code'] != subjects[ticker]['security']['corp_code']:
            raise ValueError('archive_codex_filing_security_mismatch')
        error = document_error_status(raw)
        proof = None
        if error:
            if error != result['provider_status'] or result['error'] != 'OPENDART_STATUS_'+error:
                raise ValueError('archive_codex_document_error_mismatch')
        else:
            report_path = result['raw']['path'].removesuffix('.zip')
            proof = _json(read(report_path+'.origin.json'))
            original = check_origin(doc['filing'],proof,raw)
            xml, _ = extract_dart_xml(raw,accession,corp_code=doc['filing']['corp_code'],report_code='11011')
            if (proof['origin'] != dict(kind='independent',attempt=attempt,result=result,
                                       search_sha256=doc['source']['raw_sha256'])
                    or original['finished_at'] != result['at'] or xml != read(report_path+'.xml')):
                raise ValueError('archive_codex_filing_original_mismatch')
        if accession in documents[ticker]:
            raise ValueError('archive_codex_duplicate_document_accession')
        documents[ticker][accession] = dict(filing=doc['filing'],locator=locator,raw=raw,proof=proof,
            received_at=result['at'],provider_status=error,search_sha256=doc['source']['raw_sha256'])
    if receipts:
        raise ValueError('archive_codex_unmatched_receipts')
    return pages, documents


def _weekly_observations(price_corpus, ticker, assessment_session, frozen_at):
    latest, share_bases = {}, {}
    past_conflicts = []
    for _, stocks in sorted(price_corpus,key=lambda row:datetime.fromisoformat(row[0]),reverse=True):
        if ticker not in stocks:
            continue
        inputs = stocks[ticker]
        rows, epochs = retained_weekly_prices(inputs['technical'], inputs['raw_pages'],
            assessment_session=assessment_session, dataset_frozen_at=frozen_at,split=inputs.get('split'))
        raw_locator = inputs['locators']['unadjusted_weekly_valuation']
        for row in rows:
            row['source_locator'] = dict(source_seal_sha256=raw_locator['source_seal_sha256'],
                receipt_path=raw_locator['receipt_path'], source_path=raw_locator['raw_paths'][row['source_sha256']])
        if not latest:
            latest, share_bases = {row['session']:row for row in rows}, epochs
            continue
        for row in rows:
            other = latest.get(row['session'])
            if other and any(row[k] != other[k] for k in ('opening','high','low','price')):
                # An independently preserved capture can expose a same-definition disagreement.
                # Its separate capture proof is never used to impute a missing recent week.
                past_conflicts.append(row)
    return list(latest.values()) + past_conflicts, share_bases


def prepare_archive_inputs(regular_roots, *, frozen_at, assessment_session, store_root=None, discovery_manifest=None,
                           codex_handoff=None, additional_discovery_manifests=()):
    subjects, price_corpus = _load_runs(regular_roots,frozen_at)
    discovery_inputs, statement_inputs = defaultdict(list), defaultdict(list)
    manifests = ([discovery_manifest] if discovery_manifest else []) + list(additional_discovery_manifests)
    for path in manifests:
        pages, statements = read_discovery_manifest(path,subjects)
        for ticker, rows in pages.items():
            discovery_inputs[ticker].extend(rows)
        for ticker, rows in statements.items():
            statement_inputs[ticker].extend(rows)
    codex_pages, codex_docs = read_codex_handoff(codex_handoff,subjects,frozen_at) if codex_handoff else ({},{})
    result = {}
    for ticker, source in sorted(subjects.items()):
        security, plan = source['security'],source['plan']
        identity = dict(ticker=ticker,corp_code=security['corp_code'],
                        security_id=security['canonical_security_id'],share_class='ORDINARY',currency='KRW')
        pages = source['pages'] + discovery_inputs.get(ticker,[]) + codex_pages.get(ticker,[])
        pages = [page for page in pages if datetime.fromisoformat(page['received_at']) <= datetime.fromisoformat(frozen_at)]
        catalog = catalog_filings(security,pages)
        for accession, document in codex_docs.get(ticker,{}).items():
            entry = catalog.get(accession)
            if not entry or document['search_sha256'] not in entry['discovery_evidence_refs']:
                raise ValueError('archive_codex_filing_discovery_mismatch')
            if document['proof']:
                captured = verified_codex_report(document,entry['filing'])
                existing = source['reports'].setdefault(accession,captured)
                if existing[1]['zip_sha256'] != captured[1]['zip_sha256']:
                    raise ValueError('archive_codex_filing_retained_conflict')
            else:
                entry['document_unavailable'] = {key:document[key] for key in ('provider_status','received_at','locator')}
        if store_root:
            store = DartReportStore(store_root)
            for receipt, item in catalog.items():
                if receipt in source['reports']:
                    continue
                saved = verified_store_report(store,plan,item['filing'],dataset_frozen_at=frozen_at)
                if saved:
                    source['reports'][receipt] = saved
        statements = source['statement_sources']
        for accession, raw, request, receipt, locator in statement_inputs.get(ticker,[]):
            if accession not in catalog:
                continue
            filing = catalog[accession]['filing']
            statement = verified_statement(raw,request,receipt,security=security,filing=filing)
            if datetime.fromisoformat(statement['received_at']) > datetime.fromisoformat(frozen_at):
                continue
            statements[accession].setdefault(statement['receipt_sha256'], {key:statement[key] for key in
                ('source_sha256','receipt_sha256','received_at')} | dict(locator=locator))
            if accession in source['reports']:
                for row in archived_statement_rows(statement,filing,source['reports'][accession]):
                    source['statements'][accession][digest(row)] = row
        prices, epochs = _weekly_observations(price_corpus,ticker,assessment_session,frozen_at)
        filings = project_archive_filings(security,plan,catalog,source['reports'],
            {k:list(rows.values()) for k,rows in source['statements'].items()},epochs,dataset_frozen_at=frozen_at)
        for filing in filings:
            accession = filing['receipt_no']
            if accession in statements:
                filing['statement_sources'] = list(statements[accession].values())
        methods = {m:{k:proof.get(k) for k in ('qualified','value','method','reasons')}
                   for m,proof in source['current_methods'].items()}
        page_index = [{k: page[k] for k in ('from_date','to_date','page_no','total_page','total_count','received_at','source_sha256',
                                            'query_sha256','receipt_sha256','locator','capture_kind','derived_request_sha256',
                                            'derived_receipt_sha256') if k in page}
                      for page in pages]
        current = max((f for f in filings if f['public_available_at'] < assessment_session),
                      key=lambda f:(f['period_end'],f['public_available_at'],f['receipt_no']),default=None)
        result[ticker] = dict(identity=identity,listed_from=None,filings=filings,prices=prices,
            discovery_index=page_index,discovery_windows=discovery_windows(pages),current_denominators_from_preserved_run=methods,
            newest_filing_reconstructed_offline=({key:current[key] for key in
                ('receipt_no','public_available_at','retrieved_at','denominators','denominator_variants')} if current else None),
            original_run_cutoff=source['cutoff'])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',type=Path,action='append',required=True)
    parser.add_argument('--frozen-at',required=True)
    parser.add_argument('--assessment-session',required=True)
    parser.add_argument('--store-root',type=Path)
    parser.add_argument('--codex-handoff',type=Path,help='original offline Codex DART plan, ledger, receipts and files')
    parser.add_argument('--discovery-manifest',type=Path,action='append',default=[],
                        help='retained lists and statements with exact request/receipt hashes (repeatable)')
    parser.add_argument('--sidecar-dir',type=Path,help='new offline folder for sealed <ticker>.json archive files')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result = prepare_archive_inputs(args.run,frozen_at=args.frozen_at,assessment_session=args.assessment_session,
        store_root=args.store_root,additional_discovery_manifests=args.discovery_manifest,codex_handoff=args.codex_handoff)
    durable_json(args.output,result,exclusive=True)
    if args.sidecar_dir:
        args.sidecar_dir.mkdir(parents=True,exist_ok=False)
        for ticker, row in result.items():
            payload = {key:row[key] for key in ('identity','listed_from','filings','prices','discovery_windows')}
            payload.update(assessment_session=args.assessment_session,dataset_frozen_at=args.frozen_at)
            durable_json(args.sidecar_dir/f'{ticker}.json',dict(payload=payload,sha256=digest(payload)),exclusive=True)


if __name__=='__main__':
    main()
