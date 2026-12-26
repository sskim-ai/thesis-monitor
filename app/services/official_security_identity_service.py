from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from fractions import Fraction
from html import unescape
from io import BytesIO
import json
import re
from xml.etree import ElementTree as ET

from sqlmodel import Session, select

from app.models.security import ProviderResponseCache, SecurityMaster
from app.services.security_identity_service import (
    FOREIGN_US_REPORTING,
    TIER_A_AUTHORITATIVE,
    identity_source_tier,
)


OFFICIAL_IDENTITY_PROVIDER = "sec_official_identity"
OFFICIAL_IDENTITY_CACHE_PROVIDER = "official_security_identity"
OFFICIAL_IDENTITY_CONTRACT = "authoritative-security-identity-v1"
ADR_RATIO_DIRECTION = "ordinary_shares_per_adr"

_US_DOMICILES = frozenset("""
alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|district of columbia|florida|
georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|
michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|
new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|
south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|wisconsin|wyoming|
american samoa|guam|northern mariana islands|puerto rico|u.s. virgin islands|united states|usa
""".replace("\n", "").split("|")) | frozenset("""
AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM
NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY AS GU MP PR VI US
""".lower().split())
# The DEI text is a jurisdiction, not a mailing address. Unknown spellings
# fail closed rather than turning every value outside the US list into a country.
_SUPPORTED_FOREIGN_DOMICILES = frozenset("""
alberta|australia|bermuda|british columbia|british virgin islands|canada|cayman islands|
china|england and wales|france|germany|hong kong|ireland|israel|japan|jersey|luxembourg|
netherlands|ontario|quebec|singapore|south korea|sweden|switzerland|taiwan|united kingdom
""".replace("\n", "").split("|"))
_US_REPORT_FORMS = {"10-K", "10-Q", "10-K/A", "10-Q/A"}
_FPI_REPORT_FORMS = {"20-F", "6-K", "20-F/A", "6-K/A"}
_NOT_DIRECT_OR_ADS = re.compile(r"\b(?:preferred|preference|warrants?|rights?|units?|notes?|debentures?|bonds?)\b", re.I)
_DEPOSITARY_TITLE = re.compile(r"american\s+depositary\s+(?:share|receipt)s?", re.I)
_DIRECT_SHARE_PAR_VALUE = (
    r"(?:, (?:no par value|(?:par value |nominal value )?(?:[a-z]{3} ?|[$\u00a3\u20ac])?"
    r"\.?\d+(?:[.,]\d+)?(?: (?:par|nominal) value)?(?: per share)?))?"
)
_ORDINARY_SHARE_TITLE = re.compile(
    r"(?:class [a-z0-9]+ )?(?:registered|ordinary|common) shares" + _DIRECT_SHARE_PAR_VALUE, re.I,
)
_COMMON_STOCK_TITLE = re.compile(
    r"(?:class [a-z0-9]+ )?(?:common|capital) stock" + _DIRECT_SHARE_PAR_VALUE, re.I,
)
_COMMON_SHARES_TITLE = re.compile(r"(?:class [a-z0-9]+ )?common shares" + _DIRECT_SHARE_PAR_VALUE, re.I)
_FOREIGN_DIRECT_ISSUERS = {FOREIGN_US_REPORTING, "foreign_private_issuer"}
_LISTING_FIELDS = {"TradingSymbol", "Security12bTitle", "SecurityExchangeName"}


def _clean_text(value: str) -> str:
    value = re.sub(r"<script\b.*?</script>", " ", value, flags=re.IGNORECASE | re.DOTALL)
    value = re.sub(r"<style\b.*?</style>", " ", value, flags=re.IGNORECASE | re.DOTALL)
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", unescape(value)).strip()


def is_direct_ordinary_share_title(title: str) -> bool:
    return _ORDINARY_SHARE_TITLE.fullmatch(" ".join(title.split())) is not None


def is_direct_common_stock_title(title: str) -> bool:
    return _COMMON_STOCK_TITLE.fullmatch(" ".join(title.split())) is not None


def is_direct_common_shares_title(title: str) -> bool:
    return _COMMON_SHARES_TITLE.fullmatch(" ".join(title.split())) is not None


def _normalized_security_type(title: str, *, direct_issuer: str | None) -> tuple[str, str, str | None]:
    normalized = re.sub(r"\s+", " ", title).strip()
    if _NOT_DIRECT_OR_ADS.search(normalized):
        raise ValueError("official_security_type_not_supported")
    if _DEPOSITARY_TITLE.search(normalized):
        return "ads", "adr", None
    share_class = None
    class_match = re.search(r"\bClass\s+([A-Z0-9]+)\b", normalized, re.I)
    if class_match:
        share_class = f"Class {class_match.group(1).upper()}"
    if re.search(r"\b(?:common|capital)\s+stock\b", normalized, re.I):
        # A receipt or certificate may name its underlying common stock.
        # Only a complete direct-share title enables the foreign issuer route.
        if direct_issuer in _FOREIGN_DIRECT_ISSUERS and not is_direct_common_stock_title(normalized):
            raise ValueError("official_security_type_not_supported")
        return "common_stock", direct_issuer or "domestic_us", share_class
    if direct_issuer in _FOREIGN_DIRECT_ISSUERS and is_direct_ordinary_share_title(normalized):
        return "ordinary_shares", direct_issuer, share_class
    raise ValueError("official_security_type_not_supported")


