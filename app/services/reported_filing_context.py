"""Compact observations from already selected official filings. No acquisition or decision rights."""
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from math import isfinite
import json
import re

from app.services.sec_primary_inline_financial import (
    INLINE, INSTANCE, InlineDocument, content, descendants, monetary_value, qname,
)
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


# Select whole sentences about operating drivers. Rankings are by economic topic,
# shared across issuers. Keep quotations verbatim apart from layout whitespace.
_TOPICS = {
    'acquisition_timing': r'\b(?:completed|closed|consummated)\b.{0,180}\b(?:acquisition|merger|business combination)\b|\b(?:acquisition|merger|business combination)\b.{0,180}\b(?:completed|closed|consummated)\b',
    'consolidation_scope': r'\b(?:statements?|results?|revenues?|sales|income)\b.{0,180}\b(?:include[sd]?|incorporate[sd]?|consolidat\w*)\b.{0,160}\b(?:from|since|following|after)\b.{0,100}\b(?:acquisition|merger|closing|date)\b',
    'mix': r'\b(?:accounted for|represented|contributed|was|were)\b.{0,60}% (?:and .{0,20}% )?of .{0,40}(?:revenue|sales)',
    'operations': r'\b(?:revenues?|sales|profit(?:ability)?|margin|pricing|utilization|volumes?|shipments?)\b',
    'investment': r'\b(?:capacit(?:y|ies)|capital expenditures?|production|manufacturing|facilit(?:y|ies)|construction)\b',
    'customers': r'\b(?:contracts?|agreements?|customer commitments?|deliver(?:ed|ies)|commercialization)\b',
    'capital_allocation': r'\b(?:repurchased|retired|redeemed)\b.{0,100}\b(?:shares|debt|notes)\b|\b(?:share repurchase|dividend) (?:policy|program|authorization)\b|\b(?:paid|declared|suspended|reduced) (?:cash )?dividends?\b',
    'cash': r'\b(?:cash flows?|cash outflows?|cash used in|working capital|capital returns?|repurchases?|dividends?)\b',
    'asset_remeasurement': r'\b(?:(?:gain|loss)(?:s|es)? on digital assets|fair value remeasurement|mark.to.market)\b',
    'company_adjusted_earnings': r'\badjusted (?:EBITDA|earnings|net income)\b',
    'reported_operating_result': r'\boperating (?:income|loss|profit|expenses?)\b',
    'primary_revenue': r'\b(?:reserve income|interest yield|average yields?|average daily .{0,24}in circulation)\b',
    'incident_definition': r'\b(?:unauthorized access|data (?:incident|breach)|cybersecurity incident)\b',
    'incident_impact': r'\b(?:incident|fire|inventory losses|fixed asset impairments?)\b',
    'operating_cost_drivers': r'\b(?:cost of sales|gross profit|gross margin|supply chain|customer discounts)\b',
    'customer_activity': r'\b(?:active customers?|customer growth|customer retention)\b',
    'loss_recognition': r'\b(?:administrative fines?|recognized|accrued|impairment (?:loss|charge)s?)\b',
    'cash_payment': r'\b(?:unpaid|installments?|instalments?|payment (?:schedule|terms)|paid .{0,30}fine)\b',
}
_TOPIC_WORDS = {k: re.compile(v, re.I) for k, v in _TOPICS.items()}
# Material, issuer-neutral valuation context from the selected filing. Keep
# these as qualitative source passages (never interpreted numeric facts).
# The secondary coverage pass is deliberately separate from the established
# operating-topic pass and shares its existing byte budget.
_MATERIAL_TOPIC_WORDS = {key: re.compile(pattern, re.I) for key, pattern in {
    'material_dividend': r'\b(?:special|extraordinary|one[- ]time|non[- ]recurring) (?:cash )?(?:dividends?|distributions?)\b',
    'refund_or_rebate': r'\b(?:tariff|customs|dut(?:y|ies)|import duty) refunds?\b',
    'discrete_tax': r'\b(?:discrete|one[- ]time|non[- ]recurring) tax (?:benefits?|charges?|expenses?|effects?|items?)\b',
    'nonoperating_income_outlook': r'\b(?:interest (?:income|expense)|non[- ]operating income|other income)\b',
    'customer_renewal': r'\brenewal rates?\b',
    'working_capital_timing': r'\b(?:working capital|inventor(?:y|ies)|accounts? (?:payable|receivable)|receivables?|other operating assets and liabilities)\b',
    'financing_maturity': r'\b(?:bank credit facilit(?:y|ies)|credit facilit(?:y|ies)|revolving credit|short[- ]term borrowings?|long[- ]term debt|senior notes?|debt maturit(?:y|ies)|debt obligations?)\b',
}.items()}
_MATERIAL_COVERAGE_TOPICS = tuple(_MATERIAL_TOPIC_WORDS)
_QUANTITATIVE = re.compile(r'(?:[$€£]\s*\d|\d(?:[.,]\d+)?\s*%|\b\d[\d,.]*\s+(?:million|billion|basis points?))', re.I)
_DIVIDEND_ACTION = re.compile(r'\b(?:declar(?:e[ds]?|ation)|paid|payment|record date|distribution date)\b', re.I)
_REFUND_EFFECT = re.compile(r'\b(?:received|collected|recorded|recognized|refund(?:s)? net of|invest(?:ed|ment)|reduction to|impact)\b', re.I)
_WORKING_CAPITAL_CAUSE = re.compile(r'\b(?:timing|payment terms?|turnover|early payments?|changes? in (?:other )?(?:operating assets|receivables?|inventor(?:y|ies)|accounts? payable)|primarily due to)\b', re.I)
_FINANCING_DETAIL = re.compile(r'\b(?:matur(?:e[sd]?|ing|ity|ities)|due|expir(?:e[sd]?|ation)|borrowing capacity|borrowings? outstanding|commitments?|interest rate|coupon|net of unamortized)\b', re.I)


def _material_topics(text):
    """Keep precise reported/counterfactual distinctions; numeric bytes are prose only."""
    quantified = bool(_QUANTITATIVE.search(text))
    matches = []
    for key, pattern in _MATERIAL_TOPIC_WORDS.items():
        if not pattern.search(text):
            continue
        qualified = {
            'material_dividend': quantified and _DIVIDEND_ACTION.search(text),
            'refund_or_rebate': quantified and _REFUND_EFFECT.search(text),
            'discrete_tax': quantified,
            'nonoperating_income_outlook': quantified and _PLAN.search(text),
            'customer_renewal': (re.search(r'\d(?:[.,]\d+)?\s*%', text) and re.search(
                r'\b(?:memberships?|members?|subscribers?|subscriptions?|customers?|policyholders?|contracts?)\b', text, re.I)),
            'working_capital_timing': _WORKING_CAPITAL_CAUSE.search(text),
            'financing_maturity': (quantified or re.search(r'\bno .{0,30}borrowings? outstanding\b', text, re.I)) and _FINANCING_DETAIL.search(text),
        }[key]
        if qualified:
            matches.append(key)
    return matches


