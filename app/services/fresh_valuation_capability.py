"""Exact denominator capability of the current bounded business projection.

Only source-bound concepts and verified statement columns can supply a denominator.
"""
import json
import re
from decimal import Decimal
from pathlib import Path

from app.providers.filings import FINANCIAL_ACCOUNT_IDS
from app.services.sec_financial_snapshot_service import _CONCEPTS, _IFRS_CONCEPTS
from app.services.bounded_financial_projection import CONTRACT, PROJECTED_BUSINESS_METRICS
from app.services.unified_snapshot_contract import digest


def denominator_scope(projection, *, security, issuer_bridge=None, source_inputs=None):
    names = ('basic_eps', 'diluted_eps', 'common_equity', 'owners_parent_equity', 'common_shares_outstanding')
    registry = dict(
        sec_us_gaap={k: list(_CONCEPTS[k]) for k in names if k in _CONCEPTS},
        sec_ifrs={k: list(_IFRS_CONCEPTS[k]) for k in names if k in _IFRS_CONCEPTS},
        opendart={k: sorted(FINANCIAL_ACCOUNT_IDS[k]) for k in names if k in FINANCIAL_ACCOUNT_IDS})
    registry['sec_us_gaap']['basic_eps'] = ['EarningsPerShareBasic']
    registry['sec_ifrs']['basic_eps'] = ['BasicEarningsLossPerShare']
    fields = projection.get('fields', [])
    # Business comparisons are context; only the exact raw registry can supply a denominator.
    if any(f.get('contract') != CONTRACT or f.get('metric') not in PROJECTED_BUSINESS_METRICS for f in fields):
        raise ValueError('valuation_business_projection_scope_changed_requires_denominator_owner')
    if issuer_bridge:
        reason = 'ISSUER_BRIDGE_HAS_NO_SECURITY_VALUATION_AUTHORITY'
    else:
        reason = 'CURRENT_PROJECTION_OMITS_SECURITY_OWNED_DENOMINATORS'
    raw_scope = _raw_denominator_scope(source_inputs, security, registry, projection) if source_inputs else None
    receipt = dict(contract='fresh-valuation-denominator-scope-v1',
        ticker=security['ticker'], security_sha256=digest(security), projection_sha256=digest(projection),
        registry=registry, registry_sha256=digest(registry), source_projection_contract=CONTRACT,
        projected_metrics=sorted({f['metric'] for f in fields}), raw_source_projection=raw_scope,
        source_field_hashes=sorted(f['normalized_hash'] for f in fields),
        requirements=dict(PER=['exact_share_class', 'currency_per_share', 'split_basis', 'four_compatible_quarters',
                              'raw_occurrence_lineage', 'current_price_basis'],
                          PBR=['exact_share_class', 'common_equity_attribution', 'same_basis_share_count',
                               'raw_occurrence_lineage', 'current_price_basis']),
        metrics={m: dict(status='UNAVAILABLE', denial_reason=reason, owned_denominator_refs=[],
            interpretation='Unavailability in this bounded projection, not absence in the issuer filing.')
            for m in ('PER', 'PBR')},
        forward=dict(status='UNAVAILABLE', denial_reason='NO_CONFIGURED_AUTHORIZED_EXACT_ESTIMATE_HORIZON_OWNER',
            configured_native_route='/api/v1/stock/metric', forwardPE_alone_eligible=False),
        historical=dict(status='UNAVAILABLE', denial_reason='NO_VERSIONED_SECURITY_METHOD_COMPATIBLE_DISTRIBUTION',
            current_native_method='PROVIDER_NATIVE_CURRENT_MULTIPLE',
            existing_history_method='weekly_last_valid_close_unadjusted_v2',
            interchangeable=False), overall_direction_use=False, source_authority_expanded=False)
    receipt['receipt_sha256'] = digest(receipt)
    return receipt


