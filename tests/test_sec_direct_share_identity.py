from datetime import datetime, timezone
from html import escape

import pytest

from app.models.security import SecurityMaster
from app.services.bounded_financial_acquisition import AcquisitionDenied, make_plan
from app.services.current_financial_purpose_intake import source_family
from app.services.official_security_identity_service import parse_sec_cover_page_identity
from app.services.security_identity_service import (
    FOREIGN_US_REPORTING, VERIFIED_DEPOSITARY, VERIFIED_NON_DEPOSITARY, resolve_security_identity,
)
from app.services.unified_snapshot_contract import digest
from app.services.valuation_snapshot_service import _normalize_per_share_value, _resolve_per_share_basis_context


CIK = "0000000042"
CUTOFF = datetime(2026, 10, 31, tzinfo=timezone.utc)


def facts(context, **values):
    return "".join(f'<ix:nonNumeric name="dei:{key}" contextRef="{context}">'
                   f'{escape(value)}</ix:nonNumeric>' for key, value in values.items())


def cover(title, *, jurisdiction="Switzerland", form="10-Q", ticker="ABC", **fields):
    return facts("issuer", EntityCentralIndexKey=CIK, DocumentType=form,
                 EntityRegistrantName="Example Issuer", **(
                     {"EntityIncorporationStateCountryCode": jurisdiction} if jurisdiction else {})) + facts(
        "listing", TradingSymbol=ticker, Security12bTitle=title,
        SecurityExchangeName=fields.get("exchange", "New York Stock Exchange"))


def parse(html, *, cik=CIK, ticker="ABC", form="10-Q"):
    return parse_sec_cover_page_identity(html, ticker=ticker, cik=cik,
        source_url="https://www.sec.gov/Archives/example/primary.htm",
        filing_accession="0000000042-26-000001", filing_date="2026-10-30", source_form=form)


def master(evidence):
    return SecurityMaster(ticker=evidence.ticker, exchange=evidence.exchange, cik=evidence.cik, country="US",
        company_name=evidence.issuer_name, canonical_security_id="NYSE:ABC", canonical_company_id="CIK:"+CIK,
        issuer_type=evidence.issuer_type, security_type=evidence.security_type, share_class=evidence.share_class,
        identity_quality="verified", identity_provider="sec_official_identity", adr_identifier=evidence.adr_identifier)


@pytest.mark.parametrize("title,jurisdiction,form,kind,security_type,share_class", [
    ("Registered Shares, $0.01 par value per share", "Switzerland", "10-Q",
     FOREIGN_US_REPORTING, "ordinary_shares", None),
    ("Class A Common Stock", "Ireland", "10-K", FOREIGN_US_REPORTING, "common_stock", "Class A"),
    ("Class B Ordinary Shares, no par value", "Cayman Islands", "20-F",
     "foreign_private_issuer", "ordinary_shares", "Class B"),
    ("Common Shares", "Canada", "20-F", "foreign_private_issuer", "ordinary_shares", None),
    ("Class A Common Stock", "Delaware", "10-Q", "domestic_us", "common_stock", "Class A"),
    ("Capital stock, par value $.20 per share", None, "10-K", "domestic_us", "common_stock", None),
    ("American Depositary Shares, each representing two Ordinary Shares", "Taiwan", "20-F", "adr", "ads", None),
    ("American Depositary Receipts", None, "20-F", "adr", "ads", None),
])
def test_authentic_cover_distinguishes_reporting_family_and_traded_security(
        title, jurisdiction, form, kind, security_type, share_class):
    evidence = parse(cover(title, jurisdiction=jurisdiction, form=form), form=form)
    assert (evidence.issuer_type, evidence.security_type, evidence.share_class) == (kind, security_type, share_class)
    subject = master(evidence)
    resolved = resolve_security_identity(company_name=subject.company_name, security_master=subject)
    assert resolved["identity_state"] == (VERIFIED_DEPOSITARY if kind == "adr" else VERIFIED_NON_DEPOSITARY)
    plan = make_plan(subject.model_dump(mode="json"), market="us", cutoff=CUTOFF, run_id="isolated",
                     all_subjects_fresh=True, exact_financial_owner=True, maximum_retries_per_request=0)
    is_us_family = kind in {"domestic_us", FOREIGN_US_REPORTING}
    assert source_family(plan) == ("SEC_DOMESTIC" if is_us_family else "SEC_FPI")
    assert {f for f in plan["forms"] if "/" not in f} == ({"10-K", "10-Q"} if is_us_family else {"20-F", "6-K"})


