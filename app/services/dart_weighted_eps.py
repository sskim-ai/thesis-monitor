"""Trailing basic EPS from ordinary earnings and the filing's compatible period weights."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import re

from app.services.dart_business_report import _ATTR, _CELL, _ROW, plain
from app.services.dart_business_tables import amount_digits, compact
from app.services.dart_ttm_eps import _available


METHOD = 'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS'
_INCOME = 'ifrs-full_ProfitLossAttributableToOrdinaryEquityHoldersOfParentEntity'
_WEIGHT = 'ifrs-full_WeightedAverageShares'


def _reported_ratio(income, shares, printed, places=None):
    if shares <= 0:
        return False
    literal = Decimal(str(printed))
    rounding = Decimal(1).scaleb(literal.as_tuple().exponent if places is None else -places)
    return (Decimal(income) / shares).quantize(rounding, rounding=ROUND_HALF_UP) == literal


def _interim_operands(doc, row):
    """Read the numerator and weight from the cumulative basic EPS cell's own column."""
    if (row.get('metric') != 'basic_eps' or row.get('subject_class') != 'ORDINARY'
            or row.get('profit_scope') != 'TOTAL' or row.get('statement_basis') != 'CFS'
            or row.get('period_type') not in {'ANNUAL', 'INTERIM_CUMULATIVE', 'QUARTER'}
            or not row.get('xml_unit_confirmed')
            or row.get('unit') != 'KRW/shares' or row.get('series_axis') != 'row'
            or not row.get('xml_context') or not row.get('xml_sha256')
            or re.search(r'(?:분할|병합|무상증자|재작성|조정)(?:이?전)|미조정|소급미반영',
                         compact(row.get('column_header','') + row.get('row_header','')))):
        return None
    offset = row['table_offset']
    table_end = doc.find('</TABLE>', offset)
    if table_end < 0:
        return None
    table = doc[offset:table_end]
    found = {}
    for index, match in enumerate(_ROW.finditer(table), 1):
        cells = list(_CELL.finditer(match[1]))
        # Match the physical tagged cell by context, not by its ordinal alone:
        # disclosures sometimes merge descriptive header cells.
        for col, c in enumerate(cells, 1):
            attrs = dict(_ATTR.findall(c[2]))
            fact = attrs.get('ACODE')
            if fact not in (_INCOME, _WEIGHT) or attrs.get('ACONTEXT') != row['xml_context']:
                continue
            if fact in found or attrs.get('ANEGATED', 'N') != 'N' or col != row['column']:
                return None
            label = compact(' '.join(plain(h[3]) for h in cells[:col-1] if 'ACONTEXT=' not in h[2]))
            explicit = set(re.findall(r'단위[:：]([^）)]+)[）)]', label))
            explicit.update(re.findall(r'[（(](원|천원|백만원|억원|USD|달러|천주|주)[）)]',label))
            if fact == _INCOME:
                won = explicit == {'원'} if explicit else (
                    row.get('caption_table_line') and compact(row['unit_evidence']) == '(단위:원)')
                if (not won or attrs.get('ADECIMAL') not in ('0','INF')
                        or any(word in label for word in ('희석','계속영업','중단영업','우선주'))):
                    return None
            elif (explicit != {'주'} or attrs.get('ADECIMAL') != 'INF' or '가중평균' not in label
                    or any(word in label for word in ('희석','우선주'))):
                return None
            literal = plain(c[3])
            digits = amount_digits(compact(literal))
            if digits is None or Decimal(digits) != Decimal(digits).to_integral_value():
                return None
            found[fact] = dict(value=int(Decimal(digits)), source_literal=literal, row_header=label,
                               row_index=index, line=row['table_line'] + table.count('\n',0,match.start(1)+c.start()),
                               column=col, xml_concept=fact, table_offset=offset)
    if set(found) != {_INCOME,_WEIGHT}:
        return None
    income, shares = found[_INCOME], found[_WEIGHT]
    if not _reported_ratio(income['value'], shares['value'], row['value'], row['displayed_decimal_places']):
        return None
    return dict(period_start=row['period_start'], period_end=row['period_end'],
                income=income, shares=shares, eps_ref=row['occurrence_id'], reported_eps=row['value'])


def _period(start, end):
    return (date.fromisoformat(start), date.fromisoformat(end))


def _days(span):
    return (span[1] - span[0]).days + 1


