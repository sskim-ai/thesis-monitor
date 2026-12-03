"""Opt-in, dated BLIND/ADJ research using the existing Codex CLI and validators."""

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from pydantic import ValidationError

from app.services.dated_research_model import (
    OUTPUT_LIMIT, build_prompt, digest, encoded, render_no_send, validate_output,
)
from app.services.stock_chart_handoff import load_handoff_receipt
from app.services.unified_run_artifacts import durable_bytes, durable_json
from app.services.vnext_execution_profile import SOL_HIGH_V1
from app.services.vnext_research_store import plain
from scripts.dated_economic_model import check_launcher_state, command

STAGES = ("BLIND", "ADJUDICATION")
PROFILE = SOL_HIGH_V1
INTERNAL_USAGE = "UNOBSERVABLE_CLI_INTERNAL"


@dataclass(frozen=True)
class PreparedResearch:
    view: dict
    binding: dict
    receipt: dict | None
    as_of: str
    prompt: bytes
    schema: dict
    catalog: dict
    personal_context: dict | None = None


@dataclass(frozen=True)
class EffectiveBlind:
    raw: bytes
    response: dict
    lineage: dict


def prepare_bound_input(view, binding, *, receipt=None, as_of=None, personal_context=None):
    if (view["NO_SEND"] is not True or view["STRICT_NATIVE_STAGE_READY"] is not False
            or view["ECONOMIC_REASONING_INPUT_READY"] is not True
            or binding["research_view_sha256"] != digest(encoded(view))):
        raise ValueError("research_input_subject_readiness_or_binding_mismatch")
    if receipt is None:
        if as_of is not None and as_of != view["as_of"]:
            raise ValueError("unbound_research_cutoff")
        args = {}
    else:
        args = dict(stock_chart_receipt=receipt, analysis_as_of=as_of)
    prompt, schema, catalog = build_prompt(view, binding, stage="BLIND", **args)
    return PreparedResearch(view, binding, receipt, schema["properties"]["as_of"]["const"], prompt, schema, catalog,
                            personal_context)


def prepare_input(source, *, source_sha256, prompt_sha256, receipt_dir, receipt_name, ticker, as_of):
    raw = plain(source).read_bytes()
    if digest(raw) != source_sha256:
        raise ValueError("research_input_file_sha_mismatch")
    row = json.loads(raw)
    view, binding = row["research_view"], row["source_binding"]
    if view["ticker"] != ticker:
        raise ValueError("research_input_subject_readiness_or_binding_mismatch")
    receipt = load_handoff_receipt(receipt_name, artifact_dir=receipt_dir)
    prepared = prepare_bound_input(view, binding, receipt=receipt, as_of=as_of)
    if (digest(prepared.prompt) != prompt_sha256 or prepared.prompt != row["prompt"].encode()
            or prepared.schema != row["output_schema"]):
        raise ValueError("sealed_blind_input_or_schema_mismatch")
    return prepared


def public_usage(events):
    allowed_items = {"agent_message", "reasoning"}
    counters = {"input_tokens", "cached_input_tokens", "output_tokens",
                "reasoning_output_tokens", "total_tokens"}
    seen = []
    started = completed = 0
    with events.open("rb") as source:
        for line in source:
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError("malformed_native_event")
            event_type = event.get("type", "")
            if event_type.startswith("item."):
                item = event.get("item")
                if not isinstance(item, dict) or item.get("type") not in allowed_items:
                    raise ValueError("unexpected_tool_activity")
            if event_type == "turn.started":
                started += 1
            if event_type == "turn.completed":
                completed += 1
            usage = event.get("usage")
            if isinstance(usage, dict):
                tokens = {k: v for k, v in usage.items() if k in counters and type(v) is int and v >= 0}
                if tokens:
                    seen.append(tokens)
    if started != 1 or completed != 1:
        raise ValueError("one_completed_native_turn_required")
    return seen


