"""Only an admitted same-session KR backfill may use the regular filing archive."""
import asyncio
from types import SimpleNamespace

import pytest

from app.services import production_source_transport as transport
from app.services.unified_snapshot_contract import digest


def backfill(base):
    day = "2026-12-15"
    tag = "kr-20261215-abcd0123"
    master = f"local-kr-{day}-once-{tag}"
    source = base / "one-shot" / day / tag / "source"
    generation = master + "-source"
    identity = dict(master_id=master, plan_http_market="kr", send=False,
                    children={"kr": dict(generation=generation)})
    frozen = dict(selected_market="kr", query_kst_date=day, sessions={"kr": day},
                  execution_purpose="MANUAL_SHADOW_UNSENT", master_id=master, generation_id=generation,
                  shared_run_ledger=dict(path=str(source.parent/"campaign.jsonl"), identity_sha256=digest(identity)))
    return source, frozen, identity


def test_regular_run_unchanged(tmp_path):
    assert transport._regular_dart_root(tmp_path/"kr-2026-12-15"/"source", {}, {}) == tmp_path


@pytest.mark.parametrize("which", ["tag", "date", "parent", "source", "link", "ledger", "hash", "master",
                                   "identity", "generation", "purpose", "send", "market", "other_session"])
def test_reject_mismatched_archive(tmp_path, which):
    source, frozen, identity = backfill(tmp_path)
    if which == "tag":
        source = source.parent.with_name("us-20261215-abcd0123")/"source"
    if which == "date":
        source = source.parents[1].with_name("2026-12-16")/source.parent.name/"source"
    if which == "parent":
        source = tmp_path/"regular"/source.parents[1].name/source.parent.name/"source"
    if which == "source":
        source = source.with_name("other")
    if which == "link":
        (tmp_path/"one-shot").symlink_to(tmp_path/"elsewhere")
    if which == "ledger":
        frozen["shared_run_ledger"]["path"] = str(tmp_path/"campaign.jsonl")
    if which == "hash":
        frozen["shared_run_ledger"]["identity_sha256"] = "0"*64
    if which == "master":
        frozen["master_id"] += "-other"
    if which == "identity":
        identity["master_id"] += "-other"
    if which == "generation":
        frozen["generation_id"] += "-other"
    if which == "purpose":
        frozen["execution_purpose"] = "EXACT_RESEARCH_NO_SEND"
    if which == "send":
        identity["send"] = True
    if which == "market":
        identity["plan_http_market"] = "us"
    if which == "other_session":
        frozen["query_kst_date"] = "2026-12-16"
    if which not in ("hash", "ledger"):
        frozen["shared_run_ledger"] = dict(path=str(source.parent/"campaign.jsonl"), identity_sha256=digest(identity))
    with pytest.raises(ValueError, match="dart_report_regular_run_root_required|research_artifact_unsafe_path"):
        transport._regular_dart_root(source, frozen, identity)


def test_selected_dispatcher_receives_shared_archive_and_private_output(tmp_path, monkeypatch):
    from app.services import selected_kis_sources, selected_source_dispatch, selected_source_plan

    source, frozen, identity = backfill(tmp_path)
    source.mkdir(parents=True)
    plan = SimpleNamespace(kis_night_rest=None, plan_sha256="x", purpose=selected_source_plan.SCOPE,
                           descriptors=[SimpleNamespace(endpoint_operation="dart_report")])
    frozen.update(plan={}, scope=selected_source_plan.SCOPE, config_identities={})
    (source/"production-frozen-source-plan.json").write_bytes(b"{}")
    monkeypatch.setattr(selected_source_plan, "compile_selected_plan", lambda **kw: dict(plan=plan))
    monkeypatch.setattr(selected_source_plan, "request_budget", lambda *a: dict(providers={}))
    monkeypatch.setattr(selected_kis_sources, "require_persisted_plan", lambda *a: None)
    monkeypatch.setattr(selected_source_dispatch, "SelectedSourceDispatcher", lambda **kw: SimpleNamespace(plan=plan))

    class BeforeHTTP(Exception):
        pass

    async def observe(**kwargs):
        store = kwargs["dispatcher"].dart_report_store
        assert store.root == tmp_path/"retained-dart"
        assert store.source_root == source
        assert not store.root.exists()
        raise BeforeHTTP

    monkeypatch.setattr(transport, "acquire_all", observe)
    worker = transport.NativeProductionSourceTransport(SimpleNamespace(), run_ledger=SimpleNamespace(identity=identity),
        source_policy={}, registration_owner=object(), http_transport_factory=object)
    with pytest.raises(BeforeHTTP):
        asyncio.run(worker.collect(root=source, frozen=frozen, compiler={}, kis_plan={}, credentials={}, deadline=1))
