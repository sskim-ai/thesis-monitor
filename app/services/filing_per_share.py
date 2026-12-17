"""Join captured companyfacts occurrences to the issuer's same-accession primary XBRL."""
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
import math
import re
from pathlib import Path
import xml.etree.ElementTree as ET

from app.services.bounded_financial_projection import _raw, sec_base
from app.services.official_security_identity_service import (
    _exchange_code,
    is_direct_common_shares_title,
    is_direct_common_stock_title,
    is_direct_ordinary_share_title,
)
from app.services.security_identity_service import is_foreign_us_reporting_direct_share
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest

_XBRL = '{http://www.xbrl.org/2003/instance}'
_DIM = '{http://xbrl.org/2006/xbrldi}'
_IX = '{http://www.xbrl.org/2013/inlineXBRL}'
_EDGAR = re.compile(r'https?://xbrl.sec.gov/dei/\d{4}(?:-\d{2}-\d{2})?')
_GAAP = re.compile(r'https?://fasb.org/us-gaap/\d{4}(?:-\d{2}-\d{2})?')
_SEC_TRANSFORMATION = 'http://www.sec.gov/inlineXBRL/transformation/2015-08-31'
_PREFERRED_OUTSTANDING = 'PreferredStockSharesOutstanding'
_PREFERRED_ISSUED = 'PreferredStockSharesIssued'
_PREFERRED_CLAIMS = {'PreferredStockValue', 'PreferredStockCarryingValue',
                     'PreferredStockLiquidationPreference', 'PreferredStockRedemptionAmount'}
_EPS = {'EarningsPerShareDiluted': 'diluted_eps', 'EarningsPerShareBasic': 'basic_eps'}
_SUPPLEMENT = {'NetIncomeLossAvailableToCommonStockholdersBasic',
               'NetIncomeLossAvailableToCommonStockholdersDiluted', 'NetIncomeLoss',
               'WeightedAverageNumberOfDilutedSharesOutstanding',
               'WeightedAverageNumberOfSharesOutstandingBasic', _PREFERRED_OUTSTANDING,
               _PREFERRED_ISSUED} | _PREFERRED_CLAIMS
_BOOK = {'StockholdersEquity': 'common_equity', 'CommonStockSharesOutstanding': 'common_shares_outstanding'}
_CLASS = re.compile(r'\b(?:common stock|capital stock|ordinary shares)\b', re.I)
_PRIMARY_CLASS_SHARES = 'PRIMARY_INLINE_DIRECT_LISTED_CLASS_SHARES'
_PRIMARY_CURRENT_FACT = 'PRIMARY_INLINE_CURRENT_FACT'


def empty_method(reason):
    return dict(value=None, qualified=False, quote_basis_comparable=False, simple_multiple=None,
                currency=None, period_start=None, period_end=None, publication_date=None,
                evidence_refs=[], occurrence_ids=[], reasons=[reason], observations=[], method=None)


def _date(s):
    try:
        return date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def period_role(start, end):
    if start is None:
        return 'INSTANT' if _date(end) else 'UNRESOLVED'
    a, b = _date(start), _date(end)
    if not a or not b:
        return 'UNRESOLVED'
    # Accommodate 52/53-week filers. Durations are checked again for contiguous TTM.
    days = (b-a).days + 1
    if 350 <= days <= 378:
        return 'ANNUAL'
    if 77 <= days <= 105:
        return 'QUARTER'
    return 'INTERIM_CUMULATIVE' if 106 <= days < 350 else 'UNRESOLVED'


def _context_dims(dims, name):
    resolved = [(name(axis), name(member)) for axis, member in dims]
    if (any(not all(axis) or not all(member) for axis, member in resolved)
            or len({axis for axis, _ in resolved}) != len(resolved)):
        return None
    return tuple(sorted(resolved))