def invoke_native(directory, binary, prompt, schema, receipt):
    from scripts.research_execution_request import research_shared_lease_fds

    receipt["launcher_state"] = check_launcher_state()
    input_dir = directory / "input"
    input_dir.mkdir(mode=0o700)
    schema_file = input_dir / "schema.json"
    durable_bytes(input_dir / "prompt.txt", prompt, exclusive=True)
    durable_bytes(schema_file, encoded(schema), exclusive=True)
    output = directory / "response.json"
    argv = command(binary, root=input_dir, schema=schema_file, output=output)
    env = dict(HOME=str(Path.home()), PATH="/usr/bin:/bin", TMPDIR="/private/tmp",
               CODEX_HOME=str(Path.home() / ".codex"), CODEX_DISABLE_REMOTE_CONTROL="1", RUST_LOG="off")
    events_path = directory / "events.jsonl"
    with events_path.open("xb") as stdout, (directory / "stderr.txt").open("xb") as stderr:
        proc = subprocess.Popen(argv, cwd=input_dir, env=env, stdin=subprocess.PIPE,
                                stdout=stdout, stderr=stderr, start_new_session=True,
                                pass_fds=research_shared_lease_fds())
        receipt["wrapper_invocations"] = 1
        with proc:
            try:
                proc.communicate(prompt, timeout=PROFILE.timeout_seconds)
            except BaseException:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                raise
    receipt["cli_returncode"] = proc.returncode
    if proc.returncode != 0:
        raise ValueError("native_CLI_process_nonzero")
    receipt["observed_token_usage_events"] = public_usage(events_path)
    if not output.is_file() or output.is_symlink():
        raise ValueError("native_CLI_output_missing")
    if output.stat().st_size > OUTPUT_LIMIT:
        raise ValueError("output_exceeds_128KiB")
    return output.read_bytes()