def _direct_issuer_type(facts, cik, source_form):
    domiciles = {v.casefold() for v in facts("EntityIncorporationStateCountryCode")}
    forms = facts("DocumentType")
    if not domiciles:
        if forms & _FPI_REPORT_FORMS:
            raise ValueError("official_cover_incorporation_scope_unqualified")
        return None
    if len(domiciles) != 1:
        raise ValueError("official_cover_incorporation_scope_unqualified")
    domicile, = domiciles
    if domicile in _US_DOMICILES and not forms & _FPI_REPORT_FORMS:
        return "domestic_us"
    if (domicile not in _SUPPORTED_FOREIGN_DOMICILES or not cik
            or facts("EntityCentralIndexKey") != {cik} or len(forms) != 1):
        raise ValueError("official_cover_incorporation_scope_unqualified")
    form, = forms
    if source_form is not None and source_form != form:
        raise ValueError("official_cover_document_type_mismatch")
    if form in _US_REPORT_FORMS:
        return FOREIGN_US_REPORTING
    if form in _FPI_REPORT_FORMS:
        return "foreign_private_issuer"
    raise ValueError("official_cover_direct_reporting_family_unqualified")


def _exchange_code(value: str) -> str:
    normalized = value.strip().lower()
    if "nasdaq" in normalized:
        return "NASDAQ"
    if (
        "new york stock exchange" in normalized
        or normalized in {"nyse", "nysetx"}
    ):
        return "NYSE"
    return value.strip()


def _inline_xbrl_facts(html: str, expected_exchange=None) -> dict[str, dict[str, str]]:
    contexts: dict[str, dict[str, str]] = {}
    pattern = re.compile(
        r"<ix:nonNumeric\b(?P<attrs>[^>]*)>(?P<value>.*?)</ix:nonNumeric>",
        flags=re.IGNORECASE | re.DOTALL,
    )
    for match in pattern.finditer(html):
        attrs = match.group("attrs")
        name_match = re.search(r'\bname=["\']([^"\']+)["\']', attrs, re.I)
        context_match = re.search(r'\bcontextRef=["\']([^"\']+)["\']', attrs, re.I)
        if not name_match or not context_match:
            continue
        field = name_match.group(1).split(":")[-1]
        row = contexts.setdefault(context_match.group(1), {})
        value = _clean_text(match.group("value"))
        _remember_cover_fact(row, field, value, expected_exchange)
    return contexts


def _remember_cover_fact(row, field, value, expected_exchange=None):
    if expected_exchange is not None:
        # Track each reported listing before overwrite/deduplication, including
        # legacy single-axis and issuer rows without an exchange dimension.
        if field == "SecurityExchangeName" and _scoped_exchange_code(value, expected_exchange) != expected_exchange:
            row["_conflicting_listing"] = "true"
        if field == "TradingSymbol":
            row.setdefault("_listing_symbols", set()).add(value.upper())
    if field in _LISTING_FIELDS and field in row:
        if field == "SecurityExchangeName":
            normalize = (_exchange_code if expected_exchange is None
                         else lambda v: _scoped_exchange_code(v, expected_exchange))
        else:
            normalize = str.casefold
        if normalize(row[field]) != normalize(value):
            row["_conflicting_listing"] = "true"
    if field in {"EntityCentralIndexKey", "DocumentType", "EntityRegistrantName",
                 "EntityIncorporationStateCountryCode"} and row.get(field, value) != value:
        value = "!conflicting_cover_fact"
    row[field] = value


# The exchange axis is a different dimension from the stock-class axis.
# Only supported, exact exchange members qualify the additional two-axis
# route; exact requested-exchange routes also require explicit display names.
# Do not use legacy NYSETX/substring aliases
# to merge a different listing into the requested exchange.
_LISTING_EXCHANGE_MEMBERS = {"XNYS": "NYSE", "XNAS": "NASDAQ"}
_LISTING_EXCHANGE_NAMES = {
    "nyse": "NYSE", "xnys": "NYSE", "new york stock exchange": "NYSE",
    "the new york stock exchange": "NYSE",
    "nasdaq": "NASDAQ", "xnas": "NASDAQ",
    "nasdaq stock market": "NASDAQ", "the nasdaq stock market": "NASDAQ",
    "nasdaq stock market llc": "NASDAQ", "the nasdaq stock market llc": "NASDAQ",
    "nasdaq global select market": "NASDAQ", "nasdaq global market": "NASDAQ",
    "nasdaq capital market": "NASDAQ", "the nasdaq global select market": "NASDAQ",
}