def annual_weighted_operands(xml, observations, source):
    """Use the annual report's own total basic ordinary EPS note and exact weighted cells."""
    from app.services.dart_business_report import _cover

    doc = xml.decode('utf-8-sig')
    start, end, _ = _cover(doc, source['corp_code'], '11011')
    found = {}
    for row in observations:
        if (row['role'], row['period_start'], row['period_end']) != ('current', start, end):
            continue
        pair = _interim_operands(doc, row)
        if pair:
            income, shares = pair['income'], pair['shares']
            found.setdefault((income['value'], shares['value'], row['value']), dict(
                period_start=start, period_end=end, value=income['value'], weighted_shares=shares['value'],
                reported_eps=row['value'], displayed_decimal_places=row['displayed_decimal_places'],
                subject_class='ORDINARY', line=income['line'], weight_line=shares['line'],
                source=source, reported_income=income, reported_shares=shares, eps_ref=row['occurrence_id'],
                denominator_basis='ANNUAL_REPORTED_WEIGHTED_SHARES'))
    return next(iter(found.values())) if len(found) == 1 else None


def _same_fiscal_share_basis(doc, annual, current, source, *, allow_text):
    # The interim issuer must explicitly carry the matching annual weighted basis.
    # Price movements and an equal rounded EPS cannot establish a share basis.
    from app.services.dart_business_report import _areas, _blocks, _cover

    _, _, term = _cover(doc, source['corp_code'], source['report_code'])
    for chapter, section, begin, end in (_areas(doc) if allow_text else ()):
        if '재무' not in chapter or '연결재무제표' not in compact(section) or '주석' not in section:
            continue
        for kind, at, stop in _blocks(doc, begin, end):
            if kind != 'text' or stop - at > 3500:
                continue
            text = compact(plain(doc[at:stop]))
            for sentence in re.split(r'(?<=[다함음])[.]|[;。]', text):
                if (not term or not re.search(rf'제{int(term)-1}기(?:연간|사업연도|말)|전기(?:연간|사업연도|연차)', sentence)
                        or not re.search(r'당(?:분기|반기|기)|제' + str(term) + r'기', sentence)
                        or not re.search(r'보통주.{0,25}주당|주당.{0,30}보통주', sentence)
                        or not re.search(r'동일한?(?:주식수|주식|보통주|주당|산정)기준|같은(?:주식수|주식|보통주)기준', sentence)
                        or not re.search(r'적용하였|적용했|적용되었|산정하였|산정했|계산하였|계산했', sentence)
                        or re.search(r'조정전|분할전|미반영|제외|않|경우|예정|가정|적용할|변경될', sentence)):
                    continue
                return dict(line=doc.count('\n', 0, at)+1, source_sha256=source['xml_sha256'],
                            accession=source['receipt_no'], fiscal_period_end=annual['period_end'])
    # An exact annual operand on the same explicitly linked presentation also
    # corroborates the independently published annual source.
    key = ('period_start', 'period_end', 'value', 'weighted_shares', 'reported_eps')
    for candidate in current:
        if candidate.get('current_and_prior_same_share_basis') and all(
                candidate[k] == annual[k] for k in key):
            return dict(line=candidate['weight_line'], source_sha256=source['xml_sha256'],
                        accession=source['receipt_no'], fiscal_period_end=annual['period_end'])
    return None


