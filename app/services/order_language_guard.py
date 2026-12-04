"""Detect trade instructions without banning corporate-disclosure vocabulary.

A market-price offering or commercial order fulfilment is not a broker order.
The guard therefore requires a trading action/directive for the ambiguous words
``시장가``, ``지정가`` and ``주문 실행``.  It does not exempt a whole sentence or
paragraph: a real instruction appended to a disclosure is still rejected.

This is a deterministic language guard, not trade execution authorization.
"""
import re


# Keep the unambiguous execution/position patterns previously enforced by all
# three consumers.  A separate common owner avoids stage-specific exceptions.
_DIRECT = (
    r"(?:매수|매도)\s*주문|전량\s*(?:매도|매수)|포지션\s*크기|"
    r"(?:trade|position|brokerage)\s*(?:order\s*)?size|"
    r"\b(?:buy|sell)\s+now\b"
)

# Bare market/limit-price nouns also occur in ATM offering disclosures.  Match
# them only with an investor trading action, never a generic '주식매각 계약'.
_PRICE_ACTION = (
    r"(?:시장가|지정가)(?:\s*(?:로|으로|에))?\s*"
    r"(?:(?:지금|즉시|바로|전량|분할)\s*)?"
    r"(?:(?:[0-9,.]+\s*주(?:를|을)?|주식(?:을)?|보유분(?:을)?)\s*)?"
    r"(?:매수|매도|진입|청산|사세요|파세요|사십시오|파십시오|사라|팔아)"
)

# Distinguish '주문 실행·수익성 개선' (corporate performance) from requests,
# imperative endings, prescribed actions and standalone execution commands.
_ORDER_DIRECTIVE = (
    r"주문(?:을)?\s*(?:(?:지금|즉시|바로|곧바로)\s*)?실행\s*"
    r"(?:하(?:세요|라|시오|십시오|자|겠다|겠습니다|시기\s*바랍니다|는\s*것|는\s*편)|합니다|한다|"
    r"해(?:라|\s*주세요|야)|할\s*것|권(?:고|장)|추천|필요)|"
    r"(?:^|[\n;:])\s*(?:(?:지금|즉시|바로)\s*)?주문\s*실행\s*(?:[.!?]|$)|"
    r"(?:계좌|증권사|브로커|거래소)[^\n.!?;]{0,30}주문(?:을)?\s*실행"
)

_TRADE_DIRECTIVE = (
    r"(?:매수|매도|진입|청산)(?:를|을)?\s*"
    r"(?:하(?:세요|라|시오|십시오|자)|해(?:라|\s*주세요|야)|할\s*것)|"
    r"\b(?:place|submit|execute)\s+(?:an?\s+|the\s+|your\s+)?"
    r"(?:(?:market|limit|buy|sell)\s+)?(?:trade\s+)?order\b|"
    r"\b(?:buy|sell)\s+(?:at\s+(?:the\s+)?market|with\s+(?:a\s+)?limit\s+order)\b"
)

ORDER_LANGUAGE = re.compile(
    "|".join(f"(?:{part})" for part in (
        _DIRECT, _PRICE_ACTION, _ORDER_DIRECTIVE, _TRADE_DIRECTIVE,
    )),
    re.IGNORECASE,
)
