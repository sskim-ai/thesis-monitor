"""Qualify cash-flow observations against the selected OpenDART report table."""

import bisect
import calendar
from datetime import date
from decimal import Decimal, InvalidOperation
import re

from app.services.cash_flow_capital_efficiency_service import Metric, derive_fcf
from app.services.dart_business_report import _blocks, _cover, _grid, plain
from app.services.official_cash_flow_service import (
    OfficialFilingOccurrence, SEMANTIC_REGISTRY, canonicalize_official_occurrence,
)
from app.services.unified_snapshot_contract import digest


CONTRACT = 'dart-retained-statement-cash-flow-reconciliation-v1'
METRICS = (Metric.OCF.value, Metric.CAPEX.value)
CONCEPTS = {entry.semantic.replace(':', '_', 1).lower(): entry
            for entry in SEMANTIC_REGISTRY if entry.namespace == 'ifrs-full'}
# Optional exact cash-flow concepts: preserve signs of reconciliation adjustments.
# None of these is an earnings, valuation or autonomous directional operand.
from app.services.dart_operating_quality import VERSION as DART_ECONOMIC_VERSION
EXTRA_CONCEPTS = {
    'intangible_cash_acquisition': ('dart_purchaseofintangibleassetsotherthangoodwill',
        'ifrs-full_purchaseofintangibleassetsclassifiedasinvestingactivities'),
    'cash_flow_net_income': ('ifrs-full_profitloss',),
    'operating_assets_liabilities_adjustment': ('dart_adjustmentsforassetsliabilitiesofoperatingactivities',),
    'trade_receivable_cash_adjustment': ('ifrs-full_adjustmentsfordecreaseincreaseintradeaccountreceivable',
        'ifrs-full_adjustmentsfordecreaseincreaseintradereceivables'),
    'inventory_cash_adjustment': ('ifrs-full_adjustmentsfordecreaseincreaseininventories',),
    'advance_payment_cash_adjustment': ('dart_adjustmentsfordecreaseincreaseinadvancepayments',),
    'customer_advance_cash_adjustment': ('dart_adjustmentsforincreasedecreaseinadvancescustomers',),
    'trade_payable_cash_adjustment': ('ifrs-full_adjustmentsforincreasedecreaseintradeaccountpayable',
        'ifrs-full_adjustmentsforincreasedecreaseintradepayables'),
    'contract_work_receivable_cash_adjustment': ('dart_adjustmentsfordecreaseincreaseinduefromcustomersforcontractwork',),
}
_PERIODS = {'11013': 'Q1', '11012': 'Q2', '11014': 'Q3', '11011': 'FY'}
_CF_GROUP = re.compile(r'<TABLE-GROUP\b[^>]*\bACLASS=["\']\{XBRL\}CF_C["\'][^>]*>(.*?)</TABLE-GROUP>', re.S)
_TITLE = re.compile(r'<TITLE\b[^>]*>(.*?)</TITLE>', re.S)
_TERM = re.compile(r'제\s*([0-9]+)\s*기(?:\s*(?:분기|반기|[1-4]\s*분기))?')
_DATE = r'[0-9]{4}[./-][0-9]{1,2}[./-][0-9]{1,2}'
_RANGE = re.compile(rf'({_DATE})\s*(?:부터|~|～|∼)\s*({_DATE})(?:\s*까지)?')
_UNIT = re.compile(r'\(?단위\s*[:：]\s*(원|천원|백만원|억원)\)?')
_KRW_SCALE = {'원': 1, '천원': 1_000, '백만원': 1_000_000, '억원': 100_000_000}
_CONSOLIDATED_SUFFIX = '_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
_ROLE_COLUMNS = {'current': 'thstrm_amount', 'prior': 'frmtrm_amount'}
_MAGNITUDE = r'(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?'
_REPORTED_NUMBER = re.compile(rf'(?:-?{_MAGNITUDE}|\({_MAGNITUDE}\))')


def _date(value):
    return date(*map(int, re.split(r'[./-]', value)))


def _decimal(value):
    if not isinstance(value, (int, str)) or isinstance(value, bool):
        raise ValueError('DART_CF_AMOUNT_INVALID')
    value = str(value).strip()
    if not _REPORTED_NUMBER.fullmatch(value):
        raise ValueError('DART_CF_AMOUNT_INVALID')
    value = value.replace(',', '')
    try:
        return Decimal('-' + value[1:-1] if value.startswith('(') else value)
    except InvalidOperation as exc:
        raise ValueError('DART_CF_AMOUNT_INVALID') from exc


