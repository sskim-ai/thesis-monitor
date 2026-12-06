"""Offline review-store tests. No production credentials, queue or model execution."""
import json
from hashlib import sha256
from pathlib import Path

import pytest

from app.services import recovered_research_result as review
from app.services.unified_snapshot_contract import digest, encoded


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = encoded(value) + b'\n'
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha256(raw).hexdigest()


@pytest.fixture(params=[('KR', False), ('KR', True), ('US', False), ('US', True)],
                ids=['kr_standalone', 'kr_stock_context', 'us_standalone', 'us_stock_context'])
def fixture(tmp_path, request):
    root = tmp_path / 'jobs'
    root.mkdir(mode=0o700)
    market, with_context = request.param
    ticker, exchange = ('066570','KOSPI') if market == 'KR' else ('TEST','NASDAQ')
    request_id, ref = 'research-test-01', 'MODEL_JOB_' + 'A'*20
    cycle = 'mcp-' + digest((request_id, ref))[:36] + '-analysis'
    snapshot = 'a'*64
    scope = dict(request_id=request_id, run_id=ref, ticker=ticker, market=market.lower(), exchange=exchange,
                 analysis_as_of='2026-12-06T12:38:59+00:00', context_sha256=None)
    selection = dict(request_id=request_id, ticker=ticker, market=market, exchange=exchange, stock_receipt_reference=None)
    holder = projection = None
    if with_context:
        pin = dict(receipt_reference='test.json', handoff_sha256='b'*64, evidence_ids=['evidence-1'])
        context = dict(stock=pin, independent_analysis=dict(summary='independent'))
        projection = dict(context=context, sha256=digest(context), calculations={})
        scope['context_sha256'] = projection['sha256']
        selection['stock_receipt_reference'] = pin['receipt_reference']
    execution = {k:scope[k] for k in ('request_id','run_id','ticker','market','exchange','analysis_as_of')}
    execution['engine_version'] = 'TM_CANONICAL_EXACT_RESEARCH_V1'
    record = dict(selection=selection, execution=execution, public=dict(research_reference=ref), analysis_as_of=scope['analysis_as_of'])
    if projection:
        record['personal_context'] = dict(sha256=scope['context_sha256'])
    write(root/'requests'/f'{request_id}.json', record)
    run = root/'runs'/ref
    plan = dict(ticker=ticker, run_id=ref)
    plan_sha = digest(plan)
    write(run/'PLAN.json', plan)
    write(root/'states'/f'{request_id}.json', dict(**{k: selection[k] for k in ('request_id','ticker','market','exchange')}, research_reference=ref,
        status='FAILED', NO_SEND=True, missing=['PARTIAL','RESEARCH_STAGE_FAILED'], admitted_plan_sha256=plan_sha))
    transport = dict(contract='tm-exact-research-request-v1', request_scope=scope, approval_plan_sha256=plan_sha,
                     request_sha256='c'*64, configuration_sha256='d'*64, holder_context=projection)
    write(run/'COMMON_TRANSPORT.json', transport)
    common_sha = write(run/'common/RESULT.json', dict(contract='tm-exact-research-result-v1', status='PARTIAL', NO_SEND=True,
        **{k:transport[k] for k in ('request_scope','approval_plan_sha256','request_sha256','configuration_sha256')},
        missing=['RESEARCH_STAGE_FAILED'], accounting=dict(model_invocations=5, financial_http=43)))
    write(run/'RESULT.json', dict(ticker=ticker, status='PARTIAL', engine_version=execution['engine_version'], plan=plan,
        plan_sha256=plan_sha, common_terminal_sha256=common_sha, missing=['RESEARCH_STAGE_FAILED'], NO_SEND=True,
        monitoring_registration='NOT_EXECUTED', financial_http=43, model_invocations=5))
    child = run/'common/unified-snapshot-runs'/cycle
    receipts, upstream = [], {}
    review_output = dict(review=dict(state='HOLD'), stock_evidence_reviews=[dict(evidence_id='evidence-1',state='CONDITIONAL')])
    b2 = dict(output=dict(new_buyer_shadow=dict(personal_holder_review=review_output))) if projection else dict(output={})
    for stage in review.STAGES:
        row = dict(stage=stage, run_id=cycle, status='PASS', snapshot_sha256=snapshot, output={})
        if stage == 'B2':
            row['output'] = dict(rows={ticker:dict(result=b2)}, unissued=[], limitation_decisions=[])
        relative = stage.lower()+'/response.json'
        pin_sha = write(child/relative, row)
        upstream[stage] = dict(ref=relative, sha256=pin_sha)
        receipts.append(dict(stage=stage, status='PASS', response_sha256=digest(row)))
    logical = 'e'*64
    validate_sha = write(child/'validate/request.json', dict(storage_contract='prepared-research-request-reference-v1',
        header=dict(stage='VALIDATE', run_id=cycle, snapshot_sha256=snapshot), upstream=upstream, logical_request_sha256=logical))
    receipts.append(dict(stage='VALIDATE', status='INTENT', logical_request_sha256=logical, storage_record_sha256=validate_sha))
    terminal_sha = write(child/'terminal.json', dict(status='FAILED_NO_SEND', messages=[], normal_messages_sent=False,
        failure_notifications_sent=False, child_binding=dict(run_id=cycle, market=market.lower(), message_ids=['MARKET_'+market,ticker]),
        first_failure=dict(stage='VALIDATE',code='RESEARCH_STAGE_FAILED'), stage_receipts=receipts))
    messages = [dict(message_id='MARKET_'+market, text='market', generation_id=cycle,snapshot_sha256=snapshot,NO_SEND=True),
        dict(message_id=ticker, text='company', generation_id=cycle, snapshot_sha256=snapshot, NO_SEND=True,
             status='PASS', plan_sha256='f'*64, content_sha256=digest('company'))]
    if projection:
        holder = dict(state='CONSUMED', ticker=ticker, context_sha256=scope['context_sha256'], projection_sha256=digest(projection),
            canonical_plan_sha256=messages[1]['plan_sha256'], canonical_b2_sha256=digest(b2), company_text_sha256=digest('company'),
            adjudication=dict(output=review_output, review_sha256=digest(review_output)), review=review_output['review'],
            chart=dict(receipt_reference=selection['stock_receipt_reference'], handoff_sha256=context['stock']['handoff_sha256'],
                review_evidence_ids=context['stock']['evidence_ids'], independent_view=context['independent_analysis']))
        messages[1]['personal_holder'] = holder
    recovery = dict(contract=review.RECOVERY_CONTRACT, status='RECOVERED_MESSAGES_NO_SEND', original_terminal_status='FAILED_NO_SEND',
        original_run_id=cycle, original_terminal_sha256=terminal_sha, snapshot_sha256=snapshot, validate_request_sha256=logical,
        messages=messages, messages_sha256=digest(messages), subjects=[dict(ticker=ticker,status='RENDERED_NO_SEND',content_sha256=digest(messages[1]))],
        publication_status='SEPARATE_EXPLICIT_RECONCILIATION_REQUIRED', failures=[], NO_SEND=True, original_artifacts_changed=False,
        original_status_changed=False, financial_http=0, model_calls=0, operating_db_writes=0, normal_messages_sent=False,
        failure_notifications_sent=False, monitoring_registration=False)
    recovery_path = tmp_path/'recovery.json'
    expected = write(recovery_path, recovery)
    return dict(root=root, request_id=request_id, ref=ref, ticker=ticker, recovery=recovery, recovery_file=recovery_path,
                expected=expected, child=child, has_context=with_context)


