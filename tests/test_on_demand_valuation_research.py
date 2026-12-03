import asyncio
from datetime import datetime, timezone
import json

import httpx
import pytest

from app.config import Settings
from app.services import valuation_research_preflight as research
from app.services.public_capture_storage import FileCaptureArchive

SECURITY = {
    "ticker": "123456", "country": "KR", "exchange": "KOSDAQ",
    "canonical_security_id": "KOSDAQ:123456", "company_name": "Example",
    "corp_code": "01234567", "dart_profile_raw_sha256": "a" * 64,
}
APPROVED = dict(approved_subjects=("123456",), purpose="RESEARCH_ONLY",
                maximum_physical=7, retries=0, no_operations=True, enabled=True)
LISTING = dict(code="123456", marketCode="10", marketName="KOSDAQ", name="Example")
DETAIL = dict(return_code=0, stk_cd="123456", stk_nm="Example", per="12.34", pbr="0.85")


def capture(root, replies, **scope):
    request_log = []

    def broker(request):
        api = request.headers.get("api-id", "auth")
        page = request.headers.get("next-key", "")
        request_log.append((api, page))
        if api == "auth":
            return httpx.Response(200, json=dict(
                return_code=0, token="offline-test-token", expires_dt="20990101000000",
            ))
        payload, headers = replies[(api, page)]
        body = json.loads(request.content)
        assert body == ({"mrkt_tp": "10"} if api == "ka10099" else {"stk_cd": "123456"})
        assert request.headers["cont-yn"] == ("Y" if page else "N")
        return httpx.Response(200, json=payload, headers=headers)

    settings = Settings(_env_file=None, kiwoom_app_key="offline-app-key",
                        kiwoom_secret_key="offline-secret-key")
    result = asyncio.run(research.capture_on_demand_research(
        root, run_id="mock-research", security=SECURITY, settings=settings, code_pins={},
        inner=httpx.MockTransport(broker), **(APPROVED | scope),
    ))
    return result, request_log


def listing(*rows, **headers):
    return (dict(return_code=0, list=list(rows)), dict(headers))


def test_unregistered_kosdaq_request_uses_cursor_then_detail_and_sealed_replay(tmp_path):
    root = tmp_path / "capture"
    result, calls = capture(root, {
        ("ka10099", ""): listing(**{"cont-yn": "Y", "next-key": "real-page-2"}),
        ("ka10099", "real-page-2"): listing(LISTING, **{"cont-yn": "Y", "next-key": "unused"}),
        ("ka10001", ""): (DETAIL, {}),
    })
    assert calls == [("auth", ""), ("ka10099", ""), ("ka10099", "real-page-2"), ("ka10001", "")]
    assert result["status"] == "RESEARCH_PER_PBR_CAPTURE_PASS"
    assert result["physical_started"] == 4 and result["remaining"] == 3
    assert [metric["value"] for metric in result["metrics"]] == [12.34, 0.85]
    archive = FileCaptureArchive.open_sealed_read_only(
        root, expected_manifest_sha256=result["archive_manifest_sha256"],
        expected_capture_seal_sha256=result["capture_seal_sha256"],
    )
    replay = research.replay_on_demand_research(archive, "mock-research")
    assert replay == {key: result[key] for key in replay}


def test_no_approval_or_extra_subject_is_rejected_before_creating_storage(tmp_path):
    for index, invalid in enumerate((
        dict(enabled=False), dict(approved_subjects=("123456", "234567")),
        dict(purpose="ACTIVE"), dict(maximum_physical=8), dict(retries=1),
        dict(no_operations=False),
    )):
        root = tmp_path / str(index)
        with pytest.raises(ValueError, match="research_single_subject_scope_required"):
            capture(root, {}, **invalid)
        assert not root.exists()


