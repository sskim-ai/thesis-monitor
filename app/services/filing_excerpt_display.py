"""Qualitative display for attributed filing causes with unregistered measures."""
import re


_DART_LABELS = re.compile(r'(?<![A-Za-z0-9])[A-Za-z]+-\d+[A-Za-z]*(?![A-Za-z0-9])'
    r'|임상\s*\d+(?:/\d+)?\s*상|제\s*\d+\s*기|(?<!\d)[1-4]\s*분기')
_PERIOD_LABELS = re.compile(
    r"(?<!\d)(?:(?:19|20)\d{2}|'\d{2}(?=\s*년\s*\d{1,2}\s*월))\s*년"
    r'(?:\s*\d{1,2}\s*월(?:\s*(?:\d{1,2}\s*일|말))?)?'
    r'|(?<!\d)[1-4]\s*(?:분기\s*)?[~–-]\s*[1-4]\s*분기'
    r'|\b(?:January|February|March|April|May|June|July|August|September|October|November|December) '
    r'\d{1,2}, (?:19|20)\d{2}\b', re.I)
_NUM = r'\d+(?:,\d{3})*(?:\.\d+)?'
_PERCENT = rf'{_NUM}\s*(?:%|percent\b)'
_USD_AMOUNT = rf'(?:US)?\${_NUM}(?:\s+(?:thousand|million|billion|trillion)\b)?'
_EN_CHANGE = r'increased|decreased|grew|declined|rose|fell'
_KR_CHANGE = r'증가|감소|성장|상승|하락|확대|축소|개선|절감'
_KR_AMOUNT = rf'{_NUM}\s*(?:조\s*(?:{_NUM}\s*)?)?(?:억|만|천)?원'
_DART_CONDITIONAL_CONTRACT_TOTAL = re.compile(
    rf'(?P<basis>계약\s*조건\s*:\s*'
    rf'(?=[^\d:\n]*마일스톤)(?=[^\d:\n]*(?:성공|달성|충족)\s*시\b)'
    rf'[^\d:\n]+(?:총합|합계))\s*:\s*{_KR_AMOUNT}\.?'
)
_KR_QUANTITY = rf'{_NUM}\s*(?:[만천백]\s*{_NUM}\s*){{0,3}}[만천백]?\s*'
_KR_COMPARATIVE = r'(?:전년\s*동기|전년말|전기말|전기|전월|전분기)\s*대비'
_MEASURE_RULES = (
    # Only shorten a measure attached to a stated movement. Keep its subject,
    # direction, comparative period, direct explanation and counter-clause.
    (re.compile(rf'\b({_EN_CHANGE})\s+(?:by\s+)?(?:approximately\s+)?(?:{_PERCENT}|{_USD_AMOUNT})'
                rf'(?:,\s+or\s+(?:{_PERCENT}|{_USD_AMOUNT}),|\s+to\s+{_USD_AMOUNT})?', re.I), r'\1'),
    (re.compile(rf'\b(?:a\s+)?(?:{_PERCENT})\s+(?=(?:growth|increase|decrease|decline)\b)', re.I), ''),
    (re.compile(rf'\s+of\s+(?:approximately\s+)?{_PERCENT}(?=\s+(?:in|year.over.year|compared)\b)', re.I), ''),
    (re.compile(rf'(\S[은는이가]\s+){_KR_AMOUNT}(?:으)?로,?\s*(?={_KR_COMPARATIVE})'), r'\1'),
    (re.compile(rf'\b(전년말|전기말)\s+{_PERCENT}\s*에서\s*{_PERCENT}\s*로\s*(?=(?:{_KR_CHANGE}))'), r'\1 대비 '),
    (re.compile(rf'(?<![\d.,+\-−]){_PERCENT}\s*에서\s*{_PERCENT}\s*로\s*(?=(?:{_KR_CHANGE}))'), ''),
    (re.compile(rf'(?<![\d.,+\-−]){_PERCENT}\s*\(({_KR_COMPARATIVE})\)\s*(?=(?:{_KR_CHANGE}))'), r'\1 '),
    (re.compile(rf'(?<![\d.,+\-−]){_PERCENT}\s*(?=(?:{_KR_CHANGE}))'), ''),
    (re.compile(rf'기존\s+{_KR_QUANTITY}(?P<unit>리터|톤|배치|대|개|MWh|MW)\s*에서\s*'
                rf'{_KR_QUANTITY}(?P=unit)\s*로\s*(?=확대|축소)'), ''),
)
_OUTLOOK_RANGE_RULES = (
    (re.compile(rf'\b(remain|stay) in (?:the )?(?:low|mid|high) {_PERCENT} range\b', re.I),
     r'\1 within the stated range'),
    (re.compile(rf'(?<![\d.,+\-−]){_PERCENT}\s*(?:초반|중반|후반)\s*[을를]?\s*(?=유지)'),
     '공시상 범위를 '),
)


def ordinary_filing_quote(text, *, dart, preserve_period_labels=False):
    measured = _PERIOD_LABELS.sub('', text) if preserve_period_labels else text
    if dart:
        measured = _DART_LABELS.sub('', measured)
    return bool(text.strip()) and not any(c.isdigit() for c in measured)


def qualitative_filing_excerpt(text, *, dart, classification):
    """Keep an entire attributed assertion or leave the unsatisfied amount out of display."""
    if dart and classification == 'CONTRACT_TERMS':
        terms = _DART_CONDITIONAL_CONTRACT_TOTAL.fullmatch(text.strip())
        if terms:
            return terms['basis'] + ' (금액 원문 참조)'
        return None
    if classification not in ('MANAGEMENT_EXPLANATION', 'COMPANY_REPORTED_OBSERVATION',
                              'MANAGEMENT_OUTLOOK_OR_ESTIMATE'):
        return None
    if re.search(r'(?<![\d.,])0(?:\.0+)?\s*(?:%|percent\b|원)|\$0(?:\.0+)?(?![\d,.])', text, re.I):
        return None
    summary = text
    rules = _MEASURE_RULES + _OUTLOOK_RANGE_RULES if classification == 'MANAGEMENT_OUTLOOK_OR_ESTIMATE' else _MEASURE_RULES
    for pattern, replacement in rules:
        summary = pattern.sub(replacement, summary)
    if summary == text:
        return None
    # Dates and named DART labels remain literal. Any unexplained amount,
    # count, ratio or measurement range prevents the indirect rendition.
    summary = re.sub(r' +', ' ', summary).strip()
    return summary if ordinary_filing_quote(summary, dart=dart, preserve_period_labels=True) else None