def _document(raw, issuer, *, preferred_facts=None, book_dims=None, primary_facts=None):
    # SEC primary iXBRL is XHTML. Ambiguous prefix rebindings never identify a fact.
    namespace = {}
    parser = ET.iterparse(BytesIO(raw), events=('start-ns', 'end'))
    for event, item in parser:
        if event == 'start-ns':
            prefix, url = item
            namespace[prefix] = url if namespace.get(prefix, url) == url else ''
    root = parser.root
    def name(q):
        prefix, _, local = (q or '').partition(':')
        return namespace.get(prefix, ''), local

    contexts, instant_contexts, book_keys, statement_keys = {}, set(), {}, {}
    context_nodes = list(root.iter(_XBRL+'context'))
    context_counts = Counter(ctx.get('id') for ctx in context_nodes)
    preferred_instants = defaultdict(set)
    for ctx in context_nodes:
        key = ctx.get('id')
        entity = ctx.find('./'+_XBRL+'entity/'+_XBRL+'identifier')
        if (not key or entity is None or entity.get('scheme') not in
                ('http://www.sec.gov/CIK', 'https://www.sec.gov/CIK') or
                str(entity.text).zfill(10) != str(issuer).zfill(10)):
            continue
        period = ctx.find(_XBRL+'period')
        if period is None:
            continue
        instant = period.findtext(_XBRL+'instant')
        if _date(instant):
            preferred_instants[key].add(instant)
        dims = tuple((c.get('dimension'), c.text) for c in ctx.iter(_DIM+'explicitMember'))
        complex_context = any(c.tag in (_DIM+'typedMember', _XBRL+'scenario') for c in ctx.iter())
        segments = list(ctx.iter(_XBRL+'segment'))
        if any(any(c.tag != _DIM+'explicitMember' for c in segment) for segment in segments):
            complex_context = True
        value = (period.findtext(_XBRL+'startDate'), period.findtext(_XBRL+'endDate') or
                 period.findtext(_XBRL+'instant'), dims, complex_context)
        contexts[key] = value if key not in contexts else None
        entity_node = ctx.find(_XBRL+'entity')
        if (not complex_context and context_counts[key] == 1 and len(ctx) == 2
                and len(entity_node) == 1 + len(segments) and len(segments) <= 1
                and all(c.tag in (_XBRL+'identifier', _XBRL+'segment') for c in entity_node)
                and len(entity_node.findall(_XBRL+'identifier')) == 1 and not len(entity)
                and (not segments or segments[0] in list(entity_node))
                and all(not len(c) for c in ctx.iter(_DIM+'explicitMember'))
                and (resolved := _context_dims(dims, name)) is not None):
            if book_dims is not None:
                book_dims[key] = resolved
            if len(period) == 1 and _date(instant) and not len(period[0]):
                book_keys[key] = (str(entity.text).zfill(10), instant, resolved)
                statement_keys[key] = (str(entity.text).zfill(10), None, instant, resolved)
            elif (len(period) == 2 and len(period.findall(_XBRL+'startDate')) == 1
                    and len(period.findall(_XBRL+'endDate')) == 1
                    and not any(len(child) for child in period)
                    and _date(value[0]) and _date(value[1]) and _date(value[0]) <= _date(value[1])):
                statement_keys[key] = (str(entity.text).zfill(10), value[0], value[1], resolved)
        if len(period) == 1 and _date(period.findtext(_XBRL+'instant')):
            instant_contexts.add(key)

    def measure(q):
        uri, key = name(q)
        if uri == 'http://www.xbrl.org/2003/iso4217' and re.fullmatch('[A-Z]{3}',key):
            return key
        return 'shares' if (uri, key) == (_XBRL[1:-1], 'shares') else None

    units, strict_units = {}, set()
    unit_nodes = list(root.iter(_XBRL+'unit'))
    unit_counts = Counter(unit.get('id') for unit in unit_nodes)
    for unit in unit_nodes:
        key = unit.get('id')
        materials = [measure(n.text) for n in unit.iter(_XBRL+'measure')]
        value = materials[0] if len(materials) == 1 and unit.find(_XBRL+'measure') is not None else None
        divide = unit.find(_XBRL+'divide')
        if divide is not None and len(materials)==2 and all(materials):
            num=divide.findtext('./'+_XBRL+'unitNumerator/'+_XBRL+'measure')
            den=divide.findtext('./'+_XBRL+'unitDenominator/'+_XBRL+'measure')
            if num and den and measure(num)==materials[0] and measure(den)=='shares':
                value=materials[0]+'/shares'
        units[key] = value if key not in units else None
        simple = (len(unit) == 1 and unit[0].tag == _XBRL+'measure' and not len(unit[0])
                  and bool(measure(unit[0].text)))
        divided = (len(unit) == 1 and divide is not None and len(divide) == 2
                   and [node.tag for node in divide] == [_XBRL+'unitNumerator', _XBRL+'unitDenominator']
                   and all(len(node) == 1 and node[0].tag == _XBRL+'measure' and not len(node[0])
                           for node in divide) and bool(value))
        if key and unit_counts[key] == 1 and (simple or divided):
            strict_units.add(key)

    # Certain EPS notes explicitly label the same GAAP concept as basic and
    # diluted earnings. Treat generic net income as an EPS operand only there.
    eps_income_cells = set()
    xhtml = '{http://www.w3.org/1999/xhtml}'
    for tr in root.iter(xhtml+'tr'):
        first = tr.find(xhtml+'td')
        if first is None:
            continue
        label = ' '.join(' '.join(first.itertext()).split())
        if re.fullmatch(r'net (?:income|loss)(?: \(loss\))?\s*[–—:,-]\s*basic and diluted', label, re.I):
            eps_income_cells.update(id(n) for n in tr.iter(_IX+'nonFraction'))
    listings = defaultdict(dict)
    amounts = defaultdict(list)
    cell_counts = Counter(node.get('id') for node in root.iter() if node.get('id'))
    for ordinal, node in enumerate(root.iter()):
        if node.tag not in (_IX+'nonFraction', _IX+'nonNumeric'):
            continue
        uri, concept = name(node.get('name'))
        key = node.get('contextRef')
        ctx = contexts.get(key)
        preferred = None
        primary = None
        nil = node.get('{http://www.w3.org/2001/XMLSchema-instance}nil') in ('true','1')
        if (primary_facts is not None and ctx and not ctx[2] and _GAAP.fullmatch(uri)
                and concept in _EPS.keys() | _BOOK.keys() | _SUPPLEMENT and node.tag == _IX+'nonFraction'):
            # Preserve rejected facts too: a malformed/ambiguous duplicate must
            # not disappear and make a primary-only observation look unique.
            primary = dict(concept=concept, start=ctx[0], end=ctx[1], unit=units.get(node.get('unitRef')),
                           statement_context=statement_keys.get(key), value=None,
                           unique_cell=bool(node.get('id')) and cell_counts[node.get('id')] == 1,
                           precision=node.get('precision'), decimals=node.get('decimals'),
                           strict_unit=node.get('unitRef') in strict_units,
                           eps_note_income=id(node) in eps_income_cells)
            primary_facts.append(primary)
        if (preferred_facts is not None and _GAAP.fullmatch(uri) and
                (concept in {_PREFERRED_OUTSTANDING, _PREFERRED_ISSUED} or concept in _PREFERRED_CLAIMS)
                and node.tag == _IX+'nonFraction' and key in preferred_instants):
            preferred = dict(literal=''.join(node.itertext()).strip(), format=name(node.get('format')),
                decimals=node.get('decimals'), precision=node.get('precision'), scale=node.get('scale', '0'),
                sign=node.get('sign', ''), context_id=key, cell=node.get('id'), ordinal=ordinal,
                unit=units.get(node.get('unitRef')), value=None, concept=concept, nil=nil,
                strict_unit=node.get('unitRef') in strict_units)
            for instant in preferred_instants[key]:
                preferred_facts[instant].append(preferred)
        if not ctx or ctx[3]:
            continue
        if (_EDGAR.fullmatch(uri) and node.tag == _IX+'nonNumeric' and
                concept in ('TradingSymbol', 'Security12bTitle', 'SecurityExchangeName')):
            literal = ' '.join(''.join(node.itertext()).split())
            if listings[key].get(concept, literal) != literal:
                literal = ''
            listings[key][concept] = literal
        if (not _GAAP.fullmatch(uri) or node.tag != _IX+'nonFraction' or
                concept not in _EPS.keys() | _BOOK.keys() | _SUPPLEMENT):
            continue
        unit = units.get(node.get('unitRef'))
        if not unit or node.get('continuedAt') or nil:
            continue
        value = ''.join(node.itertext()).strip()
        fmt_uri, fmt = name(node.get('format'))
        # EDGAR's numwordsen defines these explicit zeros. Do not generalize it
        # to untagged prose, other share facts or unsupported number words.
        word_zero = (concept == _PREFERRED_OUTSTANDING and (fmt_uri, fmt) == (_SEC_TRANSFORMATION, 'numwordsen')
                     and value.lower() in {'no', 'none'} and unit == 'shares' and key in instant_contexts
                     and not ctx[2] and node.get('decimals') == 'INF'
                     and node.get('sign', '') == '' and node.get('scale', '0') == '0' and bool(node.get('id')))
        if (not word_zero and node.get('format')
                and not re.fullmatch(r'https?://www.xbrl.org/inlineXBRL/transformation/\d{4}-\d{2}-\d{2}',fmt_uri)):
            continue
        if word_zero or fmt == 'fixed-zero':
            value = '0'
        elif fmt not in ('', 'num-dot-decimal'):
            continue
        if not re.fullmatch(r'(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?', value):
            continue
        if node.get('sign','') not in ('','-') or not re.fullmatch(r'-?\d{1,2}',node.get('scale','0')):
            continue
        scale = int(node.get('scale','0'))
        if abs(scale)>12:
            continue
        amount = Decimal(node.get('sign','')+value.replace(',','')).scaleb(scale)
        if primary is not None:
            primary['value'] = amount
        if preferred is not None and key in book_keys:
            preferred.update(value=amount, dims=ctx[2])
        amounts[(concept, ctx[0],ctx[1],unit)].append(dict(value=amount, dims=ctx[2], context_id=key,
                    cell=node.get('id'), decimals=node.get('decimals'), eps_note_income=id(node) in eps_income_cells,
                    ordinal=ordinal, is_instant=key in instant_contexts, book_context=book_keys.get(key),
                    statement_context=statement_keys.get(key),
                    **({'sec_word_zero': True} if word_zero else {}),
                    dimension_qnames=[(name(axis), name(member)) for axis, member in ctx[2]]))
    return listings, contexts, amounts


def _exact_preferred_zero(fact):
    if (fact['unit'] != 'shares' or fact['value'] != 0 or fact['sign']
            or fact['precision'] is not None):
        return False
    uri, transform = fact['format']
    literal = fact['literal'].lower()
    if (uri, transform) == (_SEC_TRANSFORMATION, 'numwordsen'):
        return literal in {'no', 'none'}  # The numeric parser already checked SEC word-zero admission.
    if transform == 'fixed-zero':
        return literal in {'0', 'zero', 'no', 'none', '-', '\u2013', '\u2014'}
    decimals = fact['decimals'] or ''
    return decimals == 'INF' or bool(re.fullmatch(r'[+]?[0-9]+', decimals))