def _raw_denominator_scope(inputs, security, registry, projection=None):
    """Project exact denominator candidates without inferring share dimensions.

    Keep the raw account row and its parent filing together. Class evidence
    requires a match to the retained report; price compatibility is separate.
    """
    from app.services.bounded_financial_projection import _raw
    plan = inputs['plan']
    if plan['security'] != security:
        raise ValueError('valuation_denominator_source_security_mismatch')
    rows, sources = [], []
    report, prior_annual, note = None, None, {}
    if plan['provider'] == 'opendart':
        from app.services.dart_report_artifact import verified_dart_report
        from app.services.retained_dart_annual import verified_prior_annual
        report = verified_dart_report(plan, inputs.get('acquisition') or {}, inputs['directory'], inputs['receipts'])
        if report and report[1]['filing_date'] <= plan['cutoff'][:10]:
            note = _dart_share_note(*report)
            prior_annual = verified_prior_annual(plan, inputs['acquisition'], inputs['directory'],
                                                 inputs['receipts'], report[1]['filing'])
        else:
            report = None
    directory = Path(inputs['directory']).resolve()
    for receipt in inputs['receipts']:
        if receipt.get('failure_class') or receipt.get('stage') not in {'companyfacts', 'statement'}:
            continue
        artifact = receipt['artifact']
        relative = Path(artifact)
        if relative.is_absolute() or '..' in relative.parts or any(
            directory.joinpath(*relative.parts[:i]).is_symlink() for i in range(1, len(relative.parts) + 1)):
            raise ValueError('valuation_denominator_source_path_invalid')
        payload = json.loads(_raw(directory, artifact, inputs['receipts']))
        sources.append(dict(artifact=artifact, raw_sha256=receipt['raw_sha256'], receipt_sha256=digest(receipt)))
        if receipt['stage'] == 'companyfacts':
            if str(payload.get('cik', '')).lstrip('0') != str(plan['issuer']).lstrip('0'):
                raise ValueError('valuation_denominator_issuer_mismatch')
            for taxonomy, concepts in (('us-gaap', registry['sec_us_gaap']), ('ifrs-full', registry['sec_ifrs'])):
                for metric, tags in concepts.items():
                    for tag in tags:
                        fact = payload.get('facts', {}).get(taxonomy, {}).get(tag, {})
                        for unit, occurrences in fact.get('units', {}).items():
                            for ordinal, raw in enumerate(occurrences):
                                rows.append(dict(metric=metric, semantic=taxonomy + ':' + tag, unit=unit,
                                    source_row_ordinal=ordinal, source_occurrence=raw, raw_sha256=receipt['raw_sha256'],
                                    security_basis='UNRESOLVED', split_basis='UNRESOLVED'))
        else:
            filing = _dart_parent_filing(inputs, receipt)
            exact = {concept: metric for metric, tags in registry['opendart'].items() for concept in tags}
            for ordinal, raw in enumerate(payload.get('list', [])):
                if str(raw.get('corp_code', '')) != plan['issuer']:
                    raise ValueError('valuation_denominator_issuer_mismatch')
                metric = exact.get(str(raw.get('account_id', '')).lower())
                if (_dart_sce_parent(raw) and filing and filing['role'] == 'current'
                        and (receipt.get('filing') or {}).get('basis') == 'CFS'
                        and note.get('receipt_no') == filing['receipt_no']):
                    metric = 'owners_parent_equity'
                if metric:
                    ctx = _dart_filing_context(raw, metric, filing, (receipt.get('filing') or {}).get('basis'), note)
                    candidate = dict(metric=metric, semantic=raw['account_id'], source_row_ordinal=ordinal,
                        source_occurrence=raw, raw_sha256=receipt['raw_sha256'],
                        security_basis='UNRESOLVED', split_basis='UNRESOLVED')
                    for column_context in _dart_column_contexts(ctx):
                        rows.append(dict(candidate, **({'filing_context': column_context} if column_context else {})))
    result = dict(contract='valuation-specific-source-denominator-projection-v1',
        security_sha256=digest(security), plan_sha256=digest(plan), provider=plan['provider'],
        sources=sources, candidate_occurrences=rows,
        status='UNAVAILABLE', source_authority_expanded=False,
        reason=('EXACT_DENOMINATOR_CANDIDATES_LACK_CURRENT_SECURITY_SHARE_CLASS_SPLIT_BINDING' if rows
                else 'EXACT_STANDARD_DENOMINATOR_OCCURRENCES_ABSENT_IN_ACQUIRED_STRUCTURED_SOURCE'),
        limitations=['NO_SHARE_CLASS_OR_SPLIT_INFERENCE', 'NO_TOTAL_EQUITY_UNRELATED_SHARE_DIVISION',
                     'NO_MISSING_QUARTER_OR_ANNUAL_INTERIM_SYNTHESIS'],
        absence_scope='Acquired structured source only; does not assert absence in all issuer filings.')
    if plan['provider'] == 'opendart':
        identity = dart_ordinary_identity(plan, security)
        result['traded_security_type'] = identity
        methods = _dart_methods(rows, security, identity, report, note, plan, projection or {}, prior_annual)
        result['official_per_share'] = methods
        if any(method['qualified'] for method in result['official_per_share'].values()):
            result.update(status='QUALIFIED_FILING_DENOMINATOR', reason='SAME_RECEIPT_CLASS_AND_PERIOD_RECONCILED')
    result['receipt_sha256'] = digest(result)
    return result


