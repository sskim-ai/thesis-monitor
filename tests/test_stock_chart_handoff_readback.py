from pathlib import Path
import shutil

import pytest

from app.services.stock_chart_handoff import accept_handoff, load_handoff_receipt
from app.services.unified_run_artifacts import durable_json
from test_stock_chart_handoff import payload as payload  # Reuse the isolated V1 fixture.


def test_read_after_write_by_basename(tmp_path, payload):
    ack = accept_handoff(payload, artifact_dir=tmp_path)
    assert load_handoff_receipt(ack["artifact"], artifact_dir=tmp_path) == {
        "handoff": payload, "identity": ack["identity"],
    }


@pytest.mark.parametrize("name", ["../outside.json", "/outside.json", ".hidden.json", "receipt.txt"])
def test_receipt_accepts_only_research_basenames(tmp_path, name):
    with pytest.raises(ValueError, match="invalid_stock_chart_receipt_name"):
        load_handoff_receipt(name, artifact_dir=tmp_path)


def test_refuses_symlink_and_relocated_receipt(tmp_path, payload):
    ack = accept_handoff(payload, artifact_dir=tmp_path)
    artifact = tmp_path / ack["artifact"]
    alias = tmp_path / "alias.json"
    alias.symlink_to(artifact)
    with pytest.raises(ValueError, match="research_artifact_unsafe_path"):
        load_handoff_receipt(alias.name, artifact_dir=tmp_path)
    relocated = tmp_path / "relocated.json"
    shutil.copyfile(artifact, relocated)
    with pytest.raises(ValueError, match="stock_chart_receipt_location_mismatch"):
        load_handoff_receipt(relocated.name, artifact_dir=tmp_path)


def test_refuses_nonregular_or_aliased_file(tmp_path):
    artifact = tmp_path / "directory.json"
    artifact.mkdir()
    with pytest.raises(ValueError, match="invalid_stock_chart_receipt_file"):
        load_handoff_receipt(artifact.name, artifact_dir=tmp_path)
    origin = tmp_path / "plain.json"
    origin.write_text("{}")
    link = tmp_path / "hardlink.json"
    link.hardlink_to(origin)
    with pytest.raises(ValueError, match="invalid_stock_chart_receipt_file"):
        load_handoff_receipt(link.name, artifact_dir=tmp_path)


def test_readback_revalidates_identity(tmp_path, payload):
    ack = accept_handoff(payload, artifact_dir=tmp_path)
    path = Path(tmp_path) / ack["artifact"]
    durable_json(path, {"handoff": payload, "identity": {"status": "IDENTITY_PENDING", "thesis_security_id": "invalid"}})
    with pytest.raises(ValueError, match="invalid_stock_chart_receipt_identity"):
        load_handoff_receipt(path.name, artifact_dir=tmp_path)
