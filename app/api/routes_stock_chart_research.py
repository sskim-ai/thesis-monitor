"""Opt-in Action ingress for externally supplied, reference-only chart research."""

from functools import partial
import os
from pathlib import Path
import re
from typing import Annotated, Literal
from zipfile import BadZipFile

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from app.action_schema import STOCK_CHART_RESEARCH_PATH
from app.api.security import require_action_api_key
from app.database import get_session
from app.services.research_artifact_budget import plain_path
from app.services.stock_chart_company_research import prepare_from_receipt
from app.services.stock_chart_handoff import (
    Handoff, MAX_BYTES, accept_handoff, decode_stock_chart_export, load_handoff_receipt,
    security_master_lookup,
)

NO_STORE = {"Cache-Control": "no-store"}
CONFLICTS = {
    "stock_chart_handoff_conflict", "security_master_identity_conflict",
    "security_master_receipt_conflict", "unverified_thesis_security_id",
}
RESEARCH_INPUT_ERRORS = {
    "invalid_stock_chart_receipt_name", "research_artifact_unsafe_path",
    "invalid_stock_chart_receipt_file", "company_reference_after_analysis",
    "stock_chart_generated_after_research_cutoff", "company_evidence_after_research_cutoff",
    "research_cutoff_requires_timezone",
}
INVALID_COMPANY_ARCHIVE = {
    "sealed_zip_bytes_mismatch", "sealed_input_bytes_mismatch",
    "original_bytes_to_view_provenance_mismatch", "original_financial_fields_mismatch",
    "original_technical_or_scope_mismatch",
}


class IntakeReceipt(BaseModel):
    accepted: Literal[True] = True
    intake_status: Literal["STORED", "ALREADY_STORED"]
    technical_context_status: Literal["RESEARCH_REFERENCE_ONLY"] = "RESEARCH_REFERENCE_ONLY"
    identity_status: Literal["IDENTITY_PENDING", "RESOLVED"]
    receipt_reference: str
    monitoring_registration: Literal["UNCHANGED"] = "UNCHANGED"
    model_executed: Literal[False] = False
    NO_SEND: Literal[True] = True


class ResearchInputStatus(BaseModel):
    receipt_reference: str
    state: Literal["COMPANY_EVIDENCE_UNAVAILABLE", "COMPANY_RESEARCH_INPUT_READY"]
    ticker: str
    market: Literal["KR", "US"]
    currency: Literal["KRW", "USD"]
    chart_bar_as_of_label: str
    company_evidence_as_of: str | None
    analysis_as_of: str
    technical_evidence_count: int
    identity_status: Literal["IDENTITY_PENDING", "RESOLVED"]
    research_prompt_bytes: int | None
    decision: None = None
    model_executed: Literal[False] = False
    Strict_NATIVE_STAGE_READY: Literal[False] = False
    NO_SEND: Literal[True] = True


def _reject(status_code, reason):
    return HTTPException(status_code, detail={
        "accepted": False, "intake_status": "REJECTED", "reason": reason,
    }, headers=NO_STORE)


def _request_schema():
    pointer = STOCK_CHART_RESEARCH_PATH.replace("/", "~1")
    root = f"#/paths/{pointer}/post/requestBody/content/application~1json/schema"
    chart = Handoff.model_json_schema(ref_template=root + "/$defs/{model}")
    definitions = chart.pop("$defs")
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": {
        "type": "object",
        "$defs": {**definitions, "StockChartHandoff": chart},
        "anyOf": [
            {"$ref": root + "/$defs/StockChartHandoff"},
            {"type": "object", "additionalProperties": False, "required": ["status", "handoff"],
             "properties": {"status": {"type": "string", "const": "OK"},
                            "handoff": {"$ref": root + "/$defs/StockChartHandoff"}}},
        ],
    }}}}}


async def _read_export(request: Request):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise _reject(415, "json_content_type_required")
    raw = bytearray()
    async for chunk in request.stream():
        if len(chunk) > MAX_BYTES - len(raw):
            raise _reject(413, "stock_chart_handoff_too_large")
        raw.extend(chunk)
    return decode_stock_chart_export(raw)


