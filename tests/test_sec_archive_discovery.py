"""Finite archives in the existing SEC source owner. Synthetic facts only."""
import asyncio
from copy import deepcopy
from datetime import datetime
import json

import httpx
import pytest

from app.services.bounded_financial_acquisition import (
    AcquisitionDenied, SystemicStop, collect, make_plan, sec_selection,
    sec_archive_files, sec_archive_url, sec_discovery_with_archives,
)
from app.services.bounded_financial_projection import project, verify_capture
from app.services.sealed_financial_reader import SealedFinancialReader
from app.services.sealed_financial_slots import financial_slots
from app.services.sealed_fresh_dispatch import SealedDispatcher, FreshRequestDescriptor, consume_bound_result
from app.services.sealed_response_binding import binding_owner_hash
from app.services.unified_snapshot_contract import digest
from tests.test_r9_rev11_response_slots import CONFIG, OWNER, ROOT, plan as request_plan
from tests import test_sec_ttm_primary_slots as ttm
from tests.test_external_api_accuracy import _companyfact_entry, _companyfacts_payload


def plan(cap=4, **options):
    return make_plan(ttm.IDENTITY, market='us', cutoff=datetime.fromisoformat('2026-11-07T15:00:00+00:00'),
                     run_id='fresh-1', exact_financial_owner=True, sec_ttm_slot_cap=3,
                     maximum_retries_per_request=0, sec_archive_slot_cap=cap, **options)


def split(prior=True):
    discovery, facts = ttm.responses()
    rows = discovery['filings']['recent']
    if prior:
        # Split the previous-year Q and the annual operand into distinct archived files.
        # The annual report is old enough for TTM but not the business peer.
        archives = {}
        for ordinal in (2,1):
            values = {k:[v.pop(ordinal-1)] for k,v in rows.items()}
            filename = f'CIK0000000123-submissions-{ordinal:03d}.json'
            filed = values['filingDate'][0]
            discovery['filings']['files'].append(dict(name=filename, filingFrom=filed,
                                                      filingTo=filed, filingCount=1))
            archives['https://data.sec.gov/submissions/'+filename] = values
    else:
        archives = {}
    current = {**_companyfact_entry(30, fp='Q3', start='2026-07-01', end='2026-09-30',
                                    filed='2026-11-06'), 'accn':ttm.ACCS[4]}
    pair = [current, dict(current,start='2025-07-01',end='2025-09-30',val=20)]
    ext = _companyfacts_payload('us-gaap', {
        'Revenues':[dict(row,val=100 if i == 0 else 80) for i,row in enumerate(pair)],
        'OperatingIncomeLoss':pair})
    facts['facts']['us-gaap'].update(ext['facts']['us-gaap'])
    return discovery, facts, archives


def run_fixture(tmp_path, *, split_rows=True, variant='complete'):
    p = plan()
    discovery, facts, archives = split(split_rows)
    slots = financial_slots(p, owner='test-owner', owner_sha256=OWNER, config_sha256=CONFIG)
    assert len(slots) == 11 == p['maximum_logical_requests'] == p['maximum_HTTP_attempts']
    rp = request_plan(*slots, mandatory_roles=('financial:FIXTURE',),
                      binding_owner_sha256=binding_owner_hash())
    run = SealedDispatcher(plan=rp, root=tmp_path/'dispatch', rev10_receipt=ROOT,
        owners={'test-owner':OWNER}, config_identities={'sec_edgar':CONFIG},
        credential_presence={'sec_edgar':True}, secrets=('PLAN_CREDENTIAL',))
    calls = []

    def respond(request):
        url = str(request.url)
        calls.append(url)
        if url.endswith('/CIK0000000123.json') and '/submissions/' in url:
            return httpx.Response(200, json=discovery)
        if url in archives:
            if variant == 'error':
                return httpx.Response(404)
            return httpx.Response(200, json=archives[url])
        if '/companyfacts/' in url:
            return httpx.Response(200,json=facts)
        identifier = request.url.path.rsplit('/',1)[1].removesuffix('.htm')
        start, end, _, _ = ttm.PERIODS[ttm.ACCS.index(identifier)]
        return httpx.Response(200,content=ttm.ixbrl(start,end))
    output = tmp_path/'financial'/'FIXTURE'
    output.mkdir(parents=True)
    reader = SealedFinancialReader(p,output,dispatcher=run,
        transport=httpx.MockTransport(respond), user_agent='PLAN_CREDENTIAL')
    return p, run, reader, calls, archives


@pytest.mark.parametrize('archived,expected_count', [(True,9),(False,7)])
def test_sealed_archive_to_projection_and_ttm(tmp_path,archived,expected_count):
    p,run,reader,calls,archives = run_fixture(tmp_path,split_rows=archived)
    result = asyncio.run(collect(reader))
    assert len(calls) == len(set(calls)) == expected_count
    assert [f['accessionNumber'] for f in result['selected_filings']] == [ttm.ACCS[4],ttm.ACCS[0]]
    assert [f['accessionNumber'] for f in result['ttm_filings']] == ttm.EXTRA
    assert {row['url'] for row in result['sec_archives']} == set(archives)
    archive_slots = [d for d in run.plan.descriptors if d.response_binding
                    and d.response_binding.kind == 'SEC_ARCHIVE']
    for slot in archive_slots:
        assert not slot.mandatory and slot.max_transport_attempts == 1
        assert run.results[slot.logical_request_id]['status'] == ('PASS' if slot.response_binding.selection_ordinal <= len(archives) else 'NOT_SELECTED')
    verify_capture(p,result,reader.output,reader.receipts)
    projection = project(p,result,reader.output,reader.receipts)
    assert projection['context_eligible'] and projection['direction_eligible']
    assert {'revenue','operating_income'} <= {f['metric'] for f in projection['comparisons']}
    assert projection == project(p,result,reader.output,reader.receipts)
    if archived:
        artifact = result['sec_archives'][0]['artifact']
        (reader.output/artifact).write_text('{}')
        with pytest.raises(ValueError,match='raw_receipt_hash_mismatch'):
            verify_capture(p,result,reader.output,reader.receipts)


