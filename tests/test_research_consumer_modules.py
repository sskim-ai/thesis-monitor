"""Startup module origin has to match the approved checkout and git bytes."""

from pathlib import Path
import sys
from types import ModuleType

import pytest

from scripts import research_consumer_modules as provenance


ROOT = Path(__file__).resolve().parents[1]


def test_module_guard_rejects_a_preloaded_old_script(monkeypatch, tmp_path):
    foreign = ModuleType("scripts.old_consumer_fixture")
    foreign.__file__ = str(tmp_path / "scripts/old_consumer_fixture.py")
    monkeypatch.setitem(sys.modules, foreign.__name__, foreign)
    with pytest.raises(ValueError, match="consumer_module_origin_changed"):
        provenance._check_loaded(ROOT)


def test_module_guard_rejects_a_second_search_root(monkeypatch, tmp_path):
    import scripts

    monkeypatch.setattr(scripts, "__path__", [str(ROOT / "scripts"), str(tmp_path / "scripts")])
    with pytest.raises(ValueError, match="consumer_module_search_path_changed"):
        provenance._check_loaded(ROOT)


def test_startup_uses_imported_module_files_and_pinned_blob_bytes(monkeypatch):
    import hashlib

    calls = []

    def git(argv, **kwargs):
        relative = argv[-1].split(":", 1)[1]
        calls.append(relative)
        return (ROOT / relative).read_bytes()

    monkeypatch.setattr(provenance.subprocess, "check_output", git)
    proof = provenance.readback(ROOT, "0" * 40)
    assert len(calls) == len(provenance.REQUIRED) == 4
    assert {name: hashlib.sha256(Path(row["path"]).read_bytes()).hexdigest()
            for name, row in proof.items()} == {name: row["sha256"] for name, row in proof.items()}
    monkeypatch.setattr(provenance.subprocess, "check_output", lambda *a, **k: b"wrong blob")
    with pytest.raises(ValueError, match="consumer_module_hash_changed"):
        provenance.readback(ROOT, "0" * 40)