def _preferred_absence(facts, equity_context, *, preferred_listing=False):
    # Exact aggregate absence is required. A class zero may corroborate it,
    # but does not replace it; a conflicting or unreadable same-instant fact vetoes it.
    claims = [r for r in facts if r['concept'] in _PREFERRED_CLAIMS]
    # The parent equity being divided is in USD. A nil placeholder does not
    # report a claim, but an asserted claim must be a reconciled USD zero.
    if any(r['unit'] != 'USD' or (r['value'] != 0 and not (
            r.get('nil') and r['value'] is None and not r['literal'] and not r['sign'] and not r['format'][1]))
           for r in claims):
        return False, [], None
    outstanding = [r for r in facts if r['concept'] == _PREFERRED_OUTSTANDING]
    if outstanding and not all(map(_exact_preferred_zero, outstanding)):
        return False, [], None
    aggregate = [r for r in outstanding if not r['dims']
                 and (r['format'] != (_SEC_TRANSFORMATION, 'numwordsen') or r['context_id'] == equity_context)]
    if aggregate:
        return True, sorted({r['cell'] for r in aggregate if r['cell']}), _PREFERRED_OUTSTANDING

    # Only an exact, issuer-wide zero issued at the same instant can entail
    # zero outstanding. An authorized amount, rounded count or class is not it.
    issued = [r for r in facts if r['concept'] == _PREFERRED_ISSUED]
    if (preferred_listing or not issued or
            any(r['value'] is None for r in claims) or  # Keep the stricter issued-only inference.
            any(r['decimals'] != 'INF' or not _exact_preferred_zero(r) for r in issued)):
        return False, [], None
    exact = sorted({r['cell'] for r in issued if not r['dims'] and r['cell']})
    return bool(exact), exact, _PREFERRED_ISSUED if exact else None


def _rounding_interval(amount, decimals):
    if decimals == 'INF':
        return amount, amount
    if not re.fullmatch(r'-?\d{1,2}', decimals or ''):
        return None
    half = Decimal('0.5').scaleb(-int(decimals))
    return amount - half, amount + half


def _eps_check(eps, numerator, shares):
    intervals = [_rounding_interval(row['value'], row['decimals']) for row in (eps, numerator, shares)]
    if None in intervals or intervals[2][0] <= 0:
        return 'PRECISION_OR_POSITIVE_WEIGHTED_SHARES_UNAVAILABLE'
    reported, earnings, weights = intervals
    ratios = [n/d for n in earnings for d in weights]
    return ('CONSISTENT_WITH_REPORTED_PRECISION' if max(ratios) >= reported[0] and min(ratios) <= reported[1]
            else 'REPORTED_EPS_AND_ATTRIBUTABLE_OPERANDS_CONFLICT')


def _direct_share_identity(plan):
    security = plan.get('security') or {}
    direct = is_foreign_us_reporting_direct_share(security) or (
        security.get('issuer_type') == 'domestic_us' and security.get('security_type') == 'common_stock'
        and security.get('identity_provider') == 'sec_official_identity'
        and security.get('identity_quality') in {'verified', 'full'}
        and not any(security.get(k) for k in ('adr_identifier', 'adr_ratio', 'ordinary_share_identifier')))
    return bool(direct and not security.get('share_class') and plan.get('identity_sha256') == digest(security)
                and security.get('ticker') == plan['ticker']
                and str(security.get('cik') or '').zfill(10) == str(plan['issuer']).zfill(10))


def _primary_listed_shares(rows, *, plan, filing, equity, target, multi, primary_hash):
    """Recognize an exact current-filing class count; do not allocate equity."""
    if (not rows or multi or len(target) != 1 or not _direct_share_identity(plan)
            or set(row.get('TradingSymbol') for row in equity.values()) != {plan['ticker']}):
        return None
    listing = equity[target[0]]
    title = listing['Security12bTitle']
    if not (is_direct_ordinary_share_title(title) or is_direct_common_stock_title(title)):
        return None
    try:
        exchange = _exchange_code(listing.get('SecurityExchangeName', ''))
    except ValueError:
        return None
    if not exchange or exchange != plan['security'].get('exchange'):
        return None
    title_key = re.sub(r'[^a-z0-9]', '', title.partition(',')[0].casefold())

    def matches(row):
        if not row['is_instant'] or len(row['dims']) != 1 or not row['cell']:
            return False
        exact = row['decimals'] in {'0', 'INF'}
        # A reported rounded count is a separate observation, never the
        # exact official denominator. Only on the new production plan.
        if not exact and not (plan.get('sec_ttm_slot_cap') and re.fullmatch(r'-[1-9][0-9]?', row['decimals'] or '')
                              and _rounding_interval(row['value'], row['decimals'])):
            return False
        (axis_uri, axis), (member_uri, member) = row['dimension_qnames'][0]
        return (_GAAP.fullmatch(axis_uri)
                and axis in {'StatementClassOfStockAxis', 'StatementEquityComponentsAxis'}
                and member_uri.startswith(('http://', 'https://')) and member.endswith('Member')
                and (exact or _GAAP.fullmatch(member_uri))
                and re.sub(r'[^a-z0-9]', '', member[:-6].casefold()) == title_key)

    # A different class, date, context or nonidentical count is not a second
    # operand. Only duplicate cells for the identical resolved fact collapse.
    if (not all(matches(row) and row['book_context'] for row in rows)
            or len({(row['value'], row['context_id'], row['dims']) for row in rows}) != 1
            or len({row['cell'] for row in rows}) != len(rows)):
        return None
    original = rows[0]
    value = original['value']
    if not 0 < value <= 2**53 or value != value.to_integral_value():
        return None
    evidence = dict(metric='common_shares_outstanding', semantic='us-gaap:CommonStockSharesOutstanding',
        value=int(value), unit='shares', role='INSTANT', period_start=None, period_end=filing['reportDate'],
        publication_date=filing['filingDate'], accession=filing['accessionNumber'], source_kind=_PRIMARY_CLASS_SHARES,
        context_id=original['context_id'], dimensions=list(original['dims']), title=title, listing_exchange=exchange,
        primary_sha256=primary_hash, source_sha256=primary_hash, cell=original['cell'],
        cells=[row['cell'] for row in rows], source_row_ordinal=original['ordinal'])
    if original['decimals'] not in {'0', 'INF'}:
        evidence.update(reported_decimals=original['decimals'], rounded_observation_only=True)
    return dict(evidence, occurrence_id='valuation-occurrence:' + digest(evidence),
                _book_context=original['book_context'])