@pytest.mark.parametrize("title", [
    "Registered Preferred Shares", "Preferred Stock", "Preference Shares", "Warrants to purchase Registered Shares",
    "Warrants to buy American Depositary Shares", "Registered Shares and Warrants", "Common Stock Units",
    "Registered Shares, outstanding debt", "Senior Notes", "Certificates Representing Ordinary Shares",
])
def test_title_cannot_promote_a_different_instrument(title):
    with pytest.raises(ValueError, match="official_security_type_not_supported"):
        parse(cover(title))


@pytest.mark.parametrize("jurisdiction,error", [
    (None, "official_security_type_not_supported"),
    ("", "official_security_type_not_supported"),
    ("Delaware", "official_security_type_not_supported"),
    ("unsupported place", "official_cover_incorporation_scope_unqualified"),
])
def test_registered_shares_require_positive_foreign_domicile(jurisdiction, error):
    with pytest.raises(ValueError, match=error):
        parse(cover("Registered Shares", jurisdiction=jurisdiction))


@pytest.mark.parametrize("changed,kwargs,error", [
    ({}, {"cik": "0000000099"}, "official_cover_cik_mismatch"),
    ({}, {"ticker": "OTHER"}, "official_cover_security_not_unique"),
    ({"form": "10-K"}, {}, "official_cover_document_type_mismatch"),
    ({"form": "8-K"}, {"form": "8-K"}, "official_cover_direct_reporting_family_unqualified"),
])
def test_official_cik_symbol_and_form_guards_remain(changed, kwargs, error):
    with pytest.raises(ValueError, match=error):
        parse(cover("Registered Shares", **changed), **kwargs)


def test_conflicting_domicile_even_in_same_context_cannot_supply_authority():
    raw = cover("Registered Shares") + facts("issuer", EntityIncorporationStateCountryCode="Delaware")
    with pytest.raises(ValueError, match="official_cover_incorporation_scope_unqualified"):
        parse(raw)


def test_selects_only_requested_listed_class_and_rejects_competing_same_symbol():
    raw = cover("Class A Registered Shares") + facts("b", TradingSymbol="ABCB",
        Security12bTitle="Class B Registered Shares", SecurityExchangeName="New York Stock Exchange")
    assert parse(raw).share_class == "Class A"
    assert parse(raw, ticker="ABCB").share_class == "Class B"
    with pytest.raises(ValueError, match="official_cover_security_not_unique"):
        parse(raw + facts("duplicate", TradingSymbol="ABC",
            Security12bTitle="Class B Registered Shares", SecurityExchangeName="New York Stock Exchange"))


def test_no_exchange_only_join_for_new_direct_security_type():
    venue = "New York Stock Exchange"
    raw = facts("issuer", EntityCentralIndexKey=CIK, DocumentType="10-Q", EntityRegistrantName="Example",
                EntityIncorporationStateCountryCode="Switzerland")
    raw += facts("symbol", TradingSymbol="ABC", SecurityExchangeName=venue)
    raw += facts("title", Security12bTitle="Registered Shares", SecurityExchangeName=venue)
    with pytest.raises(ValueError, match="official_direct_listing_context_unproven"):
        parse(raw)


@pytest.mark.parametrize("changes", [
    {"identity_provider": "local"}, {"identity_quality": "inferred"},
    {"issuer_type": "other_foreign"}, {"adr_identifier": "ABC"}, {"security_type": "preferred_stock"},
])
def test_only_official_direct_identity_can_enter_the_us_form_financial_route(changes):
    security = master(parse(cover("Registered Shares"))).model_dump(mode="json")
    plan = make_plan(security, market="us", cutoff=CUTOFF, run_id="isolated")
    amended = {**security, **changes}
    with pytest.raises(AcquisitionDenied, match="SECURITY_IDENTITY_UNRESOLVED"):
        make_plan(amended, market="us", cutoff=CUTOFF, run_id="isolated")
    with pytest.raises(ValueError, match="UNSUPPORTED_SOURCE_FAMILY"):
        source_family({**plan, "security": amended, "identity_sha256": digest(amended)})


def test_per_share_basis_does_not_apply_adr_scaling_or_cross_currency_to_direct_shares():
    security = master(parse(cover("Registered Shares")))
    context = _resolve_per_share_basis_context(None, security, price_currency="USD", financial_currency="USD")
    direct = _normalize_per_share_value(2.0, value_currency="USD", security_basis="ordinary_share", context=context)
    foreign = _normalize_per_share_value(2.0, value_currency="CHF", security_basis="ordinary_share", context=context)
    assert direct.value == 2 and direct.status == "directly_comparable" and direct.ratio_used is None
    assert foreign.value is None and foreign.status == "currency_mismatch"