def stock_chart_research_router(
    directory: Path, *, archive: Path | None = None, archive_sha: str | None = None,
) -> APIRouter:
    if not directory.is_absolute():
        raise ValueError("stock_chart_absolute_research_directory_required")
    directory = plain_path(directory)
    if not directory.is_dir():
        raise ValueError("stock_chart_private_research_directory_required")
    custody = directory.stat()
    if custody.st_uid != os.getuid() or custody.st_mode & 0o077:
        raise ValueError("stock_chart_private_research_directory_required")
    if (archive, archive_sha) != (None, None):
        if archive is None or not archive.is_absolute() or not re.fullmatch(r"[0-9a-f]{64}", archive_sha or ""):
            raise ValueError("stock_chart_pinned_company_archive_required")
        archive = plain_path(archive)
        if not archive.is_file():
            raise ValueError("stock_chart_company_archive_unavailable")
    router = APIRouter(dependencies=[Depends(require_action_api_key)])

    @router.post(STOCK_CHART_RESEARCH_PATH, operation_id="acceptStockChartResearch",
                 response_model=IntakeReceipt, openapi_extra=_request_schema())
    async def submit(request: Request, response: Response, session: Annotated[Session, Depends(get_session)]):
        try:
            payload = await _read_export(request)
            saved = await run_in_threadpool(
                accept_handoff, payload, artifact_dir=directory, lookup=partial(security_master_lookup, session),
            )
        except (ValueError, RecursionError) as error:
            code = str(error)
            if code in CONFLICTS:
                raise _reject(409, code) from None
            if code == "stock_chart_handoff_too_large":
                raise _reject(413, code) from None
            if code == "research_artifact_unsafe_path":
                raise _reject(503, "stock_chart_receipt_unavailable") from None
            raise _reject(422, "invalid_stock_chart_handoff") from None
        except (OSError, SQLAlchemyError):
            raise _reject(503, "stock_chart_receipt_unavailable") from None
        response.headers.update(NO_STORE)
        return IntakeReceipt(intake_status=saved["status"], identity_status=saved["identity"]["status"],
                             receipt_reference=saved["artifact"])

    @router.get(STOCK_CHART_RESEARCH_PATH, operation_id="getStockChartCompanyResearchInput",
                response_model=ResearchInputStatus)
    def research_status(
        response: Response,
        session: Annotated[Session, Depends(get_session)],
        receipt_reference: Annotated[str, Query(max_length=160)],
        analysis_as_of: Annotated[str, Query(max_length=64)],
    ):
        try:
            record = load_handoff_receipt(receipt_reference, artifact_dir=directory)
        except FileNotFoundError:
            raise _reject(404, "stock_chart_receipt_not_found") from None
        except ValueError as error:
            if str(error) in RESEARCH_INPUT_ERRORS:
                raise _reject(422, str(error)) from None
            raise _reject(503, "stock_chart_receipt_unavailable") from None
        except OSError:
            raise _reject(503, "stock_chart_receipt_unavailable") from None
        instrument = record["handoff"]["instrument"]
        try:
            result = prepare_from_receipt(
                record, receipt=receipt_reference, ticker=instrument["symbol"], market=instrument["market"],
                analysis_as_of=analysis_as_of, archive=archive, archive_sha=archive_sha,
                lookup=partial(security_master_lookup, session), allow_unavailable_subject=True,
            )
        except ValueError as error:
            code = str(error)
            if code in CONFLICTS:
                raise _reject(409, code) from None
            if code in INVALID_COMPANY_ARCHIVE:
                raise _reject(503, "company_research_input_unavailable") from None
            if code in RESEARCH_INPUT_ERRORS:
                raise _reject(422, code) from None
            raise _reject(422, "company_research_input_rejected") from None
        except (OSError, KeyError, BadZipFile, SQLAlchemyError):
            raise _reject(503, "company_research_input_unavailable") from None
        chart = result["external_technical_reference"]
        response.headers.update(NO_STORE)
        return ResearchInputStatus(
            receipt_reference=receipt_reference, state=result["state"], ticker=result["ticker"],
            market=instrument["market"], currency=instrument["currency"],
            chart_bar_as_of_label=chart["source"]["bar_as_of_label"],
            company_evidence_as_of=result["company_evidence_as_of"], analysis_as_of=result["analysis_as_of"],
            technical_evidence_count=len(chart["evidence_ids"]), identity_status=chart["identity"]["status"],
            research_prompt_bytes=result.get("research_prompt_bytes"),
        )

    return router
