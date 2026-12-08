"""Pass A language boundary with occurrence-scoped business-role exceptions.

Pass A is deliberately blind to trading price, technical timing and investor
instructions. A business noun that happens to contain ``holder`` or ``technical``
is not that information. This module classifies each occurrence, never exempts a
whole response/ticker/sentence, and leaves schema/ref/number validation to its
existing owners.
"""
from __future__ import annotations

import re
from collections.abc import Mapping


# Keep the diagnostic tokens consumed by existing review tools. Ambiguous terms
# are checked below; unambiguous price/timing expressions remain prohibited.
STRICT_TERMS = (
    "current price", "entry range", "new buyer", "현재가", "진입가",
    "진입 범위", "신규 매수", "현재 주가", "목표가", "진입 가격",
    "price target", "target price", "technical analysis", "기술적 분석",
)
AMBIGUOUS_TERMS = ("technical", "holder", "기술적", "보유자")

_EN_HOLDER = re.compile(
    r"(?<![a-z])(?:share|stock|stake|policy|bond|token|account|deposit|unit|certificate)?holders?(?![a-z])",
    re.IGNORECASE,
)
_EN_TECHNICAL = re.compile(r"(?<![a-z])technical(?![a-z])", re.IGNORECASE)
_KR_HOLDER = re.compile(r"보유자(?:들)?")
_KR_TECHNICAL = re.compile(r"기술적")

# These are local noun phrases, not security/ticker exceptions. For example,
# "holder deposits" may pass while a later "holders should sell" still fails.
_EN_HOLDER_BUSINESS_TAIL = re.compile(
    r"^(?:['’]s|['’])?\s+(?:deposits?|funds?|liabilit(?:y|ies)|equity|"
    r"redemptions?|redemption\s+rights?|premiums?|reserves?|obligations?|"
    r"balances?|voting\s+rights?|approval|claims?|benefits?|payments?)\b",
    re.IGNORECASE,
)
_KR_HOLDER_BUSINESS_TAIL = re.compile(
    r"^(?:의|에게|에\s*대한)?\s*(?:예치금|예수금|예금|고객자금|"
    r"상환(?:권|의무|부채|요구|청구|대금)|보험(?:금|료|계약)|"
    r"지급(?:의무|채무|부채)|준비금|환매(?:권|의무|청구)|수탁자산|의결권)"
)
_EN_TECHNICAL_BUSINESS_TAIL = re.compile(
    r"^[ -]+(?:capabilit(?:y|ies)|expertise|competenc(?:e|ies)|know[ -]how|"
    r"specifications?|requirements?|feasibility|complexity|architecture|"
    r"personnel|skills?|innovation|advantages?|differentiation|debt|"
    r"barriers?\s+to\s+entry|support\s+(?:services?|costs?|staff|contracts?))\b",
    re.IGNORECASE,
)
_KR_TECHNICAL_BUSINESS_TAIL = re.compile(
    r"^\s*(?:경쟁력|역량|우위|난도|복잡성|진입\s*장벽|차별(?:성|화)|"
    r"실현\s*가능성|실현성|요건|요구사항|설계|인력|혁신|부채|지원\s*(?:서비스|비용|인력|계약))"
)
_INVESTOR_INSTRUCTION = re.compile(
    r"(?:매수|매도|비중\s*(?:확대|축소)|신규\s*진입)\s*(?:를\s*)?"
    r"(?:권고|추천|권장|해야|하자|하세요|적기)|"
    r"\b(?:recommend|advise)\s+(?:to\s+)?(?:buy(?:ing)?|sell(?:ing)?|hold(?:ing)?)\b|"
    r"\bshould\s+(?:buy|sell|hold|add|reduce)\s+(?:the\s+|their\s+)?"
    r"(?:stock|shares|position|exposure)\b",
    re.IGNORECASE,
)


def _strict_occurrences(text: str, token: str):
    # English lexical boundaries prevent "entry ranges"/ordinary whitespace
    # variation from escaping the same concept, without substring matches in
    # unrelated words. Korean phrases may legitimately have particles attached.
    pattern = r"\s+".join(re.escape(part) for part in token.split())
    if token.isascii():
        pattern = r"(?<![a-z])" + pattern + r"(?:s)?(?![a-z])"
    return re.finditer(pattern, text, re.IGNORECASE)


def scan_pass_a_output(output: Mapping[str, object]) -> dict[str, object]:
    hits: list[dict[str, str]] = []
    business_mentions: list[dict[str, str]] = []

    def visit(value: object, path: str) -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                visit(child, f"{path}.{key}")
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]")
        elif isinstance(value, str):
            # An allowed business noun does not authorize a later investment
            # instruction, even when it omits the word "holder" altogether.
            if _INVESTOR_INSTRUCTION.search(value):
                hits.append({"path": path, "token": "investor instruction"})
            for token in STRICT_TERMS:
                if next(_strict_occurrences(value, token), None) is not None:
                    hits.append({"path": path, "token": token})
            for token, expression, business_tail in (
                ("holder", _EN_HOLDER, _EN_HOLDER_BUSINESS_TAIL),
                ("보유자", _KR_HOLDER, _KR_HOLDER_BUSINESS_TAIL),
                ("technical", _EN_TECHNICAL, _EN_TECHNICAL_BUSINESS_TAIL),
                ("기술적", _KR_TECHNICAL, _KR_TECHNICAL_BUSINESS_TAIL),
            ):
                rejected = False
                allowed = False
                for match in expression.finditer(value):
                    if business_tail.match(value[match.end():]):
                        allowed = True
                    else:
                        rejected = True
                if rejected:
                    hits.append({"path": path, "token": token})
                if allowed:
                    business_mentions.append({"path": path, "token": token})

    visit(output, "$output")
    return {
        "contract": "m12cs-pass-a-output-price-technical-language-scan-v2",
        "forbidden_tokens": list(STRICT_TERMS + AMBIGUOUS_TERMS),
        "hits": hits,
        "hit_count": len(hits),
        "business_role_mentions": business_mentions,
        "status": "PASS" if not hits else "FAIL",
    }
