"""Run or independently re-read one explicitly approved Kiwoom research capture."""
import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from app.config import get_settings
from app.providers.opendart_corp_codes import _parse_corp_code_zip
from app.services.kiwoom_global_lane import configured_lane
from app.services.public_capture_storage import FileCaptureArchive
from app.services.stock_chart_kr_research import _EXCHANGES, _identity_capture
from app.services.valuation_research_preflight import (
    capture_on_demand_research, replay_on_demand_research,
)
from app.services.vnext_research_store import digest, encoded

_CODE_ROOT = Path(__file__).resolve().parents[1]
_CODE_FILES = (
    "app/providers/kiwoom_rest_client.py",
    "app/services/kiwoom_global_lane.py",
    "app/services/provider_native_valuation_acquisition.py",
    "app/services/provider_native_valuation_snapshot.py",
    "app/services/public_capture_storage.py",
    "app/services/valuation_research_preflight.py",
    "app/services/vnext_legacy_reuse.py",
    "app/services/vnext_public_capture.py",
    "scripts/valuation_research_one_shot.py",
)


def exact_issuer(args):
    archive = FileCaptureArchive.open_sealed_read_only(
        args.identity_archive, expected_manifest_sha256=args.identity_manifest_sha,
        expected_capture_seal_sha256=args.identity_seal_sha,
    )
    if archive.identities() != [{"ticker": args.ticker}]:
        raise ValueError("research_dart_archive_subject_mismatch")
    cutoff = datetime.now(timezone.utc)
    raw, _ = _identity_capture(archive, args.identity_run, "/api/corpCode.xml", {}, cutoff)
    matches = [item for item in _parse_corp_code_zip(raw) if item.stock_code == args.ticker]
    if len(matches) != 1 or matches[0].corp_code != args.corp_code:
        raise ValueError("research_dart_map_identity_mismatch")
    raw, receipt = _identity_capture(
        archive, args.identity_run, "/api/company.json", {"corp_code": args.corp_code}, cutoff,
    )
    profile = json.loads(raw)
    if (profile.get("status") != "000" or profile.get("stock_code") != args.ticker
            or profile.get("corp_code") != args.corp_code
            or _EXCHANGES.get(profile.get("corp_cls")) != args.exchange):
        raise ValueError("research_dart_profile_identity_mismatch")
    return dict(ticker=args.ticker, country="KR", exchange=args.exchange,
                canonical_security_id=f"{args.exchange}:{args.ticker}",
                company_name=profile.get("stock_name"), corp_code=args.corp_code,
                dart_profile_raw_sha256=receipt["raw_sha256"],
                dart_captured_at=receipt["captured_at"])


def open_capture(args):
    archive = FileCaptureArchive.open_sealed_read_only(
        args.output, expected_manifest_sha256=args.manifest_sha,
        expected_capture_seal_sha256=args.seal_sha,
    )
    return replay_on_demand_research(archive, args.run_id)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    capture, replay = [sub.add_parser(name) for name in ("capture", "replay")]
    for command in (capture, replay):
        command.add_argument("--output", type=Path, required=True)
        command.add_argument("--run-id", required=True)
    for field in ("ticker", "exchange", "corp-code", "identity-run", "identity-manifest-sha",
                  "identity-seal-sha"):
        capture.add_argument("--" + field, required=True)
    capture.add_argument("--identity-archive", type=Path, required=True)
    capture.add_argument("--approved-physical", type=int, required=True)
    capture.add_argument("--approved-retries", type=int, required=True)
    capture.add_argument("--lane-start-sequence", type=int, required=True)
    capture.add_argument("--execute-approved-research-only", action="store_true", required=True)
    capture.add_argument("--same-account-idle-confirmed", action="store_true", required=True)
    replay.add_argument("--manifest-sha", required=True)
    replay.add_argument("--seal-sha", required=True)
    args = parser.parse_args()
    if args.command == "capture":
        security = exact_issuer(args)
        os.environ["KIWOOM_GLOBAL_LANE_REQUIRED"] = "1"
        settings = get_settings()
        if not settings.kiwoom_app_key or not settings.kiwoom_secret_key:
            raise ValueError("research_existing_kiwoom_credentials_unavailable")
        pins = {str(_CODE_ROOT / file): digest((_CODE_ROOT / file).read_bytes()) for file in _CODE_FILES}
        result = asyncio.run(capture_on_demand_research(
            args.output, run_id=args.run_id, security=security, settings=settings, code_pins=pins,
            approved_subjects=(args.ticker,), purpose="RESEARCH_ONLY", no_operations=True,
            maximum_physical=args.approved_physical, retries=args.approved_retries,
            enabled=args.execute_approved_research_only, lane=configured_lane(),
            lane_start_sequence=args.lane_start_sequence,
        ))
    else:
        result = open_capture(args)
    print(encoded(result).decode())


if __name__ == "__main__":
    main()