# An additional topic may need its immediately adjacent antecedent or qualifier.
# Limit the join to explicit references inside the same source paragraph and
# never paraphrase, aggregate or append unrelated financial measures.
def _material_passage_tail(previous, sentence):
    return (re.match(r'^A portion of these refunds\b', sentence, re.I)
            and 'refund_or_rebate' in _material_topics(previous) or
            re.match(r'^Because (?:this|the) (?:payment|distribution)\b', sentence, re.I)
            and 'material_dividend' in _material_topics(previous)
            and 'nonoperating_income_outlook' in _material_topics(sentence) or
            re.search(r'\b(?:under|from) these (?:credit )?facilities\b', sentence, re.I)
            and re.search(r'\bborrowing capacity\b', sentence, re.I)
            and _QUANTITATIVE.search(sentence)
            and _MATERIAL_TOPIC_WORDS['financing_maturity'].search(previous) or
            _MATERIAL_TOPIC_WORDS['customer_renewal'].search(sentence)
            and re.search(r'\d(?:[.,]\d+)?\s*%', sentence)
            and re.search(r'\b(?:memberships?|members?|subscribers?|subscriptions?|customers?|policyholders?|contracts?)\b', previous, re.I) or
            'discrete_tax' in _material_topics(previous)
            and re.match(r'^The effective tax rate\b', sentence, re.I) and _QUANTITATIVE.search(sentence) or
            'refund_or_rebate' in _material_topics(sentence)
            and re.search(r'\b(?:exclud\w*|adjust\w*)\b', sentence, re.I)
            and re.match(r'^Gross margin percentage (?:increased|decreased)\b', previous, re.I))


_EXPLANATION = re.compile(r'\b(?:driven by|due (?:primarily )?to|attributable to|resulted from|reflect(?:ed|ing)|as a result of)\b', re.I)
_CHANGE = re.compile(r'\b(?:increas\w*|decreas\w*|grew|declin\w*|rose|fell|expand\w*|improv\w*|deliver\w*|completed|achieved|executed|entered into|commenced|began|generated|accounted for)\b', re.I)
_REPORTED = re.compile(r'\b(?:was|were|recognized|accrued|recorded|paid|unpaid|received approval|became aware|resulted in|impacted|affected|remained)\b', re.I)
_PLAN = re.compile(r'\b(?:expect\w*|anticipat\w*|plan(?:s|ned)?|intend\w*|forecast\w*|target(?:s|ed)?|aim(?:s)?|estimat\w*|projected|scheduled|outlook|to be recognized|to be achieved|set to|goals?|committed to|may|might|could|would|will|believ\w*)\b', re.I)
_SKIP = re.compile(r'\b(?:forward.looking statements?|safe harbor|table of contents|see note|refer to note|incorporated by reference|fair value hierarchy|deferred tax assets?|stock price|share price|price target|market price of|trading price|per ADS|per ADR)\b', re.I)
_SENTENCE = re.compile(r'(?<=[.!?])\s+(?=[A-Z(•])')
_FUTURE_ALLOCATION = re.compile(r'\b(?:to be made|authorized .{0,110}repurchases?|authorization to repurchase)\b', re.I)
_ACCOUNTING_BOILERPLATE = re.compile(r'\b(?:which were as follows|classified as at FVTOCI|objective is achieved by)\b', re.I)
_FORM_INSTRUCTION = re.compile(
    r'\b(?:section|part|item|schedule)\s+(?:[ivxlcdm]+|[a-z]|\d+[a-z]?)\s+'
    r'(?:must|should|shall)\s+(?:also\s+)?be\s+(?:completed|filled (?:in|out))\b'
    r'|\b(?:participant|grantee)\s+(?:shall|will)\s+have no rights? by reason of\b', re.I)
_PRO_FORMA = re.compile(r'\bpro[ -]forma\b|\bas if\b.{0,100}\b(?:acquir\w*|acquisition|merger|combined)\b', re.I)
_PENDING_ACQUISITION = re.compile(
    r'\bnot\s+(?:(?:been|yet)\s+){0,2}(?:completed|closed|consummated)\b'
    r'|\bsubject to\b.{0,70}\bclosing conditions?\b', re.I)
_MERGER_LABELS = (
    ('PRO_FORMA_NOT_ACTUAL', _PRO_FORMA),
    ('PENDING_OR_CONDITIONAL', _PENDING_ACQUISITION),
    ('INTEGRATION_COST', re.compile(r'\b(?:integration|acquisition-related|transaction)[ -]+(?:costs?|expenses?|charges?)\b', re.I)),
    ('SYNERGY', re.compile(r'\bsynerg(?:y|ies)\b', re.I)),
    ('ORGANIC_REPORTED_BASIS', re.compile(r'\borganic(?:ally)?\b.{0,45}\b(?:growth|sales|revenues?|volumes?|declin\w*)\b', re.I)),
    ('ACTUAL_CONSOLIDATION_SCOPE', _TOPIC_WORDS['consolidation_scope']),
    ('COMPLETED_ACQUISITION', _TOPIC_WORDS['acquisition_timing']),
)
_ACHIEVED = re.compile(r'\b(?:realized|achieved|delivered|captured|generated)\b', re.I)
_INCURRED = re.compile(r'\b(?:incurred|recorded|recognized|expensed|paid)\b', re.I)
_NO_CONFIRMED_EFFECT = re.compile(r'\b(?:not|no|never|failed to|didn.t|without)\b', re.I)


def merger_passage_scope(observation):
    """Label what a retained issuer passage says, not what the deal caused."""
    text = observation.get('excerpt')
    if observation.get('excerpt_format') != 'SOURCE_PASSAGE' or not isinstance(text, str):
        return None
    tense = re.sub(r'\bMay(?=\s+\d{1,2}(?:\D|$))', '', text)
    outlook = bool(_PLAN.search(tense) or observation.get('classification') == 'MANAGEMENT_OUTLOOK_OR_ESTIMATE')
    for label, pattern in _MERGER_LABELS:
        if not pattern.search(text):
            continue
        unconfirmed = bool(_NO_CONFIRMED_EFFECT.search(text))
        if label == 'SYNERGY':
            realized = _ACHIEVED.search(text)
            return ('SYNERGY_MIXED_OR_UNRESOLVED' if unconfirmed or outlook and realized else 'SYNERGY_EXPECTED'
                    if outlook else 'SYNERGY_REPORTED_REALIZED' if realized else 'SYNERGY_UNRESOLVED')
        if label == 'INTEGRATION_COST':
            incurred = _INCURRED.search(text)
            return ('INTEGRATION_COST_MIXED_OR_UNRESOLVED' if unconfirmed or outlook and incurred else 'INTEGRATION_COST_EXPECTED'
                    if outlook else 'INTEGRATION_COST_REPORTED_INCURRED' if incurred else 'INTEGRATION_COST_UNRESOLVED')
        if label in {'COMPLETED_ACQUISITION', 'ACTUAL_CONSOLIDATION_SCOPE', 'ORGANIC_REPORTED_BASIS'} and (outlook or unconfirmed):
            return 'TRANSACTION_EFFECT_OUTLOOK_OR_UNRESOLVED'
        return label
    return None