def _reported(raw, plan, filing, candidates, *, allow_primary_class_shares=False,
              allow_primary_current=False, known_occurrences=()):
    preferred = defaultdict(list)
    book_dims = {}
    primary_facts = []
    listings, contexts, amounts = _document(raw, plan['issuer'], preferred_facts=preferred, book_dims=book_dims,
                                           primary_facts=primary_facts if allow_primary_current else None)
    tick = plan['ticker']
    foreign_direct = is_foreign_us_reporting_direct_share(plan.get('security', {}))
    equity = {key:r for key,r in listings.items()
              if ((is_direct_common_stock_title(r.get('Security12bTitle','')) or
                   is_direct_ordinary_share_title(r.get('Security12bTitle','')))
                  if foreign_direct else (_CLASS.search(r.get('Security12bTitle','')) or
                  (plan.get('security', {}).get('issuer_type') == 'domestic_us' and
                   plan['security'].get('security_type') == 'common_stock' and
                   is_direct_common_shares_title(r.get('Security12bTitle','')))))
              and not re.search(r'preferred|preference|depositary|depository|warrant|rights?\b', r['Security12bTitle'], re.I)}
    target = [k for k,r in equity.items() if r.get('TradingSymbol') == tick]
    if not target:
        return [], 'FILING_COMMON_SECURITY_TITLE_AND_TRADING_SYMBOL_UNMATCHED'
    # One listed class alone does not exclude unlisted classes. A class-qualified
    # title needs matching stock-class dimensions on the financial fact.
    named = any(re.search(r'\bclass\s+\w+',equity[k]['Security12bTitle'],re.I) for k in target)
    multi = len({x.get('TradingSymbol') for x in equity.values()})>1 or named
    if any('classofstockaxis' in str(axis).lower() and re.search(r'class[a-z0-9_]commonstock|commonstockclass[a-z0-9_]',str(member),re.I)
           for v in contexts.values() if v for axis,member in v[2]):
        multi=True
    target_dims = {contexts[k][2] for k in target}
    target_book_dims = {book_dims[k] for k in target if k in book_dims}
    def matches(rows, book=False):
        # No business segment, exchange, debt instrument or unrelated axis can prove a share class.
        if book:
            rows = [r for r in rows if r['book_context']]
            if multi:
                return [r for r in rows if r['book_context'][2] in target_book_dims and
                        len(r['dims']) == 1 and r['book_context'][2][0][0][1] == 'StatementClassOfStockAxis']
        if not multi:
            return [r for r in rows if not r['dims']]
        return [r for r in rows if r['dims'] in target_dims and len(r['dims'])==1 and
                str(r['dims'][0][0]).split(':')[-1]=='StatementClassOfStockAxis']
    primary_hash=sha256_bytes(raw)
    output = []
    admitted = []
    for c in candidates:
        raw_row = c['source_occurrence']
        ns, _, tag = c['semantic'].partition(':')
        if ns != 'us-gaap' or tag not in _EPS.keys() | _BOOK.keys() or raw_row.get('filed')!=filing['filingDate']:
            continue
        start,end,unit = raw_row.get('start'),raw_row.get('end'),c.get('unit')
        required = ('USD/shares' if tag in _EPS else 'USD' if tag=='StockholdersEquity' else 'shares')
        if unit != required:
            continue
        rr = matches(amounts.get((tag,start,end,unit),[]), book=tag in _BOOK)
        try:
            val = Decimal(str(raw_row['val']))
        except (InvalidOperation, KeyError):
            continue
        if not val.is_finite() or not math.isfinite(float(val)) or not rr or {r['value'] for r in rr}!={val}:
            continue
        src=rr[0]
        admitted.append((tag, start, end, unit, src, dict(metric=c['metric'], semantic=c['semantic'],
            occurrence_id='valuation-occurrence:'+digest(c), source_sha256=c['raw_sha256'])))

    # Companyfacts is a discovery index, not the exclusive authority for an
    # exact primary filing. Admit only missing current-period facts of an
    # independently verified, single direct class. Known Companyfacts values
    # (including conflicts or newer restatements) keep their existing join gate.
    listing = equity[target[0]]
    primary_allowed = (allow_primary_current and filing.get('role') == 'current' and not multi and len(target) == 1
                       and _direct_share_identity(plan) and
                       any(check(listing['Security12bTitle']) for check in (
                           is_direct_common_stock_title, is_direct_common_shares_title,
                           is_direct_ordinary_share_title)))
    if primary_allowed:
        try:
            primary_allowed = (bool(plan['security'].get('exchange')) and
                _exchange_code(listing.get('SecurityExchangeName', '')) == plan['security']['exchange'])
        except ValueError:
            primary_allowed = False
    if primary_allowed:
        blocked = {(c.get('semantic'), c.get('source_occurrence', {}).get('end'))
                   for c in known_occurrences
                   if c.get('source_occurrence', {}).get('filed', '9999') <= plan['cutoff'][:10]}
        for (tag, start, end, unit), raw_rows in amounts.items():
            if (tag not in _EPS.keys() | _BOOK.keys() or end != filing['reportDate']
                    or ('us-gaap:'+tag, end) in blocked
                    or (tag in _BOOK and start is not None)
                    or (tag in _EPS and period_role(start, end) not in
                        {'QUARTER', 'ANNUAL', 'INTERIM_CUMULATIVE'})):
                continue
            required = 'USD/shares' if tag in _EPS else 'USD' if tag == 'StockholdersEquity' else 'shares'
            claims = [r for r in primary_facts if (r['concept'], r['start'], r['end']) == (tag, start, end)]
            rows = matches(raw_rows, book=tag in _BOOK)
            if (unit != required or not rows or not claims
                    or any(r['value'] is None or r['unit'] != required or not r['statement_context']
                           or not r['unique_cell'] or not r['strict_unit']
                           or r['precision'] is not None for r in claims)
                    or len({r['statement_context'] for r in rows}) != 1
                    or len({r['value'] for r in rows}) != 1
                    or any(_rounding_interval(r['value'], r['decimals']) is None for r in rows)):
                continue
            # Equal repeated facts are one observation; use the tightest
            # reported precision for the optional EPS operand check.
            src = min(rows, key=lambda r: (_rounding_interval(r['value'], r['decimals'])[1] -
                                           _rounding_interval(r['value'], r['decimals'])[0], r['cell']))
            if not src['value'].is_finite() or not math.isfinite(float(src['value'])):
                continue
            if (tag == 'CommonStockSharesOutstanding' and
                    (not 0 < src['value'] <= 2**53 or src['value'] != src['value'].to_integral_value())):
                continue
            proof = dict(metric=(_EPS | _BOOK)[tag], semantic='us-gaap:'+tag, source_kind=_PRIMARY_CURRENT_FACT,
                source_sha256=primary_hash, primary_sha256=primary_hash, accession=filing['accessionNumber'],
                publication_date=filing['filingDate'], period_start=start, period_end=end, unit=unit,
                value=str(src['value']), context_id=src['context_id'], cell=src['cell'],
                reported_decimals=src['decimals'],
                cells=sorted(r['cell'] for r in rows), source_row_ordinal=src['ordinal'],
                dimensions=list(src['dims']))
            admitted.append((tag, start, end, unit, src, dict(
                metric=proof['metric'], semantic=proof['semantic'], source_kind=_PRIMARY_CURRENT_FACT,
                occurrence_id='valuation-occurrence:'+digest(proof), source_sha256=primary_hash,
                cells=proof['cells'], source_row_ordinal=src['ordinal'], reported_decimals=src['decimals'])))

    for tag, start, end, unit, src, source in admitted:
        obs=dict(value=float(src['value']), **source, period_start=start,period_end=end,
                 publication_date=filing['filingDate'], accession=filing['accessionNumber'],
                 primary_sha256=primary_hash,
                 context_id=src['context_id'], cell=src['cell'], unit=unit, role=period_role(start,end),
                 title=equity[target[0]]['Security12bTitle'],
                 dimensions=list(src['dims']))
        if tag in _EPS:
            # Retain the reported EPS directly. Any optional arithmetic check
            # names the actual numerator; total profit is never substituted.
            num = ('NetIncomeLossAvailableToCommonStockholdersDiluted' if tag=='EarningsPerShareDiluted'
                   else 'NetIncomeLossAvailableToCommonStockholdersBasic')
            den = ('WeightedAverageNumberOfDilutedSharesOutstanding' if tag=='EarningsPerShareDiluted'
                   else 'WeightedAverageNumberOfSharesOutstandingBasic')
            operands, source_operands = {}, {}
            primary_current = source.get('source_kind') == _PRIMARY_CURRENT_FACT
            for concept,u in ((num,'USD'),(den,'shares'),('NetIncomeLoss','USD')):
                hits=[x for x in amounts.get((concept,start,end,u),[]) if (
                    x['statement_context'] == src['statement_context'] if primary_current
                    else x['context_id']==src['context_id'])]
                if hits and len({r['value'] for r in hits})==1:
                    if primary_current:
                        def precision_width(row):
                            interval = _rounding_interval(row['value'], row['decimals'])
                            return interval[1]-interval[0] if interval else Decimal('Infinity')
                        operand = min(hits, key=lambda r: (not r['eps_note_income'], precision_width(r), r['cell'] or ''))
                    else:
                        operand=next((r for r in hits if r['eps_note_income']), hits[0])
                    source_operands[concept]=operand
                    operands[concept]=dict(value=float(operand['value']),cell=operand['cell'],
                                           decimals=operand['decimals'])
            obs['reported_components']=operands
            unresolved = []
            if primary_current:
                checked = [(num, 'USD'), (den, 'shares')]
                if (not any(r['concept'] == num and (r['start'], r['end']) == (start, end) for r in primary_facts)
                        and any(r['concept'] == 'NetIncomeLoss' and r['eps_note_income']
                                and (r['start'], r['end']) == (start, end) for r in primary_facts)):
                    checked.append(('NetIncomeLoss', 'USD'))
                for concept, required in checked:
                    asserted = [r for r in primary_facts
                                if (r['concept'], r['start'], r['end']) == (concept, start, end)]
                    if asserted and (any(r['value'] is None or r['unit'] != required
                            or not r['strict_unit'] or not r['unique_cell'] or r['precision'] is not None
                            or r['statement_context'] != src['statement_context']
                            or _rounding_interval(r['value'], r['decimals']) is None
                            for r in asserted) or len({r['value'] for r in asserted}) != 1
                            or (concept == den and any(r['value'] is not None and r['value'] <= 0 for r in asserted))):
                        unresolved.append(concept)
                if unresolved:
                    obs['unresolved_component_concepts'] = unresolved
                    obs['precision_check'] = 'PRIMARY_EPS_OPERANDS_UNRESOLVED'
            numerator=source_operands.get(num)
            if not numerator and source_operands.get('NetIncomeLoss',{}).get('eps_note_income'):
                num='NetIncomeLoss'
                numerator=source_operands[num]
                obs['numerator_note']='Net income – Basic and Diluted'
            if numerator and den in source_operands and not unresolved:
                obs['numerator_concept']=num
                obs['precision_check']=_eps_check(src,numerator,source_operands[den])
            # A multi-class EPS can coexist with a different aggregate income.
            # Keep the latter clearly scoped and outside the per-class equation.
            aggregate={}
            for concept in ('NetIncomeLoss','NetIncomeLossAvailableToCommonStockholdersBasic'):
                hits=[r for r in amounts.get((concept,start,end,'USD'),[]) if not r['dims']]
                if hits and len({r['value'] for r in hits})==1:
                    aggregate[concept]=dict(value=float(hits[0]['value']),context_id=hits[0]['context_id'],cell=hits[0]['cell'])
            if len(aggregate)==2 and len({v['value'] for v in aggregate.values()})>1:
                obs['distinct_entity_income_concepts']=aggregate
        if tag in _BOOK:
            obs['_book_context'] = src['book_context']
        if tag=='StockholdersEquity':
            preferred_listing = any(re.search(r'preferred|preference|depositary shares', row.get('Security12bTitle', ''), re.I)
                                    for row in listings.values())
            absent, cells, concept = _preferred_absence(preferred[end], src['context_id'],
                                                       preferred_listing=preferred_listing)
            if source.get('source_kind') == _PRIMARY_CURRENT_FACT and not all(r['strict_unit'] for r in preferred[end]):
                absent, cells, concept = False, [], None
            obs['zero_preferred_outstanding'] = absent
            if cells:
                obs['preferred_zero_sources'] = cells
            if concept == _PREFERRED_ISSUED:
                obs['preferred_zero_source_concept'] = 'us-gaap:' + concept
        output.append(obs)
    if allow_primary_class_shares and (shares := _primary_listed_shares(
            amounts.get(('CommonStockSharesOutstanding', None, filing['reportDate'], 'shares'), ()),
            plan=plan, filing=filing, equity=equity, target=target, multi=multi, primary_hash=primary_hash)):
        output.append(shares)
    return output, ('SECURITY_CLASS_DIMENSIONS_UNRESOLVED' if multi else
                    'MATCHING_INLINE_VALUE_UNIT_CONTEXT_REQUIRED')


