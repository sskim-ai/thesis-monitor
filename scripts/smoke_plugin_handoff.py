#!/usr/bin/env python3
"""Run the committed plugin intake smoke; no live collection or research."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


CASES = (
    "tests/test_research_job_discovery.py",
    "tests/test_stock_chart_transfer.py",
    "tests/test_large_stock_research_transport.py",
    "tests/test_plugin_handoff_mcp.py",
    "tests/test_stock_chart_research_mcp.py::test_stdio_preserves_synthetic_wire_wrapper_and_canonical_reference",
    "tests/test_stock_chart_research_mcp.py::test_stdio_rejects_malformed_overlimit_and_unsafe_reference",
    "tests/test_standing_queue_cutoff.py::test_plan_does_not_enqueue_and_latest_freezes_only_after_lease",
)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def snapshot(repo):
    head, tree = git(repo, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    dirty = git(repo, "status", "--porcelain=v1", "--untracked-files=no",
                "--", "app", "scripts", "tests", "docs").splitlines()
    return {"head": head, "tree": tree, "dirty_tracked": dirty}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir", required=True, type=Path)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    output = args.report_dir.expanduser().resolve()
    if output == repo or repo in output.parents or output.exists():
        parser.error("report-dir must be a new directory outside the candidate repository")
    output.mkdir(parents=True)
    report = {"status": "NOT_RUN", "started_at": datetime.now(timezone.utc).isoformat(),
              "scope": "OFFLINE_SYNTHETIC_PLUGIN_INTAKE", "cases": list(CASES),
              "python": sys.version, "python_executable": sys.executable,
              "financial_calls": 0, "model_calls": 0, "NO_SEND": True}
    code = 2
    try:
        if Path(git(repo, "rev-parse", "--show-toplevel")).resolve() != repo:
            raise ValueError("candidate_git_root_mismatch")
        before = snapshot(repo)
        report["git_before"] = before
        if before["dirty_tracked"]:
            raise ValueError("commit_candidate_before_smoke")
        git(repo, "ls-files", "--error-unmatch", "--", "scripts/smoke_plugin_handoff.py",
            *sorted({item.split("::")[0] for item in CASES}))
        with tempfile.TemporaryDirectory(prefix="tm-plugin-smoke-") as temporary:
            command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                       "--basetemp", str(Path(temporary).resolve() / "pytest"),
                       "--junitxml", str(output / "junit.xml"), *CASES]
            with (output / "pytest.log").open("w", encoding="utf-8") as log:
                completed = subprocess.run(command, cwd=repo, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
                                           stdout=log, stderr=subprocess.STDOUT, check=False)
        counts = {key: 0 for key in ("passed", "failure", "error", "skipped")}
        for item in ET.parse(output / "junit.xml").iter("testcase"):
            outcome = next((key for key in ("failure", "error", "skipped") if item.find(key) is not None), "passed")
            counts[outcome] += 1
        counts["total"] = sum(counts.values())
        after = snapshot(repo)
        report.update(git_after=after, counts=counts, pytest_exit_code=completed.returncode,
                      committed_code_unchanged=before == after)
        passed = (completed.returncode == 0 and before == after and counts["total"] > 0
                  and counts["passed"] == counts["total"])
        report["status"] = "PASS" if passed else "FAIL"
        code = 0 if passed else 1
    except (OSError, ValueError, subprocess.CalledProcessError, ET.ParseError) as error:
        report.update(status="ERROR", error=str(error))
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        (output / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"status": report["status"], "report": str(output / "result.json"),
                          "counts": report.get("counts")}, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
