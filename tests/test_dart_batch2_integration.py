"""Run in installed project environment, with no production I/O or calls."""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
import zipfile

from app.services.bounded_financial_projection import reported_filing_context
from app.services.canonical_monitoring_input import economic_context, filing_observations, pass_a_filing_context
from app.services.dart_batch2_context import VERSION
from app.services.dart_report_artifact import DART_REPORT_URL
from app.services.detailed_stock_message_v2 import _cited_filing_rows
from app.services.unified_snapshot_contract import digest
from test_dart_batch2_context import P,F,document_xml,proof_rows


def source(tmp_path):
    plan=dict(P,provider='opendart',market='kr',dart_business_report=True,cutoff='2026-11-30T09:00:00+09:00')
    stream=BytesIO()
    with zipfile.ZipFile(stream,'w') as z:
        z.writestr(F['receipt_no']+'.xml',document_xml())
    raw=stream.getvalue();artifact='request-2-attempt-1.body'
    (tmp_path/artifact).write_bytes(raw)
    cfs=json.dumps(dict(status='000',list=proof_rows())).encode()
    (tmp_path/'current.body').write_bytes(cfs)
    frozen=dict(plan_sha256=digest(plan),method='GET',stage='dart_report',logical_id=2,filing=F,url=DART_REPORT_URL,params=dict(rcept_no=F['receipt_no']))
    (tmp_path/'request-2.plan.json').write_text(json.dumps(frozen))
    receipts=[dict(stage='statement',artifact='current.body',raw_sha256=sha256(cfs).hexdigest()),
        dict(stage='dart_report',plan_sha256=digest(plan),request_sha256=digest(frozen),logical_id=2,filing=F,artifact=artifact,
             finished_at=plan['cutoff'],attempt=1,HTTP_status=200,raw_sha256=sha256(raw).hexdigest())]
    acquisition=dict(selected_filings=[F],documents=[dict(artifact='current.body',filing=dict(role='current',basis='CFS',receipt_no=F['receipt_no']))],
        dart_report=dict(filing=F,status='CAPTURED',artifact=artifact))
    records=reported_filing_context(plan,acquisition,tmp_path,receipts)
    groups=[r for r in records if r['observation'].get('selection_version')==VERSION]
    assert len(groups)==1
    projection=dict(fields=[])
    view=dict(ticker=P['ticker'],market='kr',projection=projection,valuation_view={'security_id':P['security']['canonical_security_id']},
        selected_financial_owner=dict(owner_type='direct_opendart',issuer_identity=P['issuer'],monitored_security=P['ticker'],selected_projection_sha256=digest(projection)),
        packet={'stocks':[dict(ticker=P['ticker'],reported_filing_context=records,fact_catalog=[dict(fact_id='comparison:parent',fact_type='earnings_comparison',fields={'source_receipt':F['receipt_no']})])]})
    return view,groups[0]


def test_bound_table_through_source_a_and_economic_context(tmp_path):
    view,group=source(tmp_path);ref=group['ref_id']
    assert group['kind']=='DART_BUSINESS_EXCERPT_CONTEXT_ONLY' and 'numeric_registry_entry' not in group
    grant=dict(ref_id='canonical:comparison:parent',allowed_uses=['PASS_A_ARCHETYPE'])
    blind=pass_a_filing_context(view,dict(eligible_non_price_evidence=[grant],source_use_projection={'source_permissions':[grant]}))
    assert ref in {r['ref_id'] for r in blind}
    econ=economic_context(view,dict(decision_evidence=[],source_use_projection={'source_permissions':[]}),{})
    assert ref in {r['ref_id'] for r in econ['observations']}
    projected=next(r for r in econ['observations'] if r['ref_id']==ref)
    assert 'prior_line' not in str(projected) and 'prior_line' in str(group)
    rows=_cited_filing_rows(dict(economic_context=econ),dict(valuation_context={'business_evidence_refs':[]}),view)
    [row]=[r for r in rows if ref in r.source_fact_ids]
    assert '공시 부문별 비교' in row.text and not row.numeric_registry_keys
    econ['observations']=[r for r in econ['observations'] if r['ref_id']!=ref]
    assert all(ref not in r.source_fact_ids for r in _cited_filing_rows(dict(economic_context=econ),dict(valuation_context={'business_evidence_refs':[]}),view))


def test_tampered_table_or_cross_issuer_withheld(tmp_path):
    view,g=source(tmp_path);ref=g['ref_id']
    for owner in ('direct_sec','unsupported'):
        bad=deepcopy(view);bad['selected_financial_owner']['owner_type']=owner
        assert not any(r['ref_id']==ref for r in filing_observations(bad))
    g['observation']['comparison_table']['unit_scale']=99
    assert not any(r['ref_id']==ref for r in filing_observations(view))