def _ttm(rows, end, *, price=None, series=None):
    for metric in ('diluted_eps','basic_eps'):
        same = [r for r in rows if r['metric']==metric and
                r.get('precision_check') not in {'REPORTED_EPS_AND_ATTRIBUTABLE_OPERANDS_CONFLICT',
                                                'PRIMARY_EPS_OPERANDS_UNRESOLVED'}]
        annual = [r for r in same if r['period_end']==end and r['role']=='ANNUAL']
        if len(annual)==1:
            return annual, 'ANNUAL_REPORTED_'+metric.upper()
        quarters=[]
        until = _date(end)
        while until and len(quarters)<4:
            candidates=[r for r in same if r['period_end']==until.isoformat() and r['role']=='QUARTER']
            if len(candidates)!=1:
                break
            r=candidates[0]
            quarters.insert(0,r)
            until=_date(r['period_start'])-timedelta(days=1)
        if (len(quarters)!=4 or period_role(quarters[0]['period_start'],end)!='ANNUAL'
                or len({(r['unit'],r['title'],str(r.get('dimensions'))) for r in quarters})!=1):
            continue
        if len({r['accession'] for r in quarters})>1:
            first = dict(currency='USD',period_end=quarters[0]['period_end'])
            if not price or _quote_basis(first,price,series):
                return [],'CROSS_FILING_SPLIT_COMPARABILITY_UNRESOLVED'
        return quarters,'FOUR_QUARTER_REPORTED_'+metric.upper()
    return [],None


def _selected(rows, value, method, currency):
    return dict(value=value, qualified=True, quote_basis_comparable=False, simple_multiple=None,
                currency=currency, period_start=rows[0]['period_start'], period_end=rows[-1]['period_end'],
                publication_date=max(r['publication_date'] for r in rows), method=method,
                occurrence_ids=[r['occurrence_id'] for r in rows], reasons=[],
                evidence_refs=sorted({h for r in rows for h in (r['primary_sha256'],r['source_sha256'])}))