_METRICS = {
    'RevenueFromContractWithCustomerExcludingAssessedTax': 'segment_revenue',
    'Revenues': 'segment_revenue', 'Revenue': 'segment_revenue',
    'OperatingIncomeLoss': 'segment_operating_income',
}
# A byte budget, not a count quota: reserve coverage before ranking additional
# context. The enclosing request owner's existing input bound still applies.
_MAX_EXCERPT_BYTES = 24 * 1024
_MAX_PASSAGE_CHARS = 2400
_MAX_FILING_AMOUNTS = 8
_COVERAGE_TOPICS = (
    'acquisition_timing', 'consolidation_scope',
    'asset_remeasurement', 'company_adjusted_earnings', 'reported_operating_result',
    'primary_revenue', 'revenue_total', 'incident_definition', 'incident_impact',
    'loss_recognition', 'cash_payment', 'operating_cost_drivers', 'customer_activity',
    'mix', 'cash', 'operations', 'investment', 'customers', 'capital_allocation',
)
_TABLE_LABELS = (
    ('company_adjusted_earnings', re.compile(r'^adjusted (?:EBITDA|earnings|net income)\b', re.I)),
    ('asset_remeasurement', re.compile(r'^(?:\(?gain\)?|\(?loss\)?).{0,24}(?:digital assets|fair value|mark.to.market)', re.I)),
    ('reported_operating_result', re.compile(r'^operating (?:\(?income\)?|\(?loss\)?|profit)\b', re.I)),
    ('primary_revenue', re.compile(r'^reserve income$', re.I)),
    ('revenue_total', re.compile(r'^total (?:net )?(?:revenue|revenues|sales)\b', re.I)),
    ('loss_recognition', re.compile(r'^(?:certain )?administrative fines?\b|\bfire losses$', re.I)),
    ('financing_maturity', re.compile(r'^\s*\d+(?:\.\d+)?\s*%\s+(?:senior |subordinated |secured |unsecured )?(?:notes?|bonds?)\s+(?:due|maturing)\b', re.I)),
)


def _sentences(text):
    """Do not sever a cause at an issuer/legal abbreviation or U.S. central bank."""
    parts = _SENTENCE.split(text)
    out = []
    for part in parts:
        if out and re.search(r'\b(?:[A-Z]\.){2,}$|\b(?:Inc|Corp|Ltd|Mr|Ms|Dr)\.$', out[-1]):
            out[-1] += ' ' + part
        else:
            out.append(part)
    return out

# Exact primary-statement concepts. The order retains issuer-specific operating
# lines ahead of the more common profitability and working-capital balances.
_DART_OPERATING_CONCEPTS = {
    'insurance_service_result': ('IS', ('ifrs-full_insuranceserviceresult',)),
    'investment_result': ('IS', ('dart_investmentincomeexpenses',)),
    'other_operating_result': ('IS', ('ifrs-full_otheroperatingincomeexpense',)),
    'investment_income': ('IS', ('ifrs-full_investmentincome',)),
    'research_development_expense': ('IS', ('ifrs-full_researchanddevelopmentexpense',)),
    'current_contract_assets': ('BS', ('ifrs-full_currentcontractassets',)),
    'current_contract_liabilities': ('BS', ('ifrs-full_currentcontractliabilities',)),
    'gross_profit': ('IS', ('ifrs-full_grossprofit',)),
    'current_trade_receivables': ('BS', ('ifrs-full_currenttradereceivables',)),
    'ppe_carrying_amount': ('BS', ('ifrs-full_propertyplantandequipment',
                                  'ifrs-full_propertyplantandequipmentincludingrightofuseassets')),
}