def _prior_fiscal_boundary(current, prior):
    if prior.year != current.year - 1 or prior.month != current.month:
        return False
    if prior.day == current.day:
        return True
    return all(d.day == calendar.monthrange(d.year, d.month)[1] for d in (current, prior))


def tables(xml, filing):
    """Read only the tagged consolidated primary CF table and its headers."""
    doc = xml.decode('utf-8-sig')
    if re.search(r'<!\s*(DOCTYPE|ENTITY)\b', doc, re.I):
        raise ValueError('DART_CF_DOCUMENT_ENTITY_DENIED')
    cover_start, cover_end, cover_term = _cover(doc, filing['corp_code'], filing['report_code'])
    groups = list(_CF_GROUP.finditer(doc))
    if len(groups) != 1:
        raise ValueError('DART_CF_PRIMARY_TABLE_NOT_UNIQUE')
    group = groups[0]
    title = _TITLE.search(group[1])
    if not title or not re.fullmatch(r'(?:[0-9]+(?:-[0-9]+)*\.\s*)?연결\s*현금흐름표', plain(title[1])):
        raise ValueError('DART_CF_CONSOLIDATED_TITLE_UNVERIFIED')
    offsets = [m.start() for m in re.finditer('\n', doc)]
    def lineno(offset):
        return bisect.bisect_left(offsets, offset) + 1
    context_rows, fact_tables = [], []
    for kind, start, end in _blocks(doc, group.start(1), group.end(1)):
        if kind != 'table':
            context_rows.append((plain(doc[start:end]), lineno(start)))
            continue
        grid = _grid(doc[start:end], start, lineno)
        if not grid:
            raise ValueError('DART_CF_TABLE_GRID_UNVERIFIED')
        if any(cell.fact.lower() in CONCEPTS for row in grid for cell in row):
            fact_tables.append((lineno(start), grid))
        else:
            for row in grid:
                context_rows.extend((cell.text, cell.line) for cell in dict.fromkeys(row))
    if len(fact_tables) != 1:
        raise ValueError('DART_CF_FACT_TABLE_NOT_UNIQUE')
    unit_rows = [(m[1], line) for text, line in context_rows if (m := _UNIT.fullmatch(text))]
    if len(unit_rows) != 1:
        raise ValueError('DART_CF_UNIT_UNVERIFIED')
    unit, unit_line = unit_rows[0]
    spans = {}
    for text, line in context_rows:
        span, term = _RANGE.search(text), _TERM.match(text)
        if not span or not term:
            continue
        if term[1] in spans:
            raise ValueError('DART_CF_PERIOD_NOT_UNIQUE')
        spans[term[1]] = (_date(span[1]), _date(span[2]), line)
    if cover_term is None:
        raise ValueError('DART_CF_COVER_TERM_UNVERIFIED')
    table_line, grid = fact_tables[0]
    heading = grid[0]
    if len(heading) not in (2, 3, 4) or not any(cell.tag == 'TH' for cell in heading):
        raise ValueError('DART_CF_PERIOD_COLUMNS_UNVERIFIED')
    columns = {}
    for column, cell in enumerate(heading):
        term = _TERM.fullmatch(cell.text)
        if not term or term[1] not in spans:
            continue
        start, end, span_line = spans[term[1]]
        if not start < end:
            continue
        current = (start.isoformat(), end.isoformat(), term[1]) == (cover_start, cover_end, cover_term)
        if current:
            role = 'current'
        elif int(term[1]) == int(cover_term) - 1:
            role = 'prior'
        else:
            continue
        if role in columns:
            raise ValueError('DART_CF_PERIOD_COLUMNS_AMBIGUOUS')
        columns[role] = dict(column=column, start=start, end=end, header_line=cell.line, span_line=span_line)
    if 'current' not in columns or columns['current']['end'].year != filing['business_year']:
        raise ValueError('DART_CF_CURRENT_PERIOD_UNVERIFIED')
    current, prior = columns['current'], columns.get('prior')
    if prior and not all(_prior_fiscal_boundary(current[k], prior[k]) for k in ('start', 'end')):
        columns.pop('prior')
    return unit, unit_line, table_line, columns, grid[1:]