def _dart_parent_filing(inputs, receipt):
    plan, acquisition = inputs['plan'], inputs.get('acquisition') or {}
    descriptor = receipt.get('filing') or {}
    matches = [f for f in acquisition.get('selected_filings', ())
               if f.get('receipt_no') == descriptor.get('receipt_no') and f.get('role') == descriptor.get('role')
               and f.get('ticker') == plan.get('ticker') and f.get('corp_code') == plan.get('issuer')]
    documents = [d for d in acquisition.get('documents', ()) if d.get('artifact') == receipt.get('artifact')]
    if (len(matches) != 1 or len(documents) != 1 or documents[0].get('filing') != descriptor
            or descriptor.get('basis') not in ('CFS', 'OFS')):
        return None
    filing = matches[0]
    if not filing.get('receipt_date') or filing['receipt_date'] > plan['cutoff'][:10]:
        return None
    # verify_capture binds the request descriptor, including fs_div, to this
    # receipt upstream. Also require its actual request parameters at this join.
    name = receipt['logical_id'].split(':')[-1]
    if not re.fullmatch(r'request-\d+', name):
        return None
    path = Path(inputs['directory']) / (name + '.plan.json')
    if not path.is_file() or path.is_symlink():
        return None
    request = json.loads(path.read_bytes())
    params = request.get('params', {})
    if (digest(request) != receipt['request_sha256'] or request.get('filing') != descriptor
            or params.get('corp_code') != filing['corp_code'] or params.get('fs_div') != descriptor['basis']
            or str(params.get('bsns_year')) != str(filing.get('business_year'))
            or params.get('reprt_code') != filing.get('report_code')):
        return None
    return filing


_DART_EPS = {'basic_eps': 'ifrs-full_BasicEarningsLossPerShare',
             'diluted_eps': 'ifrs-full_DilutedEarningsLossPerShare'}
_CLASS_AXIS = ('_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
               '_ifrs-full_ClassesOfShareCapitalAxis_ifrs-full_OrdinarySharesMember')