class _FilingDocument(InlineDocument):
    """Reuse the inline context/unit parser and keep visible prose at block boundaries."""
    def __init__(self):
        super().__init__()
        self.paragraph = []
        self.excerpts = {}
        self.pending_layout_line = None
        self.visible_blocks = []
        self.table_stack = []
        self.table_excerpts = []

    def flush(self):
        text = ' '.join(''.join(self.paragraph).split()).lstrip('• ').strip()
        self.paragraph.clear()
        if not text:
            return
        self.visible_blocks.append(text)
        self.visible_blocks = self.visible_blocks[-8:]
        block = self.stack[-1] if self.stack else {}
        style = block.get('attrs', {}).get('style', '').lower()
        layout = (self.stack[-2]['ordinal'] if len(self.stack) >= 2 and block['tag'] == 'div'
                  and 'position:' in style and 'top:' in style else None)
        if layout is not None and self.pending_layout_line and self.pending_layout_line[0] == layout:
            text = self.pending_layout_line[1] + ' ' + text
        self.pending_layout_line = None
        sentences = _sentences(text)
        if layout is not None and not sentences[-1].endswith(('.', '!', '?')):
            tail = sentences.pop()
            if len(tail) <= _MAX_PASSAGE_CHARS:
                self.pending_layout_line = (layout, tail)
        # Preserve a following pronoun-bound explanation with its antecedent.
        # This is source text, not a synthesized sentence or a numeric derivation.
        passages = []
        for sentence in sentences:
            if (passages and re.match(r'^(?:This|These|The (?:favorable|unfavorable) variance|The .{0,25}(?:increase|decrease))\b', sentence)
                    and len(passages[-1]) + len(sentence) + 1 <= _MAX_PASSAGE_CHARS):
                passages[-1] += ' ' + sentence
            else:
                passages.append(sentence)
        material_passages = [previous + ' ' + sentence
                             for previous, sentence in zip(passages, passages[1:])
                             if len(previous) + len(sentence) + 1 <= _MAX_PASSAGE_CHARS
                             and _material_passage_tail(previous, sentence)]
        for sentence in passages + material_passages:
            if (not 35 <= len(sentence) <= _MAX_PASSAGE_CHARS or not sentence.endswith(('.', '!'))
                    or '\ufffd' in sentence or not sentence[0].isupper() or _SKIP.search(sentence)
                    or _ACCOUNTING_BOILERPLATE.search(sentence) or _FORM_INSTRUCTION.search(sentence)
                    or re.search(r'\b(?:[A-Z]\.){2,}$|\b(?:Inc|Corp|Ltd)\.$', sentence)):
                continue
            topics = [key for key, regex in _TOPIC_WORDS.items() if regex.search(sentence)]
            material = _material_topics(sentence)
            if ('working_capital_timing' in material and 'cash' not in topics and re.search(
                    r'\bnet cash (?:provided by|used in) operating activities\b', sentence, re.I)):
                topics.append('cash')
            if 'customer_renewal' in material and 'customers' not in topics:
                topics.append('customers')
            if not material and (not topics or not (_CHANGE.search(sentence) or _EXPLANATION.search(sentence) or _REPORTED.search(sentence)
                    or set(topics) & {'acquisition_timing', 'consolidation_scope', 'capital_allocation'})):
                continue
            # In material tax context an employee 401(k) plan is not a
            # forecast. Change only the tense probe, not the retained quote.
            tense = (re.sub(r'\b401\(k\)\s+plans?\b', '', sentence, flags=re.I)
                     if 'discrete_tax' in material else sentence)
            outlook = bool(_PLAN.search(tense) or _FUTURE_ALLOCATION.search(sentence))
            if _PRO_FORMA.search(sentence) and set(topics) & {'acquisition_timing', 'consolidation_scope'}:
                kind = 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'
            elif outlook:
                kind = 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'
            elif _EXPLANATION.search(sentence):
                kind = 'MANAGEMENT_EXPLANATION'
            elif re.search(r'\b(?:increased|decreased|grew|declined|rose|fell|delivered|completed|accounted for|'
                           r'closed|consummated|achieved|entered into|executed|began|commenced|generated|represented|recognized|accrued|'
                           r'recorded|paid|unpaid|received approval|became aware|was|were)\b', sentence, re.I):
                kind = 'COMPANY_REPORTED_OBSERVATION'
            else:
                kind = 'MANAGEMENT_EXPLANATION'
            score = (3 * bool(_EXPLANATION.search(sentence)) + 2 * bool(_CHANGE.search(sentence))
                     + bool(re.search(r'\d', sentence)) + len(topics)
                     + 2 * bool(re.search(r'\b(?:demand|segment|shipments|billable|pricing|customer engagement)\b', sentence, re.I))
                     + 3 * ('mix' in topics and bool(re.search(r'\b(?:up|down) from\b', sentence, re.I)))
                     + 3 * ('cash' in topics and not outlook and bool(re.search(
                         r'\b(?:operating cash outflow|net cash used in operating|cash flows? from operating)\b',
                         sentence, re.I)))
                     - 3 * outlook)
            # Source-bound adverse causes, recognition timing and event identity
            # must compete with optimistic activity descriptions on equal terms.
            score += 4 * bool(set(topics) & {'asset_remeasurement', 'primary_revenue',
                                            'incident_definition', 'cash_payment'})
            score += 3 * bool('loss_recognition' in topics and re.search(r'\b(?:quarter|months ended)\b', sentence, re.I))
            # Label new context without boosting its score in the established
            # operating-topic ranking (material topics have their own pass).
            self.excerpts.setdefault(sentence, (score, topics + material, kind, self.ordinal))

    def _finish_table(self, table):
        rows = [row for row in table['rows'] if any(cell.strip() for cell in row['cells'])]
        headers = []
        # A coupon/maturity row can also describe an investment holding. A
        # nearby but stale liability heading must not grant a debt label.
        preceding = table['preceding']
        unit_heading = re.compile(r'^\s*\(?(?:amounts? )?in (?:USD |U\.S\. dollars |US dollars )?(?:thousands|millions)\)?[.:]?$', re.I)
        adjacent = preceding[-2:] if preceding and unit_heading.fullmatch(preceding[-1]) else preceding[-1:]
        debt_context = [value for value in adjacent if len(value) < 260 and re.search(
            r'\b(?:carrying value|principal amount|outstanding balance)\b.{0,120}\b(?:long[- ]term debt|debt obligations?|borrowings?|notes? payable)\b', value, re.I)]
        for row in rows:
            cells = [' '.join(cell.split()) for cell in row['cells'] if cell.strip()]
            label = cells[0] if cells else ''
            topics = [key for key, pattern in _TABLE_LABELS if pattern.search(label)]
            if 'financing_maturity' in topics and not debt_context:
                topics.remove('financing_maturity')
            has_values = any(re.search(r'\d', cell) for cell in cells[1:])
            if not headers or (not topics and any(re.search(r'\b(?:months? ended|December|September|March|June|thousands|millions)\b|^20\d{2}$', cell, re.I) for cell in cells)):
                # Headers may also put a unit and the period on the same row.
                if all(len(cell) < 180 for cell in cells) and sum(map(len, cells)) < 600:
                    headers.append(cells)
                continue
            if all(re.fullmatch(r'(?:20\d{2}|\(?\$?\s*(?:increase|decrease|change|percentages?|in .{0,55})\)?|\$ Change|% Change)', cell, re.I) for cell in cells):
                headers.append(cells)
                continue
            if not topics or not has_values or len(cells) < 2 or len(cells) > 24:
                continue
            # No column is reinterpreted as a normalized metric. Headers, signed
            # literals and ordering survive exactly (layout whitespace apart).
            prelude = [value for value in table['preceding'] if len(value) < 260 and (
                re.search(r'\b(?:in (?:USD |U\.S\. dollars |US dollars )?(?:thousands|millions)|statements? of (?:operations|income)|non.GAAP|reconciliation)\b', value, re.I)
                or (len(value) < 100 and re.fullmatch(r'[A-Za-z][A-Za-z /,()&:–-]+', value)
                    and not re.search(r'table of contents', value, re.I)))]
            if 'financing_maturity' in topics:
                prelude = [value for value in adjacent if value in debt_context or unit_heading.fullmatch(value)]
            for block in table['preceding']:
                for sentence in _sentences(block):
                    if (len(sentence) < 700 and sentence not in prelude
                            and re.search(r'\b(?:joint venture|JV|investee|subsidiar\w*)\b', sentence, re.I)
                            and re.search(r'\b(?:adjusted EBITDA|financial (?:performance|results)|non.GAAP)\b', sentence, re.I)):
                        prelude.append(sentence)
            text = '\n'.join(' '.join(part) for part in [*headers, cells])
            if prelude:
                text = '\n'.join(prelude) + '\n' + text
            if len(text) > _MAX_PASSAGE_CHARS or not headers or not any(re.search(r'20\d{2}', ' '.join(head)) for head in headers):
                continue
            metadata = dict(excerpt_format='TABLE_CONTEXT', numeric_authority='CONTEXT_ONLY_NOT_REGISTERED',
                            table_headers=headers.copy(), table_row=cells,
                            table_preceding_context=prelude, table_occurrence=table['ordinal'])
            # Prefer an explicit unit and a discrete-period reconciliation to a
            # less self-contained repeat, without interpreting signs or scope.
            score = 12 + 3 * bool(re.search(r'\b(?:thousands|millions)\b', text, re.I))
            if len(topics) == 1 and topics[0] == 'company_adjusted_earnings':
                score += 2 * bool(re.fullmatch(r'adjusted (?:EBITDA|earnings|net income)', label, re.I))
            self.table_excerpts.append((text, score, topics, row['ordinal'], metadata))

    def handle_starttag(self, tag, attrs):
        if tag in ('p', 'div', 'td', 'th', 'li'):
            self.flush()
        parent_hidden = bool(self.stack and self.stack[-1].get('hide_prose'))
        if tag == 'br' and not parent_hidden:
            self.paragraph.append(' ')
        super().handle_starttag(tag, attrs)
        if self.stack and self.stack[-1]['tag'] == tag:
            node = self.stack[-1]
            style = node['attrs'].get('style') or ''
            node['hide_prose'] = (parent_hidden or tag in ('head', 'script', 'style', 'ix:header', 'ix:hidden')
                                  or 'hidden' in node['attrs'] or bool(re.search(r'display\s*:\s*none', style, re.I)))
        if tag == 'table':
            self.table_stack.append(dict(rows=[], ordinal=self.ordinal,
                                         preceding=self.visible_blocks.copy(),
                                         hidden=bool(self.stack and self.stack[-1].get('hide_prose'))))
        elif tag == 'tr' and self.table_stack:
            self.table_stack[-1]['rows'].append(dict(cells=[], ordinal=self.ordinal))
        elif tag in ('td', 'th') and self.table_stack and self.table_stack[-1]['rows']:
            self.table_stack[-1]['rows'][-1]['cells'].append('')

    def handle_endtag(self, tag):
        if tag in ('p', 'div', 'td', 'th', 'li'):
            self.flush()
        if tag == 'table' and self.table_stack:
            table = self.table_stack.pop()
            if not table['hidden']:
                self._finish_table(table)
        super().handle_endtag(tag)

    def handle_data(self, value):
        if not (self.stack and self.stack[-1].get('hide_prose')):
            self.paragraph.append(value)
            if self.table_stack and self.table_stack[-1]['rows']:
                cells = self.table_stack[-1]['rows'][-1]['cells']
                if cells:
                    cells[-1] += value
        # Unlike the statement parser we do not need a second full-document text copy.
        for node in reversed(self.stack):
            if not node['capturing']:
                break
            node['text'].append(value)