def _scoped_exchange_code(value, expected_exchange):
    label = " ".join(value.casefold().split())
    if label in _LISTING_EXCHANGE_NAMES:
        return _LISTING_EXCHANGE_NAMES[label]
    # Retain exact labels for other already-eligible exchanges; do not add
    # venue aliases or qualify their compound exchange dimensions here.
    if expected_exchange not in _LISTING_EXCHANGE_MEMBERS.values() and value.strip() == expected_exchange:
        return expected_exchange
    return None


def _issuer_cover_contexts(html, cik, expected_exchange=None):
    """Bind DEI facts to the requested issuer and its unambiguous stock-class contexts."""
    xbrl = "{http://www.xbrl.org/2003/instance}"
    dim = "{http://xbrl.org/2006/xbrldi}"
    inline = "{http://www.xbrl.org/2013/inlineXBRL}"
    ns = {}
    try:
        parser = ET.iterparse(BytesIO(html.encode()), events=("start-ns", "end"))
        for event, item in parser:
            if event == "start-ns":
                prefix, uri = item
                ns[prefix] = uri if ns.get(prefix, uri) == uri else ""
        root = parser.root
    except ET.ParseError:
        if "http://www.xbrl.org/2003/instance" in html:
            raise ValueError("official_cover_xbrl_context_unreadable") from None
        return None
    nodes = list(root.iter(xbrl + "context"))
    if not nodes:
        if "http://www.xbrl.org/2003/instance" in html:
            raise ValueError("official_cover_xbrl_context_unreadable")
        return None

    def qname(value):
        prefix, _, local = (value or "").partition(":")
        return ns.get(prefix, ""), local

    gaap = r"https?://fasb\.org/us-gaap/\d{4}(?:-\d{2}-\d{2})?"
    dei = r"https?://xbrl\.sec\.gov/dei/\d{4}(?:-\d{2}-\d{2})?"
    exch = r"https?://xbrl\.sec\.gov/exch/\d{4}(?:-\d{2}-\d{2})?"
    allowed = {}
    seen = set()
    for ctx in nodes:
        key = ctx.get("id")
        if key in seen:
            raise ValueError("official_cover_context_id_not_unique")
        seen.add(key)
        entity = ctx.find(xbrl + "entity")
        identifiers = [] if entity is None else entity.findall(xbrl + "identifier")
        if (not key or len(identifiers) != 1 or identifiers[0].get("scheme") not in
                {"http://www.sec.gov/CIK", "https://www.sec.gov/CIK"}
                or (identifiers[0].text or "").strip().zfill(10) != cik):
            continue
        segments = entity.findall(xbrl + "segment")
        if (len(ctx) != 2 or ctx.find(xbrl + "period") is None
                or len(entity) != 1 + len(segments) or len(segments) > 1):
            continue
        if not segments:
            allowed[key] = ("issuer", True, None, None)
            continue
        segment = segments[0]
        if len(segment) not in (1, 2) or any(
                item.tag != dim + "explicitMember" or len(item) for item in segment):
            continue
        listing_exchange = None
        stock_member = segment[0]
        if len(segment) == 2:
            # Multi-listing selection is only authorized by an exact requested
            # exchange. Other callers retain the original single-axis path.
            if expected_exchange not in _LISTING_EXCHANGE_MEMBERS.values():
                continue
            exchange_axes = [item for item in segment
                if qname(item.get("dimension"))[1] == "EntityListingsExchangeAxis"
                and re.fullmatch(dei, qname(item.get("dimension"))[0])]
            if len(exchange_axes) != 1:
                continue
            exchange_axis = exchange_axes[0]
            listing_uri, listing_member = qname(exchange_axis.text)
            listing_exchange = (_LISTING_EXCHANGE_MEMBERS.get(listing_member)
                                if re.fullmatch(exch, listing_uri) else None)
            if listing_exchange != expected_exchange:
                continue
            stock_member = next(item for item in segment if item is not exchange_axis)
        axis_uri, axis = qname(stock_member.get("dimension"))
        member_uri, member = qname(stock_member.text)
        common = bool(re.fullmatch(gaap, member_uri) and re.fullmatch(
            r"Common(?:Stock|Class[A-Z0-9]+)Member", member))
        if (not re.fullmatch(gaap, axis_uri) or not member_uri or
                (axis != "StatementClassOfStockAxis" and not (axis == "StatementEquityComponentsAxis" and common))):
            continue
        allowed[key] = ("stock_class", common, (member_uri, member), listing_exchange)
    facts = {}
    for tag in root.iter(inline + "nonNumeric"):
        key = tag.get("contextRef")
        uri, field = qname(tag.get("name"))
        if key not in allowed or not re.fullmatch(dei, uri):
            continue
        if tag.get("continuedAt"):
            if field in _LISTING_FIELDS or field in {"EntityCentralIndexKey", "EntityRegistrantName",
                                                     "EntityIncorporationStateCountryCode", "DocumentType"}:
                raise ValueError("official_cover_continued_identity_unqualified")
            continue
        context_kind, common, stock_class, listing_exchange = allowed[key]
        row = facts.setdefault(key, {"_context_kind": context_kind, "_direct_common_context": common,
                                     "_stock_class_context": stock_class,
                                     "_listing_exchange_context": listing_exchange})
        # Plain DEI security titles can be split inside a word by XHTML
        # presentation markup. XML already supplies the decoded characters
        # (including text and tails); a tag boundary is not a space. Limit the
        # correction to untransformed text with non-separating inline elements.
        # Keep the previous extraction for other fields and complex markup.
        inline_formatting = {"{http://www.w3.org/1999/xhtml}" + name for name in
                             ("span", "b", "strong", "i", "em", "u", "s",
                              "small", "sup", "sub", "font", "a")}
        plain_title = (field == "Security12bTitle" and not tag.get("format")
                       and tag.get("escape", "false") in {"false", "0"}
                       and all(child is tag or child.tag in inline_formatting
                               for child in tag.iter()))
        value = (" ".join("".join(tag.itertext()).split()) if plain_title
                 else _clean_text(" ".join(tag.itertext())))
        _remember_cover_fact(row, field, value, expected_exchange)
    if not any(r.get("_context_kind") == "issuer" and r.get("EntityCentralIndexKey") == cik
               and r.get("EntityRegistrantName") for r in facts.values()):
        raise ValueError("official_cover_cik_mismatch")
    return facts