def dart_ordinary_identity(plan, security):
    """Adapt a frozen Korean ordinary listing to the DART market-family contract.

    KOSPI and KOSDAQ are listing markets within KRX, not different share classes.
    Keep the original identity/hash intact; only the local denominator adapter
    uses the exchange-family spelling expected by the existing DART owners.
    """
    original = str(security.get('security_type') or '')
    spelling = re.sub(r'[ _-]+', '_', original.strip().lower())
    matched = (spelling == 'common_stock' and plan.get('provider') == 'opendart'
        and plan.get('market') == 'kr' and security.get('country') == 'KR'
        and security.get('exchange') in ('KRX', 'KOSPI', 'KOSDAQ')
        and security.get('issuer_type') in ('krx', 'domestic_kr') and security.get('canonical_security_id')
        and security.get('ticker') == plan.get('ticker') and security.get('corp_code') == plan.get('issuer')
        and security.get('share_class') in (None, '', security['ticker'], 'common_stock', '보통주')
        and not security.get('adr_identifier') and not security.get('adr_ratio')
        and security == plan.get('security') and digest(security) == plan.get('identity_sha256'))
    return dict(raw_type=original, normalized_type='common_stock' if matched else None,
                reason='FROZEN_KRX_COMMON_STOCK_SPELLING' if matched else 'TRADED_ORDINARY_SECURITY_UNRESOLVED',
                security_sha256=digest(security))


def _dart_share_note(raw, proof):
    from app.services.dart_business_report import _ATTR, _cover
    try:
        doc = raw.decode('utf-8-sig')
        start, end, _ = _cover(doc, proof['corp_code'], proof['report_code'])
    except ValueError:
        return {}
    values, won_per_share, book = {}, set(), {}
    report_code = proof['report_code']
    half_year = report_code == '11012'
    endings = {'11011': ('FY', 'Y'), '11012': ('H', 'HA', 'HQ', 'HYA'),
               '11013': ('FQ', 'FQA'), '11014': ('TQA', 'TQQ')}[report_code]
    durations = r'TQ[QA]?|H[AYQ]?|FY|Y'
    if half_year:
        durations += r'|HY[QA]'
    current_instants = {'CFY' + end[:4] + 'e' + suffix for suffix in endings}
    for cell in re.finditer(r'<TE\b([^<>]*)>([\s\d(),.\-]+)</TE>', doc):
        attrs = dict(_ATTR.findall(cell[1]))
        concept, context = attrs.get('ACODE'), attrs.get('ACONTEXT', '')
        if not context.endswith(_CLASS_AXIS) or attrs.get('ANEGATED', 'N') != 'N':
            continue
        period = context.removesuffix(_CLASS_AXIS)
        if concept in ('ifrs-full_NumberOfSharesOutstanding', 'ifrs-full_EquityAttributableToOwnersOfParent'):
            if period in current_instants:
                # The header in this very row supplies the scale. Never borrow a
                # unit from another note, infer common equity, or use issued shares.
                from app.services.dart_business_tables import _numeric
                number = _numeric(cell[2])
                label = doc[doc.rfind('<TR', 0, cell.start()):cell.start()]
                label = re.sub(r'<[^<>]*>', ' ', label)
                unit = '주' if concept.endswith('Outstanding') else '원'
                if (number is not None and re.search(r'단위\s*[:：]\s*' + unit + r'\s*[)）]', label)):
                    book.setdefault(concept, set()).add(number)
            continue
        if concept not in _DART_EPS.values() or not re.fullmatch(rf'CFY\d{{4}}d(?:{durations})', period) or period[3:7] != end[:4]:
            continue
        amount = cell[2].strip().replace(',', '')
        if amount.startswith('(') and amount.endswith(')'):
            amount = '-' + amount[1:-1]
        if re.fullmatch(r'-?\d+(?:\.\d+)?', amount) and attrs.get('ANEGATED', 'N') == 'N':
            key = (concept, period[8:])
            values.setdefault(key, set()).add(Decimal(amount))
            label = re.sub(r'<[^<>]*>', ' ', doc[doc.rfind('<TR', 0, cell.start()):cell.start()])
            if re.search(r'단위\s*[:：]\s*원\s*[)）]|주당.{0,10}\(원\)', label):
                won_per_share.add(key)
    return dict(start=start, end=end, receipt_no=proof['receipt_no'], xml_sha256=proof['xml_sha256'],
                values=values, won_per_share=won_per_share, book=book)