def _segment_period(ctx, issuer, report_end):
    nodes = list(descendants(ctx))
    def one(local):
        hits = [n for n in nodes if n['name'] == (INSTANCE, local)]
        return hits[0] if len(hits) == 1 else None
    entity, start, end = (one(k) for k in ('identifier', 'startdate', 'enddate'))
    if (entity is None or start is None or end is None or content(end) != report_end
            or entity['attrs'].get('scheme') not in ('http://www.sec.gov/CIK', 'https://www.sec.gov/CIK')
            or content(entity).zfill(10) != issuer.zfill(10)
            or any(n['name'][1] in ('typedmember', 'scenario') for n in nodes)):
        return None
    dimensions = []
    for n in nodes:
        if n['name'] != ('http://xbrl.org/2006/xbrldi', 'explicitmember'):
            continue
        axis = n['attrs'].get('dimension', '')
        member = content(n)
        axis_ns, local = qname(axis, n['ns'])
        standard = re.fullmatch(r'https?://fasb\.org/(us-gaap|srt)/\d{4}(?:-\d{2}-\d{2})?', axis_ns)
        member_ns, _ = qname(member, n['ns'])
        if not standard or not member_ns:
            return None
        if (standard[1], local) == ('srt', 'ConsolidationItemsAxis') and member == 'us-gaap:OperatingSegmentsMember':
            continue
        if (standard[1], local) not in {('us-gaap', 'StatementBusinessSegmentsAxis'), ('srt', 'ProductOrServiceAxis')}:
            return None
        dimensions.append((axis, member))
    if not dimensions or len({a for a, _ in dimensions}) != len(dimensions):
        return None
    if not date.fromisoformat(content(start)) < date.fromisoformat(report_end):
        return None
    return content(start), tuple(sorted(dimensions))


def _segment_fields(parser, plan, filing, raw_sha, filename):
    from app.services.bounded_financial_projection import field_record
    contexts, units, groups = defaultdict(list), defaultdict(list), defaultdict(list)
    for n in parser.captures:
        if n['name'] == (INSTANCE, 'context'):
            contexts[n['attrs'].get('id')].append(n)
        elif n['name'] == (INSTANCE, 'unit'):
            units[n['attrs'].get('id')].append(n)
    for n in parser.captures:
        a = n['attrs']
        ns, concept = qname(a.get('name', ''), n['ns'])
        if (n['name'][0] not in INLINE or concept not in _METRICS
                or not re.fullmatch(r'https?://fasb.org/us-gaap/\d{4}(?:-\d{2}-\d{2})?', ns)):
            continue
        ctx, unit = contexts[a.get('contextref')], units[a.get('unitref')]
        if len(ctx) != 1 or len(unit) != 1:
            continue
        try:
            period = _segment_period(ctx[0], plan['issuer'], filing['reportDate'])
            if not period:
                continue
            currency, literal, scale, _, value = monetary_value(n, unit[0])
        except (ValueError, InvalidOperation):
            continue
        start, dims = period
        key = (_METRICS[concept], start, dims, currency)
        groups[key].append((value, n, literal, scale))
    fields = []
    for (metric, start, dims, currency), matches in groups.items():
        if len({m[0] for m in matches}) != 1:
            continue
        value, node, literal, scale = matches[0]
        a = node['attrs']
        lineage = dict(source_document_id=filing['accessionNumber'], source_document_type=filing['form'],
            document=filename, filing_date=filing['filingDate'], occurrence_id=a.get('id') or str(node['ordinal']),
            semantic=a['name'], context_id=a['contextref'], dimensions=dict(dims), period_start=start,
            period_end=filing['reportDate'], period_role='reported_duration', period_kind='duration',
            statement_basis='reported_segment_or_product', currency=currency, unit=currency, unit_scale=10 ** scale,
            source_literal=literal, source_sign=a.get('sign', ''))
        amount = int(value) if value == value.to_integral_value() else float(value)
        row = field_record(plan, metric=metric, value=amount, lineage=lineage,
                           quality=[], raw_sha=raw_sha, role='current')
        if row['context_eligible']:
            fields.append(row)
    # Prefer the most recent discrete duration in this filing. Never aggregate
    # products, segments, comparative periods or currencies.
    fields.sort(key=lambda r: (r['period_start'], -len(r['dimensions'])), reverse=True)
    unique = []
    seen = defaultdict(list)
    for row in fields:
        key = (row['metric'], row['period_start'], row['period_end'], row['currency'], row['value'])
        dims = set(row['dimensions'].items())
        # The same amount is sometimes tagged both at product level and at its
        # product/segment intersection. Keep the broader occurrence only once.
        if not any(previous <= dims for previous in seen[key]):
            unique.append(row)
            seen[key].append(dims)
    return unique


def extract_filing(plan, filing, filename, raw):
    """Project one previously acquired document. This helper grants no source capability."""
    parser = _FilingDocument()
    try:
        parser.feed(raw.decode('utf-8-sig', errors='replace'))
        parser.close()
    except (AssertionError, ValueError):
        # HTMLParser can reject malformed markup in an optional filing attachment.
        return [], []
    parser.flush()
    sha = sha256_bytes(raw)
    texts = []
    passages = [(sentence, score, topics, kind, ordinal, {})
                for sentence, (score, topics, kind, ordinal) in parser.excerpts.items()]
    passages.extend((text, score, topics, 'COMPANY_REPORTED_OBSERVATION', ordinal, metadata)
                    for text, score, topics, ordinal, metadata in parser.table_excerpts)
    for sentence, score, topics, kind, ordinal, metadata in passages:
        row = dict(ticker=plan['ticker'], security_id=plan['security']['canonical_security_id'],
            issuer_id=plan['issuer'], source_document_id=filing['accessionNumber'], document=filename,
            document_type=filing['form'], filing_date=filing['filingDate'], report_end=filing['reportDate'],
            raw_artifact_sha256=sha, occurrence=ordinal, classification=kind, excerpt=sentence,
            selection_version='FILING_EVIDENCE_COVERAGE_V2', evidence_topics=topics,
            excerpt_format='SOURCE_PASSAGE', numeric_authority='CONTEXT_ONLY_NOT_REGISTERED')
        row.update(metadata)
        if _PRO_FORMA.search(sentence) and set(topics) & {'acquisition_timing', 'consolidation_scope'}:
            row['reported_scope'] = 'HYPOTHETICAL_PRO_FORMA_NOT_AS_REPORTED'
        elif _PENDING_ACQUISITION.search(sentence) and set(topics) & {'acquisition_timing', 'consolidation_scope'}:
            row['reported_scope'] = 'PENDING_OR_CONDITIONAL_TRANSACTION'
        texts.append((score, topics, row))
    return texts, _segment_fields(parser, plan, filing, sha, filename)


