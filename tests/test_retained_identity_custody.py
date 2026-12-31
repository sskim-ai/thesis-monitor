from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

import pytest

from app.services.exact_research_source import _identity_custody, _raw, _retained_submissions


def pinned(path, data):
    raw = json.dumps(data).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    path.chmod(0o600)
    return {'path': str(path), 'sha256': sha256(raw).hexdigest()}


def make_case(tmp_path):
    old = tmp_path/'removed-project'/'original.json'
    relative = 'research-runtime/retained/sec-original/original.json'
    captured = '2026-12-01T01:00:00+00:00'
    cik = '0000000042'
    root = tmp_path/'research-runtime/retained/sec'
    body = pinned(root/f'CIK{cik}.json', {'cik':42})
    request = {'host':'data.sec.gov','path':f'/submissions/CIK{cik}.json','method':'GET','query':[]}
    raw_pin = pinned(tmp_path/relative, {'provider':'SEC','raw_birth':'CURRENT_HTTP','request':request,
                                       'status':200,'raw_sha256':body['sha256'],'captured_at':captured})
    legacy = {**raw_pin,'path':str(old)}
    receipt = pinned(root/f'CIK{cik}.receipt.json', {'provider':'sec_edgar','status':200,
           'request':{'method':'GET','url':f'https://data.sec.gov/submissions/CIK{cik}.json'},
           'raw_sha256':body['sha256'],'captured_at':captured,
           'custody_reference':{'kind':'PUBLIC_CAPTURE_V1','original_receipt':legacy}})
    manifest = 'Operating/config/IDENTITY_CUSTODY.json'
    proof = pinned(tmp_path/manifest, {'contract':'research-artifact-relocation-v1',
        'objects':{str(old):{'kind':'file','target':relative,'sha256':raw_pin['sha256']}}})
    policy = {'retained_identity_custody':{'root':str(tmp_path),'path':manifest,'sha256':proof['sha256']}}
    return root,cik,body,legacy,receipt,policy


def test_original_sec_receipt_path_stays_immutable_without_old_tree(tmp_path):
    root,cik,body,legacy,receipt,policy = make_case(tmp_path)
    cutoff = datetime(2026,12,2,tzinfo=timezone.utc)
    with pytest.raises(ValueError,match='pin_path_or_size'):
        _retained_submissions(root,cik,cutoff)
    result = _retained_submissions(root,cik,cutoff,custody=_identity_custody(policy))
    assert result['original_receipt'] == legacy
    assert result['sha256'] == body['sha256']
    assert sha256(Path(receipt['path']).read_bytes()).hexdigest() == receipt['sha256']


def test_existing_custody_rejects_unknown_or_mismatched_paths(tmp_path):
    root,cik,body,legacy,receipt,policy = make_case(tmp_path)
    custody = _identity_custody(policy)
    assert _raw(legacy,custody=custody)
    with pytest.raises(ValueError,match='legacy_pin_mismatch'):
        _raw({**legacy,'sha256':'0'*64},custody=custody)
    with pytest.raises(ValueError,match='legacy_path_unmapped'):
        _raw({**legacy,'path':'/not-mapped/original.json'},custody=custody)