def _dart_sce_parent(row):
    return (row.get('sj_div') == 'SCE' and row.get('account_id') == 'ifrs-full_Equity'
            and row.get('account_detail') == '자본의 구성요소 [도메인]|지배기업의 소유주에게 귀속되는 지분 [구성요소]')


def _dart_filing_context(row, metric, filing, basis, note):
    from app.services.kr_financial_lineage_service import opendart_field_lineage

    if (not filing or row.get('rcept_no') != filing['receipt_no'] or row.get('fs_div') not in (None, '', basis)
            or str(row.get('bsns_year')) != str(filing['business_year']) or row.get('reprt_code') != filing['report_code']):
        return {}
    context = dict(publication_date=filing['receipt_date'], statement_basis=basis, role=filing['role'])
    if (_dart_sce_parent(row) and metric == 'owners_parent_equity' and basis == 'CFS'
            and filing['role'] == 'current' and note.get('receipt_no') == filing['receipt_no']
            and row.get('currency') == 'KRW' and re.fullmatch(r'-?\d+', str(row.get('thstrm_amount') or ''))):
        # The component names the parent interest. Its amount is usable only
        # when independently matched to the same instant in the verified XML balance.
        instant = dict(source_column='thstrm_amount', value=int(row['thstrm_amount']),
                       period_type='INSTANT', period_start=None, period_end=note['end'])
        return {**context, **instant, 'observations': [instant]}
    records = []
    for column in ('thstrm_amount', 'thstrm_add_amount'):
        if row.get(column) in (None, '', '-') or (metric not in _DART_EPS and column != 'thstrm_amount'):
            continue
        # The upstream lineage reader accepts provider strings. Preserve numeric zero as well.
        source = {**row, column: str(row[column])}
        lineage = opendart_field_lineage(source, logical_field=metric, report_code=filing['report_code'],
            source_column=column, selected=False, requested_fs_div=basis)
        period_type = {'full_year':'ANNUAL', 'single_quarter':'QUARTER', 'year_to_date_cumulative':'INTERIM_CUMULATIVE',
                       'point_in_time':'INSTANT'}.get(lineage['amount_period_type'])
        if (not lineage['lineage_verified'] or not period_type
                or not Decimal(str(lineage['amount'])).is_finite()):
            continue
        if not re.search(r'[(（]' + re.escape(lineage['amount_period_end'][:7].replace('-', '.')) + r'[)）]',
                         filing.get('report_name', '')):
            continue
        record = dict(source_column=column, value=lineage['amount'], period_type=period_type,
                      period_start=lineage['amount_period_start'], period_end=lineage['amount_period_end'])
        # Match the actual CFS ordinary-share note to the exact amount column.
        if (metric in _DART_EPS and basis == 'CFS' and row.get('sj_div') in ('IS', 'CIS')
                and row.get('account_detail') in (None, '', '-') and note.get('receipt_no') == filing['receipt_no']
                and record['period_end'] == note['end'] and record['period_start'] >= note['start']):
            labels = {'QUARTER': ('TQQ', 'HQ'), 'INTERIM_CUMULATIVE': ('TQA', 'HA'),
                      'ANNUAL': ('FY', 'Y')}.get(period_type, ())
            if filing['report_code'] == '11012':
                labels += {'QUARTER': ('HYQ',), 'INTERIM_CUMULATIVE': ('HYA',)}.get(period_type, ())
            keys = [(_DART_EPS[metric], label) for label in labels]
            matching = [k for k in keys if note['values'].get(k) == {Decimal(str(record['value']))}]
            if matching:
                record.update(subject_class='ORDINARY', xml_sha256=note['xml_sha256'],
                              xml_unit_confirmed=any(k in note.get('won_per_share', ()) for k in matching))
        records.append(record)
    if records:
        context.update({k: records[0][k] for k in ('period_start', 'period_end', 'period_type')},
                       observations=records)
    return context