def test_exact_identity_and_cursor_fail_closed(tmp_path):
    for index, alteration in enumerate((
        dict(marketCode="0", marketName="KOSPI"), dict(name="Other"),
    )):
        result, calls = capture(tmp_path / str(index), {
            ("ka10099", ""): listing(LISTING | alteration),
        })
        assert result["reason"]["code"] == "research_listing_identity_mismatch"
        assert ("ka10001", "") not in calls and not result["metrics"]
    result, calls = capture(tmp_path / "detail", {
        ("ka10099", ""): listing(LISTING),
        ("ka10001", ""): (DETAIL | {"stk_cd": "234567"}, {}),
    })
    assert calls[-1] == ("ka10001", "")
    assert result["reason"]["code"] == "research_detail_identity_mismatch"
    assert not result["metrics"]
    result, calls = capture(tmp_path / "repeat", {
        ("ka10099", ""): listing(**{"cont-yn": "Y", "next-key": "same"}),
        ("ka10099", "same"): listing(**{"cont-yn": "Y", "next-key": "same"}),
    })
    assert result["reason"]["code"] == "research_listing_cursor_invalid"
    assert len(calls) == 3


def test_registered_planner_still_requires_original_intent(monkeypatch):
    monkeypatch.setattr(research, "retained_listing_rows", lambda _: [LISTING])
    kwargs = dict(
        routing_root=None, identities={"123456": SECURITY}, generation_id="registered-test",
        cutoff=datetime(2026, 11, 15, tzinfo=timezone.utc), code_sha="b" * 40,
        provider_config_sha256="c" * 64, enabled=True,
    )
    result = research.prepare_registered_valuation(**kwargs)
    assert result["status"] == "PREFLIGHT_PASS_LIVE_SCOPE_NOT_ISSUED"
    assert result["parent"] is None and result["receipt"]["planned_attempts"] == 7
    with pytest.raises(ValueError, match="valuation_source_live_intent_required"):
        research.prepare_registered_valuation(**kwargs, acquire_current_context=lambda: {
            "intent": None, "intent_generation": "registered-test",
        })


def test_capture_has_only_no_send_research_outputs(tmp_path):
    root = tmp_path / "capture"
    result, _ = capture(root, {
        ("ka10099", ""): listing(LISTING),
        ("ka10001", ""): (DETAIL, {}),
    })
    assert {item.name for item in root.iterdir()} == {
        "archive.json", "capture-seal.json", "captures", "http-ledger.json",
        "manual-collector.lock", "raw", "result.json", "scope-plan.json",
    }
    assert result["scope"] == "RESEARCH_ONLY" and result["delivery"] == "NO_SEND"
    for field in ("active", "production_eligible", "current_price_qualified", "direction_allowed"):
        assert result[field] is False
    assert all("new_buyer_valuation_context_eligible" not in item
               and "holder_valuation_context_eligible" not in item for item in result["metrics"])


def test_native_null_zero_negative_or_missing_is_unavailable(tmp_path):
    cases = [
        ({"per": None, "pbr": "0"}, ("UNAVAILABLE_PROVIDER_FIELD", "UNAVAILABLE_PROVIDER_SENTINEL")),
        ({"per": "-1.0"}, ("UNAVAILABLE_METHOD_BASIS", "UNAVAILABLE_PROVIDER_FIELD")),
    ]
    for index, (fields, expected) in enumerate(cases):
        payload = {**fields, "return_code": 0, "stk_cd": "123456", "stk_nm": "Example"}
        result, _ = capture(tmp_path / str(index), {
            ("ka10099", ""): listing(LISTING),
            ("ka10001", ""): (payload, {}),
        })
        assert result["status"] == "RESEARCH_PER_PBR_PROVIDER_UNAVAILABLE"
        assert tuple(item["state"] for item in result["metrics"]) == expected
        assert all(item["value"] is None and not item["display_eligible"] for item in result["metrics"])
        assert result["metrics"][1]["raw_field_present"] == ("pbr" in fields)
