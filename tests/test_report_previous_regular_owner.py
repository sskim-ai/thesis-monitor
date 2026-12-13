"""Report-only prior lookup must not invent an accepted comparison."""

from datetime import date, datetime, timezone
import json
from types import SimpleNamespace

import pytest

from app.services import investor_report_data, market_session, preopen_base, preopen_roster
from app.services.investor_report_integration import previous_regular_context


@pytest.mark.parametrize("mode", ("verified", "partial", "backfill", "child_drift", "identity_drift"))
def test_previous_regular_uses_verified_exact_prior_and_matches_identity(tmp_path, monkeypatch, mode):
    end = date(2026, 12, 10)
    finished = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    original = dict(status="RENDER_VERIFIED_NO_SEND", child_binding={"include_summary": True},
                    messages=[], messages_sha256="m", stage_receipts=[], normal_messages_sent=False,
                    failure_notifications_sent=False)
    (tmp_path / "terminal.json").write_text(json.dumps(
        original if mode != "child_drift" else {**original, "messages_sha256": "changed"}))
    lookup = SimpleNamespace(selected_kind="REGULAR_BACKFILL" if mode == "backfill" else "REGULAR",
        selected_status="PARTIAL" if mode == "partial" else "COMPLETE", session=end, completed_at=finished,
        terminal=original, consumer_dir=tmp_path, snapshot_pin="snapshot", source_snapshot=lambda: {},
        messages=(), generation_id="previous-consumer", source_generation_id="previous-source", messages_sha256="m")
    observed = []

    def read(root, market, previous, *, allow_reference, as_of):
        observed.append((root, market, previous, allow_reference, as_of))
        return lookup

    monkeypatch.setattr(market_session, "preceding_exchange_session_date",
                        lambda exchange, completed: end if exchange == "XKRX" and completed > end else None)
    monkeypatch.setattr(preopen_base, "read_preopen_base", read)
    monkeypatch.setattr(preopen_roster, "roster_projection", lambda *_: {
        "rows": [{"ticker": "005930", "preopen": {"security": {"canonical_security_id": "SEC:KR:A"}}}]
    })
    monkeypatch.setattr(investor_report_data, "build_report_document", lambda *_a, **_k: {
        "stocks": [{"ticker": "005930", "security_id": "WRONG" if mode == "identity_drift" else "SEC:KR:A",
                    "status": "COMPLETE"}]
    })
    value = previous_regular_context(tmp_path, market="kr", completed="2026-12-11",
                                     cutoff="2026-12-11T07:03:00+00:00")
    assert observed == [(tmp_path, "kr", end, False, datetime(2026, 12, 11, 7, 3, tzinfo=timezone.utc))]
    assert ("previous_regular_document" in value) == (mode == "verified")
    assert value["previous_lookup"]["status"] == (
        "VERIFIED_EXACT_PREVIOUS_REGULAR" if mode == "verified" else "UNAVAILABLE")
