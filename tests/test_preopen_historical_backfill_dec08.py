"""Mac integration regression using the existing strict backfill fixtures."""
from datetime import date, timedelta
from app.services.preopen_base import read_preopen_base
from app.services.unified_run_artifacts import durable_json, load_json
from tests.test_batch4_base_selection import DAY, OPEN, registered

NEXT = DAY + timedelta(days=1)
AS_OF = OPEN + timedelta(days=1)

def test_historical_backfill_admitted_reference_only(tmp_path, monkeypatch):
    expected, _ = registered(tmp_path, monkeypatch, failed=True)
    before = (expected/'terminal.json').read_bytes()
    _, original = registered(tmp_path, monkeypatch, tag='us-20261124-b4a00001')
    result = read_preopen_base(tmp_path,'us',NEXT,as_of=AS_OF)
    assert result.status=='MISSING' and result.session==DAY
    assert result.selected_kind=='HISTORICAL_REGULAR_BACKFILL'
    assert result.selected_status=='COMPLETE' and not result.is_current
    assert result.messages==tuple(original['messages']) and result.query_rows()==()
    assert (expected/'terminal.json').read_bytes()==before

def test_historical_backfill_without_regular_directory(tmp_path, monkeypatch):
    registered(tmp_path, monkeypatch, tag='us-20261124-b4a00001')
    result = read_preopen_base(tmp_path,'us',NEXT,as_of=AS_OF)
    assert result.session==DAY and not result.is_current
    assert result.selected_kind=='HISTORICAL_REGULAR_BACKFILL' and result.query_rows()==()

def test_historical_backfill_hash_drift_rejected(tmp_path, monkeypatch):
    registered(tmp_path, monkeypatch, failed=True)
    directory, _ = registered(tmp_path, monkeypatch, tag='us-20261124-b4a00001')
    p=next(directory.rglob('snapshots/*.json'))
    snapshot=load_json(p);snapshot['collection']['monitoring_input']['tampered']=True;durable_json(p,snapshot)
    result=read_preopen_base(tmp_path,'us',NEXT,as_of=AS_OF)
    assert result.session is None and result.query_rows()==()
    assert any(d['reason']=='preopen_source_snapshot_drift' for d in result.selection_diagnostics)