@dataclass(frozen=True)
class OfficialSecurityIdentityEvidence:
    ticker: str
    issuer_name: str
    security_title: str
    security_type: str
    issuer_type: str
    exchange: str
    source_url: str
    source_form: str
    filing_accession: str
    as_of_date: str
    source_reference: str
    cik: str | None = None
    registration_number: str | None = None
    share_class: str | None = None
    adr_identifier: str | None = None
    ordinary_share_identifier: str | None = None
    adr_ratio: float | None = None
    adr_ratio_direction: str | None = None

    def field_provenance(self) -> dict[str, dict[str, object]]:
        shared: dict[str, object] = {
            "source_tier": TIER_A_AUTHORITATIVE,
            "provider": OFFICIAL_IDENTITY_PROVIDER,
            "source_url": self.source_url,
            "source_reference": self.source_reference,
            "filing_accession": self.filing_accession,
            "as_of": self.as_of_date,
            "verification_status": "verified",
            "resolution_reason": "authoritative_sec_security_identity",
        }
        values = {
            "ticker": self.ticker,
            "issuer_name": self.issuer_name,
            "security_title": self.security_title,
            "security_type": self.security_type,
            "issuer_type": self.issuer_type,
            "exchange": self.exchange,
            "cik": self.cik,
            "registration_number": self.registration_number,
            "share_class": self.share_class,
            "adr_identifier": self.adr_identifier,
            "ordinary_share_identifier": self.ordinary_share_identifier,
            "adr_ratio": self.adr_ratio,
            "adr_ratio_direction": self.adr_ratio_direction,
        }
        return {
            field: {**shared, "value": value}
            for field, value in values.items()
            if value not in (None, "")
        }

    def to_payload(self) -> dict[str, object]:
        return {
            "contract_version": OFFICIAL_IDENTITY_CONTRACT,
            "source_tier": TIER_A_AUTHORITATIVE,
            "provider": OFFICIAL_IDENTITY_PROVIDER,
            "evidence": asdict(self),
            "field_provenance": self.field_provenance(),
            "adr_ratio_direction": self.adr_ratio_direction,
        }

    @classmethod
    def from_payload(cls, value: dict[str, object]) -> "OfficialSecurityIdentityEvidence":
        raw = value.get("evidence") if isinstance(value.get("evidence"), dict) else value
        allowed = cls.__dataclass_fields__.keys()
        return cls(**{key: raw.get(key) for key in allowed})  # type: ignore[arg-type]


def parse_sec_cover_page_identity(
    html: str,
    *,
    ticker: str,
    source_url: str,
    filing_accession: str,
    filing_date: str,
    cik: str | None = None,
    source_form: str | None = None,
    expected_exchange: str | None = None,
) -> OfficialSecurityIdentityEvidence:
    return _parse_sec_cover_page_identity(html, ticker=ticker, source_url=source_url,
        filing_accession=filing_accession, filing_date=filing_date, cik=cik, source_form=source_form,
        expected_exchange=expected_exchange)