def _one_occurrence(row, entry, *, cell, period, role, filing, plan, xml_source, cfs_source,
                    row_index, table_row, table_line, unit, unit_line):
    column = _ROLE_COLUMNS[role]
    if row.get('currency') != 'KRW':
        raise ValueError('DART_CF_CURRENCY_UNVERIFIED')
    prefix = ('CFY' if role == 'current' else 'PFY') + str(period['end'].year)
    context = rf'{prefix}d[A-Z]+{re.escape(_CONSOLIDATED_SUFFIX)}'
    if not re.fullmatch(context, cell.context) or cell.tag != 'TE':
        raise ValueError('DART_CF_CONSOLIDATED_TOTAL_CONTEXT_UNVERIFIED')
    number = _decimal(cell.text)
    cfs_value = _decimal(row.get(column))
    reported = number * _KRW_SCALE[unit]
    stated = abs(reported) if entry.metric == Metric.CAPEX else reported
    other = abs(cfs_value) if entry.metric == Metric.CAPEX else cfs_value
    if stated != other or stated != stated.to_integral_value():
        raise ValueError('DART_CF_XML_JSON_AMOUNT_MISMATCH')
    decision = canonicalize_official_occurrence(OfficialFilingOccurrence(
        issuer_id=plan['issuer'], value=reported, currency='KRW', unit='KRW',
        period_start=period['start'], period_end=period['end'], fiscal_year=period['end'].year,
        fiscal_period=_PERIODS[filing['report_code']], source_provider='opendart_document_statement',
        source_document_id=filing['receipt_no'], source_document_type=filing['report_code'],
        filing_date=date.fromisoformat(filing['receipt_date']), namespace=entry.namespace, tag=entry.tag,
        raw_payload_sha256=xml_source['xml_sha256'], entity_scope='consolidated', statement_basis='consolidated',
        frame=f'{table_row}:{period["column"]}'), as_of_date=date.fromisoformat(plan['cutoff'][:10]))
    if decision.fact is None or decision.fact.value != stated:
        raise ValueError('DART_CF_CANONICALIZATION_UNAVAILABLE')
    audit = dict(contract=CONTRACT, metric=entry.metric.value, selected_filing=dict(filing),
        canonical_company_id=plan['security']['canonical_company_id'],
        canonical_security_id=plan['security']['canonical_security_id'], provider_issuer_id=plan['issuer'],
        statement_basis='consolidated', current_prior_role=role, fiscal_year=period['end'].year,
        period_start=period['start'].isoformat(), period_end=period['end'].isoformat(),
        period_role='full_year' if _PERIODS[filing['report_code']] == 'FY' else 'year_to_date_cumulative',
        currency='KRW', unit='KRW', value=int(stated), cfs_reported_decimal=str(cfs_value),
        xml_reported_krw_decimal=str(reported), xml_display_unit=unit, xml_unit_scale=_KRW_SCALE[unit],
        sign_rule=decision.fact.normalization_transform, semantic=entry.semantic, cfs_source=dict(cfs_source),
        xml_source=dict(xml_source),
        cfs_locator=dict(row=row_index, column=column, account_id=row['account_id']),
        xml_locator=dict(table_line=table_line, row=table_row, column=period['column'], line=cell.line,
                         header_line=period['header_line'], period_line=period['span_line'], unit_line=unit_line,
                         context=cell.context, account_code=cell.fact),
        raw_values=dict(cfs=row[column], xml=cell.text),
        authority=dict(reported_observation=True, interpretation='CONTEXT_ONLY',
                       independent_direction=False, recurring_profit=False, valuation_denominator=False))
    audit['observation_sha256'] = digest(audit)
    return audit, decision.fact


