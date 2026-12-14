"""Regression tests: title character data, not a relaxation of security identity."""
import pytest
from app.services.official_security_identity_service import parse_sec_cover_page_identity

CIK = "0000123456"


def cover(title, *, domicile="Switzerland", extra="", title_attrs="", listing_cik=CIK, form="10-Q"):
    return f'''<html xmlns="http://www.w3.org/1999/xhtml"
       xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
       xmlns:xbrli="http://www.xbrl.org/2003/instance"
       xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
       xmlns:dei="http://xbrl.sec.gov/dei/2026"
       xmlns:us-gaap="http://fasb.org/us-gaap/2026">
       <body><ix:header><ix:resources>
       <xbrli:context id="issuer"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">{CIK}</xbrli:identifier></xbrli:entity><xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>
       <xbrli:context id="listing"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">{listing_cik}</xbrli:identifier><xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">us-gaap:CommonStockMember</xbrldi:explicitMember></xbrli:segment></xbrli:entity><xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>
       </ix:resources></ix:header>
       <ix:nonNumeric name="dei:EntityCentralIndexKey" contextRef="issuer">{CIK}</ix:nonNumeric>
       <ix:nonNumeric name="dei:EntityRegistrantName" contextRef="issuer">Example Issuer</ix:nonNumeric>
       <ix:nonNumeric name="dei:DocumentType" contextRef="issuer">{form}</ix:nonNumeric>
       <ix:nonNumeric name="dei:EntityIncorporationStateCountryCode" contextRef="issuer">{domicile}</ix:nonNumeric>
       <ix:nonNumeric name="dei:Security12bTitle" contextRef="listing" {title_attrs}>{title}</ix:nonNumeric>
       <ix:nonNumeric name="dei:TradingSymbol" contextRef="listing">EXAM</ix:nonNumeric>
       <ix:nonNumeric name="dei:SecurityExchangeName" contextRef="listing">New York Stock Exchange</ix:nonNumeric>
       {extra}</body></html>'''


def parse(html, **overrides):
    args = dict(ticker="EXAM", source_url="https://www.sec.gov/Archives/example.htm",
                filing_accession="0000123456-26-000001", filing_date="2026-10-28",
                cik=CIK, source_form="10-Q")
    return parse_sec_cover_page_identity(html, **(args | overrides))


@pytest.mark.parametrize("title,expected", [
    ("<span>Comm</span><span>on Shares, par value CHF 0.50 per share</span>", "Common Shares, par value CHF 0.50 per share"),
    ("<span>Com<b>m</b></span>on Shares", "Common Shares"),
    ("<span>Common</span> <span>Shares</span>", "Common Shares"),
    ("Common&#160;<em>Shares</em>", "Common Shares"),
    ("<i>Class</i> A <span>Ord</span>inary Shares", "Class A Ordinary Shares"),
    ("Common Shares", "Common Shares"),
])
def test_preserve_character_data_and_real_whitespace(title, expected):
    result = parse(cover(title))
    assert result.security_title == expected
    assert result.security_type == "ordinary_shares"
    assert result.issuer_type == "foreign_us_reporting"
    assert result.exchange == "NYSE"
    assert result.cik == CIK


@pytest.mark.parametrize("title", [
    "<span>Comm </span><span>on Shares</span>",
    "<span>Common</span><span>Shares</span>",
    "Class A Subordinate Voting Shares",
    "Common Shares with warrants",
    "<span>Pre</span><span>ferred Shares</span>",
    "Common Shares, senior <span>no</span><span>tes</span>",
    "<span>Comm</span><br/><span>on Shares</span>",
    "<span>Comm</span><ix:exclude>on</ix:exclude> Shares",
])
def test_no_invented_whitespace_or_security_type_expansion(title):
    with pytest.raises(ValueError, match="official_security_type_not_supported"):
        parse(cover(title))


def test_domestic_split_preferred_claim_not_accepted_as_common_stock():
    with pytest.raises(ValueError, match="official_security_type_not_supported"):
        parse(cover("Common Stock and <span>Pre</span><span>ferred Stock</span>", domicile="Delaware"))


def test_domestic_common_shares_with_explicit_common_context_still_accepted():
    out = parse(cover("<span>Com</span>mon Shares, $0.10 par value", domicile="Delaware"))
    assert (out.security_type, out.issuer_type) == ("common_stock", "domestic_us")


@pytest.mark.parametrize("overrides,error", [
    ({"cik": "0000000001"}, "official_cover_cik_mismatch"),
    ({"ticker": "OTHER"}, "official_cover_security_not_unique"),
    ({"source_form": "10-K"}, "official_cover_document_type_mismatch"),
])
def test_identity_checks_unchanged(overrides, error):
    with pytest.raises(ValueError, match=error):
        parse(cover("<span>Comm</span>on Shares"), **overrides)


def test_other_entity_listing_not_used():
    with pytest.raises(ValueError, match="official_cover_security_not_unique"):
        parse(cover("<span>Comm</span>on Shares", listing_cik="0000000001"))


def test_duplicate_conflicting_title_not_merged():
    extra = '<ix:nonNumeric name="dei:Security12bTitle" contextRef="listing">Preferred Shares</ix:nonNumeric>'
    with pytest.raises(ValueError, match="official_cover_security_not_unique"):
        parse(cover("<span>Comm</span>on Shares", extra=extra))


@pytest.mark.parametrize("attrs,error", [
    ('continuedAt="part2"', "official_cover_continued_identity_unqualified"),
    ('escape="true"', "official_security_type_not_supported"),
    ('format="dei:unknown"', "official_security_type_not_supported"),
])
def test_no_new_plain_title_interpretation_for_complex_facts(attrs, error):
    with pytest.raises(ValueError, match=error):
        parse(cover("<span>Comm</span>on Shares", title_attrs=attrs))