def dart_operating_observations(plan, filing, rows, raw_sha):
    from app.services.bounded_financial_projection import field_record
    from app.services.kr_financial_lineage_service import opendart_field_lineage
    from app.services.opendart_financial_recovery_service import FieldSpec, select_basis_occurrence

    # The lineage owner assigns calendar-quarter bounds. A filing ending in a
    # different fiscal month cannot substantiate those dates.
    period = re.search(r'\((\d{4})[./-](\d{1,2})\)', filing.get('report_name', '').replace(' ', ''))
    end_month = {'11013': 3, '11012': 6, '11014': 9, '11011': 12}.get(filing['report_code'])
    if not period or (int(period[1]), int(period[2])) != (filing['business_year'], end_month):
        return []
    totals = [r for r in rows if r.get('account_detail') in (None, '', '-')]
    current, comparative = [], []
    for metric, (statement, concepts) in _DART_OPERATING_CONCEPTS.items():
        statements = ('IS', 'CIS') if statement == 'IS' else ('BS',)
        columns = ['thstrm_amount']
        if statement == 'IS':
            columns.append('frmtrm_amount' if filing['report_code'] == '11011' else 'frmtrm_q_amount')
        current_identity = None
        for column in columns:
            spec = FieldSpec(metric, concepts, (), statements, source_column=column)
            selected = select_basis_occurrence(totals, spec, basis='CFS')
            if selected.status != 'selected':
                break
            row = selected.row
            identity = (row['sj_div'], row['account_id'], row.get('account_nm'), row.get('ord'))
            if current_identity is not None and identity != current_identity:
                break
            lineage = opendart_field_lineage(row, logical_field=metric, report_code=filing['report_code'],
                source_column=column, selected=True, requested_fs_div='CFS')
            literal = str(row[column]).strip()
            if (not lineage['lineage_verified'] or not isfinite(lineage['amount'])
                    or not re.fullmatch(r'[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)', literal)):
                break
            role = 'current' if column == 'thstrm_amount' else 'prior'
            witness = dict(source_document_id=filing['receipt_no'], source_document_type=filing['report_code'],
                filing_date=filing['receipt_date'], document=filing['report_name'], semantic=row['account_id'],
                account_name=row.get('account_nm'), source_column=column, source_literal=literal,
                occurrence_id=lineage['source_row_identity'], period_start=lineage['amount_period_start'],
                period_end=lineage['amount_period_end'], period_role=lineage['amount_period_type'],
                statement_basis=lineage['statement_basis'], currency=lineage['currency'], unit='KRW', unit_scale=1)
            field = field_record(plan, metric=metric, value=int(literal.replace(',', '')), lineage=witness,
                                 quality=[], raw_sha=raw_sha, role=role, allow_instant=True)
            if not field['context_eligible']:
                break
            (current if role == 'current' else comparative).append(field)
            current_identity = identity
    # Leave space for up to two same-statement comparative income amounts.
    keep = _MAX_FILING_AMOUNTS - min(2, len(comparative))
    numeric = current[:keep]
    kept_metrics = {r['metric'] for r in numeric}
    remaining = (r for r in comparative if r['metric'] in kept_metrics)
    numeric += list(remaining)[:_MAX_FILING_AMOUNTS - len(numeric)]
    return _registered_observations(numeric, 'reported_operating', 'REPORTED_OPERATING_CONTEXT_ONLY')