def _extra_occurrence(metric, row, *, cell, period, role, filing, plan, xml_source, cfs_source,
                      row_index, table_row, table_line, unit, unit_line):
    # The CF table has already proved the selected consolidated primary
    # statement, exact fiscal bounds, and the reported currency/unit. Require
    # the same statement occurrence in JSON and XML, not a note-table match.
    column = _ROLE_COLUMNS[role]
    prefix = ('CFY' if role == 'current' else 'PFY') + str(period['end'].year)
    if (row.get('currency') != 'KRW' or cell.tag != 'TE'
            or not re.fullmatch(rf'{prefix}d[A-Z]+{re.escape(_CONSOLIDATED_SUFFIX)}', cell.context)):
        raise ValueError('DART_CF_EXTRA_CONTEXT_UNVERIFIED')
    reported = _decimal(cell.text) * _KRW_SCALE[unit]
    cfs_value = _decimal(row.get(column))
    purchase = metric == 'intangible_cash_acquisition'
    # Like the existing PPE payment concept, exact intangible purchase tags
    # can be presented as an outflow or a payment magnitude. Preserve both
    # source signs, normalize only the explicitly identified payment.
    stated = abs(reported) if purchase else reported
    if stated != (abs(cfs_value) if purchase else cfs_value) or stated != stated.to_integral_value():
        raise ValueError('DART_CF_EXTRA_XML_JSON_AMOUNT_MISMATCH')
    audit = dict(contract=CONTRACT, metric=metric, selected_filing=dict(filing),
        canonical_company_id=plan['security']['canonical_company_id'],
        canonical_security_id=plan['security']['canonical_security_id'], provider_issuer_id=plan['issuer'],
        statement_basis='consolidated', current_prior_role=role, fiscal_year=period['end'].year,
        period_start=period['start'].isoformat(), period_end=period['end'].isoformat(),
        period_role='full_year' if _PERIODS[filing['report_code']] == 'FY' else 'year_to_date_cumulative',
        currency='KRW', unit='KRW', value=int(stated), cfs_reported_decimal=str(cfs_value),
        xml_reported_krw_decimal=str(reported), xml_display_unit=unit, xml_unit_scale=_KRW_SCALE[unit],
        sign_rule='CASH_OUTFLOW_MAGNITUDE' if purchase else 'SIGNED_REPORTED_ADJUSTMENT',
        semantic=row['account_id'], cfs_source=dict(cfs_source), xml_source=dict(xml_source),
        cfs_locator=dict(row=row_index,column=column,account_id=row['account_id']),
        xml_locator=dict(table_line=table_line,row=table_row,column=period['column'],line=cell.line,
                         header_line=period['header_line'],period_line=period['span_line'],unit_line=unit_line,
                         context=cell.context,account_code=cell.fact),
        raw_values=dict(cfs=row[column],xml=cell.text), selection_version=DART_ECONOMIC_VERSION,
        authority=dict(reported_observation=True,interpretation='CONTEXT_ONLY',
                       independent_direction=False,recurring_profit=False,valuation_denominator=False))
    audit['observation_sha256'] = digest(audit)
    return audit


def extra_observations(rows, *, columns, grid, filing, plan, xml_source, cfs_source, table_line, unit, unit_line):
    """Optional paired amounts only. Missing is not zero; no component summation."""
    observed, denied = [], []
    for metric, concepts in EXTRA_CONCEPTS.items():
        candidates = [(i,r) for i,r in enumerate(rows) if r.get('sj_div')=='CF'
            and r.get('account_detail') in (None,'','-') and r.get('fs_div') in (None,'','CFS')
            and str(r.get('account_id','')).lower() in concepts
            and str(r.get('rcept_no'))==filing['receipt_no'] and str(r.get('corp_code'))==plan['issuer']
            and str(r.get('bsns_year'))==str(filing['business_year']) and r.get('reprt_code')==filing['report_code']]
        if not candidates:
            continue
        if len(candidates)!=1:
            denied.append(dict(metric=metric,reason='DART_CF_EXTRA_JSON_NOT_UNIQUE'))
            continue
        idx,row=candidates[0]; pair=[]
        for role in _ROLE_COLUMNS:
            period=columns.get(role)
            if period is None:
                break
            col=period['column']
            matches=[(i,r[col]) for i,r in enumerate(grid,1) if r[col].fact.lower()==str(row['account_id']).lower()]
            if len(matches)!=1:
                denied.append(dict(metric=metric,role=role,reason='DART_CF_EXTRA_XML_NOT_UNIQUE'))
                break
            table_row,cell=matches[0]
            try:
                pair.append(_extra_occurrence(metric,row,cell=cell,period=period,role=role,filing=filing,
                    plan=plan,xml_source=xml_source,cfs_source=cfs_source,row_index=idx,table_row=table_row,
                    table_line=table_line,unit=unit,unit_line=unit_line))
            except ValueError as exc:
                denied.append(dict(metric=metric,role=role,reason=str(exc)))
                break
        if len(pair)==2:
            observed.extend(pair)
    return observed,denied