def _parse_sec_cover_page_identity(
    html: str, *, ticker: str, source_url: str, filing_accession: str,
    filing_date: str, cik: str | None, source_form: str | None,
    annual_ads_footnote: bool = False, expected_exchange: str | None = None,
) -> OfficialSecurityIdentityEvidence:
    contexts = (_issuer_cover_contexts(html, cik, expected_exchange)
                if source_form is not None and cik else None)
    structured = contexts is not None
    if contexts is None:
        contexts = _inline_xbrl_facts(html, expected_exchange)

    def fact_values(key: str) -> set[str]:
        return {row[key] for row in contexts.values() if row.get(key)}

    if source_form is not None:
        if not cik or fact_values("EntityCentralIndexKey") != {cik}:
            raise ValueError("official_cover_cik_mismatch")
        if fact_values("DocumentType") != {source_form}:
            raise ValueError("official_cover_document_type_mismatch")
        if len(fact_values("EntityRegistrantName")) != 1 or "!conflicting_cover_fact" in fact_values("EntityRegistrantName"):
            raise ValueError("official_cover_issuer_not_unique")
        date.fromisoformat(filing_date)
    if expected_exchange is not None and any(ticker.upper() in row.get("_listing_symbols", ())
            and row.get("_conflicting_listing") for row in contexts.values()):
        raise ValueError("official_cover_listing_exchange_or_fact_conflict")
    matches = [
        fields
        for fields in contexts.values()
        if fields.get("TradingSymbol", "").upper() == ticker.upper()
        and fields.get("Security12bTitle")
        and fields.get("SecurityExchangeName")
    ]
    # Record this before identical listing tuples are deduplicated; a clean
    # duplicate context must not erase another context's contradictory facts.
    conflicting_listing = any(fields.get("_conflicting_listing") for fields in matches)
    compound_matches = [fields for fields in matches if fields.get("_listing_exchange_context")]
    unique_matches = {
        (
            fields["Security12bTitle"],
            fields["TradingSymbol"],
            fields["SecurityExchangeName"],
        ): fields
        for fields in matches
    }
    matches = list(unique_matches.values())
    if not matches and not structured:
        # Keep the legacy fallback, but use exact exchange labels in a
        # scoped request. A lossy normalized alias cannot supply a title.
        exchange_code = (_exchange_code if expected_exchange is None
                         else lambda v: _scoped_exchange_code(v, expected_exchange))
        symbol_rows = [
            fields
            for fields in contexts.values()
            if fields.get("TradingSymbol", "").upper() == ticker.upper()
            and fields.get("SecurityExchangeName")
        ]
        exchanges = {
            exchange_code(fields["SecurityExchangeName"])
            for fields in symbol_rows
        }
        title_rows = [
            fields
            for fields in contexts.values()
            if fields.get("Security12bTitle")
            and not fields.get("TradingSymbol")
            and exchange_code(fields.get("SecurityExchangeName", "")) in exchanges
            and (expected_exchange is None or not fields.get("_conflicting_listing"))
        ]
        if (len(exchanges) == 1 and len(title_rows) == 1
                and (expected_exchange is None or exchanges == {expected_exchange})):
            matches = [
                {
                    **title_rows[0],
                    "TradingSymbol": ticker.upper(),
                    "SecurityExchangeName": next(iter(exchanges)),
                }
            ]
    if len(matches) != 1:
        raise ValueError("official_cover_security_not_unique")
    fields = matches[0]
    if structured and (conflicting_listing or len({row["_stock_class_context"] for row in contexts.values()
            if row.get("TradingSymbol", "").upper() == ticker.upper() and row["_stock_class_context"]}) > 1):
        raise ValueError("official_cover_security_not_unique")
    title = fields["Security12bTitle"]
    annual_ads = (annual_ads_footnote and re.search(r"\bcommon shares\b", title, re.I)
                  and not _NOT_DIRECT_OR_ADS.search(title))
    if annual_ads:
        security_type, issuer_type, share_class = "ordinary_shares", "foreign_private_issuer", None
    else:
        # Depositary identification remains based on the listed instrument,
        # independent of the underlying issuer's domicile or reporting family.
        direct_issuer = None if _DEPOSITARY_TITLE.search(title) else _direct_issuer_type(fact_values, cik, source_form)
        if (direct_issuer == "domestic_us" and structured and unique_matches
                and fields.get("_direct_common_context") and is_direct_common_shares_title(title)):
            security_type, issuer_type = "common_stock", direct_issuer
            share = re.match(r"Class ([a-z0-9]+) ", title, re.I)
            share_class = f"Class {share[1].upper()}" if share else None
        else:
            security_type, issuer_type, share_class = _normalized_security_type(title, direct_issuer=direct_issuer)
        if (issuer_type in _FOREIGN_DIRECT_ISSUERS
                and security_type in {"common_stock", "ordinary_shares"}
                and (not unique_matches or conflicting_listing)):
            raise ValueError("official_direct_listing_context_unproven")
    if compound_matches:
        # Widen only the direct common-stock listing route. Company debt,
        # preferred shares, and depositary/foreign-ordinary wrappers retain
        # their existing independently qualified routes.
        for row in compound_matches:
            member = row["_stock_class_context"][1]
            member_class = re.fullmatch(r"CommonClass([A-Z0-9]+)Member", member)
            expected_class = f"Class {member_class[1]}" if member_class else None
            if (security_type != "common_stock" or not row.get("_direct_common_context")
                    or not (is_direct_common_stock_title(row["Security12bTitle"])
                            or is_direct_common_shares_title(row["Security12bTitle"]))
                    or share_class != expected_class):
                raise ValueError("official_cover_compound_stock_class_unqualified")
    issuer_name = next(
        (
            item.get("EntityRegistrantName", "")
            for item in contexts.values()
            if item.get("EntityRegistrantName")
        ),
        "",
    )
    if not issuer_name:
        raise ValueError("official_issuer_name_missing")
    return OfficialSecurityIdentityEvidence(
        ticker=ticker.upper(),
        issuer_name=issuer_name,
        security_title=title,
        security_type=security_type,
        issuer_type=issuer_type,
        exchange=(expected_exchange if expected_exchange is not None
                  else _exchange_code(fields["SecurityExchangeName"])),
        source_url=source_url,
        source_form=source_form or "SEC cover page",
        filing_accession=filing_accession,
        as_of_date=filing_date,
        source_reference=f"SEC accession {filing_accession}",
        cik=cik,
        share_class=share_class,
        adr_identifier=ticker.upper() if security_type == "ads" else None,
    )