@pytest.mark.parametrize("title,share_class", [
    ("Common Stock", None),
    ("Class A Common Stock, $0.001 par value", "Class A"),
    ("Class B Capital Stock, par value $.20 per share", "Class B"),
    ("Common Stock, no par value", None),
    ("  Class A\n Common Stock,\t par value USD 0.01 per share  ", "Class A"),
])
def test_foreign_common_stock_title_accepts_complete_class_and_par_value(title, share_class):
    evidence = parse(cover(title, jurisdiction="Ireland"))
    assert (evidence.issuer_type, evidence.security_type, evidence.share_class) == (
        FOREIGN_US_REPORTING, "common_stock", share_class)
    assert evidence.adr_identifier is None and evidence.adr_ratio is None


@pytest.mark.parametrize("form,jurisdiction", [("10-Q", "Ireland"), ("20-F", "Canada")])
@pytest.mark.parametrize("title", [
    "Subscription Receipts for Class A Common Stock",
    "Depositary Receipts for Common Stock",
    "Certificates Representing Common Stock",
    "Common Stock Subscription Receipts",
    "Class A Capital Stock Certificates",
])
def test_foreign_stock_substring_never_promotes_another_instrument(title, form, jurisdiction):
    with pytest.raises(ValueError, match="^official_security_type_not_supported$"):
        parse(cover(title, jurisdiction=jurisdiction, form=form), form=form)


@pytest.mark.parametrize("form,jurisdiction", [("10-Q", "Ireland"), ("20-F", "Canada")])
def test_foreign_common_stock_requires_same_listing_context(form, jurisdiction):
    venue = "New York Stock Exchange"
    raw = facts("issuer", EntityCentralIndexKey=CIK, DocumentType=form,
                EntityRegistrantName="Example", EntityIncorporationStateCountryCode=jurisdiction)
    raw += facts("symbol", TradingSymbol="ABC", SecurityExchangeName=venue)
    raw += facts("title", Security12bTitle="Class A Common Stock", SecurityExchangeName=venue)
    with pytest.raises(ValueError, match="^official_direct_listing_context_unproven$"):
        parse(raw, form=form)


@pytest.mark.parametrize("field,valid,conflicting", [
    ("TradingSymbol", "ABC", "OTHER"),
    ("Security12bTitle", "Class A Common Stock", "Subscription Receipts for Class A Common Stock"),
    ("SecurityExchangeName", "New York Stock Exchange", "Nasdaq"),
])
@pytest.mark.parametrize("conflict_first", [False, True])
def test_foreign_listing_conflict_cannot_be_overwritten(field, valid, conflicting, conflict_first):
    raw = facts("issuer", EntityCentralIndexKey=CIK, DocumentType="10-Q",
                EntityRegistrantName="Example", EntityIncorporationStateCountryCode="Ireland")
    listing = dict(TradingSymbol="ABC", Security12bTitle="Class A Common Stock",
                   SecurityExchangeName="New York Stock Exchange")
    listing[field] = conflicting if conflict_first else valid
    raw += facts("listing", **listing)
    raw += facts("listing", **{field: valid if conflict_first else conflicting})
    # A later identical copy must not clear the earlier conflict.
    raw += facts("listing", **{field: valid})
    with pytest.raises(ValueError, match="^official_direct_listing_context_unproven$"):
        parse(raw)


def test_foreign_listing_identical_fact_repetition_and_unrelated_class_remain_eligible():
    raw = cover("Class A Common Stock", jurisdiction="Ireland")
    raw += facts("listing", TradingSymbol="ABC", Security12bTitle="Class A Common Stock",
                 SecurityExchangeName="New York Stock Exchange")
    raw += facts("another", TradingSymbol="XYZ", Security12bTitle="Class B Common Stock",
                 SecurityExchangeName="Nasdaq")
    evidence = parse(raw)
    assert (evidence.ticker, evidence.share_class, evidence.issuer_type) == (
        "ABC", "Class A", FOREIGN_US_REPORTING)


@pytest.mark.parametrize("clean_first", [False, True])
def test_foreign_listing_tuple_deduplication_keeps_a_conflicting_context(clean_first):
    bad = cover("Subscription Receipts for Class A Common Stock", jurisdiction="Ireland")
    bad += facts("listing", Security12bTitle="Class A Common Stock")
    clean = facts("copy", TradingSymbol="ABC", Security12bTitle="Class A Common Stock",
                  SecurityExchangeName="New York Stock Exchange")
    raw = clean + bad if clean_first else bad + clean
    with pytest.raises(ValueError, match="^official_direct_listing_context_unproven$"):
        parse(raw)