def test_archive_error_is_not_complete_and_no_downstream_request(tmp_path):
    p, run, reader, calls, _ = run_fixture(tmp_path,variant='error')
    with pytest.raises(AcquisitionDenied):
        asyncio.run(collect(reader))
    assert len(calls) == 2 and not any('/companyfacts/' in x for x in calls)
    assert not reader.filings


@pytest.mark.parametrize('mutation,reason', [
    ('foreign_name','SEC_ARCHIVE_INDEX_UNRESOLVED'),('path','SEC_ARCHIVE_INDEX_UNRESOLVED'),
    ('bad_dates','SEC_ARCHIVE_DATE_UNRESOLVED'),('count','SEC_ARCHIVE_FILE_COUNT_MISMATCH'),
    ('range','SEC_ARCHIVE_FILE_RANGE_MISMATCH'),('duplicate','SEC_ARCHIVE_ACCESSION_CONFLICT'),
    ('missing','SEC_ARCHIVE_DISCOVERY_INCOMPLETE'),('wrong_url','SEC_ARCHIVE_RESPONSE_SCOPE_MISMATCH'),
])
def test_archive_no_rebinding_or_partial_discovery(mutation,reason):
    p = plan()
    discovery,_, archives = split()
    files = discovery['filings']['files']
    if mutation == 'foreign_name':
        files[0]['name']='CIK0000000456-submissions-001.json'
    if mutation == 'path':
        files[0]['name']='../CIK0000000123-submissions-001.json'
    if mutation == 'bad_dates':
        files[0]['filingFrom']='bad'
    try:
        selected = sec_archive_files(discovery,p)
        ordered = [(sec_archive_url(x),archives[sec_archive_url(x)]) for x in selected]
    except AcquisitionDenied as exc:
        assert str(exc) == reason
        return
    if mutation == 'count':
        ordered[0][1]['filingDate'].append('2025-11-06')
    if mutation == 'range':
        ordered[0][1]['filingDate'][0]='2026-09-15'
    if mutation == 'duplicate':
        ordered[0][1]['accessionNumber'][0]=ttm.ACCS[4]
    if mutation == 'missing':
        ordered.pop()
    if mutation == 'wrong_url':
        ordered[0]=('https://data.sec.gov/submissions/CIK0000000123-submissions-099.json',ordered[0][1])
    with pytest.raises(AcquisitionDenied,match=reason):
        sec_discovery_with_archives(discovery,p,ordered)


def test_bound_exhaustion_and_legacy_path_preserved():
    discovery,_,_ = split()
    with pytest.raises(AcquisitionDenied,match='SEC_ARCHIVE_DISCOVERY_BOUND_EXHAUSTED'):
        sec_archive_files(discovery,plan(cap=1))
    with pytest.raises(AcquisitionDenied,match='SEC_DISCOVERY_BOUND_EXHAUSTED'):
        sec_selection(discovery,plan(cap=0))
    assert plan(cap=0)['maximum_HTTP_attempts'] == 7


def test_open_archive_wire_cannot_be_compiled_without_bound_descriptor():
    slots = financial_slots(plan(),owner='test-owner',owner_sha256=OWNER,config_sha256=CONFIG)
    descriptor=next(d for d in slots if d.response_binding and d.response_binding.kind=='SEC_ARCHIVE')
    unsafe=descriptor.model_dump()
    unsafe['response_binding']=None
    with pytest.raises(ValueError,match='sec_archive_requires_response_owned_optional_slot'):
        FreshRequestDescriptor.model_validate(unsafe)


def test_archive_optional_scope_does_not_change_fpi_or_explicit_trials():
    with pytest.raises(AcquisitionDenied,match='sec_archive_domestic_no_retry_scope_required'):
        make_plan({**ttm.IDENTITY,'issuer_type':'foreign_private_issuer'}, market='us',
                  cutoff=datetime.fromisoformat('2026-11-07T15:00:00+00:00'),run_id='fresh-1',
                  exact_financial_owner=True,maximum_retries_per_request=0,sec_archive_slot_cap=4)


def test_stale_archive_metadata_does_not_change_legacy_recent_result():
    payload, _, _ = split(prior=False)
    payload['filings']['files'] = [{'filingTo':'2020-01-01'}]
    p=plan()
    assert sec_archive_files(payload,p)==[]
    assert sec_discovery_with_archives(payload,p,[]) is payload
    assert sec_selection(payload,p)==sec_selection(payload,plan(cap=0))


def test_archive_replay_rejects_stripped_sealed_linkage(tmp_path):
    p,run,reader,_,_=run_fixture(tmp_path)
    result=asyncio.run(collect(reader))
    altered=deepcopy(reader.receipts)
    archive=next(r for r in altered if r['stage']=='sec_archive_discovery')
    del archive['sealed_logical_id']
    with pytest.raises(ValueError,match='sec_archive_receipt_scope_mismatch'):
        verify_capture(p,result,reader.output,altered)
