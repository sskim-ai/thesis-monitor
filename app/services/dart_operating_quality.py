"""Selected same-filing CFS context, not a new comparison or valuation owner."""
from datetime import date
from decimal import Decimal
import re

from app.services.kr_financial_lineage_service import opendart_field_lineage
from app.services.opendart_financial_recovery_service import FieldSpec, select_basis_occurrence

VERSION = 'DART_ECONOMIC_CONTEXT_V1'

# Exact concepts only. Do not fall back to entity-specific names, other scopes,
# forecast values, or the sum of components.
IS_CONCEPTS = {
    'gross_profit': ('ifrs-full_grossprofit',),
    'selling_general_admin_expense': ('dart_totalsellinggeneraladministrativeexpenses',
                                      'ifrs-full_sellinggeneralandadministrativeexpense'),
}
REVENUE = ('ifrs-full_revenue', 'ifrs-full_revenuefromcontractswithcustomers')


def income_pairs(plan, filing, rows, concepts, *, cumulative=False, exact_aliases=None):
    """Return exact, matched pairs for the selected calendar-fiscal CFS filing."""
    period = re.search(r'\((\d{4})[./-](\d{1,2})\)', filing['report_name'].replace(' ', ''))
    month = {'11013': 3, '11012': 6, '11014': 9, '11011': 12}.get(filing['report_code'])
    if (not period or (int(period[1]), int(period[2])) != (filing['business_year'], month)
            or filing.get('role') != 'current' or filing.get('corp_code') != plan['issuer']
            or filing.get('ticker') != plan['ticker'] or filing['receipt_date'] > plan['cutoff'][:10]):
        return []
    eligible = [r for r in rows if r.get('account_detail') in (None, '', '-')
                and r.get('fs_div') in (None, '', 'CFS') and r.get('currency') == 'KRW'
                and str(r.get('rcept_no')) == filing['receipt_no'] and str(r.get('corp_code')) == plan['issuer']
                and str(r.get('bsns_year')) == str(filing['business_year'])
                and r.get('reprt_code') == filing['report_code']]
    annual = month == 12
    columns = ('thstrm_amount', 'frmtrm_amount') if annual else (
        ('thstrm_add_amount', 'frmtrm_add_amount') if cumulative else ('thstrm_amount', 'frmtrm_q_amount'))
    pairs = []
    for metric, ids in concepts.items():
        found = []
        for role, column in zip(('current', 'prior'), columns):
            spec = FieldSpec(metric, ids, (exact_aliases or {}).get(metric, ()), ('IS','CIS'), source_column=column)
            sel = select_basis_occurrence(eligible, spec, basis='CFS')
            if sel.status != 'selected':
                break
            row = sel.row
            literal = str(row[column]).strip()
            if not re.fullmatch(r'[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)', literal):
                break
            lineage = opendart_field_lineage(row, logical_field=metric, report_code=filing['report_code'],
                source_column=column, selected=True, requested_fs_div='CFS')
            if not lineage['lineage_verified']:
                break
            found.append(dict(metric=metric, role=role, row=row, lineage=lineage,
                              value=int(literal.replace(',', '')), source_literal=literal, column=column))
        if len(found) != 2:
            continue
        a,b = found
        identity = ('sj_div','account_id','account_nm','ord')
        if all(a['row'].get(k) == b['row'].get(k) for k in identity):
            pairs.extend(found)
    return pairs


def revenue_periods(plan, filing, rows, raw_sha=None):
    """Reconcile ambiguous report table periods to exact CFS total revenues."""
    periods = {}
    for accumulated in (False, True):
        for row in income_pairs(plan, filing, rows, {'revenue':REVENUE}, cumulative=accumulated):
            p = row['lineage']
            key = (row['role'],p['amount_period_start'],p['amount_period_end'])
            periods[key] = dict(role=row['role'], start=key[1], end=key[2], value=row['value'],
                account_id=row['row']['account_id'], source_column=row['column'],
                occurrence_id=p['source_row_identity'], **({'cfs_raw_sha256':raw_sha} if raw_sha else {}))
    return list(periods.values())