def _dart_column_contexts(context):
    # thstrm_amount and thstrm_add_amount share a provider row, but their
    # registered occurrences represent different periods and amounts.
    if not context.get('observations'):
        yield context
        return
    for observation in context['observations']:
        yield {**context, **{k: observation[k] for k in ('source_column', 'period_start', 'period_end', 'period_type')},
               'observations': [observation]}


def _dart_xml_occurrence(observation, source):
    # The existing inventory hashes an occurrence envelope. Retain the original
    # cell and its parser reference inside that envelope and bind its period to
    # the same verified report that supplied the bytes.
    original = {**observation, 'rcept_no': source['receipt_no'], 'reprt_code': source['report_code']}
    context = dict(period_start=observation['period_start'], period_end=observation['period_end'],
                   period_type=(observation['period_type'] if observation['period_type'] != 'FISCAL_TERM_ONLY' else 'UNRESOLVED'),
                   role=observation['role'], publication_date=source['filing_date'],
                   statement_basis=observation['statement_basis'])
    return dict(**({'unit': observation['unit']} if observation['metric'] in
                  ('ordinary_attributable_profit', 'weighted_average_shares') else {}),
        metric=observation['metric'], semantic=observation.get('xml_concept') or observation['metric'],
        source_row_ordinal=observation['line'], source_occurrence=original, raw_sha256=source['xml_sha256'],
        filing_context=context, security_basis='UNRESOLVED', split_basis='UNRESOLVED')


