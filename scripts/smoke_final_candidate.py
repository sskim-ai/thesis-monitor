#!/usr/bin/env python3
"""Run a small offline smoke set from committed candidate code.

This invokes existing synthetic pytest cases, not a market run, model request,
or launchd operation. Reports and pytest temporary files stay outside the repo.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


CORE_TEST = "tests/test_core_business_facets_wire.py"
B2_TEST = "tests/test_economic_summary_scope.py"
ONE_SHOT_TEST = "tests/test_install_local_one_shot.py"
COMMON_CASES = (
    "tests/test_pass_a_limit_partition.py::test_mixed_a_limit_first",
    "tests/test_pass_a_limit_partition.py::test_all_limited_a_does_not_invent_classifications[True]",
    CORE_TEST + "::test_actual_bridge_records_original_wire_and_replays_same_contract[False]",
    B2_TEST + "::test_frozen_step2_without_new_suffix_keeps_original_prompt_and_schema",
    B2_TEST + "::test_new_step2_owner_opts_into_versioned_economic_reason_and_reads_it_back",
    "tests/test_conditional_scenario_guidance.py::test_new_owned_inputs_propagate_guidance_without_changing_method_operands",
    "tests/test_complete_method_prose.py::test_historical_method_guidance_keeps_original_acceptance_limits",
    "tests/test_complete_method_prose.py::test_reviewed_prechange_validator_only_permits_archived_read",
    "tests/test_p1_followup_archive.py::test_nonstep2_research_guidance_cannot_borrow_dec08_or_dec09_pin",
    "tests/test_source_quality_history_explanation.py::test_display_window_or_seeded_indicator_names_do_not_prove_missing_history",
    "tests/test_regular_summary_v4.py::test_mixed_completion_count_preserves_unknown_and_exhausted_timeout_without_decisions",
)
REGULAR_CASES = COMMON_CASES + (
    CORE_TEST + "::test_one_bad_keyed_subject_keeps_good_peers_and_original_guards"
    "[missing_key-PROVIDER_SCHEMA_FAILURE-missing_required]",
    B2_TEST + "::test_v3_uses_accepted_independent_method_reason_instead_of_historical_denominator_gap",
    ONE_SHOT_TEST + "::test_only_one_attempt_reaches_existing_gate_without_a_substituted_clock[busy]",
    ONE_SHOT_TEST + "::test_execute_rejects_early_late_and_later_year_without_entrypoint[60]",
    "tests/test_regular_summary_v4.py::test_v4_is_prepared_once_for_validate_and_render_with_the_same_details",
)


def git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], check=check,
                          capture_output=True, text=True)


def git_snapshot(repo):
    head, tree = git(repo, "rev-parse", "HEAD", "HEAD^{tree}").stdout.splitlines()
    branch = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    dirty = git(repo, "status", "--porcelain=v1", "--untracked-files=no",
                "--", "app", "scripts", "tests").stdout.splitlines()
    return dict(head=head, tree=tree, branch=branch.stdout.strip() or None,
                dirty_tracked_code=dirty)


def junit_results(path):
    cases = []
    for item in ET.parse(path).iter("testcase"):
        outcome = next((tag for tag in ("error", "failure", "skipped")
                        if item.find(tag) is not None), "passed")
        cases.append(dict(classname=item.get("classname"), name=item.get("name"),
                          outcome=outcome))
    counts = {tag: sum(case["outcome"] == tag for case in cases)
              for tag in ("passed", "failure", "error", "skipped")}
    return dict(total=len(cases), **counts), cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", required=True, choices=("regular", "engine"))
    parser.add_argument("--report-dir", required=True, type=Path,
                        help="Artifact directory outside the candidate repository")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    base = args.report_dir.expanduser().resolve()
    if base == repo or repo in base.parents:
        parser.error("--report-dir must be outside the candidate repository")

    started = datetime.now(timezone.utc)
    report_dir = base / f"smoke-{args.role}-{started:%Y%m%dT%H%M%S%fZ}-{os.getpid()}"
    report_dir.mkdir(parents=True, exist_ok=False)
    cases = REGULAR_CASES if args.role == "regular" else COMMON_CASES
    report_path = report_dir / "result.json"
    log_path, junit_path = report_dir / "pytest.log", report_dir / "junit.xml"
    report = dict(role=args.role, status="NOT_RUN", started_at=started.isoformat(),
                  repository=str(repo), python_executable=sys.executable,
                  python_version=sys.version, selected_cases=list(cases),
                  expected_test_count=len(cases),
                  log=str(log_path), junit=str(junit_path),
                  scope="Offline synthetic tests; no live finance, model or launchd calls")
    exit_code = 2
    try:
        if Path(git(repo, "rev-parse", "--show-toplevel").stdout.strip()).resolve() != repo:
            raise ValueError("script is not at the candidate Git root")
        report["git_before"] = before = git_snapshot(repo)
        required = sorted({"scripts/smoke_final_candidate.py", *(case.split("::", 1)[0] for case in cases)})
        report["required_tracked_files"] = required
        git(repo, "ls-files", "--error-unmatch", "--", *required)
        if before["dirty_tracked_code"]:
            raise ValueError("commit tracked app/scripts/tests changes before running this smoke")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        report["status"] = "RUNNING"
        # Synthetic private runtime files must stay outside any enclosing Git
        # worktree too. Resolve the system temp path for macOS symlink aliases.
        with tempfile.TemporaryDirectory(prefix=f"tm-smoke-{args.role}-",
                dir=Path(tempfile.gettempdir()).resolve()) as temporary:
            basetemp = Path(temporary).resolve() / "pytest-tmp"
            command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                       "--basetemp", str(basetemp), "--junitxml", str(junit_path), *cases]
            report.update(command=command, pytest_basetemp=str(basetemp))
            with log_path.open("w", encoding="utf-8") as log:
                result = subprocess.run(command, cwd=repo, env=env, stdout=log,
                                        stderr=subprocess.STDOUT)
        report["pytest_exit_code"] = result.returncode
        report["git_after"] = after = git_snapshot(repo)
        stable = (before["head"] == after["head"] and before["tree"] == after["tree"]
                  and not after["dirty_tracked_code"])
        report["committed_code_unchanged"] = stable
        counts, outcomes = junit_results(junit_path)
        report["counts"], report["cases"] = counts, outcomes
        passed = (result.returncode == 0 and stable and counts["total"] == len(cases)
                  and counts["passed"] == len(cases))
        report["status"] = "PASS" if passed else "FAIL"
        exit_code = 0 if passed else 1
    except (OSError, ValueError, subprocess.CalledProcessError, ET.ParseError) as exc:
        report["error"] = str(exc)
        if report["status"] != "NOT_RUN":
            report["status"] = "ERROR"
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(dict(status=report["status"], role=args.role,
                              report=str(report_path), counts=report.get("counts")), ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