def same_period_pairs(plan, filing, rows, raw_sha):
    from app.services.bounded_financial_projection import field_record
    from app.services.reported_filing_context import _registered_observations
    records = []
    # Both gross profit and SG&A must form complete same-filing comparisons.
    # The old gross-profit observation remains authoritative if there is no pair.
    pairs = income_pairs(plan, filing, rows, IS_CONCEPTS)
    if {r['metric'] for r in pairs} != set(IS_CONCEPTS):
        return []
    for item in pairs:
        row, lin = item['row'], item['lineage']
        witness = dict(source_document_id=filing['receipt_no'], source_document_type=filing['report_code'],
            filing_date=filing['receipt_date'], document=filing['report_name'], semantic=row['account_id'],
            account_name=row['account_nm'], source_column=item['column'], source_literal=item['source_literal'],
            occurrence_id=lin['source_row_identity'], period_start=lin['amount_period_start'],
            period_end=lin['amount_period_end'], period_role=lin['amount_period_type'],
            statement_basis='consolidated', currency='KRW', unit='KRW', unit_scale=1, selection_version=VERSION)
        records.append(field_record(plan, metric=item['metric'], value=item['value'], lineage=witness,
                        quality=[], raw_sha=raw_sha, role=item['role']))
    if not all(r['context_eligible'] for r in records):
        return []
    registered = _registered_observations(records, 'reported_operating', 'REPORTED_OPERATING_CONTEXT_ONLY')
    return registered if len(registered)==4 else []


def margin_bridge(observations):
    """Decompose operating margin from comparable revenue, op, gross and SG&A.

    Explicit source refs are required for every operand. Do not manufacture
    an operating income when an issuer has other operating items.
    """
    pairs = {}
    for metric in ('revenue','operating_income'):
        matches = [r for r in observations if r['kind']=='REPORTED_COMPARISON' and r['observation']['metric']==metric]
        if len(matches)!=1:
            return None
        pairs[metric] = matches[0]
    revenue, op = (pairs[m]['observation'] for m in ('revenue','operating_income'))
    keys=('period_start','period_end','prior_period_start','prior_period_end','period_type','currency',
          'statement_basis','issuer_id','source_ticker','source_receipt')
    if not all(revenue.get(k) is not None and revenue[k]==op.get(k) for k in keys):
        return None
    if revenue['currency']!='KRW' or revenue['statement_basis']!='consolidated':
        return None
    vals, refs = {}, [pairs[m]['ref_id'] for m in ('revenue','operating_income')]
    for role, prefix in (('current',''),('prior','prior_')):
        value_key='current_value' if role=='current' else 'prior_comparable_value'
        r, o = (Decimal(str(x[value_key])) for x in (revenue,op))
        if not r.is_finite() or not o.is_finite() or r<=0 or any(v!=v.to_integral_value() for v in (r,o)):
            return None
        amounts = []
        for metric in IS_CONCEPTS:
            found=[x for x in observations if x['kind']=='REPORTED_OPERATING_CONTEXT_ONLY'
                   and (v:=x['observation']).get('selection_version')==VERSION and v['metric']==metric
                   and v['current_prior_role']==role and v['source_document_id']==revenue['source_receipt']
                   and v['statement_basis']=='consolidated' and v['currency']=='KRW'
                   and v['period_start']==revenue[prefix+'period_start'] and v['period_end']==revenue[prefix+'period_end']]
            if len(found)!=1:
                return None
            refs.append(found[0]['ref_id']); amounts.append(Decimal(str(found[0]['observation']['value'])))
        gross,sga=amounts
        if not gross.is_finite() or not sga.is_finite() or sga<0 or any(v!=v.to_integral_value() for v in (gross,sga)):
            return None
        other=o-gross+sga
        vals[role] = dict(revenue=int(r), operating_income=int(o), gross_profit=int(gross),
            selling_general_admin_expense=int(sga), other_operating_net_residual=int(other),
            gross_margin_pct=float(gross/r*100), sga_ratio_pct=float(sga/r*100),
            operating_margin_pct=float(o/r*100), other_operating_net_ratio_pct=float(other/r*100),
            period_start=revenue[prefix+'period_start'],period_end=revenue[prefix+'period_end'])
    return dict(kind='DART_OPERATING_MARGIN_BRIDGE_CONTEXT_ONLY', selection_version=VERSION,
        source_refs=refs, currency='KRW', statement_basis='consolidated', source_document_id=revenue['source_receipt'],
        **vals, change_pp={m:vals['current'][m]-vals['prior'][m] for m in ('gross_margin_pct','sga_ratio_pct',
                  'operating_margin_pct','other_operating_net_ratio_pct')},
        scope='DERIVED_CONTEXT_NOT_INDEPENDENT_DIRECTION_OR_VALUATION')


CASH_LABELS = {
    'operating_cash_flow': '영업활동현금흐름',
    'ppe_capex_cash_outflow': '유형자산 현금취득',
    'intangible_cash_acquisition': '무형자산 현금취득',
    'cash_flow_net_income': '현금흐름표의 당기순이익',
    'operating_assets_liabilities_adjustment': '영업활동 자산·부채 변동 조정 합계',
    'trade_receivable_cash_adjustment': '매출채권 변동 조정',
    'inventory_cash_adjustment': '재고자산 변동 조정',
    'advance_payment_cash_adjustment': '선급금 변동 조정',
    'customer_advance_cash_adjustment': '선수금 변동 조정',
    'trade_payable_cash_adjustment': '매입채무 변동 조정',
    'contract_work_receivable_cash_adjustment': '공사계약 관련 채권 변동 조정',
}