def sec_methods(inputs, raw_scope, price=None, series=None):
    plan=inputs['plan']
    acq=inputs['acquisition']
    cutoff=plan['cutoff'][:10]
    filings=[f for f in acq.get('selected_filings',[]) if f.get('role')=='current' and f.get('filingDate','')<=cutoff]
    def empty(reason):
        return {m:empty_method(reason) for m in ('PER','PBR')}
    if not filings:
        return empty('CURRENT_PRIMARY_FILING_AT_CUTOFF_UNAVAILABLE')
    filing=max(filings,key=lambda f:(f['reportDate'],f['filingDate']))
    if filing['form'].split('/')[0] not in ('10-K','10-Q'):
        return empty('COMPATIBLE_DOMESTIC_SECURITY_PRIMARY_STATEMENT_UNAVAILABLE')
    selected = acq['selected_filings']
    documents = acq.get('documents', [])
    ttm_accessions = set()
    if plan.get('sec_ttm_accessions') or plan.get('sec_ttm_slot_cap'):
        from app.services.bounded_financial_projection import verify_capture
        verify_capture(plan, acq, Path(inputs['directory']), inputs['receipts'])
        selected = [*selected, *acq['ttm_filings']]
        documents = [*documents, *acq['ttm_documents']]
        ttm_accessions = {r['accessionNumber'] for r in acq['ttm_filings']}
    doc_by_accession=defaultdict(list)
    for d in documents:
        f=d['filing']
        if (f not in selected or f['form'].split('/')[0] not in ('10-K','10-Q')
                or f['filingDate']>cutoff or not _date(f['reportDate'])
                or not 0<=(_date(filing['reportDate'])-_date(f['reportDate'])).days<=380
                or d.get('url')!=sec_base(plan,f)+f['primaryDocument']):
            continue
        doc_by_accession[f['accessionNumber']].append(d)
    if len(doc_by_accession[filing['accessionNumber']])!=1:
        return empty('SAME_ACCESSION_PRIMARY_DOCUMENT_UNAVAILABLE')
    cs=raw_scope.get('candidate_occurrences',[])
    # A newer known restatement cannot be replaced with the older local document.
    latest=defaultdict(set)
    for c in cs:
        r=c['source_occurrence']
        if r.get('filed','9999')<=cutoff:
            key=(c['semantic'],c.get('unit'),r.get('start'),r.get('end'))
            latest[key].add((r['filed'],r['accn'],str(r.get('val'))))
    eligible=defaultdict(list)
    for c in cs:
        r=c['source_occurrence']
        key=(c['semantic'],c.get('unit'),r.get('start'),r.get('end'))
        versions=latest.get(key,set())
        last=max((v[0] for v in versions),default=None)
        if last and r.get('filed')==last and sum(v[0]==last for v in versions)==1:
            eligible[r['accn']].append(c)
    obs=[]
    reason='MATCHING_INLINE_VALUE_UNIT_CONTEXT_REQUIRED'
    for accession, docs in doc_by_accession.items():
        allow_primary_current = accession == filing['accessionNumber'] and _direct_share_identity(plan)
        allow_primary_shares = (accession == filing['accessionNumber'] and _direct_share_identity(plan) and not any(
            c.get('semantic') == 'us-gaap:CommonStockSharesOutstanding'
            and c['source_occurrence'].get('end') == filing['reportDate']
            and c['source_occurrence'].get('filed', '9999') <= cutoff for c in cs))
        if len(docs)!=1 or not (eligible.get(accession) or allow_primary_shares or allow_primary_current):
            continue
        doc=docs[0]
        raw=_raw(Path(inputs['directory']),doc['artifact'],inputs['receipts'])
        try:
            candidates = eligible[accession]
            if accession in ttm_accessions:
                candidates = [r for r in candidates if r.get('semantic') in
                              {'us-gaap:'+concept for concept in _EPS}]
            observations, why=_reported(raw,plan,doc['filing'],candidates,
                                         allow_primary_class_shares=allow_primary_shares,
                                         allow_primary_current=allow_primary_current, known_occurrences=cs)
        except ET.ParseError:
            observations, why=[], 'PRIMARY_INLINE_XBRL_UNREADABLE'
        obs.extend(observations)
        if accession==filing['accessionNumber']:
            reason=why
    methods=empty(reason)
    end=filing['reportDate']
    eps=[r for r in obs if r['metric'] in ('basic_eps','diluted_eps')]
    rows,method=_ttm(eps,end,price=price,series=series)
    if rows:
        methods['PER'].update(_selected(rows,float(sum(Decimal(str(r['value'])) for r in rows)),method,'USD'))
    elif eps:
        methods['PER']['reasons']=[method or 'ANNUAL_OR_FOUR_CONTIGUOUS_SAME_SHARE_BASIS_QUARTERS_MISSING']
        if any(r.get('precision_check')=='REPORTED_EPS_AND_ATTRIBUTABLE_OPERANDS_CONFLICT' for r in eps):
            methods['PER']['reasons'].append('REPORTED_EPS_AND_ATTRIBUTABLE_OPERANDS_CONFLICT')
        if any(r.get('precision_check') == 'PRIMARY_EPS_OPERANDS_UNRESOLVED' for r in eps):
            methods['PER']['reasons'].append('PRIMARY_EPS_OPERANDS_UNRESOLVED')
    book=[r for r in obs if r['period_end']==end and r['role']=='INSTANT']
    eq=[r for r in book if r['metric']=='common_equity']
    shares=[r for r in book if r['metric']=='common_shares_outstanding']
    same_context = (len(eq) == len(shares) == 1 and eq[0].get('_book_context') is not None
                    and eq[0]['_book_context'] == shares[0].get('_book_context')
                    and not shares[0].get('rounded_observation_only')
                    and eq[0]['primary_sha256'] == shares[0]['primary_sha256']
                    and eq[0]['accession'] == shares[0]['accession'])
    for r in book:
        r.pop('_book_context', None)
    if same_context and shares[0]['value']>0 and eq[0]['zero_preferred_outstanding']:
        methods['PBR'].update(_selected(eq+shares,eq[0]['value']/shares[0]['value'],
                                       'SAME_INSTANT_COMMON_EQUITY_OVER_OUTSTANDING','USD'))
    elif book:
        methods['PBR']['reasons']=[r for r,bad in (
            ('PARENT_EQUITY_EXCLUDING_NONCONTROLLING_INTEREST_MISSING',len(eq)!=1),
            ('COMMON_EQUITY_PREFERRED_ATTRIBUTION_UNRESOLVED',len(eq)==1 and not eq[0]['zero_preferred_outstanding']),
            ('SAME_INSTANT_OUTSTANDING_COMMON_SHARES_UNPROVEN',len(shares)!=1 or shares[0]['value']<=0),
            ('EQUITY_SHARE_CONTEXT_MISMATCH',len(eq)==len(shares)==1 and not same_context),
            ('ROUNDED_CLASS_SHARE_COUNT_OBSERVATION_ONLY',len(shares)==1 and shares[0].get('rounded_observation_only'))) if bad]
    # Keep the model input bounded. The exact occurrence inventory remains on Source.
    for key, observations in (('PER',eps),('PBR',book)):
        methods[key]['observations']=sorted(observations,key=lambda r:(
            r['metric']=='diluted_eps',r['period_end'],r['period_start'] or ''),reverse=True)[:8]
    if plan.get('sec_ttm_slot_cap'):
        # Keep a distinct verified prior annual row even if recent cumulative
        # EPS filled the ordinary eight-row context cap.
        annual_refs = [r for r in eps if r['role'] == 'ANNUAL' and r['accession'] in ttm_accessions]
        if annual_refs:
            annual = max(annual_refs, key=lambda r:(r['period_end'], r['metric']=='diluted_eps'))
            if annual not in methods['PER']['observations']:
                methods['PER']['observations'][-1:] = [annual]
            methods['PER']['additional_primary_context'] = True
    return methods