def run_stages(prepared, *, destination, binary, invoke=invoke_native, effective_blind=None):
    root = plain(destination)
    root.mkdir(mode=0o700, exist_ok=False)
    final = {"ticker": prepared.view["ticker"], "as_of": prepared.as_of, "NO_SEND": True,
             "model_profile": PROFILE.model_request(), "provider_attempts": INTERNAL_USAGE,
             "credit_usage": "NOT_IN_CLI_RECEIPT", "retry": 0, "stages": []}
    prior = None
    binding = prepared.binding
    stages = STAGES
    if effective_blind is not None:
        if (type(effective_blind) is not EffectiveBlind
                or digest(effective_blind.raw) != effective_blind.lineage["derived_sha"]
                or json.loads(effective_blind.raw) != effective_blind.response
                or effective_blind.lineage["validator_verdict"] != "EFFECTIVE_BLIND_PASS"):
            raise ValueError("invalid_effective_blind")
        prior = effective_blind.response
        binding = dict(prepared.binding, citation_recovery=effective_blind.lineage)
        durable_bytes(root / "effective_blind.json", effective_blind.raw, exclusive=True)
        durable_json(root / "citation_recovery.json", effective_blind.lineage, exclusive=True)
        final["stages"].append(dict(stage="BLIND", accepted=True, raw_accepted=False,
            wrapper_invocations=0, response_sha256=effective_blind.lineage["derived_sha"],
            acceptance_status="RECONSTRUCTED_EFFECTIVE_BLIND"))
        stages = ("ADJUDICATION",)
    for stage in stages:
        directory = root / stage
        directory.mkdir(mode=0o700, exist_ok=False)
        receipt = dict(stage=stage, wrapper_invocations=0, accepted=False)
        began = time.monotonic()
        try:
            prompt, schema, catalog = prepared.prompt, prepared.schema, prepared.catalog
            context = prepared.personal_context if stage == "ADJUDICATION" else None
            if prior is not None:
                args = (dict(stock_chart_receipt=prepared.receipt, analysis_as_of=prepared.as_of)
                        if prepared.receipt is not None else {})
                if context is not None:
                    args["personal_context"] = context
                prompt, schema, catalog = build_prompt(prepared.view, binding, stage=stage, prior=prior,
                                                       **args)
            receipt.update(prompt_sha256=digest(prompt), schema_sha256=digest(encoded(schema)))
            raw = invoke(directory, binary, prompt, schema, receipt)
            receipt.update(response_sha256=digest(raw), response_bytes=len(raw))
            context_args = {} if context is None else dict(personal_context=context, prior=prior)
            prior = validate_output(raw, view=prepared.view, binding=binding, stage=stage,
                                    catalog=catalog, **context_args)
            durable_json(directory / "accepted.json", prior, exclusive=True)
            message = render_no_send(prior, **({} if context is None else dict(personal_context=context)))
            durable_bytes(directory / "NO-SEND.md", message.encode(), exclusive=True)
            receipt.update(accepted=True, acceptance_status="ORIGINAL_SCHEMA_AND_CITATIONS_PASS")
        except ValidationError as exc:
            first = exc.errors(include_input=False, include_context=False, include_url=False)[0]
            receipt.update(failure="original_schema_validation_error", first_field=first["loc"],
                           first_error_type=first["type"])
        except subprocess.TimeoutExpired:
            receipt["failure"] = "native_CLI_timeout_no_retry"
        except ValueError as exc:
            receipt["failure"] = str(exc).splitlines()[0][:180]
        except OSError as exc:
            receipt["failure"] = type(exc).__name__
        finally:
            receipt["elapsed_seconds"] = round(time.monotonic() - began, 3)
            final["stages"].append(receipt)
            durable_json(directory / "result.json", receipt, exclusive=True)
        if not receipt["accepted"]:
            break
    final["model_executed"] = any(r["wrapper_invocations"] for r in final["stages"])
    final["model_accepted_stages"] = [r["stage"] for r in final["stages"] if r["accepted"]]
    final["model_accepted"] = final["model_accepted_stages"] == list(STAGES)
    durable_json(root / "RESULT.json", final, exclusive=True)
    return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--source-sha256", required=True)
    parser.add_argument("--prompt-sha256", required=True)
    parser.add_argument("--receipt-dir", type=Path, required=True)
    parser.add_argument("--receipt-name", required=True)
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--execute-approved", action="store_true")
    parser.add_argument("--accept-unobservable-provider-attempts-and-credits", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    binary = args.binary.resolve(strict=True)
    if digest(binary.read_bytes()) != args.binary_sha256 or not os.access(binary, os.X_OK):
        raise ValueError("approved_CLI_executable_drift")
    if args.execute_approved and (not args.accept_unobservable_provider_attempts_and_credits or args.out is None):
        raise ValueError("explicit_approval_of_native_cost_uncertainty_required")
    prepared = prepare_input(
        args.source, source_sha256=args.source_sha256, prompt_sha256=args.prompt_sha256,
        receipt_dir=args.receipt_dir, receipt_name=args.receipt_name, ticker=args.ticker, as_of=args.as_of,
    )
    if args.execute_approved:
        row = run_stages(prepared, destination=args.out, binary=binary)
    else:
        row = dict(status="OFFLINE_BINDING_READY", requested_contexts=list(STAGES), wrapper_invocations=0,
                   prompt_bytes=len(prepared.prompt), prompt_sha256=digest(prepared.prompt),
                   schema_sha256=digest(encoded(prepared.schema)), NO_SEND=True,
                   model_profile=PROFILE.model_request(), provider_attempts=INTERNAL_USAGE,
                   reference_count=len(prepared.catalog["refs"]), numeric_fact_count=len(prepared.catalog["numeric_facts"]))
    print(json.dumps(row, ensure_ascii=False))
    return 0 if not args.execute_approved or row["model_accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