def reconcile(xml, rows, *, filing, plan, xml_source, cfs_source):
    """Retain independently reconciled amounts; ambiguity withholds only that amount."""
    try:
        unit, unit_line, table_line, columns, grid = tables(xml, filing)
    except (ValueError, UnicodeError) as exc:
        return dict(observations=[], denied=[dict(metric=m, reason=str(exc)) for m in METRICS], relationships=[])
    observed, denied, facts, relations = [], [], {}, []
    for metric in METRICS:
        candidates = [(idx, row, CONCEPTS[str(row['account_id']).lower()]) for idx, row in enumerate(rows)
                      if row.get('sj_div') == 'CF' and row.get('account_detail') in (None, '-')
                      and row.get('fs_div') in (None, '', 'CFS')
                      and str(row.get('account_id')).lower() in CONCEPTS
                      and CONCEPTS[str(row['account_id']).lower()].metric == metric]
        if len(candidates) != 1:
            denied.append(dict(metric=metric, reason='DART_CF_JSON_TOTAL_NOT_UNIQUE', occurrences=len(candidates)))
            continue
        row_index, row, entry = candidates[0]
        for role in _ROLE_COLUMNS:
            period = columns.get(role)
            if period is None:
                denied.append(dict(metric=metric, role=role, reason='DART_CF_COMPARABLE_PERIOD_UNVERIFIED'))
                continue
            col = period['column']
            matches = [(i, r[col]) for i, r in enumerate(grid, 1)
                       if r[col].fact.lower() == str(row['account_id']).lower()]
            if len(matches) != 1:
                denied.append(dict(metric=metric, role=role, reason='DART_CF_XML_TOTAL_NOT_UNIQUE',
                                   occurrences=len(matches), cfs_row=row_index))
                continue
            table_row, cell = matches[0]
            try:
                audit, fact = _one_occurrence(row, entry, cell=cell, period=period, role=role,
                    filing=filing, plan=plan, xml_source=xml_source, cfs_source=cfs_source, row_index=row_index,
                    table_row=table_row, table_line=table_line, unit=unit, unit_line=unit_line)
            except ValueError as exc:
                denied.append(dict(metric=metric, role=role, reason=str(exc), xml_line=cell.line,
                                   cfs_row=row_index))
            else:
                observed.append(audit)
                facts[metric, role] = (audit, fact)
    for metric in METRICS:
        if (current := facts.get((metric, 'current'))) and (prior := facts.get((metric, 'prior'))):
            current, prior = current[0], prior[0]
            a, b = current['value'], prior['value']
            sign = lambda value: 'POSITIVE' if value > 0 else 'NEGATIVE' if value < 0 else 'ZERO'
            relations.append(dict(kind='REPORTED_CASH_FLOW_SAME_FISCAL_PERIOD', metric=metric,
                observation_shas=[current['observation_sha256'], prior['observation_sha256']],
                change=a-b, current_state=sign(a), prior_state=sign(b), currency='KRW', unit='KRW',
                scope='CONTEXT_ONLY_NO_INDEPENDENT_DIRECTION_OR_VALUATION'))
    for role in _ROLE_COLUMNS:
        ocf, capex = (facts.get((m, role)) for m in METRICS)
        if ocf and capex:
            decision = derive_fcf(ocf[1], capex[1])
            if decision.fact is not None:
                relations.append(dict(kind='OPERATING_CASH_FLOW_MINUS_PPE_CASH_ACQUISITION',
                    observation_shas=[ocf[0]['observation_sha256'], capex[0]['observation_sha256']],
                    value=int(decision.fact.value), role=role, currency='KRW', unit='KRW',
                    label='영업현금흐름−유형자산 현금취득액',
                    scope='CONTEXT_ONLY_NO_INDEPENDENT_DIRECTION_OR_VALUATION'))
    extra, extra_denied = extra_observations(rows, columns=columns, grid=grid, filing=filing, plan=plan,
        xml_source=xml_source, cfs_source=cfs_source, table_line=table_line, unit=unit, unit_line=unit_line)
    result = dict(observations=observed + extra, denied=denied + extra_denied, relationships=relations)
    # Opt new complete CFO/PPE pairs into bounded cash presentation even when
    # no other CF components were disclosed. Retained source objects have no
    # such marker and keep the previous prompt/presentation.
    if all((metric,role) in facts for metric in METRICS for role in _ROLE_COLUMNS):
        result['selection_version'] = DART_ECONOMIC_VERSION
    return result