def publish(f):
    return review.publish_recovered_review(f['root'], request_id=f['request_id'], recovery_file=f['recovery_file'],
                                           expected_recovery_sha256=f['expected'])


def lookup(f, reference, ticker=None):
    return review.read_recovered_review(f['root'], ticker=ticker or f['ticker'],research_reference=reference)


def snapshot(root):
    return {str(p.relative_to(root)):sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file() and review.STORE not in p.parts}


def test_roundtrip_exact_review_idempotent_no_original_change(fixture):
    f=fixture
    before=snapshot(f['root'])
    assert lookup(f, 'MODEL_RECOVERED_'+'0'*20)['status']=='RESEARCH_NOT_READY'
    receipt=publish(f)
    assert receipt==publish(f)
    result=lookup(f,receipt['research_reference'])
    assert result['status']=='RESEARCH_RECOVERY_READY'
    assert result['original_status']=='FAILED' and result['monitoring_eligible'] is False
    assert result['terminal_pin_basis']=='OPERATOR_RECOVERY_BYTE_PIN'
    assert result['original_research_reference']==f['ref']
    assert result['rendered']['messages']==f['recovery']['messages']
    assert 'stored_model' not in result and 'accepted_sha256' not in result and 'canonical_research' not in result
    assert snapshot(f['root'])==before
    assert not (f['root']/'CATALOG.json').exists()
    assert lookup(f,receipt['research_reference'],'005930')['status']=='RESEARCH_NOT_READY'
    assert lookup(f,f['ref'])['status']=='RESEARCH_NOT_READY'