def weighted_trailing_eps(xml, annual, observations, *, source, period_end, cutoff, separate_annual=None):
    """Return the calculation and its six registerable XML cells if the period algebra is proved."""
    if not (annual or separate_annual) or not _available(dict(publication_date=source['filing_date'],
                                         retrieved_at=source.get('retrieved_at')), cutoff):
        return None
    end = date.fromisoformat(period_end)
    doc = xml.decode('utf-8-sig')
    interims = {}
    for row in observations:
        if row['accession'] != source['receipt_no'] or row['xml_sha256'] != source['xml_sha256']:
            continue
        pair = _interim_operands(doc, row)
        if pair:
            span = _period(pair['period_start'], pair['period_end'])
            previous = interims.get(span)
            if previous is not None:
                if (pair['income']['value'], pair['shares']['value']) != (
                        previous['income']['value'], previous['shares']['value']):
                    return None
                continue
            interims[span] = pair
    amounts = []
    assessments = list(annual)
    if separate_annual:
        published = separate_annual['source']
        if (_available(dict(publication_date=published['filing_date'],
                            retrieved_at=published.get('retrieved_at')), cutoff)
                and all(source[k] == published[k] for k in ('ticker', 'corp_code'))):
            witness = _same_fiscal_share_basis(doc, separate_annual, annual, source,
                allow_text=published['filing_date'] < source['filing_date'])
            fiscal_span = (separate_annual['period_start'], separate_annual['period_end'])
            # A selected independent annual correction takes precedence. Never
            # fall back to an older FY operand when a newer publication disagrees.
            assessments = [item for item in assessments
                           if (item['period_start'], item['period_end']) != fiscal_span]
            if witness:
                assessments.append(dict(separate_annual, current_and_prior_same_share_basis=True,
                                        comparative_share_basis=witness))
    for fy in assessments:
        fy_span = _period(fy['period_start'], fy['period_end'])
        curr_span = (fy_span[1]+timedelta(days=1), end)
        first = curr_span[0]
        try:
            previous_end = end.replace(year=end.year-1)
        except ValueError:  # February 29 to the comparable prior February closing date
            previous_end = date(end.year-1,2,28)
        prev_span = (fy_span[0], previous_end)
        if (not 0 < _days(curr_span) < 365 or not 0 < _days(prev_span) < 365
                or not (364 < _days(fy_span) < 367) or fy_span[0].month != first.month
                or fy_span[0].day != first.day or curr_span not in interims or prev_span not in interims):
            continue
        # An FY parent-profit presentation needs its own fiscal corroboration.
        # A benefit to a different class cannot be ruled out by this year's
        # ending shares or by a rounded EPS quotient.
        if fy['subject_class'] != 'ORDINARY' and not (
                fy['subject_class'] == 'PARENT' and fy.get('fiscal_dividend_corroboration')
                and fy.get('fiscal_common_paid_in_capital')):
            continue
        current, comparison = interims[curr_span], interims[prev_span]
        weights = [fy['weighted_shares'], current['shares']['value'], comparison['shares']['value']]
        # A fixed EPS divisor expressly covering both displayed periods is
        # different from a year-specific reported weighted average. The latter
        # may vary with ordinary issues or buybacks on a common split basis.
        fixed = fy.get('denominator_basis') == 'EXPLICIT_SHARES_USED_FOR_PERIOD_EPS'
        if (not fy.get('current_and_prior_same_share_basis') or fixed and weights[0] != weights[1]
                or not _reported_ratio(fy['value'], weights[0], fy['reported_eps'], fy.get('displayed_decimal_places'))):
            continue
        if fy['subject_class'] == 'PARENT' and current['income']['value'] != fy.get('current_parent_income'):
            continue
        profit = fy['value'] + current['income']['value'] - comparison['income']['value']
        fy_days, current_days, prior_days = (w * _days(span) for w,span in
                                            zip(weights, (fy_span,curr_span,prev_span)))
        # The inferred Q4 must itself have a positive weighted share count.
        if fy_days <= prior_days:
            continue
        share_days = fy_days + current_days - prior_days
        ttm_span = (previous_end + timedelta(days=1), end)
        source_cells = []
        def add(span, kind, item, **details):
            source_cells.append(dict(metric=kind, unit='shares' if kind == 'weighted_average_shares' else 'KRW',
                statement_basis='CFS', role='current' if span==curr_span else 'prior', **item, **details,
                period_start=span[0].isoformat(),period_end=span[1].isoformat(),
                period_type='ANNUAL' if span==fy_span else 'INTERIM_CUMULATIVE'))
        add(fy_span,'ordinary_attributable_profit',fy.get('reported_income',dict(value=fy['value'],line=fy['line'])),
            annual_evidence=fy)
        add(fy_span,'weighted_average_shares',fy.get('reported_shares',dict(value=weights[0],line=fy['weight_line'])),
            annual_evidence=fy)
        for span,pair in ((curr_span,current),(prev_span,comparison)):
            add(span,'ordinary_attributable_profit',pair['income'],eps_ref=pair['eps_ref'])
            add(span,'weighted_average_shares',pair['shares'],eps_ref=pair['eps_ref'])
        derived = Decimal(profit)*_days(ttm_span)/share_days
        amounts.append((dict(qualified=True, method=METHOD, value=float(derived), currency='KRW',
            period_start=ttm_span[0].isoformat(),period_end=period_end,
            publication_date=max(source['filing_date'], fy.get('source', source)['filing_date']),
            operands=dict(ordinary_profit_krw=profit, weighted_share_days=share_days, days=_days(ttm_span),
                          fy_profit=fy['value'], current_ytd_profit=current['income']['value'],
                          prior_ytd_profit=comparison['income']['value'], eps_unrounded=str(derived)),
            reasons=[]), source_cells))
    return amounts[0] if len(amounts) == 1 else None