KIS_FILING_CLOSE_BASIS = 'KIS_REGULAR_DAILY_WITH_KIWOOM_RAW_WEEK'
_WEEK_PRICES = ('open', 'high', 'low', 'close')


def _kis_daily_basis(inputs, subject):
    from scripts.kis_current_fy1_owner import PRICE, PRICE_BASIS

    ticker, security_id, _, target = subject
    price, raw = inputs['receipt'], inputs['raw']
    if (price.get('contract') != PRICE or price.get('state') != 'QUALIFIED'
            or price.get('receipt_sha256') != digest({k:v for k,v in price.items() if k != 'receipt_sha256'})
            or (price.get('security_code'), price.get('canonical_security_id'), price.get('session_date')) !=
               (ticker, security_id, target)
            or price.get('market') != 'KRX' or price.get('currency') != 'KRW'
            or price.get('fid_org_adj_prc') != '0' or price.get('price_basis') != PRICE_BASIS
            or not price.get('current_session_complete') or sha256_bytes(raw) != price.get('raw_response_sha256')):
        return None
    import json
    rows = {}
    for item in json.loads(raw)['output']:
        day = date.fromisoformat(item['stck_bsop_date']).isoformat()
        if day in rows or item.get('sht_cd', ticker) != ticker:
            return None
        o,h,l,c = map(Decimal,(item[k] for k in ('stck_oprc','stck_hgpr','stck_lwpr','stck_clpr')))
        if not all(x.is_finite() for x in (o,h,l,c)) or not 0 < l <= min(o,c) <= max(o,c) <= h:
            return None
        rows[day] = dict(zip(_WEEK_PRICES,(o,h,l,c)))
    if target not in rows or rows[target]['close'] != Decimal(price['close']):
        return None
    return price, rows


def weekly_price_basis(technical, *, filing_close=None):
    """Read both previously verified weekly wires; retain observations only in memory."""
    import json
    out = {'role_receipts': {}}
    subject = None
    for key, adjusted in (('adjusted_weekly',True), ('unadjusted_weekly_valuation',False), ('adjusted_daily',True)):
        receipt=technical['receipts'].get(key,{})
        entry=receipt.get('entry',{})
        if (receipt.get('status')!='CAPTURED' or entry.get('role')!=key or
                entry.get('subject')!=technical['ticker'] or entry.get('adjusted') is not adjusted):
            if key == 'adjusted_daily':
                continue
            return None
        owner = (entry['subject'], entry.get('canonical_security_id'), receipt.get('run_id'),
                 entry.get('latest_completed_session'))
        if not all(owner) or subject is not None and subject != owner:
            return None
        subject = owner
        out['role_receipts'][key] = digest(receipt)
        raw=technical['artifacts'][receipt['normalized_artifact']]
        if sha256_bytes(raw)!=receipt['normalized_sha256']:
            raise ValueError('valuation_weekly_source_hash_mismatch')
        rows=json.loads(raw)
        if len(rows)!=len({r['date'] for r in rows}):
            return None
        out[key]=(receipt['normalized_sha256'],{r['date']:r for r in rows})
        if key == 'adjusted_daily':
            out['market']=entry.get('market')
            out['target_session']=entry.get('latest_completed_session')
    out['subject'] = subject
    if filing_close and out.get('market') == 'kr':
        try:
            selected = _kis_daily_basis(filing_close, subject)
        except (KeyError, ValueError, TypeError, InvalidOperation):
            selected = None
        if selected:
            out['kis_daily'] = selected
    return out


def _current_week_key(series, session, raw_week, quote):
    kr_session = series.get('market') == 'kr'
    if not kr_session and session in raw_week and raw_week[session]['close']==quote:
        return session
    # Most providers key a partial weekly row to the first session. Prove its
    # cutoff using all actual daily sessions and all four prices, not its label.
    if ('adjusted_daily' not in series or series.get('target_session')!=session
            or series.get('market') not in ('us','kr')):
        return None
    from app.services.price_structure_wave_fibonacci_v3_service import _calendar_for_range
    end=_date(session)
    start=end-timedelta(days=end.weekday())
    _,cal=_calendar_for_range(series['market'].upper(),start=start,end=end)
    days=[s.date().isoformat() for s in cal.sessions_in_range(start,end)]
    daily=series['adjusted_daily'][1]
    if not days or days[-1]!=session or days[0] not in raw_week or any(d not in daily for d in days):
        return None
    weekly=raw_week[days[0]]
    ohlc=(daily[days[0]]['open'],max(daily[d]['high'] for d in days),
          min(daily[d]['low'] for d in days),daily[session]['close'])
    if ohlc[-1]==quote and ohlc==tuple(weekly[k] for k in ('open','high','low','close')):
        return days[0]
    return None


def _kr_regular_basis(row, price, series):
    """Bind the regular raw close only when all completed sessions explain the raw week."""
    from app.services.price_structure_wave_fibonacci_v3_service import _calendar_for_range

    receipt, kis = series['kis_daily']
    session = str(price['as_of_date'])
    end = _date(row['period_end'])
    target = _date(session)
    if not end or not target or end > target or session != receipt['session_date']:
        return 'INVALID_QUOTE_DENOMINATOR_PERIOD'
    monday = target - timedelta(days=target.weekday())
    _, cal = _calendar_for_range('KR', start=monday, end=target)
    days = [d.date().isoformat() for d in cal.sessions_in_range(monday,target)]
    adjusted_hash, adjusted = series['adjusted_weekly']
    raw_hash, raw = series['unadjusted_weekly_valuation']
    daily_hash, daily = series['adjusted_daily']
    if not days or days[-1] != session or any(d not in kis or d not in daily for d in days):
        return 'KIS_KIWOOM_COMPLETED_REGULAR_SESSIONS_NOT_ALIGNED'
    week = days[0]
    if week not in raw or week not in adjusted:
        return 'KIS_KIWOOM_COMPLETED_REGULAR_SESSIONS_NOT_ALIGNED'
    kis_week = (kis[week]['open'], max(kis[d]['high'] for d in days), min(kis[d]['low'] for d in days),
                kis[session]['close'])
    if kis_week != tuple(raw[week][k] for k in _WEEK_PRICES):
        return 'KIS_REGULAR_DAILY_AND_KIWOOM_RAW_WEEK_OHLC_CONFLICT'
    # Exact intraday ranges confirm the share unit on each current-week
    # session. The unadjusted daily/weekly pair owns the closing definition.
    if any(kis[d][k] != daily[d][k] for d in days for k in ('open','high','low')):
        return 'KIS_KIWOOM_DAILY_PRICE_SHARE_BASIS_UNRESOLVED'
    # Independently match the preceding adjusted/raw history across the filing
    # instant. The current week's raw daily aggregation supplies its own anchor.
    anchors = [d for d in raw if end-timedelta(days=16) <= _date(d) <= end-timedelta(days=7)]
    if not anchors:
        return 'UNADJUSTED_CLOSE_OR_FILING_PERIOD_PRICE_ANCHOR_MISSING'
    first = max(anchors)
    dates = sorted(d for d in raw if first <= d <= week)
    if (not dates or dates[-1]!=week or dates!=sorted(d for d in adjusted if first<=d<=week)
            or any((_date(b)-_date(a)).days>12 for a,b in zip(dates,dates[1:]))):
        return 'PRICE_BASIS_WINDOW_INCOMPLETE'
    if (any(raw[d][k]!=adjusted[d].get(k) for d in dates[:-1] for k in _WEEK_PRICES)
            or any(raw[week][k]!=adjusted[week][k] for k in ('open','high','low'))):
        return 'ADJUSTED_AND_UNADJUSTED_FILING_TO_QUOTE_BASIS_DIFFER'
    if _current_week_key(series, session, adjusted, price['current_price']) is None:
        return 'KIWOOM_ADJUSTED_WEEK_DAILY_OHLC_CONFLICT'
    row['price_basis_evidence'] = dict(method=KIS_FILING_CLOSE_BASIS, first_week=first, last_week=week,
        quote_session=session, observations=len(dates), numerator=float(kis[session]['close']),
        price_basis='regular_close',
        source_sha256=[adjusted_hash,raw_hash,daily_hash,receipt['raw_response_sha256']],
        role_receipts={**series['role_receipts'],'kis_regular_daily':receipt['source_receipt_sha256']})
    return None