def _dart_methods(rows, security, identity, artifact, note, plan, projection, prior_annual=None):
    from app.services.dart_common_bps import common_book_basis
    from app.services.dart_eps_evidence import eps_evidence
    from app.services.dart_ttm_eps import reported_quarter_ttm
    from app.services.dart_weighted_eps import annual_weighted_operands, weighted_trailing_eps

    # Never rewrite the frozen listing or its occurrence lineage. The already
    # verified identity alone permits the existing KRX-family denominator code.
    ordinary = {**security, 'security_type': identity['normalized_type'],
                'exchange': 'KRX' if identity['normalized_type'] else security.get('exchange')}
    eps = _dart_official_eps(rows, ordinary)
    book = _dart_official_bps(rows, ordinary, note)
    if not artifact or not note:
        for method in (eps, book):
            method['reasons'].append('CURRENT_DART_REPORT_OR_VERIFIED_COVER_MISSING')
        return {'PER': eps, 'PBR': book}
    xml, source = artifact
    inventory = eps_evidence(xml, source, security)
    def bind(observations, default_source=source):
        linked = []
        for value in observations:
            evidence_source = value.get('annual_evidence', {}).get('source', default_source)
            candidate = _dart_xml_occurrence(value, evidence_source)
            rows.append(candidate)
            linked.append({**value, 'occurrence_id': 'valuation-occurrence:' + digest(candidate),
                           'retrieved_at': evidence_source['retrieved_at']})
        return linked
    bound = bind(inventory['observations'])
    annual_refs = bind(inventory['annual_references'])
    if identity['normalized_type']:
        eps = _dart_official_eps(rows, ordinary, xml_rows=bound)
        fallback = common_book_basis(xml, source, rows)
        if any(len(amounts) > 1 for amounts in note['book'].values()) or (
                book['qualified'] and fallback['qualified'] and book['value'] != fallback['value']):
            book = dict(qualified=False, observations=fallback['observations'],
                        reasons=['CONFLICTING_SAME_INSTANT_COMMON_BOOK_OPERANDS'])
        elif not book['qualified']:
            book = fallback
        if not eps['qualified']:
            annual_reasons = eps['reasons'] if source['report_code'] == '11011' else []
            ttm = reported_quarter_ttm(bound, security=ordinary, period_end=note['end'], cutoff=plan['cutoff'])
            if not ttm['qualified']:
                fiscal = None
                if prior_annual:
                    annual_xml, annual_source = prior_annual
                    annual_rows = eps_evidence(annual_xml, annual_source, security)['observations']
                    fiscal = annual_weighted_operands(annual_xml, annual_rows, annual_source)
                contiguous = inventory.get('annual_operands', [])
                if prior_annual and not fiscal:
                    contiguous = [item for item in contiguous if item['period_end'][:4] !=
                                  str(prior_annual[1]['business_year'])]
                weighted = weighted_trailing_eps(xml, contiguous, bound, source=source,
                    period_end=note['end'], cutoff=plan['cutoff'], separate_annual=fiscal)
                if not weighted:
                    if prior_annual:
                        ttm['reasons'].append('DART_FY_CROSS_FILING_BASIS_UNRESOLVED' if fiscal else
                                              'DART_FY_ORDINARY_EARNINGS_OR_WEIGHTS_UNRESOLVED')
                    elif plan.get('dart_business_report'):
                        ttm['reasons'].append('DART_VERIFIED_PRIOR_ANNUAL_OR_SAME_FILING_OPERANDS_MISSING')
                if weighted:
                    selected, cells = weighted
                    refs = [r['occurrence_id'] for r in bind(cells)]
                    source_refs = dict.fromkeys([source['xml_sha256'], *(c['annual_evidence']['source']['xml_sha256']
                        for c in cells if c.get('annual_evidence', {}).get('source'))])
                    selected.update(occurrence_ids=refs, evidence_refs=[*source_refs, *refs])
                    ttm.update(selected)
                    ttm.pop('missing_quarter_periods', None)
            ttm['observations'] = eps['observations'] + bound
            if not ttm['qualified']:
                ttm['reasons'].extend(annual_reasons)
            eps = ttm
        else:
            eps['observations'].extend(bound)
        if not eps['qualified']:
            eps['reasons'] = list(dict.fromkeys(eps['reasons'] + inventory['reasons']))
    else:
        eps['observations'].extend(bound)
    eps['annual_references'] = annual_refs
    # A current-vintage summary of an older year remains a reference even when
    # the latest full selected statement is unavailable or the existing policy marks it stale.
    denial = next((r['reason'] for r in projection.get('denials', ()) if r.get('reason') in
                  ('EXISTING_FINANCIAL_FRESHNESS_STALE', 'LATEST_SELECTED_PERIOD_UNAVAILABLE_NO_OLDER_SUBSTITUTION')), None)
    if denial:
        for method in (eps, book):
            if method['qualified']:
                method.update(qualified=False, reasons=[denial], value=None, occurrence_ids=[], evidence_refs=[])
    return {'PER': eps, 'PBR': book}