def dart_document_observations(plan, filing, parsed, provenance):
    """Bind selected original document spans to the existing economic-context path."""
    from app.services.bounded_financial_projection import field_record
    from app.services.numeric_semantic_registry import build_numeric_registry, resolve_numeric_semantic

    if not parsed or not parsed.get('period_end'):
        return []
    if (plan['provider'] != 'opendart' or plan['market'] != 'kr'
            or filing.get('role') != 'current' or filing['corp_code'] != plan['issuer']
            or filing['ticker'] != plan['ticker']
            or any(provenance[key] != filing[key] for key in ('corp_code','ticker','receipt_no','report_code'))
            or provenance['filing_date'] != filing['receipt_date']
            or not parsed['period_end'] <= filing['receipt_date'] <= plan['cutoff'][:10]):
        return []
    report_month = re.search(r'\((\d{4})[./-](\d{1,2})\)', filing['report_name'].replace(' ', ''))
    if (not report_month or (int(report_month[1]), int(report_month[2])) !=
            (int(parsed['period_end'][:4]), int(parsed['period_end'][5:7]))):
        return []
    common = dict(source_document_id=filing['receipt_no'], source_document_type=filing['report_code'],
                  document=filing['report_name'], filing_date=filing['receipt_date'],
                  report_start=parsed['period_start'], report_end=parsed['period_end'],
                  xml_name=provenance['xml_name'], xml_sha256=provenance['xml_sha256'],
                  retrieved_at=provenance['retrieved_at'])
    raw_sha = provenance['zip_sha256']
    result = []
    for text in parsed['texts']:
        observation = dict(**common, source_provider='opendart', ticker=plan['ticker'],
            issuer_id=plan['issuer'], security_id=plan['security']['canonical_security_id'],
            raw_artifact_sha256=raw_sha, section=text['section'], line=text['line'],
            statement_basis=text['scope'], classification=text['classification'], excerpt=text['excerpt'])
        if text.get('contract_subject'):
            observation['contract_subject'] = text['contract_subject']
        if text.get('comparison_table'):
            from app.services.dart_batch2_context import VERSION as comparative_version
            if text.get('selection_version') != comparative_version or text['scope'] != 'consolidated':
                continue
            observation['selection_version'] = comparative_version
            observation['comparison_table'] = text['comparison_table']
        result.append(dict(ref_id=digest(observation), as_of=filing['receipt_date'],
                           kind='DART_BUSINESS_EXCERPT_CONTEXT_ONLY', observation=observation))
    if 'comparison_coverage' in parsed:
        from app.services.dart_batch2_context import COVERAGE_VERSION, verify_comparison_coverage
        coverage=verify_comparison_coverage(parsed['comparison_coverage'])
        observation=dict(**common, source_provider='opendart', ticker=plan['ticker'],
            issuer_id=plan['issuer'], security_id=plan['security']['canonical_security_id'],
            raw_artifact_sha256=raw_sha, section='검증된 연결 부문·현금흐름 주석의 표 선택 범위', line=1,
            statement_basis='consolidated', classification='SOURCE_SELECTION_DIAGNOSTIC',
            excerpt='공시 비교표 수집 범위와 선택 제한(구조화된 진단 참조). 회사 실적의 추가 근거가 아닙니다.',
            selection_version=COVERAGE_VERSION, comparison_coverage=coverage)
        result.append(dict(ref_id=digest(observation), as_of=filing['receipt_date'],
                           kind='DART_BUSINESS_EXCERPT_CONTEXT_ONLY', observation=observation))
    for cell in parsed['numbers']:
        metric, unit = cell['metric'], cell['unit']
        spec, _ = resolve_numeric_semantic('dart_business_metric', 'fields.'+metric, {'unit':unit})
        if spec is None:
            continue
        amount = Decimal(str(cell['value'])) * cell['unit_scale']
        value = int(amount) if amount == amount.to_integral_value() else float(amount)
        anchor = dict(section=cell['section'], line=cell['line'], subject=cell['subject'],
                      row_header=cell['row_header'], column_header=cell['column_header'])
        monetary = unit in ('KRW', 'USD')
        lineage = dict(**common, **anchor, occurrence_id=digest([provenance['xml_sha256'],anchor,metric]),
            classification=cell['classification'], semantic=metric, statement_basis=cell['scope'],
            period_start=cell['period_start'], period_end=cell['period_end'], period_role=cell['period_role'],
            source_literal=cell['source_text'], source_unit=cell['unit_label'], unit_scale=cell['unit_scale'],
            currency=unit if monetary else None, unit=unit, notes=cell.get('notes', []))
        for key in ('selection_version','table_group','period_reconciliation'):
            if key in cell:
                lineage[key] = cell[key]
        role = 'current' if cell['period_end'] == parsed['period_end'] else 'historical'
        record = field_record(plan, metric=metric, value=value, lineage=lineage, quality=[],
                              raw_sha=raw_sha, role=role, allow_instant=True, monetary=monetary)
        if not record['context_eligible'] or cell['period_end'] > parsed['period_end']:
            continue
        ref = record['normalized_hash']
        entry, = build_numeric_registry([dict(fact_type='dart_business_metric', fact_id=ref,
            as_of_date=cell['period_end'], fields={metric:value,'unit':unit})])
        if entry['registered'] and entry['prose_allowed'] and entry['value'] == value and entry['unit'] == unit:
            result.append(dict(ref_id=ref, as_of=record['period_end'], kind='DART_BUSINESS_METRIC_CONTEXT_ONLY',
                               observation=record, numeric_registry_entry=entry))
    return result