@pytest.mark.parametrize('mutation', ['wrong_pin','no_send','model_calls','partial','message_hash','wrong_terminal','tampered_stage','ready_state','wrong_context'])
def test_rejects_unproven_publication(fixture, mutation):
    f=fixture; r=f['recovery']
    if mutation=='wrong_pin': f['expected']='0'*64
    elif mutation=='tampered_stage':
        p=f['child']/'b2/response.json'; row=json.loads(p.read_bytes()); row['output']['bad']=True; write(p,row)
    elif mutation=='ready_state':
        p=f['root']/'states'/f"{f['request_id']}.json"; row=json.loads(p.read_bytes()); row['status']='READY'; write(p,row)
    else:
        if mutation=='no_send': r['NO_SEND']=False
        elif mutation=='model_calls': r['model_calls']=1
        elif mutation=='partial': r['status']='RECOVERY_INCOMPLETE_NO_SEND'
        elif mutation=='message_hash': r['messages'][0]['text']='altered'
        elif mutation=='wrong_terminal': r['original_terminal_sha256']='0'*64
        elif mutation=='wrong_context':
            r['messages'][1]['personal_holder']={'state':'CONSUMED','ticker':'BAD'}
            r['messages_sha256']=digest(r['messages']);r['subjects'][0]['content_sha256']=digest(r['messages'][1])
        f['expected']=write(f['recovery_file'],r)
    with pytest.raises((ValueError,KeyError)):
        publish(f)
    assert not (f['root']/review.STORE).exists()


def test_read_rejects_mutated_original_and_review(fixture):
    f=fixture; receipt=publish(f); ref=receipt['research_reference']
    target=f['root']/review.STORE/(ref+'.json')
    raw=target.read_bytes()
    target.write_bytes(raw+b' ')
    assert lookup(f,ref)['status']=='RESEARCH_NOT_READY'
    target.write_bytes(raw)
    p=f['child']/'terminal.json'; p.write_bytes(p.read_bytes()+b' ')
    assert lookup(f,ref)['status']=='RESEARCH_NOT_READY'


def test_symlink_and_insecure_review_rejected(fixture):
    f=fixture; receipt=publish(f); ref=receipt['research_reference']
    target=f['root']/review.STORE/(ref+'.json')
    target.chmod(0o644)
    assert lookup(f,ref)['status']=='RESEARCH_NOT_READY'
    target.chmod(0o600)
    moved=target.with_suffix('.copy'); target.rename(moved); target.symlink_to(moved)
    assert lookup(f,ref)['status']=='RESEARCH_NOT_READY'


def test_existing_mcp_read_tool_dispatch(fixture, tmp_path):
    pytest.importorskip('mcp')
    import asyncio
    from types import SimpleNamespace
    from zipfile import ZipFile
    from mcp.types import CallToolRequestParams
    from app.stock_chart_research_mcp import create_server, SAVED_RESEARCH

    f=fixture; receipt=publish(f)
    directory=tmp_path/'input'; directory.mkdir(mode=0o700)
    archive=tmp_path/'empty.zip'
    with ZipFile(archive,'w') as z:
        z.writestr('MANIFEST.json','{"files":{}}')
    catalog={'research':{}}
    jobs=SimpleNamespace(root=f['root'],catalog_snapshot=lambda:(catalog,None))
    server=create_server(directory,archive=archive,archive_sha=sha256(archive.read_bytes()).hexdigest(),
                         research_catalog=catalog,enable_ticker_research=True,jobs=jobs,authenticated_research_ingress=True)
    handler=server.get_request_handler('tools/call').handler
    def call(ref,ticker):
        value=asyncio.run(handler(None,CallToolRequestParams(name=SAVED_RESEARCH,arguments=dict(
            ticker=ticker,research_reference=ref))))
        assert not value.is_error
        return value.structured_content
    assert call(receipt['research_reference'],f['ticker'])['status']=='RESEARCH_RECOVERY_READY'
    assert call(f['ref'],f['ticker'])['status']=='RESEARCH_NOT_READY'
    assert call(receipt['research_reference'],'005930')['status']=='RESEARCH_NOT_READY'
    assert catalog=={'research':{}}