def _quote_basis(row, price, series):
    if price.get('current_price') is None:
        return 'CURRENT_PRICE_UNAVAILABLE'
    if price.get('price_basis') not in ('close','regular_close','adjusted_close'):
        return 'UNRECOGNIZED_TRADED_PRICE_BASIS'
    if row['currency']!=price['currency']:
        return 'QUOTE_DENOMINATOR_CURRENCY_MISMATCH'
    if not series:
        return 'UNADJUSTED_AND_ADJUSTED_SHARE_BASIS_HISTORY_MISSING'
    adjusted_sha,a=series['adjusted_weekly']
    raw_sha,b=series['unadjusted_weekly_valuation']
    session=str(price['as_of_date'])
    end=_date(row['period_end'])
    if not end or not _date(session) or end>_date(session):
        return 'INVALID_QUOTE_DENOMINATOR_PERIOD'
    # Weekly dates can denote the week start. Anchor a fully closed week before
    # the reporting instant, and require contemporaneous raw price equivalence.
    anchors=[d for d in b if end-timedelta(days=16)<=_date(d)<=end-timedelta(days=7)]
    last=_current_week_key(series,session,b,price['current_price'])
    if not last and series.get('market') == 'kr':
        return 'DART_UNADJUSTED_WEEK_OHLC_NOT_MATCHED_TO_COMPLETED_DAILY_SESSIONS'
    if not anchors or not last:
        return 'UNADJUSTED_CLOSE_OR_FILING_PERIOD_PRICE_ANCHOR_MISSING'
    first=max(anchors)
    dates=sorted(d for d in b if first<=d<=session)
    if (not dates or dates[-1]!=last or dates!=sorted(d for d in a if first<=d<=session) or
            any((_date(y)-_date(x)).days>12 for x,y in zip(dates,dates[1:]))):
        return 'PRICE_BASIS_WINDOW_INCOMPLETE'
    if any(not isinstance(b[d].get(k),(float,int)) or b[d][k]<=0 or b[d][k]!=a[d].get(k)
           for d in dates for k in ('open','high','low','close')):
        return 'ADJUSTED_AND_UNADJUSTED_FILING_TO_QUOTE_BASIS_DIFFER'
    daily_used = last != session or series.get('market') == 'kr'
    row['price_basis_evidence']=dict(method='MATCHED_ADJUSTED_AND_RAW_WEEKLY_OHLC',
        first_week=first,last_week=last,quote_session=session,observations=len(dates),
        source_sha256=[adjusted_sha,raw_sha]+([series['adjusted_daily'][0]] if daily_used else []),
        role_receipts={role:sha for role,sha in series.get('role_receipts',{}).items()
                       if role!='adjusted_daily' or daily_used})
    return None


def official_methods(inputs, raw_scope, security, price, *, issuer_bridge=None, identity_conflict=False,
                     price_basis_series=None):
    if not inputs or not raw_scope:
        return None
    if price_basis_series and price_basis_series.get('subject') != (
            inputs['plan']['ticker'], security.get('canonical_security_id'), inputs['plan'].get('run_id'),
            str(price.get('as_of_date'))):
        price_basis_series = None
    dart = inputs['plan']['provider'] == 'opendart'
    security_type = security.get('security_type')
    if dart:
        from app.services.fresh_valuation_capability import dart_ordinary_identity
        identity = dart_ordinary_identity(inputs['plan'], security)
        stored_identity = raw_scope.get('traded_security_type')
        legacy_common = (stored_identity is None and security_type == 'common_stock'
                         and raw_scope.get('security_sha256') == digest(security)
                         and raw_scope.get('plan_sha256') == digest(inputs['plan']))
        security_type = identity['normalized_type'] if identity == stored_identity or legacy_common else None
        if price_basis_series and (price_basis_series.get('market') != 'kr'
                                   or 'adjusted_daily' not in price_basis_series):
            price_basis_series = None
    blocked=None
    if issuer_bridge or security.get('security_type') in ('adr','ads') or security.get('issuer_type')=='adr':
        blocked='DEPOSITARY_OR_ISSUER_BRIDGE_HAS_NO_TRADED_SHARE_CONVERSION'
    elif (identity_conflict or (security_type!='common_stock' and not (
          not dart and security_type=='ordinary_shares'
          and is_foreign_us_reporting_direct_share(security)
          and inputs['plan'].get('identity_sha256') == digest(security)
          and str(security.get('cik') or '').zfill(10)==inputs['plan']['issuer'])) or
          inputs['plan']['provider']=='sec_edgar' and security.get('cik') and
          str(security['cik']).zfill(10)!=str(inputs['plan']['issuer']).zfill(10)):
        blocked='TRADED_COMMON_SECURITY_IDENTITY_UNRESOLVED'
    if blocked and inputs['plan']['provider']!='opendart':
        return {key:empty_method(blocked) for key in ('PER','PBR')}
    if inputs['plan']['provider']=='sec_edgar':
        methods=sec_methods(inputs,raw_scope,price,price_basis_series)
    else:
        methods = {}
        for key in ('PER', 'PBR'):
            row = empty_method('DART_TRAILING_PERIOD_OR_COMMON_SHARE_BASIS_UNRESOLVED')
            row.update(deepcopy(raw_scope.get('official_per_share', {}).get(key, {})))
            methods[key] = row
    for row in methods.values():
        if blocked:
            observed = row['observations']
            row.clear()
            row.update(empty_method(blocked), observations=observed)
            if dart:
                row['traded_share_class_unmatched'] = True
        if not row['qualified']:
            continue
        problem=_quote_basis(row,price,price_basis_series)
        if dart and price_basis_series and 'kis_daily' in price_basis_series:
            kis_close = price_basis_series['kis_daily'][1][str(price['as_of_date'])]['close']
            if problem or kis_close != price['current_price']:
                problem = _kr_regular_basis(row,price,price_basis_series)
                if problem:
                    row.pop('price_basis_evidence', None)
        if problem:
            row['reasons'].append(problem)
        else:
            row['quote_basis_comparable']=True
            if row['value']>0:
                numerator=row['price_basis_evidence'].get('numerator',price['current_price'])
                row['simple_multiple']=numerator/row['value']
        if row['value']<=0:
            row['reasons'].append('NONPOSITIVE_DENOMINATOR_NOT_MEANINGFUL')
    return methods