_CARDINALS = {word: i for i, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen".split()
)}
_TENS = {word: 10 * i for i, word in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2
)}
_FRACTION_DENOMINATORS = dict(half=2, third=3, fourth=4, fifth=5, sixth=6,
    seventh=7, eighth=8, ninth=9, tenth=10, twentieth=20)


def _ratio_number(value: str) -> Fraction:
    value = value.lower().strip()
    if re.fullmatch(r"[+-]?\d{1,8}(?:\s*/\s*\d{1,8})?", value):
        try:
            return Fraction(re.sub(r"\s+", "", value))
        except ZeroDivisionError as exc:
            raise ValueError("official_ads_ratio_invalid") from exc
    parts = re.split(r"[ -]+", value)
    if len(parts) == 2 and parts[0] == "one" and parts[1] in _FRACTION_DENOMINATORS:
        return Fraction(1, _FRACTION_DENOMINATORS[parts[1]])
    if value in _CARDINALS:
        return Fraction(_CARDINALS[value])
    if parts[0] in _TENS and (len(parts) == 1 or len(parts) == 2
            and 0 < _CARDINALS.get(parts[1], 0) < 10):
        return Fraction(_TENS[parts[0]] + (_CARDINALS[parts[1]] if len(parts) == 2 else 0))
    raise ValueError("official_ads_ratio_invalid")


def _ads_ratio(text: str) -> float | None:
    matches = re.finditer(
        r"\bEach\s+(?:ADS|American\s+Depositary\s+Share)(?:\s+\(ADS\))?\s+represents?\s+"
        r"(?P<amount>[\w+/-]+(?:[ /-][\w/-]+){0,4}?)"
        r"(?:\s+\((?P<check>[+-]?\d{1,8}(?:\s*/\s*\d{1,8})?)\))?\s+"
        r"(?:of\s+(?:a|one)\s+)?(?:common\s+shares?|shares?\s+of\s+(?:our\s+)?common\s+stock)\b",
        text, re.I,
    )
    values = set()
    for match in matches:
        ratio = _ratio_number(match["amount"])
        if ratio <= 0 or (match["check"] and _ratio_number(match["check"]) != ratio):
            raise ValueError("official_ads_ratio_invalid")
        values.add(ratio)
    if len(values) > 1:
        raise ValueError("official_ads_ratio_conflict")
    return float(next(iter(values))) if values else None