def cash_bridge(observations):
    """Build a comparable signed cash context from the already verified rows.

    The total working capital adjustment is not a sum of the displayed subset.
    A missing capex component is not zero. Never derive a valuation denominator.
    """
    candidates = [r for r in observations if r.get('kind')=='REPORTED_ABSOLUTE_CONTEXT_ONLY'
                  and (v:=r.get('observation', {})).get('reported_value_basis')=='DOCUMENT_XML_CFS_RECONCILED'
                  and v.get('statement_basis')=='consolidated' and v.get('currency')=='KRW'
                  and v.get('unit')=='KRW' and not v.get('issuer_scope')
                  and v.get('valuation_or_recurring_profit_eligible') is False]
    def pair(metric):
        found = [[r for r in candidates if r['observation'].get('metric')==metric
                  and r['observation'].get('current_prior_role')==role] for role in ('current','prior')]
        if any(len(x)!=1 for x in found):
            return None
        out=[x[0] for x in found]
        if any(type(x['observation'].get('value')) is not int for x in out):
            return None
        return out
    base=pair('operating_cash_flow')
    if not base or not any(r['observation'].get('selection_version')==VERSION for r in candidates):
        return None
    def identity(row):
        v=row['observation']
        return tuple(v.get(k) for k in ('source_document_id','provider_issuer_id','period_start','period_end','period_role'))
    identities=list(map(identity,base))
    if any(None in x for x in identities) or identities[0][:2]!=identities[1][:2]:
        return None
    data={}
    for metric in CASH_LABELS:
        p=pair(metric)
        if not p or list(map(identity,p))!=identities:
            continue
        vals=[r['observation']['value'] for r in p]
        if metric in ('ppe_capex_cash_outflow','intangible_cash_acquisition') and min(vals)<0:
            continue
        data[metric]=dict(current=vals[0],prior=vals[1],source_refs=[r['ref_id'] for r in p])
    if 'ppe_capex_cash_outflow' not in data:
        return None
    capex=['ppe_capex_cash_outflow']
    if 'intangible_cash_acquisition' in data:
        capex.append('intangible_cash_acquisition')
    return dict(kind='DART_CASH_RESOURCE_BRIDGE_CONTEXT_ONLY',selection_version=VERSION,
        source_document_id=identities[0][0],currency='KRW',statement_basis='consolidated',
        current_period=dict(start=identities[0][2],end=identities[0][3]),
        prior_period=dict(start=identities[1][2],end=identities[1][3]),
        accounts=data,selected_cash_acquisitions=capex,
        after_selected_acquisitions={role:data['operating_cash_flow'][role]-sum(data[m][role] for m in capex)
                                    for role in ('current','prior')},
        source_refs=[ref for row in data.values() for ref in row['source_refs']],
        scope='SELECTED_CASH_ACQUISITIONS_ONLY_NOT_TOTAL_CASH_CHANGE_OR_VALUATION')


def table_relationships(observations):
    """Derive table shares only from complete, source-owned totals/operands."""
    groups={}
    for r in observations:
        v=r.get('observation',{})
        if (r.get('kind')=='DART_BUSINESS_METRIC_CONTEXT_ONLY' and v.get('selection_version')==VERSION
                and v.get('table_group') and v.get('currency')=='KRW' and type(v.get('value')) is int):
            groups.setdefault(v['table_group'],[]).append(r)
    result=[]
    for group,rows in groups.items():
        for total in rows:
            v=total['observation']; proof=v.get('period_reconciliation',{})
            denom=proof.get('value')
            if (v['metric']!='disclosed_customer_revenue_total' or v.get('statement_basis')!='consolidated' or type(denom) is not int or denom<=0
                    or not 0<=v['value']<=denom or (v['period_start'],v['period_end'])!=(proof.get('start'),proof.get('end'))):
                continue
            # The same table's exact disclosed customer sum and independently
            # reconciled CFS denominator, never a sum of all customer scopes.
            parts=[r for r in rows if r['observation']['metric']=='major_customer_revenue'
                   and r['observation'].get('period_reconciliation')==proof]
            if not parts or sum(r['observation']['value'] for r in parts)!=v['value']:
                continue
            result.append(dict(kind='DART_DISCLOSED_CUSTOMER_CONCENTRATION_CONTEXT_ONLY',selection_version=VERSION,
                table_group=group,period_start=v['period_start'],period_end=v['period_end'],
                customer_revenue=v['value'],consolidated_revenue=denom,share_pct=float(Decimal(v['value'])*100/denom),
                source_refs=[total['ref_id'],*[r['ref_id'] for r in parts]],
                scope='DISCLOSED_CUSTOMER_GROUP_ONLY_NOT_CUSTOMER_IDENTITY_OR_DIRECTION'))
    return result