def _dart_official_eps(rows, security, *, xml_rows=None):
    observed = []
    for row in rows:
        ctx = row.get('filing_context', {})
        if row['metric'] not in _DART_EPS or ctx.get('role') != 'current' or ctx.get('statement_basis') != 'CFS':
            continue
        for record in ctx.get('observations', ()):
            observed.append(dict(record, metric=row['metric'], currency=row['source_occurrence'].get('currency'),
                publication_date=ctx['publication_date'], accession=row['source_occurrence']['rcept_no'],
                occurrence_id='valuation-occurrence:' + digest(row)))
    # A cumulative interim EPS stays observable. It is never annualized.
    reasons = ['NO_CURRENT_CFS_EPS_COLUMN_WITH_EXACT_PERIOD'] if not observed else ['NO_CLASS_MATCHED_ANNUAL_OR_TRAILING_EPS']
    result = dict(qualified=False, observations=observed, reasons=reasons)
    if security.get('security_type') != 'common_stock' or security.get('exchange') != 'KRX':
        return dict(result, reasons=['TRADED_ORDINARY_SECURITY_UNRESOLVED'])
    for metric in ('diluted_eps', 'basic_eps'):
        annual = [o for o in observed if o['metric'] == metric and o['period_type'] == 'ANNUAL'
                  and o.get('subject_class') == 'ORDINARY' and o.get('currency') == 'KRW' and o['xml_unit_confirmed']]
        if xml_rows is not None:
            # Pair all current API annual occurrences with a financial statement
            # cell for the same ordinary class, profit scope, period and accession.
            api = [r for r in observed if r['metric'] == metric and r['period_type'] == 'ANNUAL'
                   and r['currency'] == 'KRW']
            xml = [r for r in xml_rows if r['metric'] == metric and r['period_type'] == 'ANNUAL'
                   and r['role'] == 'current' and r['subject_class'] == 'ORDINARY' and r['profit_scope'] == 'TOTAL'
                   and r['currency'] == 'KRW' and r['unit'] == 'KRW/shares' and r['unit_scale'] == 1]
            annual = [*xml, *api] if xml and api else []
        if not annual:
            continue
        if len({(o['period_start'], o['period_end'], o['value'], o['accession']) for o in annual}) != 1:
            return dict(result, reasons=['AMBIGUOUS_SAME_METHOD_ANNUAL_CFS_EPS'])
        first = annual[0]
        ids = sorted({o['occurrence_id'] for o in annual})
        return dict(result, qualified=True, method='DART_REPORTED_ANNUAL_' + metric.upper(), currency='KRW',
            value=first['value'], period_start=first['period_start'], period_end=first['period_end'],
            publication_date=first['publication_date'], evidence_refs=[first['xml_sha256'], *ids],
            occurrence_ids=ids, reasons=[])
    return result


def _dart_official_bps(rows, security, note):
    book = note.get('book', {})
    equity = book.get('ifrs-full_EquityAttributableToOwnersOfParent', set())
    shares = book.get('ifrs-full_NumberOfSharesOutstanding', set())
    reasons = []
    if len(equity) != 1:
        reasons.append('COMMON_CLASS_EQUITY_NOT_UNIQUELY_REPORTED_AT_INSTANT')
    if len(shares) != 1 or next(iter(shares), 0) <= 0:
        reasons.append('END_ORDINARY_SHARES_NOT_UNIQUELY_REPORTED_AT_INSTANT')
    if security.get('security_type') != 'common_stock' or security.get('exchange') != 'KRX':
        reasons.append('TRADED_ORDINARY_SECURITY_UNRESOLVED')
    # Only a class-attributed balance can be matched, even when an unallocated
    # parent balance and an exact end share count are both present.
    matches = [r for r in rows if r['metric'] == 'owners_parent_equity' and r['source_occurrence'].get('rcept_no')
               == note.get('receipt_no') and r['source_occurrence'].get('currency') == 'KRW'
               and r.get('filing_context', {}).get('statement_basis') == 'CFS'
               and r['filing_context'].get('role') == 'current' and r['filing_context'].get('period_end') == note.get('end')
               and r['filing_context'].get('period_type') == 'INSTANT']
    balances = {o['value'] for r in matches for o in r['filing_context'].get('observations', ())}
    if len(equity) == 1 and balances != equity:
        reasons.append('COMMON_EQUITY_CFS_ACCOUNT_NOT_RECONCILED')
    if reasons:
        return dict(qualified=False, reasons=reasons, observations=[])
    row = matches[0]
    end = note['end']
    ids = ['valuation-occurrence:' + digest(row)]
    return dict(qualified=True, method='DART_CLASS_EQUITY_PER_END_ORDINARY_SHARE', currency='KRW',
        value=next(iter(equity)) / next(iter(shares)), period_start=end, period_end=end,
        publication_date=row['filing_context']['publication_date'], evidence_refs=[note['xml_sha256'], *ids],
        occurrence_ids=ids, observations=[], reasons=[])