def parse_sec_annual_ads_identity(
    html: str, *, ticker: str, source_url: str, filing_accession: str,
    filing_date: str, cik: str,
) -> OfficialSecurityIdentityEvidence:
    cover = _parse_sec_cover_page_identity(html, ticker=ticker, source_url=source_url,
        filing_accession=filing_accession, filing_date=filing_date, cik=cik,
        source_form="20-F", annual_ads_footnote=True)
    text = _clean_text(html)
    # Some covers tag the underlying class; its footnote identifies what trades.
    if cover.security_type != "ads":
        before_contents = re.split(r"\bTABLE OF CONTENTS\b", text, maxsplit=1, flags=re.I)[0]
        if not re.search(r"not for trading,? but only in connection with the listing"
                r".{0,150}American Depositary Shares.{0,60}representing such Common Shares",
                before_contents, re.I):
            raise ValueError("official_annual_cover_ads_basis_missing")
    exchanges = {
        _exchange_code(m.group(1))
        for m in re.finditer(
            rf"\bADSs? have been listed on the (NYSE|New York Stock Exchange|Nasdaq)"
            rf" under the symbol [^\w]{{0,2}}{re.escape(ticker)}\b", text, re.I)
    }
    if exchanges != {cover.exchange}:
        raise ValueError("official_annual_ads_listing_mismatch")
    ratio = _ads_ratio(text)
    symbols = set(re.findall(
        r"\bcommon shares have been listed on the Taiwan Stock Exchange under the symbol [^\w]{0,2}(\d{4,6})\b",
        text, re.I))
    if len(symbols) > 1:
        raise ValueError("official_annual_underlying_conflict")
    return replace(cover, issuer_type="adr", security_type="ads",
        security_title="American Depositary Shares", adr_identifier=ticker.upper(),
        ordinary_share_identifier=f"TWSE:{next(iter(symbols))}" if symbols else None,
        adr_ratio=ratio, adr_ratio_direction=ADR_RATIO_DIRECTION if ratio is not None else None)


def parse_sec_ads_prospectus_identity(
    html: str,
    *,
    ticker: str,
    issuer_name: str,
    source_url: str,
    filing_accession: str,
    filing_date: str,
    cik: str | None = None,
    registration_number: str | None = None,
) -> OfficialSecurityIdentityEvidence:
    text = _clean_text(html)
    ticker_pattern = re.compile(
        rf"(?:symbol|ticker)\W+{re.escape(ticker)}\b", re.I
    )
    if not ticker_pattern.search(text):
        raise ValueError("official_ads_ticker_missing")
    if not re.search(r"American\s+Depositary\s+Shares?", text, re.I):
        raise ValueError("official_ads_security_type_missing")
    exchange_match = re.search(
        rf"(?:list|listed|approved\s+to\s+list).*?"
        rf"(Nasdaq(?:\s+Global\s+Select\s+Market)?|New\s+York\s+Stock\s+Exchange)"
        rf".*?(?:symbol|ticker)\W+{re.escape(ticker)}\b",
        text,
        re.I,
    )
    if not exchange_match:
        raise ValueError("official_ads_exchange_missing")
    ratio = _ads_ratio(text)
    ordinary_match = re.search(
        r"KRX\s+KOSPI\s+Market.*?(?:identification\s+code|code)\D+(\d{6})",
        text,
        re.I,
    )
    return OfficialSecurityIdentityEvidence(
        ticker=ticker.upper(),
        issuer_name=issuer_name,
        security_title="American Depositary Shares",
        security_type="ads",
        issuer_type="adr",
        exchange=_exchange_code(exchange_match.group(1)),
        source_url=source_url,
        source_form="424(b)(4)",
        filing_accession=filing_accession,
        as_of_date=filing_date,
        source_reference=(
            f"SEC registration {registration_number}; accession {filing_accession}"
            if registration_number
            else f"SEC accession {filing_accession}"
        ),
        cik=cik,
        registration_number=registration_number,
        adr_identifier=ticker.upper(),
        ordinary_share_identifier=(ordinary_match.group(1) if ordinary_match else None),
        adr_ratio=ratio,
        adr_ratio_direction=ADR_RATIO_DIRECTION if ratio is not None else None,
    )


def _security_snapshot(row: SecurityMaster) -> dict[str, object]:
    return {
        "ticker": row.ticker,
        "exchange": row.exchange,
        "country": row.country,
        "cik": row.cik,
        "security_type": row.security_type,
        "share_class": row.share_class,
        "issuer_type": row.issuer_type,
        "ordinary_share_identifier": row.ordinary_share_identifier,
        "adr_identifier": row.adr_identifier,
        "adr_ratio": row.adr_ratio,
        "adr_ratio_source": row.adr_ratio_source,
        "adr_ratio_as_of": row.adr_ratio_as_of.isoformat() if row.adr_ratio_as_of else None,
        "identity_quality": row.identity_quality,
        "identity_provider": row.identity_provider,
        "identity_warnings": row.identity_warnings,
    }


def load_official_identity_provenance(
    session: Session, ticker: str
) -> dict[str, object]:
    row = session.exec(
        select(ProviderResponseCache).where(
            ProviderResponseCache.provider == OFFICIAL_IDENTITY_CACHE_PROVIDER,
            ProviderResponseCache.ticker == ticker.upper(),
            ProviderResponseCache.data_type == "identity_evidence",
        )
    ).first()
    if row is None:
        return {}
    try:
        payload = json.loads(row.payload)
    except json.JSONDecodeError:
        return {}
    evidence = payload.get("evidence_payload") if isinstance(payload, dict) else None
    return dict(evidence) if isinstance(evidence, dict) else {}