def select_observations(texts, fields):
    """Bound model input and retain distinct documents, operating topics and segment metrics."""
    ranked = sorted(texts, key=lambda t: (t[2]['report_end'], t[0]), reverse=True)
    chosen = []
    used = set()
    used_bytes = 0
    # Reserve the diagnostic allowance before selecting. It reports missing
    # coverage without turning a missing optional source into a run failure.
    budget = _MAX_EXCERPT_BYTES - 1800
    def size(row):
        envelope = dict(ref_id='0' * 64, as_of=row['filing_date'],
                        kind='FILING_EXCERPT_CONTEXT_ONLY', observation=row)
        return len(json.dumps(envelope, ensure_ascii=False, sort_keys=True).encode('utf-8'))
    def take(candidates):
        nonlocal used_bytes
        for _, _, row in candidates:
            key = (row['source_document_id'], ' '.join(row['excerpt'].split()))
            if key in used:
                continue
            if row.get('excerpt_format') != 'TABLE_CONTEXT' and any(
                    existing['source_document_id'] == row['source_document_id']
                    and existing.get('excerpt_format') != 'TABLE_CONTEXT'
                    and key[1] in ' '.join(existing['excerpt'].split()) for existing in chosen):
                continue
            cost = size(row)
            if cost + used_bytes <= budget:
                chosen.append(dict(row))
                used.add(key)
                used_bytes += cost
                return True
        return False
    def coverage_rank(item, topic):
        score, _, row = item
        text = row['excerpt']
        preferred = {
            'acquisition_timing': r'\b(?:completed|closed|consummated)\b.{0,100}\b(?:acquisition|merger)\b',
            'consolidation_scope': r'\bfrom (?:the )?date (?:of|that)\b|\bsince (?:the )?(?:acquisition|closing)\b',
            'cash': r'\b(?:cash (?:used|provided) (?:for|by|in) operating|cash flows? from operating|operating cash (?:inflow|outflow)|net cash (?:used in|provided by) operating)\b',
            'asset_remeasurement': r'^(?:Gain|Loss)(?:s|es)? on digital assets\b',
            'company_adjusted_earnings': r'\b(?:we define|defined as|reconciliation)\b',
            'incident_definition': r'\b(?:became aware|unauthorized access)\b',
            'loss_recognition': r'\b(?:quarter|months ended)\b.{0,45}\b(?:recognized|accrued)\b',
            'cash_payment': r'\b(?:received approval|payment schedule|installments?|instalments?)\b',
            'operating_cost_drivers': r'\b(?:cost of sales as a percentage|supply chain|customer discounts)\b',
            'customer_activity': r'\b(?:growth|decline|decrease|increase)\b',
        }.get(topic)
        score += 15 * bool(preferred and re.search(preferred, text, re.I))
        if topic == 'cash_payment':
            score += 15 * bool(re.search(r'\breceived approval\b', text, re.I))
        if topic == 'customer_activity':
            score += 15 * bool(re.search(r'\b(?:lower .{0,35}growth|negatively affected|declin\w*)\b', text, re.I))
        return row['report_end'], score
    for topic in _COVERAGE_TOPICS:
        # An economic cause and its source table fill different coverage needs.
        # Do not let a numeric row crowd out the company's causal explanation.
        candidates = sorted((r for r in ranked if topic in r[1]),
                            key=lambda r: coverage_rank(r, topic), reverse=True)
        take(r for r in candidates if r[2].get('excerpt_format') != 'TABLE_CONTEXT')
        take(r for r in candidates if r[2].get('excerpt_format') == 'TABLE_CONTEXT')
    def material_rank(item, topic):
        score, _, row = item
        text = row['excerpt']
        preferred = {
            'material_dividend': r'\b(?:paid|payable|payment)\b',
            'refund_or_rebate': r'\b(?:received|collected)\b.{0,80}\brefunds?\b.{0,180}\b(?:recorded|recognized)\b',
            'discrete_tax': r'\beffective tax rate\b.{0,140}\b(?:discrete|one[- ]time|non[- ]recurring) tax\b',
            'nonoperating_income_outlook': r'\b(?:expect\w*|anticipat\w*|forecast\w*)\b.{0,80}\binterest (?:income|expense)\b',
            'customer_renewal': r'\brenewal rates?\b.{0,80}\b\d+(?:[.,]\d+)?\s*%',
            'working_capital_timing': r'\bnet cash (?:provided by|used in) operating activities\b',
            'financing_maturity': r'\bborrowing capacity\b|\b(?:outstanding|unused|available) borrowings?\b',
        }[topic]
        score += 12 * bool(re.search(preferred, text, re.I))
        if topic == 'material_dividend':
            score += 12 * bool(re.search(r'\b(?:aggregate|total)\b', text, re.I))
            score += 8 * bool(re.search(r'\brecord\b', text, re.I))
            # Keep reported cash distributions distinct from earnings outlook,
            # award adjustments, and tax consequences of the payment.
            score -= 20 * (row['classification'] == 'MANAGEMENT_OUTLOOK_OR_ESTIMATE')
            score -= 12 * bool(re.search(r'\b(?:discrete tax|RSUs?|adjustments)\b', text, re.I))
        elif topic == 'refund_or_rebate':
            score += 8 * bool(re.search(r'\b(?:merchandise|production|operating) costs?\b', text, re.I))
            score += 8 * bool(re.search(r'\bA portion of these refunds\b', text, re.I))
            score += 4 * bool(re.match(r'^Gross margin percentage (?:increased|decreased)\b', text, re.I))
        elif topic == 'discrete_tax':
            score += 12 * (len(re.findall(r'\beffective tax rate\b', text, re.I)) > 1)
        elif topic == 'customer_renewal':
            score += 12 * bool(re.search(r'\b(?:membership|subscription|customer) fee revenue\b', text, re.I))
        elif topic == 'financing_maturity':
            score += 15 * bool(re.search(r'\bborrowing capacity\b', text, re.I))
        elif topic == 'nonoperating_income_outlook':
            score += 10 * bool(re.search(r'\bBecause (?:this|the) (?:payment|distribution)\b', text, re.I))
        return row['report_end'], score

    def take_material_best(candidates, topic):
        # Prefer the highest-quality quote, but an identical or already
        # contained quote needs no second slot.
        for item in sorted(candidates, key=lambda row: material_rank(row, topic), reverse=True):
            row = item[2]
            key = (row['source_document_id'], ' '.join(row['excerpt'].split()))
            if key in used or (row.get('excerpt_format') != 'TABLE_CONTEXT' and any(
                    existing['source_document_id'] == row['source_document_id']
                    and existing.get('excerpt_format') != 'TABLE_CONTEXT'
                    and key[1] in ' '.join(existing['excerpt'].split()) for existing in chosen)):
                return True
            if take([item]):
                return True
        return False

    for topic in _MATERIAL_COVERAGE_TOPICS:
        candidates = [r for r in ranked if topic in r[1]]
        take_material_best((r for r in candidates if r[2].get('excerpt_format') != 'TABLE_CONTEXT'), topic)
        if topic == 'refund_or_rebate':
            # Keep the issuer's already-reported margin reconciliation, when
            # present, alongside the gross receipt/reinvestment explanation.
            # Do not synthesize a refund-adjusted income statement.
            take_material_best((r for r in candidates if r[2].get('excerpt_format') != 'TABLE_CONTEXT'
                and re.search(r'\b(?:exclud\w*|adjust\w*)\b', r[2]['excerpt'], re.I)
                and re.search(r'\b(?:gross margin|operating margin|operating income)\b', r[2]['excerpt'], re.I)), topic)
        # A financing narrative and up to two liability-table rows address
        # different context needs. Do not let a long notes schedule displace
        # the established operating drivers during general ranking.
        table_candidates = [r for r in candidates if r[2].get('excerpt_format') == 'TABLE_CONTEXT']
        if topic == 'financing_maturity':
            for item in sorted(table_candidates, key=lambda row: material_rank(row, topic), reverse=True)[:2]:
                take([item])
        else:
            take_material_best(table_candidates, topic)
    for item in ranked:
        if set(item[1]).intersection(_COVERAGE_TOPICS):
            take([item])
    coverage_topics = (_COVERAGE_TOPICS + _MATERIAL_COVERAGE_TOPICS
                       if any(set(topics).intersection(_MATERIAL_COVERAGE_TOPICS) for _, topics, _ in texts)
                       else _COVERAGE_TOPICS)
    if chosen:
        candidate_topics = set().union(*(set(topics) for _, topics, _ in texts)) if texts else set()
        selected_topics = set().union(*(set(row.get('evidence_topics', ())) for row in chosen))
        chosen[0]['coverage'] = dict(selection_version='FILING_EVIDENCE_COVERAGE_V2',
            candidate_count=len(texts), selected_count=len(chosen), byte_budget=_MAX_EXCERPT_BYTES,
            present_topics=sorted(candidate_topics), selected_topics=sorted(selected_topics),
            unavailable_topics=[topic for topic in coverage_topics if topic not in candidate_topics],
            omitted_topics=[topic for topic in coverage_topics if topic in candidate_topics and topic not in selected_topics],
            status='CONTEXT_ONLY_NOT_A_COMPLETENESS_OR_DECISION_GRANT')
        # Recompute after each removal since omitted diagnostics also affect
        # the serialized byte total.
        while True:
            chosen[0]['coverage']['selected_count'] = len(chosen)
            selected_topics = set().union(*(set(row.get('evidence_topics', ())) for row in chosen))
            chosen[0]['coverage']['selected_topics'] = sorted(selected_topics)
            chosen[0]['coverage']['omitted_topics'] = [topic for topic in coverage_topics
                if topic in candidate_topics and topic not in selected_topics]
            if sum(size(row) for row in chosen) <= _MAX_EXCERPT_BYTES:
                break
            chosen.pop()
            if not chosen:
                break
    # Round-robin across metric and dimension families, so large segment catalogs
    # cannot crowd out product revenue or operating income.
    families = defaultdict(list)
    for row in fields:
        families[(row['metric'], tuple(sorted(row['dimensions'])))].append(row)
    numeric = []
    while families and len(numeric) < _MAX_FILING_AMOUNTS:
        for key in list(families):
            numeric.append(families[key].pop(0))
            if not families[key]:
                del families[key]
            if len(numeric) == _MAX_FILING_AMOUNTS:
                break
    return [dict(ref_id=digest(r), as_of=r['filing_date'], kind='FILING_EXCERPT_CONTEXT_ONLY', observation=r)
            for r in chosen] + _registered_observations(numeric, 'reported_segment', 'REPORTED_SEGMENT_CONTEXT_ONLY')


def _registered_observations(numeric, fact_type, kind):
    from app.services.numeric_semantic_registry import build_numeric_registry
    registered = []
    for row in numeric:
        fact = dict(fact_id=row['normalized_hash'], fact_type=fact_type,
            as_of_date=row['period_end'], fields={row['metric']: row['value'], 'currency': row['currency']})
        entry, = build_numeric_registry([fact])
        if entry['registered'] and entry['unit'] == row['currency']:
            registered.append(dict(ref_id=row['normalized_hash'], as_of=row['period_end'],
                kind=kind, observation=row, numeric_registry_entry=entry))
    return registered
