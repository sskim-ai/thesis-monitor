"""P1F only: archived BLIND -> approved child -> fake ADJ -> isolated Catalog."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import mkdtemp
import unittest
from unittest.mock import patch

from app.services.dated_research_model import digest, encoded
from app.services.research_jobs import ResearchJobs
from app.services.stock_chart_saved_research import saved_ticker_research
from app.services.unified_run_artifacts import durable_bytes
from app.stock_chart_research_mcp import _offline_only
from scripts import research_job_worker as worker
from scripts.dated_research_dispatch import run_stages
from scripts.on_demand_research_execution import compile_plan, execute
from scripts.research_citation_recovery import _canonicalize, derive, draft_child, prepare_child
from scripts.research_execution_request import MODEL_COST_CONFIRMATION


ROOT = Path(os.environ["P1F_ORIGINAL_JOB_ROOT"])
PARENT = os.environ["P1F_ORIGINAL_REQUEST_ID"]
BASE = json.loads(Path(os.environ["P1F_BASE_CATALOG_PIN"]).read_bytes())
PRIVATE = Path(os.environ["P1F_TEST_PRIVATE"])
REPORT = Path(os.environ["P1F_TEST_REPORT"])
MOCK_CHILD = "p1f-offline-recovery-01"
P0_RAW = "e17023d9e807f1dba4ff2ddd2974e567c76ad07701bfaa1ace27beb4ec162a88"
P0_DERIVED = "fa353ab2e6da0b4a9968861cd13d2dbb219b36204e1c6706e098dcd9a0a13b64"
blocked_io = []


def io_guard(event, args):
    try:
        _offline_only(event,args)
    except RuntimeError:
        blocked_io.append(event)
        raise
    if event == "open" and args[2] & 3 and Path(str(args[0])).is_relative_to(ROOT):
        blocked_io.append(event)
        raise RuntimeError("active_original_archive_read_only")


class LocalTTY(io.StringIO):
    def isatty(self):
        return True


def read(path):
    return json.loads(path.read_bytes())


class RecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.replay = ResearchJobs.__new__(ResearchJobs)
        cls.replay.runs = ROOT / "runs"
        cls.replay.requests = ROOT / "requests"
        cls.replay.states = ROOT / "states"
        cls.parent, cls.prepared, cls.effective = derive(cls.replay,PARENT)
        cls.original_run = ROOT / "runs" / cls.parent["run_id"]
        cls.blind = (cls.original_run / "model/BLIND/response.json").read_bytes()
        cls.policy = dict(model_binary={"path":str(PRIVATE/"mock-executable"),"sha256":digest(b"mock\n")},
                          protected_windows=[])
        binary = PRIVATE/"mock-executable"
        binary.write_bytes(b"mock\n")
        binary.chmod(0o700)

    def setUp(self):
        self.folder = Path(mkdtemp(prefix="p1f-case-",dir=PRIVATE))
        self.jobs = ResearchJobs(self.folder/"jobs",base_catalog=BASE,policy=self.policy)
        self.parent_root = self.jobs.runs/self.parent["run_id"]
        identity = self.parent["run_id"]+".identity"
        shutil.copytree(self.original_run,self.parent_root)
        shutil.copytree(ROOT/"runs"/identity,self.jobs.runs/identity)
        shutil.copy2(ROOT/"requests"/(PARENT+".json"),self.jobs.requests/(PARENT+".json"))
        shutil.copy2(ROOT/"states"/(PARENT+".json"),self.jobs.states/(PARENT+".json"))
        self.before = {p:digest(p.read_bytes()) for p in (
            self.parent_root/"RESULT.json", self.parent_root/"model/BLIND/response.json",
            self.parent_root/"model/BLIND/result.json", self.jobs.states/(PARENT+".json"),
        )}
        self.model_calls = []
        now = datetime.now(timezone.utc)
        self.start = (now-timedelta(seconds=5)).isoformat()
        self.end = (now+timedelta(minutes=35)).isoformat()

    def tearDown(self):
        self.assertFalse(blocked_io)

    def plan(self, *, start=None, end=None, identifier=MOCK_CHILD):
        return prepare_child(self.jobs,PARENT,identifier,start or self.start,end or self.end)

    def record(self):
        return self.jobs.request_record(MOCK_CHILD)

    def mocked_model(self, *, invalid=False):
        def invoke(directory, _binary, prompt, schema, receipt):
            payload = json.loads(prompt.split(b"BOUND_RESEARCH_INPUT:\n",1)[1])
            self.assertEqual(receipt["stage"],"ADJUDICATION")
            self.assertEqual(payload["accepted_blind"],self.effective.response)
            self.assertEqual(payload["source_binding"]["citation_recovery"],self.record()["execution"]["citation_recovery"])
            self.assertIn(b"validated effective BLIND",prompt)
            self.assertEqual(self.record()["execution"]["recovery_adjudication"],
                             dict(prompt_sha256=digest(prompt), schema_sha256=digest(encoded(schema))))
            self.model_calls.append(dict(stage=receipt["stage"],prompt_sha=digest(prompt),schema_sha=digest(encoded(schema))))
            receipt["wrapper_invocations"]=1
            inputs = directory / "input"
            inputs.mkdir(mode=0o700)
            durable_bytes(inputs / "prompt.txt", prompt, exclusive=True)
            durable_bytes(inputs / "schema.json", encoded(schema), exclusive=True)
            output=dict(payload["accepted_blind"],stage="ADJUDICATION",
                adjudication_change_reason="Offline mock response for verification only.")
            if invalid:
                output["input_digest"]="0"*64
            raw=encoded(output)
            durable_bytes(directory/"response.json",raw,exclusive=True)
            return raw
        def runner(prepared, **kwargs):
            return run_stages(prepared,invoke=invoke,**kwargs)
        def execute_mock(request, **kwargs):
            return execute(request,model_runner=runner,**kwargs)
        return execute_mock

    def start_worker(self, sha, *, publisher=worker.publish_result, invalid=False):
        with patch("sys.stdin",LocalTTY()), patch("sys.stdout",LocalTTY()), \
                patch("builtins.input",return_value=f"APPROVE {sha} {MODEL_COST_CONFIRMATION}"):
            self.assertEqual(worker.approve_for_queue(self.jobs, MOCK_CHILD)["status"], "QUEUED")
        fixture_lease = self.folder / "schedule.lock"
        fixture_lease.touch(mode=0o600)
        return worker.drain_queue_once(self.jobs, shared_lease=worker.SharedResearchLease(fixture_lease),
                                       executor=self.mocked_model(invalid=invalid), publisher=publisher)

    def unchanged(self):
        self.assertEqual(self.before,{p:digest(p.read_bytes()) for p in self.before})
        self.assertEqual(self.jobs.read_state(self.jobs.request_record(PARENT))["status"],"FAILED")

    def replace_raw(self, new):
        model = self.parent_root/"model"
        path = model/"BLIND/response.json"
        path.write_bytes(new)
        attempt = model/"BLIND/result.json"
        data=read(attempt)
        data.update(response_sha256=digest(new),response_bytes=len(new))
        attempt.write_bytes(encoded(data))
        model_receipt = model/"RESULT.json"
        summary=read(model_receipt)
        summary["stages"]=[data]
        model_receipt.write_bytes(encoded(summary))
        result=self.parent_root/"RESULT.json"
        whole=read(result)
        whole["model"]=summary
        result.write_bytes(encoded(whole))

    def test_real_archive_child_one_mock_adj_and_atomic_readback(self):
        self.assertEqual(digest(self.blind),P0_RAW)
        self.assertEqual(self.effective.lineage["derived_sha"],P0_DERIVED)
        planned=self.plan()
        self.assertEqual(planned,self.plan())
        record=self.record()
        self.assertEqual(record["execution"]["analysis_as_of"],self.parent["analysis_as_of"])
        self.assertEqual(planned["approval_plan"]["maximum_provider_physical_http"],{})
        self.assertEqual(planned["approval_plan"]["model_stages"],["ADJUDICATION"])
        self.assertFalse(self.jobs.index.exists())
        sha=planned["approval_plan"]["plan_sha256"]
        status=self.start_worker(sha)
        self.assertEqual(status["status"],"READY")
        again=self.start_worker(sha)
        self.assertEqual(again,status)
        self.assertEqual(len(self.model_calls),1)
        self.unchanged()
        catalog,pin=self.jobs.catalog_snapshot(strict=True)
        self.assertEqual(pin["path"],str(self.jobs.index))
        for ticker,entr in self.jobs.base["research"].items():
            self.assertEqual(catalog["research"][ticker],entr)
        ticker=record["selection"]["ticker"]
        ref=planned["research_reference"]
        saved=saved_ticker_research(catalog,ticker=ticker,research_reference=ref)
        self.assertEqual(saved["status"],"RESEARCH_RESULT_READY")
        self.assertEqual(saved["original_model"]["stage"],"ADJUDICATION")
        self.assertTrue(saved["NO_SEND"])
        child=self.jobs.runs/ref
        result=read(child/"RESULT.json")
        self.assertEqual(result["financial_http"],0)
        self.assertEqual(result["model_invocations"],1)
        self.assertEqual(result["model"]["stages"][0]["raw_accepted"],False)
        self.assertFalse((child/"model/BLIND").exists())
        archived=read(Path(catalog["research"][ticker][ref]["input"]["path"]))
        self.assertEqual(archived["citation_recovery"],record["execution"]["citation_recovery"])
        with (REPORT/"MOCK_CHILD_AND_PUBLICATION.json").open("x") as log:
            json.dump(dict(child_request=record, stage_result=result["model"], mock_model_calls=self.model_calls,
                state=status,result_status=saved["status"],isolated_index=pin,original_request="FAILED",
                parent_original_sha256=P0_RAW,effective_sha256=P0_DERIVED,original_catalog_preserved=True,
                actual_model_calls=0,NO_SEND=True),log,ensure_ascii=False,indent=2)

    def test_unaccepted_adj_preserves_original_and_index_absence(self):
        plan=self.plan()
        out=self.start_worker(plan["approval_plan"]["plan_sha256"],invalid=True)
        self.assertEqual(out["status"],"FAILED")
        self.assertEqual(out["missing"],["PARTIAL_MODEL_REJECTED"])
        self.assertEqual(len(self.model_calls),1)
        self.assertFalse(self.jobs.index.exists())
        self.unchanged()

    def test_publisher_rejects_tampered_child_effective_bytes(self):
        plan=self.plan()
        def tamper(jobs,record,sha):
            effective=jobs.runs/record["execution"]["run_id"]/"model/effective_blind.json"
            effective.write_bytes(effective.read_bytes()+b"\n")
            return worker.publish_result(jobs,record,sha)
        out=self.start_worker(plan["approval_plan"]["plan_sha256"],publisher=tamper)
        self.assertEqual(out["missing"],["CATALOG_PUBLICATION_FAILED"])
        self.assertFalse(self.jobs.index.exists())
        self.unchanged()

    def test_publisher_rejects_tampered_adj_input(self):
        plan = self.plan()

        def tamper(jobs, record, sha):
            ref = record["execution"]["run_id"]
            prompt = jobs.runs / ref / "model/ADJUDICATION/input/prompt.txt"
            prompt.write_bytes(prompt.read_bytes() + b"\n")
            return worker.publish_result(jobs, record, sha)

        out = self.start_worker(plan["approval_plan"]["plan_sha256"], publisher=tamper)
        self.assertEqual(out["missing"], ["CATALOG_PUBLICATION_FAILED"])
        self.assertFalse(self.jobs.index.exists())
        self.unchanged()

    def test_historical_approval_cannot_start_child(self):
        self.plan()
        archived=self.jobs.request_record(PARENT)["public"]["approval_plan"]["plan_sha256"]
        with self.assertRaisesRegex(ValueError,"exact_operator_plan_approval_required"):
            self.start_worker(archived)
        self.assertFalse(self.model_calls)
        self.assertEqual(self.jobs.read_state(self.record())["status"],"APPROVAL_REQUIRED")
        self.unchanged()

    def test_expired_child_and_parent_alias_are_rejected(self):
        now=datetime.now(timezone.utc)
        plan=self.plan(start=(now-timedelta(minutes=25)).isoformat(),end=(now-timedelta(minutes=1)).isoformat())
        with self.assertRaisesRegex(ValueError,"approved_recovery_window_closed"):
            self.start_worker(plan["approval_plan"]["plan_sha256"])
        with self.assertRaisesRegex(ValueError,"distinct_recovery_child_request_required"):
            self.plan(identifier=PARENT)
        self.assertFalse(self.model_calls)

    def test_direct_approved_executor_needs_local_running_admission(self):
        self.plan()
        record=self.record()
        with self.assertRaisesRegex(ValueError,"citation_recovery_requires_new_worker_admission"):
            execute(record["execution"],output=self.jobs.runs,recovery_jobs=self.jobs,
                    approved_plan_sha=record["public"]["approval_plan"]["plan_sha256"],accept_internal_cost=True,
                    model_runner=self.mocked_model())
        self.assertFalse(self.model_calls)

    def test_synthetic_p0_files_cannot_authorize_child_or_change_derivation(self):
        (self.parent_root/"DERIVED_BLIND_CANONICAL_VIEW.json").write_text('{"bad":"yes"}')
        (self.parent_root/"CITATION_EQUIVALENCE_RECEIPT.json").write_text('{"derived_sha":"forged"}')
        plan=self.plan()
        record=self.record()
        self.assertEqual(record["execution"]["citation_recovery"]["derived_sha"],P0_DERIVED)
        record["execution"]["citation_recovery"]["derived_sha"]="0"*64
        plan_sha=digest(encoded(compile_plan(record["execution"],output=self.jobs.runs)))
        record["public"]["approval_plan"]["plan_sha256"]=plan_sha
        (self.jobs.requests/(MOCK_CHILD+".json")).write_bytes(encoded(record))
        with self.assertRaisesRegex(ValueError,"recovery_child_lineage_changed"):
            self.start_worker(plan_sha)
        self.assertFalse(self.model_calls)
        self.assertFalse(self.jobs.index.exists())
        self.assertEqual(plan["status"],"APPROVAL_REQUIRED")

    def test_adjudication_prompt_sha_must_match_before_cost(self):
        self.plan()
        record = self.record()
        record["execution"]["recovery_adjudication"]["prompt_sha256"] = "0" * 64
        plan_sha = digest(encoded(compile_plan(record["execution"], output=self.jobs.runs)))
        record["public"]["approval_plan"]["plan_sha256"] = plan_sha
        (self.jobs.requests / (MOCK_CHILD + ".json")).write_bytes(encoded(record))
        with self.assertRaisesRegex(ValueError, "recovery_adjudication_pin_changed"):
            self.start_worker(plan_sha)
        self.assertFalse(self.model_calls)
        self.assertFalse(self.jobs.index.exists())
        self.unchanged()

    def test_forged_parent_request_id_and_raw_digest_are_rejected(self):
        fake="wrong-origin"
        shutil.copy2(self.jobs.requests/(PARENT+".json"),self.jobs.requests/(fake+".json"))
        with self.assertRaisesRegex(ValueError,"recovery_requires_original_failed_dated_job"):
            draft_child(self.jobs,fake,MOCK_CHILD,self.start,self.end)
        path=self.parent_root/"model/BLIND/response.json"
        path.write_bytes(path.read_bytes()+b"\n")
        with self.assertRaisesRegex(ValueError,"recovery_raw_blind_changed"):
            self.plan()

    def test_existing_valid_blind_and_different_validation_error_are_not_recovered(self):
        self.replace_raw(self.effective.raw)
        with self.assertRaisesRegex(ValueError,"recovery_raw_already_valid"):
            self.plan()
        raw=json.loads(self.blind)
        raw["ticker"]="000000"
        self.replace_raw(encoded(raw))
        with self.assertRaisesRegex(ValueError,"recovery_raw_has_different_validation_failure"):
            self.plan()

    def test_preserved_sources_must_match_original_bytes(self):
        body=self.parent_root/"monthly/response.body"
        body.write_bytes(body.read_bytes()+b"\n")
        with self.assertRaisesRegex(ValueError,"recovery_source_pin_mismatch"):
            self.plan()

    def test_ineligible_or_ambiguous_matches_cannot_be_canonicalized(self):
        def rejects(mutate):
            raw=json.loads(self.blind)
            prepared=deepcopy(self.prepared)
            issuer=self.effective.lineage["issuer"]
            ref=self.effective.lineage["new_ref"]
            sec=dict(ticker=self.parent["ticker"],canonical_company_id=issuer)
            mutate(raw,prepared.catalog,ref)
            with self.assertRaises(ValueError):
                _canonicalize(prepared,encoded(raw),sec)
        mutations=[
            lambda raw, cat, ref: raw["citations"][1].update(ref="second typo"),
            lambda raw, cat, ref: raw["citations"][0].update(period="2026-04-01/2026-06-30"),
            lambda raw, cat, ref: raw["citations"][0].update(basis="separate single_quarter"),
            lambda raw, cat, ref: raw["citations"][0].update(value=1),
            lambda raw, cat, ref: cat["refs"][ref]["fields"].update(issuer_id="DART:00424242"),
            lambda raw, cat, ref: raw[raw["citations"][0]["axis"]]["refs"].remove(ref),
            lambda raw, cat, ref: cat["numeric_facts"].append(next(f for f in cat["numeric_facts"] if f["ref"]==ref)),
        ]
        for i,mutation in enumerate(mutations):
            with self.subTest(i=i):
                rejects(mutation)

    def test_non_recovery_parent_plan_compiles_to_original_bytes(self):
        plan=read(self.parent_root/"PLAN.json")
        self.assertEqual(compile_plan(self.parent,output=Path(plan["output_root"])),plan)
        self.assertFalse(self.jobs.index.exists())


if __name__ == "__main__":
    sys.addaudithook(io_guard)
    unittest.main(verbosity=2)