class OfficialSecurityIdentityService:
    def plan(
        self,
        security: SecurityMaster,
        evidence: OfficialSecurityIdentityEvidence,
    ) -> dict[str, object]:
        if security.ticker.upper() != evidence.ticker.upper():
            raise ValueError("official_identity_ticker_mismatch")
        before = _security_snapshot(security)
        current_tier = identity_source_tier(
            security.identity_provider, security.identity_quality
        )
        target = {
            **before,
            "exchange": evidence.exchange,
            "country": security.country or "US",
            "cik": evidence.cik or security.cik,
            "security_type": evidence.security_type,
            "share_class": evidence.share_class,
            "issuer_type": evidence.issuer_type,
            "ordinary_share_identifier": evidence.ordinary_share_identifier,
            "adr_identifier": evidence.adr_identifier,
            "adr_ratio": evidence.adr_ratio,
            "adr_ratio_source": evidence.source_url if evidence.adr_ratio is not None else None,
            "adr_ratio_as_of": evidence.as_of_date if evidence.adr_ratio is not None else None,
            "identity_quality": "verified",
            "identity_provider": OFFICIAL_IDENTITY_PROVIDER,
            "identity_warnings": "[]",
        }
        if current_tier == TIER_A_AUTHORITATIVE:
            comparable = {
                key: before.get(key)
                for key in target
                if key not in {"adr_ratio_as_of"}
            }
            target_comparable = {
                key: target.get(key)
                for key in comparable
            }
            if comparable == target_comparable:
                action = "no_op_already_authoritative"
            else:
                action = "conflict_no_write_existing_authoritative"
        else:
            action = "apply_authoritative_identity"
        return {
            "contract_version": OFFICIAL_IDENTITY_CONTRACT,
            "ticker": security.ticker,
            "action": action,
            "before": before,
            "after": target,
            "rollback_snapshot": before,
            "evidence_payload": evidence.to_payload(),
            "resolution_reason": action,
        }

    def _cache_plan(
        self,
        session: Session,
        *,
        ticker: str,
        data_type: str,
        status: str,
        plan: dict[str, object],
    ) -> None:
        now = datetime.now(timezone.utc)
        cache = session.exec(
            select(ProviderResponseCache).where(
                ProviderResponseCache.provider == OFFICIAL_IDENTITY_CACHE_PROVIDER,
                ProviderResponseCache.ticker == ticker,
                ProviderResponseCache.data_type == data_type,
            )
        ).first() or ProviderResponseCache(
            provider=OFFICIAL_IDENTITY_CACHE_PROVIDER,
            ticker=ticker,
            data_type=data_type,
        )
        cache.status = status
        cache.payload = json.dumps(plan, ensure_ascii=False, sort_keys=True)
        cache.fetched_at = now
        cache.last_success_at = now if status == "success" else cache.last_success_at
        cache.last_error = None if status == "success" else status
        session.add(cache)
        session.flush()

    def ingest(
        self,
        session: Session,
        evidence: OfficialSecurityIdentityEvidence,
        *,
        dry_run: bool = True,
    ) -> dict[str, object]:
        security = session.exec(
            select(SecurityMaster).where(SecurityMaster.ticker == evidence.ticker.upper())
        ).first()
        if security is None:
            raise ValueError("official_identity_security_master_missing")
        plan = self.plan(security, evidence)
        if dry_run:
            return {**plan, "dry_run": dry_run, "mutated": False}
        if plan["action"] == "conflict_no_write_existing_authoritative":
            self._cache_plan(
                session,
                ticker=evidence.ticker.upper(),
                data_type="identity_evidence_conflict",
                status="conflict",
                plan=plan,
            )
            return {**plan, "dry_run": False, "mutated": False}
        if plan["action"] != "apply_authoritative_identity":
            return {**plan, "dry_run": False, "mutated": False}

        after = dict(plan["after"])
        for field in (
            "exchange",
            "country",
            "cik",
            "security_type",
            "share_class",
            "issuer_type",
            "ordinary_share_identifier",
            "adr_identifier",
            "adr_ratio",
            "adr_ratio_source",
            "identity_quality",
            "identity_provider",
            "identity_warnings",
        ):
            setattr(security, field, after[field])
        security.adr_ratio_as_of = (
            date.fromisoformat(evidence.as_of_date)
            if evidence.adr_ratio is not None
            else None
        )
        security.updated_at = datetime.now(timezone.utc)
        session.add(security)
        session.flush()

        self._cache_plan(
            session,
            ticker=evidence.ticker.upper(),
            data_type="identity_evidence",
            status="success",
            plan=plan,
        )
        return {**plan, "dry_run": False, "mutated": True}
